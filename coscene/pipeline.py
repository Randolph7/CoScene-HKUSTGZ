"""Demo v1 face contract: identical decoded PNG pixels locally and remotely."""
from __future__ import annotations

import hashlib
import io
import json
import math
import threading
import time
import importlib.metadata
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

MAX_SIDE = 1600
MAX_PIXELS = MAX_SIDE * MAX_SIDE
MAX_BYTES = 8 * 1024 * 1024
CONTRACT = "face-rgb-exif-lanczos1600-png-v1"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical_image(image):
    image = ImageOps.exif_transpose(image).convert("RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, "PNG")
    raw = buf.getvalue()
    if len(raw) > MAX_BYTES:
        raise ValueError("canonical input exceeds byte budget")
    return image, raw


def decode_input(raw, width, height):
    if not 0 < len(raw) <= MAX_BYTES or width * height > MAX_PIXELS:
        raise ValueError("input budget exceeded")
    with Image.open(io.BytesIO(raw)) as image:
        if image.format != "PNG" or image.mode != "RGB" or image.size != (width, height):
            raise ValueError("canonical input mismatch")
        if max(image.size) > MAX_SIDE:
            raise ValueError("input dimensions exceeded")
        return image.copy()


def validate_faces(faces, dim):
    if not isinstance(faces, list) or len(faces) > 512:
        raise ValueError("invalid face count")
    out = []
    for f in faces:
        box, score, emb = f["box"], f["score"], np.asarray(f["emb"], dtype=np.float32)
        if (len(box) != 4 or any(not math.isfinite(x) or not 0 <= x <= 1 for x in box)
                or box[0] > box[2] or box[1] > box[3]
                or not math.isfinite(score) or not 0 <= score <= 1
                or emb.shape != (dim,) or not np.isfinite(emb).all()
                or abs(float(np.linalg.norm(emb)) - 1) > 0.02):
            raise ValueError("invalid face output")
        out.append((tuple(box), score, emb))
    return out


class FacePipeline:
    """Wrap the existing backend; provider list is configuration, not per-op proof."""
    def __init__(self, face, face_id, demo_delay_ms=0):
        self.face = face
        self.demo_delay_ms = demo_delay_ms
        self.dim = 48 if face_id == "fake-face" else 512
        weights = [digest(Path(p).read_bytes()) for p in getattr(face, "weight_paths", [])]
        if face_id != "fake-face" and not weights:
            raise ValueError("face backend has no verifiable weight files")
        spec = {"contract": CONTRACT, "face": face_id, "weights": weights,
                "det_size": getattr(face, "size", None), "det_threshold": getattr(face, "thresh", None),
                # Git may check out CRLF on Windows and LF on Linux. Both must
                # advertise the same pipeline; preserve sensitivity to code changes.
                "implementation": digest(Path(__file__).with_name("embed.py").read_bytes().replace(b"\r\n", b"\n"))}
        self.pipeline_id = digest(json.dumps(spec, sort_keys=True).encode())
        self.backend = {"kind": "synthetic" if face_id == "fake-face" else "onnxruntime",
                        "synthetic_delay_ms": demo_delay_ms,
                        "session_providers": {name: getattr(face, name).get_providers()
                                              for name in ("det", "rec") if hasattr(face, name)},
                        "execution_evidence": "session configuration; no per-operator profiling"}
        self.backend['session_threads'] = {
            name: {'intra_op': getattr(face, name).get_session_options().intra_op_num_threads,
                   'inter_op': getattr(face, name).get_session_options().inter_op_num_threads}
            for name in ('det', 'rec') if hasattr(face, name)}
        for package in ("numpy", "Pillow", "onnxruntime-gpu", "onnxruntime", "opencv-python"):
            try:
                self.backend[package] = importlib.metadata.version(package)
            except importlib.metadata.PackageNotFoundError:
                pass
        self.runtime_profile_id = digest(json.dumps({"pipeline": self.pipeline_id, "backend": self.backend}, sort_keys=True).encode())

    def execute(self, raw, width, height):
        t0 = time.perf_counter()
        image = decode_input(raw, width, height)
        t1 = time.perf_counter()
        if self.demo_delay_ms:
            time.sleep(self.demo_delay_ms / 1000)
        faces = [{"box": list(b), "score": float(s), "emb": np.asarray(e).tolist()}
                 for b, s, e in self.face.faces(image)]
        validate_faces(faces, self.dim)
        return {"faces": faces, "timings": {"decode_ms": (t1 - t0) * 1000,
                "inference_post_ms": (time.perf_counter() - t1) * 1000}}


class Profile:
    def __init__(self, pipeline):
        self.lock = threading.Lock()
        self.pipeline = pipeline
        self.state, self.reason = "CALIBRATING", None
        self.samples, self.service_ms, self.residual_ms = 0, 1.0, 0.0
        self.calibration = []

    def observe(self, elapsed_ms):
        with self.lock:
            old = self.service_ms
            self.service_ms = max(0.1, elapsed_ms if not self.samples else old * 0.9 + elapsed_ms * 0.1)
            self.residual_ms = self.residual_ms * 0.9 + abs(elapsed_ms - old) * 0.1 if self.samples else 0
            self.samples += 1

    def snapshot(self):
        with self.lock:
            return {"state": self.state, "reason": self.reason,
                    "pipeline_id": self.pipeline.pipeline_id, "service_ms": self.service_ms,
                    "runtime_profile_id": self.pipeline.runtime_profile_id,
                    "margin_ms": self.residual_ms, "samples": self.samples,
                    "confidence": "low: small calibration sample; not a quality benchmark",
                    "calibration": self.calibration, "backend": self.pipeline.backend,
                    "dimension": self.pipeline.dim}

    def calibrate(self, paths):
        try:
            inputs = []
            if not paths and self.pipeline.dim != 48:
                raise ValueError("InsightFace requires --calibration-image with a detectable face")
            for path in paths:
                with Image.open(path) as img:
                    image, raw = canonical_image(img)
                inputs.append((raw, image.width, image.height))
            if not inputs:
                image, raw = canonical_image(Image.new("RGB", (640, 480), (96, 128, 192)))
                inputs.append((raw, image.width, image.height))
            found_face = False
            for raw, w, h in inputs:
                warm = self.pipeline.execute(raw, w, h)
                found_face |= bool(warm["faces"])
                self.calibration.append({"input_hash": digest(raw), "width": w, "height": h,
                                         "faces": len(warm["faces"])})
                for _ in range(3):
                    start = time.perf_counter()
                    self.pipeline.execute(raw, w, h)
                    self.observe((time.perf_counter() - start) * 1000)
            if not found_face:
                raise ValueError("no face detected: recognition path was not calibrated")
            self.state = "READY"
        except Exception as exc:
            self.state, self.reason = "UNAVAILABLE", str(exc)
