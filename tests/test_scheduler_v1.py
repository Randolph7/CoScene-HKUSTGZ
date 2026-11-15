import concurrent.futures
import copy
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import httpx

from coscene.api_v2 import install
from coscene.coordinator import Coordinator, source_version
from coscene.db import DB
from coscene.embed import FakeFace
from coscene.pipeline import FacePipeline, Profile, canonical_image, digest, validate_faces
from coscene.scheduler import Candidate, rank
from coscene.task_store import TaskStore
from coscene.worker import AdmissionError, Worker


def make_profile(delay=0):
    p = Profile(FacePipeline(FakeFace(), "fake-face", delay))
    p.calibrate([])
    return p


def make_spec(worker, task="task", attempt=1):
    img, raw = canonical_image(Image.new("RGB", (64, 48), "red"))
    return dict(task_id=task, owner_id="owner", item_id=task, source_version="v1",
                input_hash=digest(raw), pipeline_id=worker.profile.pipeline.pipeline_id,
                worker_boot_id=worker.boot_id, attempt=attempt, bytes=len(raw), width=64, height=48), raw


def wait_done(worker, spec, token):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = worker.status(spec["task_id"], spec["attempt"], token)
        if status["state"] not in {"RESERVED", "UPLOADING", "READY", "RUNNING"}:
            return status
        time.sleep(0.005)
    raise AssertionError("worker did not finish")


class RankingTests(unittest.TestCase):
    def test_bluebook_actual_ranking_core(self):
        a, b, upload, decisions, ends = 0, 0, 0, [], []
        for _ in range(10):
            options = [Candidate("A", False, a, 50, upload + 20, 5), Candidate("B", True, b, 200)]
            chosen = rank(options)[0]
            decisions.append(chosen.node_id)
            ends.append(chosen.finish_ms)
            if chosen.node_id == "A":
                upload += 20
                a = max(a, upload) + 50
            else:
                b += 200
        self.assertEqual("".join(decisions), "AAABAAAABA")
        self.assertEqual(max(ends), 425)

    def test_busy_weak_network_and_tie(self):
        local = Candidate("B", True, 0, 200)
        for remote in [Candidate("A", False, 600, 50, 20, 5), Candidate("A", False, 0, 50, 300, 5),
                       Candidate("A", False, 0, 195)]:
            self.assertEqual(rank([remote, local])[0], local)

    def test_invalid_quote(self):
        for value in [float("nan"), -1, float("inf")]:
            with self.assertRaises(ValueError):
                rank([Candidate("A", False, value, 50)])


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.worker = Worker(make_profile(), "worker", max_tasks=1)

    def tearDown(self):
        self.worker.close()

    def test_concurrent_last_slot(self):
        barrier = threading.Barrier(12)
        def reserve(i):
            spec, _ = make_spec(self.worker, str(i))
            barrier.wait()
            try:
                self.worker.reserve(spec)
                return True
            except AdmissionError:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            self.assertEqual(sum(pool.map(reserve, range(12))), 1)
        self.assertEqual(self.worker.load()["active"], 1)

    def test_idempotent_reservation_conflict_and_token(self):
        spec, raw = make_spec(self.worker)
        r = self.worker.reserve(spec)
        self.assertEqual(r["token"], self.worker.reserve(spec)["token"])
        with self.assertRaises(AdmissionError):
            self.worker.reserve(dict(spec, input_hash="different"))
        with self.assertRaises(AdmissionError):
            self.worker.status("task", 1, "wrong")
        self.assertEqual(self.worker.load()["active"], 1)

    def test_expired_reservation_releases(self):
        self.worker.lease_s = 0.01
        spec, _ = make_spec(self.worker)
        r = self.worker.reserve(spec)
        time.sleep(0.02)
        self.assertEqual(self.worker.load()["active"], 0)
        self.assertEqual(self.worker.status("task", 1, r["token"])["state"], "EXPIRED")

    def test_running_cancel_and_expiry_do_not_release(self):
        entered, release = threading.Event(), threading.Event()
        execute = self.worker.profile.pipeline.execute
        def blocking(*args):
            entered.set()
            release.wait(3)
            return execute(*args)
        self.worker.profile.pipeline.execute = blocking
        self.worker.lease_s = 0.02
        spec, raw = make_spec(self.worker)
        r = self.worker.reserve(spec)
        self.worker.claim_upload("task", 1, r["token"])
        self.worker.submit("task", 1, r["token"], raw)
        try:
            self.assertTrue(entered.wait(1))
            time.sleep(0.03)
            self.assertEqual(self.worker.cancel("task", 1, r["token"])["state"], "RUNNING")
            self.assertEqual(self.worker.load()["active"], 1)
            with self.assertRaises(AdmissionError):
                self.worker.reserve(make_spec(self.worker, "second")[0])
        finally:
            release.set()
        self.assertEqual(wait_done(self.worker, spec, r["token"])["state"], "DONE")
        self.assertEqual(self.worker.load()["active"], 0)

    def test_bad_hash_and_duplicate_upload(self):
        spec, raw = make_spec(self.worker)
        r = self.worker.reserve(spec)
        self.worker.claim_upload("task", 1, r["token"])
        with self.assertRaises(AdmissionError):
            self.worker.claim_upload("task", 1, r["token"])
        with self.assertRaises(AdmissionError):
            self.worker.submit("task", 1, r["token"], raw + b"x")
        self.assertEqual(self.worker.load()["active"], 0)

    def test_helper_disabled_does_not_disable_local(self):
        self.worker.helper = False
        spec, _ = make_spec(self.worker)
        with self.assertRaises(AdmissionError):
            self.worker.reserve(spec)
        self.worker.reserve(spec, local=True)

    def test_boot_and_work_budget(self):
        spec, _ = make_spec(self.worker)
        with self.assertRaises(AdmissionError):
            self.worker.reserve(dict(spec, worker_boot_id="old"))
        self.worker.max_work_ms = 0.001
        with self.assertRaises(AdmissionError):
            self.worker.reserve(spec)

    def test_query_uses_same_admission(self):
        spec, _ = make_spec(self.worker)
        self.worker.reserve(spec)
        with self.assertRaises(AdmissionError):
            self.worker.run_query(lambda: "hello")

    def test_upload_cancel_keeps_bytes_until_receiver_stops(self):
        self.worker.lease_s = 0.01
        spec, _ = make_spec(self.worker)
        r = self.worker.reserve(spec)
        self.worker.claim_upload("task", 1, r["token"])
        time.sleep(0.02)
        self.assertEqual(self.worker.cancel("task", 1, r["token"])["state"], "UPLOADING")
        self.assertEqual(self.worker.load()["reserved_bytes"], spec["bytes"])
        with self.assertRaises(AdmissionError):
            self.worker.reserve(make_spec(self.worker, "other")[0])
        self.worker.abort_upload("task", 1, r["token"])
        self.assertEqual(self.worker.load()["active"], 0)


class ContractTests(unittest.TestCase):
    def test_pipeline_fingerprint_ignores_checkout_line_endings_but_not_code_changes(self):
        ids = []
        for source in (b"def model():\n    return 1\n", b"def model():\r\n    return 1\r\n",
                       b"def model():\n    return 2\n"):
            with patch.object(Path, "read_bytes", return_value=source):
                ids.append(FacePipeline(FakeFace(), "fake-face").pipeline_id)
        self.assertEqual(ids[0], ids[1])
        self.assertNotEqual(ids[0], ids[2])

    def test_failed_calibration_is_unavailable(self):
        profile = make_profile()
        profile.calibrate([Path("definitely-missing-image.png")])
        self.assertEqual(profile.state, "UNAVAILABLE")
        worker = Worker(profile, "failed")
        try:
            with self.assertRaises(AdmissionError):
                worker.reserve(make_spec(worker)[0])
        finally:
            worker.close()

    def test_local_remote_identical_pixels_and_vectors(self):
        pipeline = FacePipeline(FakeFace(), "fake-face")
        img, raw = canonical_image(Image.new("RGB", (2400, 1800), (12, 80, 127)))
        self.assertEqual(img.size, (1600, 1200))
        remote = pipeline.execute(raw, *img.size)["faces"]
        self.assertEqual(remote[0]["emb"], FakeFace().faces(img)[0][2].tolist())
        with self.assertRaises(ValueError):
            pipeline.execute(raw, 10, 10)

    def test_reject_bad_vectors(self):
        for emb in [[float("nan")] * 48, [0] * 48, [1], [float("inf")] * 48]:
            with self.assertRaises(ValueError):
                validate_faces([dict(box=[0, 0, 1, 1], score=1, emb=emb)], 48)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.temp.name) / "index.db")
        self.store = TaskStore(self.db)
        self.identity = dict(task_id="t", owner_id="o", item_id="i", source_version="v",
                             input_hash="hash", pipeline_id="p")
        self.store.begin(self.identity, "photo.png")
        self.attempt = self.store.attempt("t", "worker", "boot", [])
        self.result = dict(self.identity, attempt=self.attempt, worker_boot_id="boot", state="DONE")
        self.meta = dict(mtime=1, size=2, taken_at=3, width=10, height=10)

    def tearDown(self):
        self.db.conn.close()
        self.temp.cleanup()

    def test_idempotent_commit_and_stable_photo_id(self):
        pid = self.store.commit(self.identity, self.result, self.meta, [])
        self.assertEqual(pid, self.store.commit(self.identity, self.result, self.meta, []))
        self.assertEqual(self.db.stats()["photos"], 1)
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM v2_commits").fetchone()[0], 1)
        self.assertEqual(pid, self.db.upsert_photo("photo.png", 2, 3, 4, 20, 20, None, []))

    def test_reject_wrong_identity_boot_attempt(self):
        for key in ["task_id", "owner_id", "item_id", "source_version", "input_hash", "pipeline_id", "worker_boot_id", "attempt"]:
            result = dict(self.result, **{key: 99 if key == "attempt" else "wrong"})
            with self.assertRaises(ValueError, msg=key):
                self.store.commit(self.identity, result, self.meta, [])
        self.assertEqual(self.db.stats()["photos"], 0)

    def test_reject_old_source_and_old_attempt(self):
        self.store.attempt("t", "worker", "boot", [])
        with self.assertRaises(ValueError):
            self.store.commit(self.identity, self.result, self.meta, [])
        newer = dict(self.identity, task_id="new", source_version="new")
        self.store.begin(newer, "photo.png")
        with self.assertRaises(ValueError):
            self.store.commit(self.identity, dict(self.result, attempt=2), self.meta, [])

    def test_transaction_rolls_back_photo_on_face_error(self):
        with self.assertRaises(ValueError):
            self.store.commit(self.identity, self.result, self.meta, [("invalid",)])
        self.assertEqual(self.db.stats()["photos"], 0)
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM v2_commits").fetchone()[0], 0)

    def test_attempt_survives_owner_restart(self):
        self.db.conn.close()
        self.db = DB(Path(self.temp.name) / "index.db")
        self.store = TaskStore(self.db)
        self.assertEqual(self.store.attempt("t", "worker", "newboot", []), 2)

    def test_reindex_after_photo_deleted(self):
        self.store.commit(self.identity, self.result, self.meta, [])
        self.db.delete_paths(["photo.png"])
        pid = self.store.commit(self.identity, self.result, self.meta, [])
        self.assertIsNotNone(self.db.photo(pid))


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / "test.png"
        self.image, self.raw = canonical_image(Image.new("RGB", (64, 48), "red"))
        self.path.write_bytes(self.raw)
        self.version = source_version(self.path)
        self.db = DB(self.root / "index.db")
        self.worker = Worker(make_profile(20), "local")
        cfg = SimpleNamespace(node_id="local", offload="never", peers=[])
        self.coordinator = Coordinator(cfg, self.db, self.worker, SimpleNamespace(list=lambda: []))
        stat = self.path.stat()
        self.meta = dict(mtime=stat.st_mtime, size=stat.st_size, taken_at=stat.st_mtime, width=64, height=48)

    def tearDown(self):
        self.worker.close()
        self.db.conn.close()
        self.temp.cleanup()

    def test_local_dispatch_and_repeat_commit(self):
        pid = self.coordinator.process(str(self.path), self.version, self.raw, self.meta)
        self.assertEqual(pid, self.coordinator.process(str(self.path), self.version, self.raw, self.meta))
        self.assertEqual(self.db.stats()["photos"], 1)
        self.assertEqual(self.coordinator.store.recent()[0]["state"], "COMMITTED")

    def test_changed_source_cannot_commit(self):
        self.path.write_bytes(self.raw + b"different")
        with self.assertRaises(RuntimeError):
            self.coordinator.process(str(self.path), self.version, self.raw, self.meta)
        self.assertEqual(self.db.stats()["photos"], 0)

    def test_rejected_remote_falls_back_without_upload(self):
        offers = [(Candidate("remote", False, 0, 0.1), "http://worker", "remote-boot"),
                  (Candidate("local", True, 0, 20), "", self.worker.boot_id)]
        calls = []
        def transport(request):
            calls.append(request.url.path)
            return httpx.Response(429, json={"detail": "busy"})
        client = httpx.Client(transport=httpx.MockTransport(transport))
        with patch.object(self.coordinator, "_offers", return_value=offers), patch("coscene.coordinator.httpx.Client", return_value=client):
            pid = self.coordinator.process(str(self.path), self.version, self.raw, self.meta)
        self.assertIsNotNone(self.db.photo(pid))
        self.assertEqual(calls, ["/api/v2/reservations"])
        self.assertEqual(self.coordinator.store.recent()[0]["attempt"], 2)

    def test_no_ready_path_stays_pending(self):
        self.worker.profile.state = "UNAVAILABLE"
        with self.assertRaises(RuntimeError):
            self.coordinator.process(str(self.path), self.version, self.raw, self.meta)
        self.assertEqual(self.db.stats()["photos"], 0)

    def test_explicit_compute_peer_excludes_unrelated_mdns(self):
        self.coordinator.cfg.offload = 'auto'
        self.coordinator.cfg.peers = ['http://selected']
        self.coordinator.mesh = SimpleNamespace(list=lambda: [dict(url='http://stale', helper=True)])
        requests = []
        def respond(request):
            requests.append(str(request.url))
            return httpx.Response(404)
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            offers = self.coordinator._offers(len(self.raw), client)
        self.assertEqual(requests, ['http://selected/api/v2/capabilities'])
        self.assertEqual(len(offers), 1)
        self.assertTrue(offers[0][0].local)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.worker = Worker(make_profile(), "worker")
        app = FastAPI()
        install(app, SimpleNamespace(worker=self.worker))
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.worker.close()

    def test_http_reserve_upload_poll(self):
        spec, raw = make_spec(self.worker)
        r = self.client.post("/api/v2/reservations", json=spec)
        self.assertEqual(r.status_code, 200)
        headers = {"X-Reservation-Token": r.json()["token"]}
        self.assertEqual(self.client.post("/api/v2/tasks/task/input?attempt=1", content=raw, headers=headers).status_code, 202)
        status = wait_done(self.worker, spec, r.json()["token"])
        self.assertEqual(status["state"], "DONE")
        self.assertEqual(len(status["result"]["faces"]), 1)
        self.assertEqual(self.client.get("/api/v2/tasks/task?attempt=1", headers=headers).json()["state"], "DONE")

    def test_oversize_before_decode_and_metadata_budget(self):
        spec, raw = make_spec(self.worker)
        r = self.client.post("/api/v2/reservations", json=spec).json()
        headers = {"X-Reservation-Token": r["token"]}
        response = self.client.post("/api/v2/tasks/task/input?attempt=1", content=raw + b"x", headers=headers)
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.worker.load()["active"], 0)
        self.assertEqual(self.client.post("/api/v2/reservations", content=b"x" * 17000).status_code, 413)

    def test_legacy_mode_has_no_v2(self):
        app = FastAPI()
        install(app, SimpleNamespace(worker=None))
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/v2/capabilities").status_code, 404)


class MeshListTests(unittest.TestCase):
    def test_mesh_only_lists_reachable_matching_nodes_and_rediscovers_them(self):
        from coscene import server

        local = dict(id="local", name="Local", models={"clip": "off"})
        peer = dict(id="peer", name="Peer", models={"clip": "off"})
        mode = 0

        def respond(request):
            if request.url.host == "peer" and mode == 0:
                raise httpx.ConnectError("offline", request=request)
            if request.url.host == "old-address":
                return httpx.Response(200, json=peer)
            if request.url.host == "bad-status":
                return httpx.Response(503, json=peer)
            return httpx.Response(200, json=peer)

        peers = [dict(id="peer", url="http://peer"), dict(id="stale", url="http://old-address"),
                 dict(id="peer", url="http://bad-status"), dict(id="peer", url="http://peer")]
        ctx = SimpleNamespace(mesh=SimpleNamespace(list=lambda: peers), cfg=SimpleNamespace(clip_id="off"))
        client_class = httpx.AsyncClient
        with TestClient(server.app) as client, patch.object(server, "ctx", ctx), patch.object(server, "info", return_value=local), patch.object(
            server.httpx, "AsyncClient", side_effect=lambda **kwargs: client_class(transport=httpx.MockTransport(respond), **kwargs)
        ):
            self.assertEqual([n["id"] for n in client.get("/api/mesh").json()["nodes"]], ["local"])
            mode = 1
            self.assertEqual([n["id"] for n in client.get("/api/mesh").json()["nodes"]], ["local", "peer"])


if __name__ == "__main__":
    unittest.main()
