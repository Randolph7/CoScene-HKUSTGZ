"""Local append-only transcript, active queue cursor and full-text recall."""
import json
import re
import sqlite3
from pathlib import Path

PAGE = 5
HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0002ffff]")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def segmented(text):
    return HAN.sub(r" \g<0> ", text)


class Recall:
    def __init__(self, path):
        Path(path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            PRAGMA cache_size=-2048;
            PRAGMA wal_autocheckpoint=256;
            PRAGMA temp_store=FILE;
            CREATE TABLE IF NOT EXISTS state(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                working TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
                cursor INTEGER NOT NULL DEFAULT 0, warned INTEGER NOT NULL DEFAULT 0);
            INSERT OR IGNORE INTO state(singleton) VALUES(1);
            CREATE TABLE IF NOT EXISTS history(
                id INTEGER PRIMARY KEY, batch INTEGER NOT NULL, payload TEXT NOT NULL,
                created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
            CREATE INDEX IF NOT EXISTS time_idx ON history(created,id);
            CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(body, content='');
        """)

    def close(self):
        self.db.close()

    def state(self):
        return self.db.execute("SELECT * FROM state").fetchone()

    def active(self):
        rows = self.db.execute("SELECT * FROM history WHERE id > ? ORDER BY id",
                               (self.state()["cursor"],))
        return [(row["id"], row["batch"], json.loads(row["payload"])) for row in rows]

    def add(self, messages):
        batch = self.db.execute("SELECT coalesce(max(id),0)+1 FROM history").fetchone()[0]
        for message in messages:
            row = self.db.execute("INSERT INTO history(batch,payload) VALUES(?,?)",
                                  (batch, encode(message)))
            if message["role"] in ("user", "assistant") and message.get("content"):
                self.db.execute("INSERT INTO words(rowid,body) VALUES(?,?)",
                                (row.lastrowid, segmented(message["content"])))
        return batch

    def search(self, query, page, before):
        if not isinstance(query, str) or not re.search(r"\w", query) or len(query) > 128:
            raise ValueError("query 需要 1 到 128 个字符，包含可检索文字")
        if type(page) is not int or not 1 <= page <= 10000:
            raise ValueError("page 必须是 1 到 10000 的整数")
        phrase = '"' + segmented(query.strip()).replace('"', '""') + '"'
        rows = self.db.execute("""
            SELECT history.* FROM words JOIN history ON history.id=words.rowid
            WHERE words MATCH ? AND words.rowid < ?
            ORDER BY bm25(words), history.id DESC LIMIT ? OFFSET ?
        """, (phrase, before, PAGE + 1, (page - 1) * PAGE)).fetchall()
        items = []
        for row in rows[:PAGE]:
            message = json.loads(row["payload"])
            text = message["content"]
            start = max(0, text.lower().find(query.strip().lower()) - 48)
            items.append(dict(id=row["id"], time=row["created"], role=message["role"],
                              text=text[start:start + 192]))
        return encode(dict(page=page, has_more=len(rows) > PAGE, items=items))
