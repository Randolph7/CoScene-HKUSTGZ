"""Background indexer: scans media folders, makes thumbnails, computes CLIP + face embeddings."""
from __future__ import annotations

import base64
import io
import os
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

import httpx
import numpy as np
from PIL import Image, ImageOps

from .activity import Activity

try:  # iPhone HEIC photos
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIF = True
except ImportError:
    HEIF = False

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"} | ({".heic", ".heif"} if HEIF else set())
THUMB = 480
MAX_SIDE = 1600   # downscale before face detection to keep a Pi responsive


def taken_at(img: Image.Image, fallback: float) -> float:
    try:
        exif = img.getexif()
        raw = exif.get_ifd(0x8769).get(36867) or exif.get(306)   # DateTimeOriginal / DateTime
        if raw:
            return datetime.strptime(str(raw).strip()[:19], "%Y:%m:%d %H:%M:%S").timestamp()
    except Exception:
        pass
    return fallback


class Indexer:
    def __init__(self, cfg, db, clip, face, text_compute=None, activity=None):
        self.cfg, self.db, self.clip, self.face = cfg, db, clip, face
        self.text_compute = text_compute
        self.activity = activity or Activity()
        self.status = {"state": "idle", "queued": 0, "done": 0, "last_scan": None,
                       "library": {"enabled": bool(cfg.media), "total": None, "done": 0, "phase": None}}
        self.scan_condition = threading.Condition()
        self.requested_scan = self.completed_scan = 0
        self.mesh = None   # set after the mesh starts; used to find helpers
        self.text_dispatch = None   # OCR + BGE placement, created on first use
        self.coordinator = None

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="indexer").start()

    def rescan(self):
        with self.scan_condition:
            self.requested_scan += 1
            self.scan_condition.notify()

    def snapshot(self):
        with self.scan_condition:
            return {**self.status, "rescan_pending": self.requested_scan > self.completed_scan}

    def _update_library(self, **changes):
        self.status["library"] = {**self.status["library"], **changes}

    def thumb_path(self, pid: int) -> Path:
        return self.cfg.data_dir / "thumbs" / f"{pid}.jpg"

    # ------------------------------------------------------------------
    def _scan(self, retry_errors):
        seen, todo = set(), []
        text_model = self.text_compute.model if self.text_compute is not None else None
        known = self.db.known_files(text_model)
        done = 0
        for root in self.cfg.media:
            if not root.exists():
                print(f"[index] media folder missing: {root}")
                continue
            for dirpath, dirnames, files in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fn in files:
                    if Path(fn).suffix.lower() not in EXTS or fn.startswith("."):
                        continue
                    p = os.path.join(dirpath, fn)
                    if p in seen:
                        continue
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    seen.add(p)
                    row = known.get(p)
                    if row is None or (row["mtime"], row["size"]) != (st.st_mtime, st.st_size):
                        todo.append((p, st.st_mtime, st.st_size))
                    elif row["error"] is not None or row["face_error"] is not None:
                        if retry_errors:
                            todo.append((p, st.st_mtime, st.st_size))
                    elif self.clip is not None and not row["clip_done"]:
                        todo.append((p, st.st_mtime, st.st_size))
                    elif text_model is None or row["text_done"]:
                        done += 1
        gone = [p for p in known if p not in seen]
        return todo, gone, len(seen), done

    def _process_batch(self, batch):
        if self.coordinator is not None:
            from concurrent.futures import ThreadPoolExecutor
            # Bounded owner window: at most four payloads and outstanding dispatches.
            with ThreadPoolExecutor(max_workers=min(4, len(batch))) as pool:
                return sum(pool.map(self._process_v2, batch))
        imgs, metas = [], []
        for path, mtime, size in batch:
            try:
                with Image.open(path) as original:
                    ts = taken_at(original, mtime)
                    img = ImageOps.exif_transpose(original).convert("RGB")
                img.thumbnail((MAX_SIDE, MAX_SIDE))
                imgs.append(img)
                metas.append((path, mtime, size, ts))
            except Exception as e:
                self.db.upsert_photo(path, mtime, size, None, None, None, None, [], error=str(e)[:200])
        if not imgs:
            return 0
        results = self._offload(imgs) or self._local(imgs, metas)
        succeeded = 0
        for img, (path, mtime, size, ts), (vec, faces, error) in zip(imgs, metas, results):
            pid = self.db.upsert_photo(path, mtime, size, ts, img.width, img.height, vec, faces, face_error=error)
            t = img.copy()
            t.thumbnail((THUMB, THUMB))
            t.save(self.thumb_path(pid), "JPEG", quality=82)
            if error is None and (self.clip is None or vec is not None):
                succeeded += 1
        return succeeded

    def _process_v2(self, item):
        from .coordinator import source_version
        from .pipeline import canonical_image
        path, mtime, size = item
        try:
            preparation_start = time.perf_counter()
            version = source_version(path)
            with Image.open(path) as original:
                if original.width * original.height > 40_000_000:
                    raise ValueError("source image exceeds 40 megapixels")
                ts = taken_at(original, mtime)
                image, raw = canonical_image(original)
            if source_version(path) != version:
                raise ValueError("source changed during preparation")
            stat = Path(path).stat()
            if stat.st_mtime != mtime or stat.st_size != size:
                raise ValueError("source changed since scan")
            meta = dict(mtime=mtime, size=size, taken_at=ts, width=image.width, height=image.height,
                        preparation_ms=(time.perf_counter() - preparation_start) * 1000)
            pid = self.coordinator.process(path, version, raw, meta)
            image.thumbnail((THUMB, THUMB))
            image.save(self.thumb_path(pid), "JPEG", quality=82)
            self.status["scheduler"] = "eft"
            return True
        except Exception as exc:
            # No success/error photo row: next scan can retry after a device recovers.
            self.status["last_error"] = str(exc)[:300]
            print(f"[eft] deferred {Path(path).name}: {exc}")
            return False

    # ------------------------------------------------------------ compute
    def _local(self, imgs, metas):
        self.status["helper"] = None
        vecs = [None] * len(imgs)
        if self.clip is not None:
            with self.activity.track("clip", photos=len(imgs)):
                vecs = self.clip.images(imgs)
        out = []
        for img, meta, vec in zip(imgs, metas, vecs):
            faces = []
            error = None
            if self.face is not None:
                try:
                    with self.activity.track("face"):
                        faces = self.face.faces(img)
                except Exception as e:
                    print(f"[index] face error {meta[0]}: {e}")
                    error = str(e)[:200] or type(e).__name__
            out.append((vec, faces, error))
        return out

    def _pick_helper(self):
        """Most powerful idle peer with the same models, clearly stronger than us."""
        if self.cfg.offload == "never" or self.mesh is None:
            return None
        cands = [p for p in self.mesh.list()
                 if p.get("helper", True) and p.get("clip") == self.cfg.clip_id
                 and p.get("face") == self.cfg.face_id
                 and float(p.get("power", 1)) >= 1.5 * self.cfg.power]
        best, best_key = None, None
        for p in cands:
            try:
                q = httpx.get(f"{p['url']}/api/info", timeout=2, trust_env=False).json()["compute"]["queue"]
            except Exception:
                continue
            key = (q, -float(p.get("power", 1)))
            if best_key is None or key < best_key:
                best, best_key = p, key
        return best

    def _offload(self, imgs):
        """Send downscaled JPEGs (not originals) to a helper; get vectors back. None = do it locally."""
        helper = self._pick_helper()
        if helper is None:
            return None
        files, sent = [], 0
        for i, img in enumerate(imgs):
            small = img.copy()
            small.thumbnail((self.cfg.offload_side, self.cfg.offload_side))
            buf = io.BytesIO()
            small.save(buf, "JPEG", quality=85)
            sent += buf.tell()
            files.append(("images", (f"{i}.jpg", buf.getvalue(), "image/jpeg")))
        try:
            r = httpx.post(f"{helper['url']}/api/compute/index", timeout=120, trust_env=False,
                           data={"clip_model": self.cfg.clip_id, "face_model": self.cfg.face_id},
                           files=files, headers={"X-CoScene-Node": self.cfg.node_id})
            r.raise_for_status()
            items = r.json()["items"]
        except Exception as e:
            print(f"[index] offload to {helper['name']} failed ({e}); indexing locally")
            return None
        dec = lambda s: None if s is None else np.frombuffer(base64.b64decode(s), dtype=np.float32)
        self.status["helper"] = helper["name"]
        self.status["offloaded"] = self.status.get("offloaded", 0) + len(items)
        self.status["sent_kb"] = self.status.get("sent_kb", 0) + sent // 1024
        return [(dec(it["clip"]), [(tuple(f["box"]), f["score"], dec(f["emb"])) for f in it["faces"]], None)
                for it in items]

    def _index_text(self):
        """OCR + BGE for photos without text vectors. Each photo is placed by earliest finish
        time (TextDispatcher, same ranking as the face EFT) with one photo in flight per
        execution target, so a slower local node works alongside a busy faster peer."""
        from concurrent.futures import ThreadPoolExecutor
        from .text_compute import MAX_IMAGE_BYTES
        from .text_dispatch import TextDispatcher

        if self.text_dispatch is None:
            self.text_dispatch = TextDispatcher(self.cfg, self.mesh, self.text_compute)
        model = self.text_compute.model
        progress = threading.Lock()

        def one(row):
            try:
                path = Path(row["path"])
                with path.open("rb") as image:
                    before = os.fstat(image.fileno())
                    if (before.st_mtime, before.st_size) != (row["mtime"], row["size"]):
                        return 0
                    raw = image.read(MAX_IMAGE_BYTES + 1)
                if len(raw) > MAX_IMAGE_BYTES:
                    return 0
                text, vector = self.text_dispatch.run(raw)
                after = path.stat()
                if ((after.st_mtime, after.st_size) == (before.st_mtime, before.st_size)
                        and self.db.set_photo_text(row, model, text, vector)):
                    if row["face_error"] is None and (self.clip is None or row["clip_done"]):
                        with progress:
                            self._update_library(done=self.status["library"]["done"] + 1)
                    return 1
            except Exception as exc:
                print(f"[text] indexing deferred for {Path(row['path']).name}: {exc}")
            return 0

        rows = list(self.db.pending_text(model))
        if not rows:
            return
        with ThreadPoolExecutor(max_workers=self.text_dispatch.window()) as pool:
            indexed = sum(pool.map(one, rows))
        self.status["text"] = self.text_dispatch.snapshot()
        if indexed:
            print(f"[text] indexed {indexed} photos, placed {self.status['text']['placed']}", flush=True)

    def _scan_once(self, retry_errors=False):
        self.status["state"] = "scanning"
        self._update_library(phase=None)
        todo, gone, total, done = self._scan(retry_errors)
        if gone and self.cfg.media:
            self.db.delete_paths(gone)
        todo.sort(key=lambda t: -t[1])          # newest first: demo-friendly
        self._update_library(total=total, done=done, phase="photos")
        self.status.update(state="indexing", queued=len(todo), done=0)
        bs = self.cfg.batch_size
        t0 = time.time()
        for i in range(0, len(todo), bs):
            succeeded = self._process_batch(todo[i:i + bs])
            self.status["done"] = min(i + bs, len(todo))
            if self.text_compute is None:
                done += succeeded
                self._update_library(done=done)
        if todo:
            dt = time.time() - t0
            print(f"[index] {len(todo)} photos in {dt:.1f}s ({len(todo) / max(dt, 1e-6):.1f} img/s)")
        if self.text_compute is not None:
            self._update_library(phase="text")
            self._index_text()
        self._update_library(phase=None)

    def _loop(self):
        if self.cfg.offload != "never":
            time.sleep(4)   # let mDNS find helpers before the first (largest) indexing pass
        while True:
            with self.scan_condition:
                scan_request = self.requested_scan
            try:
                self._scan_once(retry_errors=scan_request > self.completed_scan)
                outcome = {"state": "idle", "last_scan": time.time()}
            except Exception:
                traceback.print_exc()
                outcome = {"state": "error"}
            with self.scan_condition:
                self.completed_scan = scan_request
                self.status.update(outcome)
                self.scan_condition.wait_for(
                    lambda: self.requested_scan > self.completed_scan, timeout=self.cfg.scan_interval)
