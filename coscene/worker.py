"""One physical execution lane shared by calibration, queries and v2 indexing.

The in-memory worker is boot-scoped. Owner-side SQLite survives restarts.
Running work NEVER releases capacity on a lease timeout or cancel request.
"""
from __future__ import annotations

import secrets
import threading
import time
import uuid

from .pipeline import MAX_BYTES, MAX_PIXELS, MAX_SIDE, digest
from .activity import Activity

ACTIVE = {"RESERVED", "UPLOADING", "READY", "RUNNING"}
TERMINAL = {"DONE", "FAILED", "CANCELLED", "EXPIRED"}
IDENTITY = ("task_id", "owner_id", "item_id", "source_version", "input_hash", "pipeline_id", "attempt")


class AdmissionError(Exception):
    def __init__(self, reason, status=409):
        super().__init__(reason)
        self.status = status


class Worker:
    def __init__(self, profile, node_id, helper=True, max_tasks=8, max_work_ms=4000,
                 max_bytes=32 * 1024 * 1024, lease_s=10, result_ttl_s=120, activity=None):
        self.profile, self.node_id, self.helper = profile, node_id, helper
        self.activity = activity or Activity()
        self.boot_id = uuid.uuid4().hex
        self.max_tasks, self.max_work_ms, self.max_bytes = max_tasks, max_work_ms, max_bytes
        self.lease_s, self.result_ttl_s = lease_s, result_ttl_s
        self.cv = threading.Condition(threading.RLock())
        self.records, self.seq, self.query_burst = {}, 0, 0
        self.closed = False
        self.thread = threading.Thread(target=self._loop, daemon=True, name="compute-lane")
        self.thread.start()

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify_all()
        self.thread.join(timeout=5)

    def _finish(self, record, state):
        record.update(state=state, finished=time.monotonic())
        record.pop("raw", None)
        record.pop("callback", None)
        self.seq += 1
        self.cv.notify_all()

    def _expire(self):
        now = time.monotonic()
        for record in self.records.values():
            if record["state"] == "RESERVED" and record["expires"] < now:
                self._finish(record, "EXPIRED")
        for key, record in list(self.records.items()):
            if record["state"] in TERMINAL and now - record["finished"] > self.result_ttl_s:
                del self.records[key]

    def capabilities(self):
        return {"schema_version": 2, "node_id": self.node_id, "boot_id": self.boot_id,
                "helper": self.helper, "resource_domain": "node-shared-single-slot",
                "profile": self.profile.snapshot()}

    def load(self):
        with self.cv:
            self._expire()
            active = [r for r in self.records.values() if r["state"] in ACTIVE]
            ready_ms = sum(max(r["estimate_ms"] - (time.monotonic() - r["started"]) * 1000,
                               r["estimate_ms"] * 0.1) if r["state"] == "RUNNING" else r["estimate_ms"]
                           for r in active)
            return {"boot_id": self.boot_id, "seq": self.seq, "ttl_ms": 1000,
                    "ready_ms": ready_ms, "admitted_work_ms": sum(r["estimate_ms"] for r in active),
                    "reserved_bytes": sum(r["spec"]["bytes"] for r in active), "active": len(active),
                    "running": sum(r["state"] == "RUNNING" for r in active),
                    "max_tasks": self.max_tasks, "max_work_ms": self.max_work_ms,
                    "max_bytes": self.max_bytes}

    def reserve(self, spec, local=False, query=False):
        with self.cv:
            self._expire()
            if self.closed:
                raise AdmissionError("worker stopping", 503)
            if not local and not self.helper:
                raise AdmissionError("helper disabled", 403)
            profile = self.profile.snapshot()
            if profile["state"] != "READY":
                raise AdmissionError(profile["reason"] or "profile not ready", 503)
            if spec.get("worker_boot_id") != self.boot_id or spec.get("pipeline_id") != profile["pipeline_id"]:
                raise AdmissionError("boot or pipeline mismatch")
            if (any(not isinstance(spec.get(k), str) or not 0 < len(spec[k]) <= 256 for k in IDENTITY[:-1])
                    or type(spec.get("attempt")) is not int or not 1 <= spec["attempt"] <= 1000000
                    or any(type(spec.get(k)) is not int or spec[k] < 1 for k in ("bytes", "width", "height"))
                    or spec["bytes"] > MAX_BYTES or spec["width"] * spec["height"] > MAX_PIXELS
                    or max(spec["width"], spec["height"]) > MAX_SIDE):
                raise AdmissionError("invalid task or input budget", 422)
            key = (spec["task_id"], spec["attempt"])
            if key in self.records:
                record = self.records[key]
                if record["spec"] != spec:
                    raise AdmissionError("attempt identity conflict")
                return self._public(record, token=True)
            # Refuse when result cache is full; never evict active work to make room.
            if len(self.records) >= 256:
                raise AdmissionError("result cache full; retry later", 429)
            load = self.load()
            estimate = max(0.1, profile["service_ms"] + profile["margin_ms"])
            if (load["active"] >= self.max_tasks or load["admitted_work_ms"] + estimate > self.max_work_ms
                    or load["reserved_bytes"] + spec["bytes"] > self.max_bytes):
                raise AdmissionError("capacity exhausted", 429)
            record = {"spec": dict(spec), "token": secrets.token_urlsafe(24), "state": "RESERVED",
                      "expires": time.monotonic() + self.lease_s, "created": time.monotonic(),
                      "estimate_ms": estimate, "priority": "query" if query else "background"}
            self.records[key] = record
            self.seq += 1
            return self._public(record, token=True)

    def _public(self, record, token=False):
        reply = {k: record["spec"][k] for k in IDENTITY}
        reply.update(worker_boot_id=self.boot_id, state=record["state"],
                     quote_ms=record["estimate_ms"], lease_ms=max(0, (record["expires"] - time.monotonic()) * 1000))
        if token:
            reply["token"] = record["token"]
        for k in ("result", "error"):
            if k in record:
                reply[k] = record[k]
        return reply

    def _get(self, task_id, attempt, token):
        self._expire()
        record = self.records.get((task_id, attempt))
        if record is None:
            raise AdmissionError("unknown attempt or expired result", 404)
        if not secrets.compare_digest(record["token"], token):
            raise AdmissionError("invalid reservation token", 403)
        return record

    def status(self, task_id, attempt, token):
        with self.cv:
            return self._public(self._get(task_id, attempt, token))

    def claim_upload(self, task_id, attempt, token):
        with self.cv:
            record = self._get(task_id, attempt, token)
            if record["state"] != "RESERVED":
                raise AdmissionError("upload already claimed or task no longer reserved")
            record["state"] = "UPLOADING"
            return dict(record["spec"], upload_timeout_s=max(0.001, record["expires"] - time.monotonic()))

    def abort_upload(self, task_id, attempt, token):
        """Called by the receiver after it stops reading, so memory is no longer in flight."""
        with self.cv:
            record = self._get(task_id, attempt, token)
            if record["state"] == "UPLOADING":
                self._finish(record, "CANCELLED")

    def submit(self, task_id, attempt, token, raw):
        with self.cv:
            record = self._get(task_id, attempt, token)
            if record["state"] != "UPLOADING":
                raise AdmissionError("task is not accepting input")
            if record.get("cancel_requested") or record["expires"] < time.monotonic():
                self._finish(record, "CANCELLED" if record.get("cancel_requested") else "EXPIRED")
                raise AdmissionError("upload cancelled or lease expired")
            spec = record["spec"]
            if len(raw) != spec["bytes"] or digest(raw) != spec["input_hash"]:
                self._finish(record, "FAILED")
                raise AdmissionError("input length or hash mismatch", 422)
            record.update(raw=raw, state="READY", ready=time.monotonic())
            self.seq += 1
            self.cv.notify_all()
            return self._public(record)

    def cancel(self, task_id, attempt, token):
        with self.cv:
            record = self._get(task_id, attempt, token)
            if record["state"] in {"RESERVED", "READY"}:
                self._finish(record, "CANCELLED")
            elif record["state"] == "UPLOADING":
                record["cancel_requested"] = True  # Charge bytes until receiver actually stops.
            # RUNNING stays charged until the actual backend invocation returns.
            return self._public(record)

    def run_query(self, callback, input_bytes=1):
        identity = uuid.uuid4().hex
        spec = dict(task_id=identity, owner_id=self.node_id, item_id=identity,
                    source_version="query", input_hash="query", pipeline_id=self.profile.pipeline.pipeline_id,
                    attempt=1, worker_boot_id=self.boot_id, bytes=input_bytes, width=1, height=1)
        reservation = self.reserve(spec, local=True, query=True)
        with self.cv:
            record = self._get(identity, 1, reservation["token"])
            record.update(state="READY", callback=callback, ready=time.monotonic())
            self.cv.notify_all()
            while record["state"] in ACTIVE:
                self.cv.wait(0.1)
            try:
                if record["state"] != "DONE":
                    raise AdmissionError(record.get("error", "query failed"), 503)
                return record["value"]
            finally:
                self.records.pop((identity, 1), None)

    def _loop(self):
        while True:
            with self.cv:
                self._expire()
                ready = [r for r in self.records.values() if r["state"] == "READY"]
                if not ready:
                    if self.closed:
                        return
                    self.cv.wait(0.1)
                    continue
                queries = [r for r in ready if r["priority"] == "query"]
                background = [r for r in ready if r["priority"] != "query"]
                pool = queries if queries and (self.query_burst < 4 or not background) else background
                record = min(pool, key=lambda r: r["ready"])
                self.query_burst = self.query_burst + 1 if record["priority"] == "query" else 0
                record.update(state="RUNNING", started=time.monotonic())
                self.seq += 1
            try:
                start = time.perf_counter()
                if "callback" in record:
                    record["value"] = record["callback"]()
                else:
                    spec = record["spec"]
                    with self.activity.track("face", spec["owner_id"]):
                        result = self.profile.pipeline.execute(record["raw"], spec["width"], spec["height"])
                    elapsed = (time.perf_counter() - start) * 1000
                    result["timings"].update(service_ms=elapsed,
                        queue_ms=(record["started"] - record["ready"]) * 1000)
                    result["backend"] = self.profile.pipeline.backend
                    record["result"] = result
                    self.profile.observe(elapsed)
                with self.cv:
                    self._finish(record, "DONE")
            except Exception as exc:
                with self.cv:
                    record["error"] = str(exc)[:300]
                    self._finish(record, "FAILED")
