"""SQLite storage for photos and faces, plus in-memory search matrices."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    taken_at REAL,
    width INTEGER, height INTEGER,
    clip BLOB,
    error TEXT
);
CREATE TABLE IF NOT EXISTS faces (
    id INTEGER PRIMARY KEY,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    x1 REAL, y1 REAL, x2 REAL, y2 REAL,
    score REAL,
    emb BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS faces_photo ON faces(photo_id);
CREATE TABLE IF NOT EXISTS photo_text (
    photo_id INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    recognized TEXT NOT NULL,
    embedding BLOB
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""

# caption columns (hybrid mode: a vision API describes each photo); added in place on old DBs
PHOTO_COLUMNS = {"caption": "TEXT", "tags": "TEXT", "slide_text": "TEXT",
                 "is_slide": "INTEGER", "cap_tries": "INTEGER DEFAULT 0", "cap_error": "TEXT",
                 "face_error": "TEXT"}


def to_blob(v: np.ndarray) -> bytes:
    return np.asarray(v, dtype=np.float32).tobytes()


def from_blob(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype=np.float32)


class DB:
    def __init__(self, path: Path):
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(photos)")}
        for col, typ in PHOTO_COLUMNS.items():
            if col not in have:
                self.conn.execute(f"ALTER TABLE photos ADD COLUMN {col} {typ}")
        self.conn.commit()
        self.version = 0          # bumped on every write so matrices can be rebuilt lazily
        self._mat_version = -1
        self._clip = None

    # ---------- model guard ----------
    def check_models(self, clip_id: str, face_id: str) -> None:
        """Embeddings from different models can't be compared: wipe the index if the model changed."""
        with self.lock:
            row = self.conn.execute("SELECT v FROM meta WHERE k='models'").fetchone()
            cur = f"{clip_id}|{face_id}"
            if row and row["v"] != cur:
                print(f"[db] model changed ({row['v']} -> {cur}); clearing index")
                self.conn.execute("DELETE FROM faces")
                self.conn.execute("DELETE FROM photos")
                if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='v2_commits'").fetchone():
                    self.conn.execute("DELETE FROM v2_commits")  # old commits no longer address live vectors
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('models', ?)", (cur,))
            self.conn.commit()

    # ---------- writes ----------
    def known_files(self, text_model=None) -> dict[str, sqlite3.Row]:
        with self.lock:
            return {r["path"]: r for r in self.conn.execute(
                "SELECT p.path, p.mtime, p.size, p.error, p.face_error, p.clip IS NOT NULL AS clip_done, "
                "t.photo_id IS NOT NULL AS text_done "
                "FROM photos p LEFT JOIN photo_text t ON t.photo_id=p.id AND t.model=? "
                "AND (t.recognized='' OR length(t.embedding)=2048)", (text_model,))}

    def delete_paths(self, paths: list[str]) -> None:
        with self.lock:
            self.conn.executemany("DELETE FROM photos WHERE path=?", [(p,) for p in paths])
            self.conn.commit()
            self.version += 1

    def upsert_photo(self, path: str, mtime: float, size: int, taken_at: float | None,
                     w: int | None, h: int | None, clip: np.ndarray | None,
                     faces: list[tuple[tuple[float, float, float, float], float, np.ndarray]],
                     error: str | None = None, *, face_error: str | None = None) -> int:
        with self.lock:
            with self.conn:
                pid = self._write_photo(path, mtime, size, taken_at, w, h, clip, faces, error, face_error)
            self.version += 1
            return pid

    def _write_photo(self, path, mtime, size, taken_at, w, h, clip, faces, error=None, face_error=None):
        """Caller owns lock and transaction. Preserve photo id across reindexing."""
        # JetPack 4.x ships SQLite 3.22, before UPSERT's ON CONFLICT DO UPDATE.
        # Both statements run under the caller's lock and transaction.
        values = (mtime, size, taken_at, w, h, to_blob(clip) if clip is not None else None, error)
        self.conn.execute(
            "INSERT OR IGNORE INTO photos (path,mtime,size,taken_at,width,height,clip,error) VALUES (?,?,?,?,?,?,?,?)",
            (path, *values))
        self.conn.execute(
            "UPDATE photos SET mtime=?,size=?,taken_at=?,width=?,height=?,clip=?,error=?,face_error=?,"
            "caption=NULL,tags=NULL,slide_text=NULL,is_slide=NULL,cap_tries=0,cap_error=NULL WHERE path=?",
            (*values, face_error, path))
        pid = self.conn.execute("SELECT id FROM photos WHERE path=?", (path,)).fetchone()[0]
        self.conn.execute("DELETE FROM photo_text WHERE photo_id=?", (pid,))
        self.conn.execute("DELETE FROM faces WHERE photo_id=?", (pid,))
        self.conn.executemany(
            "INSERT INTO faces (photo_id,x1,y1,x2,y2,score,emb) VALUES (?,?,?,?,?,?,?)",
            [(pid, *box, sc, to_blob(e)) for box, sc, e in faces])
        return pid

    # ---------- searchable text ----------
    def pending_text(self, model: str):
        with self.lock:
            return self.conn.execute(
                "SELECT p.id, p.path, p.mtime, p.size, p.face_error, p.clip IS NOT NULL AS clip_done FROM photos p "
                "LEFT JOIN photo_text t ON t.photo_id=p.id AND t.model=? "
                "AND (t.recognized='' OR length(t.embedding)=2048) "
                "WHERE p.error IS NULL AND t.photo_id IS NULL ORDER BY p.taken_at DESC", (model,)).fetchall()

    def set_photo_text(self, row, model, text, vector):
        with self.lock:
            with self.conn:
                written = self.conn.execute(
                    "INSERT OR REPLACE INTO photo_text (photo_id, model, recognized, embedding) "
                    "SELECT id, ?, ?, ? FROM photos WHERE id=? AND path=? AND mtime=? AND size=? AND error IS NULL",
                    (model, text, to_blob(vector) if vector is not None else None,
                     row["id"], row["path"], row["mtime"], row["size"])).rowcount
            if written:
                self.version += 1
            return bool(written)

    # ---------- captions ----------
    def uncaptioned(self, limit: int, max_tries: int):
        with self.lock:
            return self.conn.execute(
                "SELECT id, path FROM photos WHERE error IS NULL AND caption IS NULL AND cap_tries < ?"
                " ORDER BY taken_at DESC LIMIT ?", (max_tries, limit)).fetchall()

    def set_caption(self, pid: int, caption: str, tags: list[str], slide_text: str, is_slide: bool):
        with self.lock:
            self.conn.execute(
                "UPDATE photos SET caption=?, tags=?, slide_text=?, is_slide=?, cap_error=NULL WHERE id=?",
                (caption, " | ".join(tags), slide_text, int(is_slide), pid))
            self.conn.commit()
            self.version += 1

    def caption_failed(self, pid: int, err: str):
        with self.lock:
            self.conn.execute("UPDATE photos SET cap_tries=cap_tries+1, cap_error=? WHERE id=?", (err, pid))
            self.conn.commit()

    # ---------- reads ----------
    def photo(self, pid: int):
        with self.lock:
            return self.conn.execute("SELECT * FROM photos WHERE id=?", (pid,)).fetchone()

    def photo_ocr(self, pid: int):
        with self.lock:
            row = self.conn.execute("SELECT recognized FROM photo_text WHERE photo_id=?", (pid,)).fetchone()
            return row["recognized"] if row else None

    def faces_of(self, pid: int):
        with self.lock:
            return self.conn.execute(
                "SELECT id, x1, y1, x2, y2, score FROM faces WHERE photo_id=?", (pid,)).fetchall()

    def face_vec(self, fid: int) -> np.ndarray | None:
        with self.lock:
            r = self.conn.execute("SELECT emb FROM faces WHERE id=?", (fid,)).fetchone()
            return from_blob(r["emb"]) if r else None

    def stats(self) -> dict:
        with self.lock:
            c = self.conn.execute(
                "SELECT COUNT(*) n, SUM(error IS NULL) ok, SUM(error IS NOT NULL) err,"
                " SUM(caption IS NOT NULL) cap, SUM(is_slide = 1) slides FROM photos"
            ).fetchone()
            f = self.conn.execute("SELECT COUNT(*) n FROM faces").fetchone()
            return {"photos": c["n"], "indexed": c["ok"] or 0, "errors": c["err"] or 0, "faces": f["n"],
                    "captioned": c["cap"] or 0, "slides": c["slides"] or 0}

    def matrices(self):
        """Return cached photo and face matrices, keyword fields, and model-tagged text vectors.
        Every indexed photo is included; photos without a CLIP vector get a zero row."""
        with self.lock:
            if self._mat_version == self.version and self._clip is not None:
                return self._clip
            rows = self.conn.execute(
                "SELECT p.id, p.taken_at, p.clip, p.caption, p.tags, p.slide_text, "
                "t.recognized, t.model, t.embedding FROM photos p "
                "LEFT JOIN photo_text t ON t.photo_id=p.id WHERE p.error IS NULL"
            ).fetchall()
            ids = np.array([r["id"] for r in rows], dtype=np.int64)
            taken = np.array([r["taken_at"] or 0 for r in rows], dtype=np.float64)
            dim = next((len(from_blob(r["clip"])) for r in rows if r["clip"]), 1)
            clip = np.zeros((len(rows), dim), np.float32)
            for i, r in enumerate(rows):
                if r["clip"]:
                    clip[i] = from_blob(r["clip"])
            # lower-cased text for keyword search: (caption + tags, slide text)
            texts = [(f"{r['caption'] or ''} {r['tags'] or ''}".lower(),
                      f"{r['slide_text'] or ''}\n{r['recognized'] or ''}".lower())
                     for r in rows]
            text_vectors = tuple((r["model"], from_blob(r["embedding"])) if r["embedding"] else None for r in rows)
            frows = self.conn.execute("SELECT id, photo_id, emb FROM faces").fetchall()
            fids = np.array([r["id"] for r in frows], dtype=np.int64)
            fpids = np.array([r["photo_id"] for r in frows], dtype=np.int64)
            fmat = (np.stack([from_blob(r["emb"]) for r in frows])
                    if frows else np.zeros((0, 1), np.float32))
            self._clip = (ids, taken, clip, fids, fpids, fmat, texts, text_vectors)
            self._mat_version = self.version
            return self._clip
