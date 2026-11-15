"""Bounded, in-memory telemetry for local model execution."""

from collections import deque
from contextlib import contextmanager
from threading import Lock
from time import monotonic, time


class Activity:
    def __init__(self):
        self.lock = Lock()
        self.active = {}
        self.recent = deque(maxlen=24)
        # Cumulative per-stage counters since start: the dashboard turns deltas into throughput.
        self.totals = {}
        self.flows = {}            # (stage, source) -> counters; sources are node ids or peer IPs
        self.started_at = time()

    @contextmanager
    def track(self, stage, source=None, photos=1):
        key = object()
        started = monotonic()
        task = dict(stage=stage, source=source, photos=photos)
        with self.lock:
            self.active[key] = task
        outcome = "done"
        try:
            yield
        except BaseException:
            outcome = "failed"
            raise
        finally:
            duration_ms = round((monotonic() - started) * 1000)
            with self.lock:
                self.active.pop(key)
                self.recent.appendleft(dict(task, outcome=outcome, finished_at=time(),
                                            duration_ms=duration_ms))
                t = self.totals.setdefault(stage, dict(done_tasks=0, done_photos=0, failed_tasks=0,
                                                       failed_photos=0, busy_ms=0))
                t[outcome + "_tasks"] += 1
                t[outcome + "_photos"] += photos
                t["busy_ms"] += duration_ms
                # who sent the work: lets the dashboard draw source -> executor flows per stage
                f = self.flows.setdefault((stage, source), dict(done_tasks=0, done_photos=0,
                                                                failed_tasks=0, failed_photos=0))
                f[outcome + "_tasks"] += 1
                f[outcome + "_photos"] += photos

    def snapshot(self):
        with self.lock:
            return dict(active=[task.copy() for task in self.active.values()],
                        recent=[task.copy() for task in self.recent])

    def totals_snapshot(self):
        with self.lock:
            return dict(started_at=self.started_at, stages={k: v.copy() for k, v in self.totals.items()},
                        flows=[dict(v, stage=stage, source=source) for (stage, source), v in self.flows.items()])
