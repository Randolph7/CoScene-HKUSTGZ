"""Earliest-finish-time placement for OCR + BGE, the text half of indexing.

Faces already go through the EFT coordinator (coordinator.py). Text used to go to "the
strongest peer", so a Jetson handed all OCR to the GPU PC and idled. This places every photo
with the same ranking function (scheduler.rank) over the same kind of quote:

    finish = max(ready, upload) + service + return + margin

for this node (local OCR) and every peer serving the same text model. Several photos are in
flight at once, so once the fast peer has a queue, the slower local node finishes sooner
and takes its share. Service times are measured: the local one at startup on a synthetic
slide, every target's afterwards as an EWMA of real requests; a peer's prior is scaled from
the local measurement by announced power until its first real result.
"""
from __future__ import annotations

import base64
import io
import threading
import time

import httpx
import numpy as np
from PIL import Image, ImageDraw

from .scheduler import Candidate, rank

PER_BYTE_PRIOR = 1000 / (10 * 1024 * 1024)   # ms per byte, 10 MB/s, as in coordinator.py
PEER_INFO_TTL = 2.0                          # s between /api/info reads of a peer's queue
UNREACHABLE_S = 30.0


def calibration_slide() -> bytes:
    """A representative slide photo for the local OCR + BGE timing."""
    img = Image.new("RGB", (1280, 720), (248, 249, 252))
    d = ImageDraw.Draw(img)
    for i, line in enumerate(["CoScene calibration slide", "Attention: Query Key Value",
                              "Softmax weights, weighted sum", "Distributed photo search"]):
        d.text((80, 120 + i * 120), line, fill=(20, 25, 40))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


class TextDispatcher:
    def __init__(self, cfg, mesh, text_compute):
        self.cfg, self.mesh, self.text = cfg, mesh, text_compute
        self.lock = threading.Lock()
        self.service = {}        # target ("local" or peer url) -> measured ms per photo
        self.inflight = {}       # target -> photos we have in flight there
        self.per_byte = {}       # peer url -> ms per byte
        self.rtt = {}            # peer url -> ms
        self.peer_info = {}      # peer url -> (queue, monotonic time read)
        self.unreachable = {}    # peer url -> monotonic time until skipped
        self.placed = {}         # target name -> photos placed there (status / dashboard)
        start = time.perf_counter()
        self.text.from_image(calibration_slide())
        self.service["local"] = (time.perf_counter() - start) * 1000
        print(f"[text] local OCR+BGE calibrated at {self.service['local']:.0f} ms/photo", flush=True)

    # ------------------------------------------------------------------ quotes
    def _peers(self):
        if getattr(self.cfg, "offload", "auto") == "never" or self.mesh is None:
            return []
        now = time.monotonic()
        return [p for p in self.mesh.list()
                if p.get("helper", True) and p.get("text") == self.text.model
                and self.unreachable.get(p["url"], 0) <= now]

    def _queue(self, url):
        q, at = self.peer_info.get(url, (0, 0))
        if time.monotonic() - at < PEER_INFO_TTL:
            return q
        try:
            start = time.perf_counter()
            r = httpx.get(url + "/api/info", timeout=httpx.Timeout(3, connect=1.5), trust_env=False)
            r.raise_for_status()
            q = int(r.json().get("compute", {}).get("queue", 0))
            self.rtt[url] = (time.perf_counter() - start) * 1000
        except httpx.HTTPError:
            self.unreachable[url] = time.monotonic() + UNREACHABLE_S
            raise
        self.peer_info[url] = (q, time.monotonic())
        return q

    def _choose(self, size):
        """Rank local and every reachable peer; reserve a slot on the winner."""
        quotes = {}
        local = self.service["local"]
        with self.lock:
            quotes["local"] = (Candidate(getattr(self.cfg, "node_id", "local"), True, self.inflight.get("local", 0) * local, local), None)
        for p in self._peers():
            url = p["url"]
            try:
                queue = self._queue(url)
            except httpx.HTTPError:
                continue
            with self.lock:
                svc = self.service.get(url) or local * float(getattr(self.cfg, "power", 1)) / max(float(p.get("power", 1)), 0.1)
                rtt = self.rtt.get(url, 5.0)
                cand = Candidate(p["id"], False, (queue + self.inflight.get(url, 0)) * svc, svc,
                                 upload_ms=size * self.per_byte.get(url, PER_BYTE_PRIOR) + rtt, return_ms=rtt)
            quotes[url] = (cand, p)
        best = rank([c for c, _ in quotes.values()])[0]
        target = next(k for k, (c, _) in quotes.items() if c is best)
        with self.lock:
            self.inflight[target] = self.inflight.get(target, 0) + 1
        return target, quotes[target][1], {k: round(c.finish_ms) for k, (c, _) in quotes.items()}

    def _measured(self, target, ms):
        with self.lock:
            old = self.service.get(target, ms)
            self.service[target] = 0.7 * old + 0.3 * ms
            self.inflight[target] = max(0, self.inflight.get(target, 1) - 1)

    # ------------------------------------------------------------------ work
    def run(self, raw):
        """OCR + BGE for one photo wherever it finishes first. Returns (text, vector or None)."""
        target, peer, quotes = self._choose(len(raw))
        if target != "local":
            start = time.perf_counter()
            try:
                r = httpx.post(target + "/api/compute/text", data={"text_model": self.text.model},
                               files={"image": ("photo.jpg", raw, "application/octet-stream")},
                               # lets the executor's dashboard attribute the work to this node
                               headers={"X-CoScene-Node": getattr(self.cfg, "node_id", "")},
                               timeout=httpx.Timeout(120, connect=3), trust_env=False)
                r.raise_for_status()
                j = r.json()
                total = (time.perf_counter() - start) * 1000
                upload = len(raw) * self.per_byte.get(target, PER_BYTE_PRIOR)
                self._measured(target, max(1.0, total - upload))
                vec = None if j.get("vec") is None else np.frombuffer(base64.b64decode(j["vec"]), dtype="<f4")
                if vec is None or vec.shape == (512,):
                    self._count(peer["name"])
                    return j.get("text") or "", vec
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                print(f"[text] {peer['name']} failed ({type(exc).__name__}); OCR locally", flush=True)
                self.unreachable[target] = time.monotonic() + UNREACHABLE_S
            with self.lock:
                self.inflight[target] = max(0, self.inflight.get(target, 1) - 1)
                self.inflight["local"] = self.inflight.get("local", 0) + 1
        start = time.perf_counter()
        try:
            return self.text.from_image(raw)
        finally:
            self._measured("local", (time.perf_counter() - start) * 1000)
            self._count(getattr(self.cfg, "name", "local"))

    def _count(self, name):
        with self.lock:
            self.placed[name] = self.placed.get(name, 0) + 1

    def window(self):
        """Photos in flight at once: one per execution target, so every target can be busy."""
        return max(1, min(4, 1 + len(self._peers())))

    def snapshot(self):
        with self.lock:
            return {"service_ms": {k: round(v) for k, v in self.service.items()}, "placed": dict(self.placed)}
