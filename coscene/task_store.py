"""Owner task/attempt journal and unique logical commit in the photo transaction."""
import json
import time

from .worker import IDENTITY

SCHEMA = """
CREATE TABLE IF NOT EXISTS v2_tasks (
 task_id TEXT PRIMARY KEY, path TEXT NOT NULL, identity TEXT NOT NULL,
 attempt INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS v2_current (path TEXT PRIMARY KEY, task_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS v2_attempts (
 task_id TEXT NOT NULL, attempt INTEGER NOT NULL, worker_boot_id TEXT NOT NULL,
 node_id TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL,
 PRIMARY KEY(task_id,attempt));
CREATE TABLE IF NOT EXISTS v2_commits (
 task_id TEXT PRIMARY KEY, photo_id INTEGER NOT NULL, committed REAL NOT NULL);
"""


class TaskStore:
    def __init__(self, db):
        self.db = db
        with db.lock, db.conn:
            db.conn.executescript(SCHEMA)

    def begin(self, identity, path):
        with self.db.lock, self.db.conn:
            self.db.conn.execute("INSERT OR IGNORE INTO v2_tasks VALUES (?,?,?,0,'PENDING',?)",
                                 (identity["task_id"], path, json.dumps(identity), time.time()))
            self.db.conn.execute("INSERT OR IGNORE INTO v2_current VALUES (?,?)",
                                 (path, identity["task_id"]))
            self.db.conn.execute("UPDATE v2_current SET task_id=? WHERE path=?", (identity["task_id"], path))

    def attempt(self, task_id, node_id, boot_id, quotes):
        with self.db.lock, self.db.conn:
            self.db.conn.execute("UPDATE v2_tasks SET attempt=attempt+1,state='DISPATCHING',updated=? WHERE task_id=?",
                                 (time.time(), task_id))
            attempt = self.db.conn.execute("SELECT attempt FROM v2_tasks WHERE task_id=?", (task_id,)).fetchone()[0]
            self.db.conn.execute("INSERT INTO v2_attempts VALUES (?,?,?,?,'DISPATCHING',?)",
                                 (task_id, attempt, boot_id, node_id, json.dumps({"quotes": quotes})))
            return attempt

    def record(self, task_id, attempt, state, detail):
        with self.db.lock, self.db.conn:
            row = self.db.conn.execute("SELECT detail FROM v2_attempts WHERE task_id=? AND attempt=?",
                                       (task_id, attempt)).fetchone()
            data = json.loads(row[0])
            data.update(detail)
            # Reservation tokens are credentials; keep them out of the review journal.
            data.pop("token", None)
            self.db.conn.execute("UPDATE v2_attempts SET state=?,detail=? WHERE task_id=? AND attempt=?",
                                 (state, json.dumps(data), task_id, attempt))
            self.db.conn.execute("UPDATE v2_tasks SET state=?,updated=? WHERE task_id=? AND attempt=?",
                                 (state, time.time(), task_id, attempt))

    def commit(self, identity, result, meta, faces):
        task_id = identity["task_id"]
        with self.db.lock, self.db.conn:
            task = self.db.conn.execute("SELECT * FROM v2_tasks WHERE task_id=?", (task_id,)).fetchone()
            attempt = self.db.conn.execute("SELECT * FROM v2_attempts WHERE task_id=? AND attempt=?",
                                           (task_id, result["attempt"])).fetchone()
            current = self.db.conn.execute("SELECT task_id FROM v2_current WHERE path=?", (task["path"],)).fetchone()
            if (json.loads(task["identity"]) != identity or current[0] != task_id or result["attempt"] != task["attempt"] or not attempt
                    or result["worker_boot_id"] != attempt["worker_boot_id"] or result["state"] != "DONE"
                    or any(result.get(k) != identity[k] for k in IDENTITY if k != "attempt")):
                raise ValueError("stale or mismatched result")
            existing = self.db.conn.execute("SELECT photo_id FROM v2_commits WHERE task_id=?", (task_id,)).fetchone()
            if existing:
                photo = self.db.conn.execute("SELECT path FROM photos WHERE id=?", (existing[0],)).fetchone()
                if photo and photo[0] == task["path"]:
                    self.db.conn.execute("UPDATE v2_tasks SET state='COMMITTED' WHERE task_id=?", (task_id,))
                    self.db.conn.execute("UPDATE v2_attempts SET state='COMMITTED' WHERE task_id=? AND attempt=?", (task_id, result["attempt"]))
                    return existing[0]
                self.db.conn.execute("DELETE FROM v2_commits WHERE task_id=?", (task_id,))
            pid = self.db._write_photo(task["path"], meta["mtime"], meta["size"], meta["taken_at"],
                                      meta["width"], meta["height"], None, faces)
            self.db.conn.execute("INSERT INTO v2_commits VALUES (?,?,?)", (task_id, pid, time.time()))
            self.db.conn.execute("UPDATE v2_tasks SET state='COMMITTED',updated=? WHERE task_id=?", (time.time(), task_id))
            self.db.conn.execute("UPDATE v2_attempts SET state='COMMITTED' WHERE task_id=? AND attempt=?",
                                 (task_id, result["attempt"]))
            self.db.version += 1
            return pid

    def recent(self, limit=30):
        with self.db.lock:
            rows = self.db.conn.execute(
                "SELECT t.task_id,t.attempt,t.state,t.updated,a.node_id,a.detail FROM v2_tasks t "
                "LEFT JOIN v2_attempts a ON t.task_id=a.task_id AND t.attempt=a.attempt "
                "ORDER BY t.updated DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r, detail=json.loads(r["detail"] or "{}")) for r in rows]
