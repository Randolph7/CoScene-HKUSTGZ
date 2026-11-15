"""Two real HTTP processes with synthetic face compute. No GPU claims or production data.

Run from repository root: python scripts/demo_v1.py [--keep-running]
All generated inputs, databases, logs and report.json stay under data/demo-v1/<run>/.
"""
import argparse
import json
import random
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from coscene.pipeline import canonical_image, digest


def wait_for(client, url, predicate, timeout=40):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            response = client.get(url)
            response.raise_for_status()
            result = response.json()
            if predicate(result):
                return result
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError("timed out waiting for " + url)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fast-port", type=int, default=8871)
    parser.add_argument("--owner-port", type=int, default=8872)
    parser.add_argument("--keep-running", action="store_true")
    args = parser.parse_args()
    if args.fast_port == args.owner_port:
        parser.error("ports must be distinct")
    for port in (args.fast_port, args.owner_port):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))  # Fail before starting if a port is in use.
    run = ROOT / "data" / "demo-v1" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    media = run / "media"
    media.mkdir(parents=True)
    procs, logs = [], []
    fast_url, owner_url = f"http://127.0.0.1:{args.fast_port}", f"http://127.0.0.1:{args.owner_port}"

    def launch(name, port, delay, extra=()):
        log = (run / (name + ".log")).open("w", encoding="utf-8")
        logs.append(log)
        command = [sys.executable, "-u", "-m", "coscene", "--name", name, "--port", str(port),
                   "--ip", "127.0.0.1", "--data", str(run / name), "--clip", "off", "--face", "fake",
                   "--captions", "off", "--llm", "off", "--scheduler", "eft", "--power", "1",
                   "--demo-delay-ms", str(delay), "--scan-interval", "3600", *extra]
        process = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        procs.append(process)
        return process

    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    report = {"kind": "synthetic_compute_real_http_not_gpu_benchmark", "seed": 42,
              "configured_delays_ms": {"fast": 200, "owner": 500}, "checks": {}}
    try:
        fast = launch("fast", args.fast_port, 200, ["--offload", "never"])
        launch("owner", args.owner_port, 500, ["--media", str(media), "--peer", fast_url])
        with httpx.Client(timeout=3, trust_env=False) as client:
            ready = lambda r: r["profile"]["state"] == "READY"
            fast_cap = wait_for(client, fast_url + "/api/v2/capabilities", ready)
            owner_cap = wait_for(client, owner_url + "/api/v2/capabilities", ready)
            report["profiles"] = {"fast": fast_cap, "owner": owner_cap}
            wait_for(client, owner_url + "/api/info", lambda r: r["index"]["last_scan"] is not None)
            rng = random.Random(42)
            for i in range(24):
                Image.new("RGB", (320, 240), tuple(rng.randint(20, 235) for _ in range(3))).save(media / f"image-{i:02}.png")
            start = time.perf_counter()
            client.post(owner_url + "/api/rescan").raise_for_status()
            info = wait_for(client, owner_url + "/api/info", lambda r: r["stats"]["photos"] == 24 and r["index"]["state"] == "idle")
            report["batch_elapsed_ms"] = (time.perf_counter() - start) * 1000
            review = client.get(owner_url + "/api/v2/review").json()
            counts = {"local": 0, "remote": 0}
            for task in review["tasks"]:
                assert task["state"] == "COMMITTED", task
                counts["local" if task["detail"]["local"] else "remote"] += 1
            assert all(counts.values()), counts
            report["distribution"] = counts
            report["checks"]["both_nodes_used"] = True
            report["first_batch_review"] = review

            # Hold admission capacity on fast worker, without pretending to execute GPU work.
            _, payload = canonical_image(Image.new("RGB", (64, 48), "blue"))
            reservations = []
            for i in range(8):
                spec = dict(task_id=f"busy-{i}", owner_id="demo-controller", item_id=f"busy-{i}",
                            source_version="v1", input_hash=digest(payload), pipeline_id=fast_cap["profile"]["pipeline_id"],
                            worker_boot_id=fast_cap["boot_id"], attempt=1, bytes=len(payload), width=64, height=48)
                response = client.post(fast_url + "/api/v2/reservations", json=spec)
                response.raise_for_status()
                reservations.append(response.json())
            Image.new("RGB", (320, 240), "blue").save(media / "busy.png")
            client.post(owner_url + "/api/rescan").raise_for_status()
            wait_for(client, owner_url + "/api/info", lambda r: r["stats"]["photos"] == 25 and r["index"]["state"] == "idle")
            busy = client.get(owner_url + "/api/v2/review").json()["tasks"][0]
            assert busy["detail"]["local"], busy
            report["checks"]["busy_fast_chooses_local"] = True
            report["busy_task"] = busy
            for reservation in reservations:
                client.post(fast_url + f"/api/v2/tasks/{reservation['task_id']}/cancel?attempt=1",
                            headers={"X-Reservation-Token": reservation["token"]}).raise_for_status()

            # The actual search API uses the same lane; generated images contain synthetic faces.
            with (media / "image-00.png").open("rb") as stream:
                response = client.post(owner_url + "/api/search", files={"selfie": ("query.png", stream, "image/png")}, timeout=10)
            response.raise_for_status()
            assert response.json()["results"], response.text
            report["checks"]["search_returns_results"] = True

            stop(fast)
            Image.new("RGB", (320, 240), "green").save(media / "offline.png")
            client.post(owner_url + "/api/rescan").raise_for_status()
            wait_for(client, owner_url + "/api/info", lambda r: r["stats"]["photos"] == 26 and r["index"]["state"] == "idle")
            offline = client.get(owner_url + "/api/v2/review").json()["tasks"][0]
            assert offline["detail"]["local"] and offline["state"] == "COMMITTED"
            report["checks"]["offline_helper_local_completion"] = True

            # Inspect the source database, not just an HTTP success flag.
            with sqlite3.connect(run / "owner" / "index.db") as conn:
                commits = conn.execute("SELECT count(*) FROM v2_commits").fetchone()[0]
                photos = conn.execute("SELECT count(*) FROM photos").fetchone()[0]
                assert commits == photos == 26, (commits, photos)
                report["database"] = {"unique_commits": commits, "photos": photos}
            report["checks"]["unique_source_commits"] = True
            report["final_review"] = client.get(owner_url + "/api/v2/review").json()
            (run / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            print(json.dumps({"report": str(run / "report.json"), "distribution": counts, "checks": report["checks"]}, ensure_ascii=False), flush=True)
            if args.keep_running:
                fast = launch("fast", args.fast_port, 200, ["--offload", "never"])
                wait_for(client, fast_url + "/api/v2/capabilities", ready)
                print(f"Review gallery: {owner_url} | JSON: {owner_url}/api/v2/review | Ctrl+C to stop", flush=True)
                while True:
                    time.sleep(1)
    finally:
        for process in reversed(procs):
            stop(process)
        for log in logs:
            log.close()
        print("Demo files retained at " + str(run), flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
