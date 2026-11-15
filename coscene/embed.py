"""Embedding backends. Every node in a mesh must use the same backends so scores are comparable."""
from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import numpy as np
from PIL import Image


def _norm(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32)
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.maximum(n, 1e-8)


# ---------------------------------------------------------------- CLIP (semantic)
class ClipEmbedder:
    """open_clip image/text encoder. Text encoding only runs on the node that receives the query."""

    def __init__(self, model: str, pretrained: str):
        import open_clip
        import torch

        self.torch = torch
        self.model, _, self.preprocess = open_clip.create_model_and_transforms(model, pretrained=pretrained)
        self.model.eval()
        self.tokenizer = open_clip.get_tokenizer(model)
        self.lock = threading.Lock()

    def images(self, imgs: list[Image.Image]) -> np.ndarray:
        with self.lock, self.torch.no_grad():
            x = self.torch.stack([self.preprocess(i) for i in imgs])
            return _norm(self.model.encode_image(x).float().numpy())

    def text(self, q: str) -> np.ndarray:
        with self.lock, self.torch.no_grad():
            return _norm(self.model.encode_text(self.tokenizer([q])).float().numpy())[0]


class FakeClip:
    """Dependency-free stand-in for dev/testing: a 4x4 color grid. Understands a few color words."""

    COLORS = {"red": (1, 0, 0), "红": (1, 0, 0), "green": (0, 1, 0), "绿": (0, 1, 0),
              "blue": (0, 0, 1), "蓝": (0, 0, 1), "white": (1, 1, 1), "白": (1, 1, 1),
              "yellow": (1, 1, 0), "黄": (1, 1, 0), "black": (0.05, 0.05, 0.05), "黑": (0.05, 0.05, 0.05)}

    def images(self, imgs: list[Image.Image]) -> np.ndarray:
        out = [np.asarray(i.convert("RGB").resize((4, 4)), dtype=np.float32).reshape(-1) / 255 + 0.01
               for i in imgs]
        return _norm(np.stack(out))

    def text(self, q: str) -> np.ndarray:
        hits = [c for w, c in self.COLORS.items() if w in q.lower()]
        if hits:
            rgb = np.mean(hits, axis=0)
        else:  # deterministic pseudo-random color for unknown words
            h = hashlib.sha256(q.encode()).digest()
            rgb = np.frombuffer(h[:3], dtype=np.uint8).astype(np.float32) / 255
        return _norm(np.tile(np.asarray(rgb, np.float32) + 0.01, 16))


# ---------------------------------------------------------------- faces
MODEL_URL = "https://github.com/deepinsight/insightface/releases/download/v0.7/{name}.zip"
MODEL_DIR = Path.home() / ".coscene" / "models"
# ArcFace 112x112 reference positions of eyes, nose tip, mouth corners
ARCFACE_DST = np.array([[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
                        [41.5493, 92.3655], [70.7299, 92.2041]], dtype=np.float32)


def ensure_model_pack(name: str) -> Path:
    """Download + unzip an InsightFace model pack (buffalo_l / buffalo_s) once."""
    d = MODEL_DIR / name
    if not list(d.rglob("*.onnx")):
        import io as _io
        import zipfile

        import httpx
        print(f"[embed] downloading {name} face models ...")
        r = httpx.get(MODEL_URL.format(name=name), follow_redirects=True, timeout=600)
        r.raise_for_status()
        d.mkdir(parents=True, exist_ok=True)
        zipfile.ZipFile(_io.BytesIO(r.content)).extractall(d)
    return d


class FaceEmbedder:
    """InsightFace SCRFD detector + ArcFace recognizer (512-d), run directly on onnxruntime.
    Same models as the `insightface` package, without its compiled extension (no MSVC needed)."""

    def __init__(self, model: str, det_size: int = 640, det_thresh: float = 0.5):
        import cv2
        import onnxruntime as ort

        self.cv2 = cv2
        d = ensure_model_pack(model)
        det = next(d.rglob("det_*.onnx"))
        rec = next(d.rglob("w600k_*.onnx"))
        self.weight_paths = (det, rec)
        if hasattr(ort, "preload_dlls"):      # onnxruntime-gpu >= 1.21: use CUDA/cuDNN from pip nvidia-* wheels
            try:
                ort.preload_dlls()
            except Exception:
                pass
        prefer = ["CUDAExecutionProvider", "CoreMLExecutionProvider", "CPUExecutionProvider"]
        providers = [p for p in prefer if p in ort.get_available_providers()]
        self.det = ort.InferenceSession(str(det), providers=providers)
        self.rec = ort.InferenceSession(str(rec), providers=providers)
        print(f"[embed] face models on {self.det.get_providers()[0]}")   # CPU fallback shows here
        self.det_in = self.det.get_inputs()[0].name
        self.rec_in = self.rec.get_inputs()[0].name
        self.size, self.thresh = det_size, det_thresh
        self.lock = threading.Lock()

    # -------- detection (SCRFD, strides 8/16/32, 2 anchors per cell)
    def _detect(self, bgr: np.ndarray):
        cv2, S = self.cv2, self.size
        h, w = bgr.shape[:2]
        scale = min(S / w, S / h)
        nw, nh = int(w * scale), int(h * scale)
        canvas = np.zeros((S, S, 3), np.uint8)
        canvas[:nh, :nw] = cv2.resize(bgr, (nw, nh))
        blob = cv2.dnn.blobFromImage(canvas, 1 / 128, (S, S), (127.5, 127.5, 127.5), swapRB=True)
        outs = self.det.run(None, {self.det_in: blob})
        outs = [o[0] if o.ndim == 3 else o for o in outs]
        boxes, scores, kpss = [], [], []
        for i, stride in enumerate((8, 16, 32)):
            sc, bb, kp = outs[i].reshape(-1), outs[i + 3] * stride, outs[i + 6] * stride
            g = S // stride
            centers = np.stack(np.mgrid[:g, :g][::-1], axis=-1).reshape(-1, 2).astype(np.float32) * stride
            centers = np.repeat(centers, 2, axis=0)
            keep = sc >= self.thresh
            c, bb, kp = centers[keep], bb[keep], kp[keep]
            boxes.append(np.hstack([c - bb[:, :2], c + bb[:, 2:4]]))
            kpss.append((np.repeat(c, 5, axis=0).reshape(-1, 10) + kp).reshape(-1, 5, 2))
            scores.append(sc[keep])
        boxes, scores, kpss = np.vstack(boxes) / scale, np.concatenate(scores), np.vstack(kpss) / scale
        if len(scores) == 0:
            return []
        xywh = np.hstack([boxes[:, :2], boxes[:, 2:] - boxes[:, :2]])
        idx = cv2.dnn.NMSBoxes(xywh.tolist(), scores.tolist(), self.thresh, 0.4)
        return [(boxes[i], float(scores[i]), kpss[i]) for i in np.array(idx).reshape(-1)]

    # -------- recognition (align 5 landmarks -> 112x112 -> ArcFace)
    def _embed(self, bgr: np.ndarray, kps: np.ndarray) -> np.ndarray:
        cv2 = self.cv2
        M, _ = cv2.estimateAffinePartial2D(kps.astype(np.float32), ARCFACE_DST, method=cv2.LMEDS)
        face = cv2.warpAffine(bgr, M, (112, 112), borderValue=0)
        blob = cv2.dnn.blobFromImage(face, 1 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
        return _norm(self.rec.run(None, {self.rec_in: blob})[0][0])

    def faces(self, img: Image.Image):
        """Return [((x1,y1,x2,y2) normalized 0..1, det_score, unit embedding)]."""
        rgb = np.asarray(img.convert("RGB"))
        bgr = np.ascontiguousarray(rgb[:, :, ::-1])
        h, w = rgb.shape[:2]
        out = []
        with self.lock:
            for (x1, y1, x2, y2), score, kps in self._detect(bgr):
                box = (max(0.0, float(x1) / w), max(0.0, float(y1) / h),
                       min(1.0, float(x2) / w), min(1.0, float(y2) / h))
                out.append((box, score, self._embed(bgr, kps)))
        return out


class FakeFace:
    """Treats the image center as one 'face'. Lets the face-search flow be tested without models."""

    def __init__(self):
        self.clip = FakeClip()

    def faces(self, img: Image.Image):
        w, h = img.size
        crop = img.crop((w // 4, h // 4, 3 * w // 4, 3 * h // 4))
        return [((0.25, 0.25, 0.75, 0.75), 0.99, self.clip.images([crop])[0])]


def make_clip(cfg):
    if cfg.clip_backend == "off":
        return None
    if cfg.clip_backend == "fake":
        return FakeClip()
    print(f"[embed] loading CLIP {cfg.clip_model}/{cfg.clip_pretrained} (first run downloads weights)")
    return ClipEmbedder(cfg.clip_model, cfg.clip_pretrained)


def make_face(cfg):
    if cfg.face_backend == "off":
        return None
    if cfg.face_backend == "fake":
        return FakeFace()
    print(f"[embed] loading InsightFace {cfg.face_model} (first run downloads weights)")
    return FaceEmbedder(cfg.face_model)
