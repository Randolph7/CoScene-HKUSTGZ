"""Bounded owner-side dispatch using measured local and fresh remote offers."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import httpx

from .pipeline import digest, validate_faces
from .scheduler import Candidate, rank
from .task_store import TaskStore
from .worker import AdmissionError


def source_version(path):
    path = Path(path)
    before = path.stat()
    if before.st_size > 64 * 1024 * 1024:
        raise ValueError("source file exceeds 64 MiB demo limit")
    checksum = digest(path.read_bytes())
    after = path.stat()
    if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
        raise ValueError("source changed while reading")
    return f"{after.st_mtime_ns}:{after.st_size}:{checksum}"


class Coordinator:
    def __init__(self, cfg, db, worker, mesh):
        self.cfg, self.worker, self.mesh = cfg, worker, mesh
        self.store = TaskStore(db)
        self.network = {}
        self.unreachable = {}     # url -> monotonic time until which it is skipped
        self.select_lock = threading.Lock()

    def _offers(self, size, client):
        profile = self.worker.profile.snapshot()
        offers = []
        def add_local():
            if profile["state"] == "READY":
                load = self.worker.load()
                offers.append((Candidate(self.cfg.node_id, True, load["ready_ms"], profile["service_ms"],
                                         margin_ms=profile["margin_ms"]), "", self.worker.boot_id))
        if self.cfg.offload == "never":
            add_local()
            return offers
        snapshots = []
        # Explicit peers pin the EFT experiment topology. Discovery is still used
        # for search, and for compute when no explicit peers were configured.
        peers = set(self.cfg.peers) if self.cfg.peers else {
            p["url"] for p in self.mesh.list() if p.get("helper", True)}
        # Bounded discovery cost. URLs are freshly probed; stale mDNS advertisements do not grant admission.
        for url in sorted(peers)[:4]:
            # A peer that just failed to connect (left the Wi-Fi, stale mDNS entry) is skipped
            # for 30 s. Otherwise its connect timeout ages every other offer past its 1 s TTL
            # and EFT silently degrades to local-only.
            if self.unreachable.get(url, 0) > time.monotonic():
                continue
            try:
                start = time.perf_counter()
                cap_response = client.get(url + "/api/v2/capabilities")
                cap_response.raise_for_status()
                cap = cap_response.json()
                rtt = (time.perf_counter() - start) * 1000
                p = cap["profile"]
                if (cap["schema_version"] != 2 or not cap["helper"] or cap["node_id"] == self.cfg.node_id
                        or p["state"] != "READY" or p["pipeline_id"] != profile["pipeline_id"]):
                    continue
                load_response = client.get(url + "/api/v2/load")
                load_response.raise_for_status()
                remote = load_response.json()
                if remote["boot_id"] != cap["boot_id"]:
                    continue
                # Initial bandwidth prior is conservative and explicit; updated from completed transfers.
                per_byte = self.network.get(url, 1000 / (10 * 1024 * 1024))
                candidate = Candidate(cap["node_id"], False, remote["ready_ms"], p["service_ms"],
                                      size * per_byte + rtt, rtt, margin_ms=p["margin_ms"])
                _ = candidate.finish_ms  # Reject NaN/negative/malformed quotes.
                snapshots.append((candidate, url, cap["boot_id"], time.monotonic(), min(1000, remote["ttl_ms"])))
            except httpx.TransportError:
                self.unreachable[url] = time.monotonic() + 30
                continue
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                continue
        offers.extend((c, url, boot) for c, url, boot, received, ttl in snapshots
                      if (time.monotonic() - received) * 1000 <= ttl)
        add_local()  # Local load must be current after possibly slow network probes.
        return offers

    def process(self, path, version, raw, meta):
        process_start = time.perf_counter()
        identity = dict(owner_id=self.cfg.node_id, item_id=digest(str(Path(path).resolve()).encode()),
                        source_version=version, input_hash=digest(raw),
                        pipeline_id=self.worker.profile.pipeline.pipeline_id)
        identity["task_id"] = digest(json.dumps(identity, sort_keys=True).encode())
        self.store.begin(identity, str(path))
        errors = []
        excluded = set()
        with httpx.Client(timeout=2, trust_env=False) as client:
            for _ in range(3):
                reservation, chosen = None, None
                attempt = None
                try:
                    start = time.perf_counter()
                    # Serialize selection+reservation across this owner's small in-flight window.
                    with self.select_lock:
                        offers = self._offers(len(raw), client)
                        offers = [o for o in offers if o[0].node_id not in excluded or o[0].local]
                        if not offers:
                            raise AdmissionError("no ready compatible execution path", 503)
                        ordered = rank([o[0] for o in offers])
                        best = ordered[0]
                        chosen = next(o for o in offers if o[0] is best)
                        candidate, url, boot_id = chosen
                        quotes = [dict(node_id=c.node_id, local=c.local, finish_ms=c.finish_ms,
                                       ready_ms=c.ready_ms, service_ms=c.service_ms,
                                       upload_ms=c.upload_ms, return_ms=c.return_ms, margin_ms=c.margin_ms)
                                  for c in ordered]
                        attempt = self.store.attempt(identity["task_id"], candidate.node_id, boot_id, quotes)
                        spec = dict(identity, attempt=attempt, worker_boot_id=boot_id, bytes=len(raw),
                                    width=meta["width"], height=meta["height"])
                        decision_ms = (time.perf_counter() - start) * 1000
                        if candidate.local:
                            reservation = self.worker.reserve(spec, local=True)
                        else:
                            reply = client.post(url + "/api/v2/reservations", json=spec)
                            reply.raise_for_status()
                            reservation = reply.json()
                    token = reservation["token"]
                    self.store.record(identity["task_id"], attempt, "RESERVED", {"local": candidate.local})
                    if candidate.local:
                        self.worker.claim_upload(identity["task_id"], attempt, token)
                        self.worker.submit(identity["task_id"], attempt, token, raw)
                    else:
                        transfer_start = time.perf_counter()
                        response = client.post(url + f"/api/v2/tasks/{identity['task_id']}/input",
                                               params={"attempt": attempt}, headers={"X-Reservation-Token": token},
                                               content=raw, timeout=10)
                        response.raise_for_status()
                        sample = max(0.0, (time.perf_counter() - transfer_start) * 1000) / len(raw)
                        with self.select_lock:
                            old = self.network.get(url, sample)
                            self.network[url] = 0.9 * old + 0.1 * sample
                    deadline = time.monotonic() + 30
                    while True:
                        if candidate.local:
                            result = self.worker.status(identity["task_id"], attempt, token)
                        else:
                            reply = client.get(url + f"/api/v2/tasks/{identity['task_id']}",
                                               params={"attempt": attempt}, headers={"X-Reservation-Token": token})
                            reply.raise_for_status()
                            result = reply.json()
                        if result["state"] == "DONE":
                            break
                        if result["state"] in {"FAILED", "CANCELLED", "EXPIRED"}:
                            raise ValueError("worker ended task: " + result["state"])
                        if time.monotonic() >= deadline:
                            raise TimeoutError("attempt budget exceeded")
                        time.sleep(0.02)
                    if result["attempt"] != attempt:
                        raise ValueError("attempt mismatch")
                    faces = validate_faces(result["result"]["faces"], self.worker.profile.pipeline.dim)
                    if source_version(path) != version:
                        raise ValueError("source changed before commit")
                    elapsed = (time.perf_counter() - start) * 1000
                    self.store.record(identity["task_id"], attempt, "VALIDATED",
                                      {"dispatch_to_result_ms": elapsed, "decision_ms": decision_ms,
                                       "timings": result["result"]["timings"]})
                    commit_start = time.perf_counter()
                    pid = self.store.commit(identity, result, meta, faces)
                    self.store.record(identity["task_id"], attempt, "COMMITTED",
                                      {"commit_ms": (time.perf_counter() - commit_start) * 1000,
                                       "preparation_ms": meta.get("preparation_ms", 0),
                                       "elapsed_ms": (time.perf_counter() - process_start) * 1000 + meta.get("preparation_ms", 0)})
                    return pid
                except (AdmissionError, httpx.HTTPError, ValueError, KeyError, TypeError, OSError) as exc:
                    errors.append(str(exc)[:200])
                    if chosen and not chosen[0].local:
                        excluded.add(chosen[0].node_id)
                    if attempt is not None:
                        self.store.record(identity["task_id"], attempt, "RETRY_WAIT", {"error": errors[-1]})
                    if reservation and chosen:
                        try:
                            if chosen[0].local:
                                self.worker.cancel(identity["task_id"], attempt, reservation["token"])
                            else:
                                client.post(chosen[1] + f"/api/v2/tasks/{identity['task_id']}/cancel",
                                            params={"attempt": attempt}, headers={"X-Reservation-Token": reservation["token"]})
                        except (AdmissionError, httpx.HTTPError):
                            pass  # Next attempt invalidates late results; remote RUNNING keeps its slot.
                    time.sleep(0.1)
        raise RuntimeError("bounded dispatch failed: " + "; ".join(errors))
