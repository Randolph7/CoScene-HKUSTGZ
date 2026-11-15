"""Local PP-OCR and BGE text compute for CoScene peers."""

import io
import threading

import numpy as np
from PIL import Image, ImageOps

from .activity import Activity


MODEL = "bge-small-zh-v1.5"
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 12_000_000
MIN_CONFIDENCE = 0.5   # RapidOCR line score; lower lines are mostly noise on photos of slides


class TextCompute:
    model = MODEL

    def __init__(self, model_dir, cuda, activity=None):
        import onnxruntime as ort
        from rapidocr_onnxruntime import RapidOCR
        from tokenizers import Tokenizer

        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        gpu = "CUDAExecutionProvider"
        providers = ["CPUExecutionProvider"]
        if cuda:
            providers.insert(0, (gpu, {"cudnn_conv_algo_search": "HEURISTIC"}))
        self.ocr = RapidOCR(det_use_cuda=cuda, cls_use_cuda=cuda, rec_use_cuda=cuda,
                            intra_op_num_threads=4, inter_op_num_threads=1)
        self.session = ort.InferenceSession(str(model_dir / "bge-small-zh.onnx"), options, providers=providers)
        self.tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.inputs = [item.name for item in self.session.get_inputs()]
        self.lock = threading.RLock()
        sessions = {"det": self.ocr.text_det.infer.session, "cls": self.ocr.text_cls.infer.session,
                    "rec": self.ocr.text_rec.session.session, "bge": self.session}
        self.providers = {name: session.get_providers() for name, session in sessions.items()}
        if cuda and any(gpu not in value for value in self.providers.values()):
            raise RuntimeError(f"OCR+BGE CUDA provider unavailable: {self.providers}")
        self.activity = Activity()
        # Check the complete backend before making the model discoverable.
        image = Image.new("RGB", (320, 128), "white")
        with io.BytesIO() as buffer:
            image.save(buffer, format="PNG")
            self.from_image(buffer.getvalue())
        self.encode("局域网文本算力")
        self.activity = activity or Activity()

    def encode(self, text, source=None, photos=0):
        tokens = self.tokenizer.encode(text)
        inputs = {"input_ids": tokens.ids, "attention_mask": tokens.attention_mask,
                  "token_type_ids": tokens.type_ids}
        feed = {name: np.asarray([inputs[name]], dtype=np.int64) for name in self.inputs}
        with self.lock:
            with self.activity.track("bge", source, photos):
                vector = self.session.run(None, feed)[0][0, 0, :]
                norm = float(np.linalg.norm(vector))
                if vector.shape != (512,) or not np.isfinite(norm) or norm <= 0:
                    raise RuntimeError("invalid BGE embedding")
        return (vector / norm).astype("<f4")

    def from_image(self, raw, source=None):
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > MAX_PIXELS:
                raise ValueError("image exceeds pixel limit")
            rgb = np.asarray(ImageOps.exif_transpose(image).convert("RGB"))
        with self.lock:
            with self.activity.track("ocr", source):
                lines, _ = self.ocr(np.ascontiguousarray(rgb[:, :, ::-1]))
            # keep confident lines only, top-to-bottom then left-to-right
            kept = sorted((line[0][0][1], line[0][0][0], line[1]) for line in lines or []
                          if float(line[2]) >= MIN_CONFIDENCE)
            text = "\n".join(t for _, _, t in kept)
            return text, self.encode(text, source, photos=1) if text else None

    def encode_query(self, text):
        return self.encode("为这个句子生成表示以用于检索相关文章：" + text)
