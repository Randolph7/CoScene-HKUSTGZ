import concurrent.futures
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from coscene.activity import Activity
from coscene import server


class MonitorTests(unittest.TestCase):
    def test_parallel_failure_cleans_up_without_losing_other_sources(self):
        activity = Activity()
        entered = threading.Barrier(5)
        release = threading.Event()

        def work(number):
            with activity.track("bge", f"source-{number}", photos=0 if number == 0 else 1):
                entered.wait(timeout=5)
                if not release.wait(timeout=5):
                    raise TimeoutError("test did not release workers")
                if number == 1:
                    raise ValueError("inference failure")

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(work, number) for number in range(4)]
            try:
                entered.wait(timeout=5)
                snapshot = activity.snapshot()
                self.assertEqual(len(snapshot["active"]), 4)
                self.assertEqual(sum(task["photos"] for task in snapshot["active"]), 3)
                snapshot["active"][0]["source"] = "changed-by-reader"
                self.assertNotIn("changed-by-reader", [task["source"] for task in activity.snapshot()["active"]])
            finally:
                release.set()
            for number, future in enumerate(futures):
                if number == 1:
                    with self.assertRaises(ValueError):
                        future.result(timeout=5)
                else:
                    future.result(timeout=5)

        snapshot = activity.snapshot()
        self.assertEqual(snapshot["active"], [])
        self.assertEqual({task["source"] for task in snapshot["recent"]}, {f"source-{i}" for i in range(4)})
        self.assertEqual(sum(task["outcome"] == "failed" for task in snapshot["recent"]), 1)
        for _ in range(30):
            with activity.track("ocr"):
                pass
        self.assertEqual(len(activity.snapshot()["recent"]), 24)

    def test_monitor_resolves_owner_and_ambiguous_ip_and_disabled_models(self):
        activity = Activity()
        peers = [dict(id="jetson-owner", name="jetson", url="http://192.168.1.20:8765"),
                 dict(id="jetson-eft", name="jetson-eft", url="http://192.168.1.20:8882"),
                 dict(id="pc-owner", name="pc", url="http://192.168.1.30:8765")]
        ctx = SimpleNamespace(activity=activity, cfg=SimpleNamespace(name="gpu", node_id="local-id"),
                              mesh=SimpleNamespace(self_url="http://192.168.1.10:8765", list=lambda: peers),
                              text_compute=None)
        for source in (None, "192.168.1.10", "jetson-owner", "192.168.1.20", "192.168.1.30"):
            with activity.track("face", source):
                pass
        with patch.object(server, "ctx", ctx):
            result = server.api_monitor()
        labels = {task["source"]: task["source_label"] for task in result["recent"]}
        self.assertEqual(labels[None], "gpu · 本机")
        self.assertEqual(labels["192.168.1.10"], "gpu · 本机")
        self.assertEqual(labels["jetson-owner"], "jetson")
        self.assertEqual(labels["192.168.1.20"], "192.168.1.20")
        self.assertEqual(labels["192.168.1.30"], "pc · 192.168.1.30")
        self.assertFalse(result["ocr"]["enabled"])
        self.assertFalse(result["bge"]["enabled"])
        self.assertIsNone(result["bge"]["model"])
        self.assertTrue(all("source_label" not in task for task in activity.snapshot()["recent"]))
