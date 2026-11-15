"""Photo understanding via a vision API (hybrid mode): faces stay on-device, but each node sends
its own photos (downscaled) to a vision model - DeepSeek by default, or Claude / Qwen / any
OpenAI-compatible one - which writes a Chinese caption, tags and any slide / whiteboard / screen
text. Search then matches keywords against that text locally.

Runs as its own background worker so indexing (faces, thumbnails) never waits on the network,
and a weak Raspberry Pi needs no compute for it - only a network connection."""
from __future__ import annotations

import base64
import io
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageOps

SIDE = 1280         # long side sent to the API: enough to read slide text, small enough to be cheap
MAX_TRIES = 3

CAPTION_SCHEMA = {
    "type": "object",
    "properties": {
        "caption": {"type": "string",
                    "description": "1-2 sentences in Simplified Chinese: the scene, activity, setting, "
                                   "how many people and what they are doing."},
        "tags": {"type": "array", "items": {"type": "string"},
                 "description": "8-15 short search tags, mixing Chinese and English synonyms "
                                "(e.g. 蛋糕, cake, 生日, birthday, 合影, group photo)."},
        "is_slide": {"type": "boolean",
                     "description": "True if the main subject is a presentation slide, whiteboard, "
                                    "projector screen or document."},
        "slide_text": {"type": "string",
                       "description": "All legible text on any slide/whiteboard/screen/sign, verbatim, "
                                      "in its original language. Empty if none."},
    },
    "required": ["caption", "tags", "is_slide", "slide_text"],
    "additionalProperties": False,
}

PROMPT = ("Describe this photo for a search index. Describe people generically (clothing, pose, "
          "activity, how many) - do not guess who they are. Transcribe any visible slide, "
          "whiteboard or screen text exactly.")


def _jpeg_b64(path: str) -> str:
    img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    img.thumbnail((SIDE, SIDE))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


class ClaudeCaptioner:
    def __init__(self, model: str):
        import anthropic
        self.client = anthropic.Anthropic()   # ANTHROPIC_API_KEY or an `ant auth login` profile
        self.model = model

    def describe(self, path: str) -> dict:
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=4000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": CAPTION_SCHEMA}},
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": _jpeg_b64(path)}},
                {"type": "text", "text": PROMPT},
            ]}],
        )
        if resp.stop_reason == "refusal":
            raise RuntimeError("model declined this photo")
        return json.loads(next(b.text for b in resp.content if b.type == "text"))


JSON_EXAMPLE = ('{"caption": "几个人围着桌子切生日蛋糕，背景有气球。", '
                '"tags": ["蛋糕", "cake", "生日", "birthday", "派对", "party"], '
                '"is_slide": false, "slide_text": ""}')


class OpenAICaptioner:
    """Any OpenAI-compatible vision model - DeepSeek (`deepseek-flash`), Qwen-VL, ..."""

    def __init__(self, provider: str, model: str):
        from .openai_compat import ChatJSON
        self.chat = ChatJSON(provider, model)

    def describe(self, path: str) -> dict:
        system = ("You index photos for search and answer in json only, with exactly these keys: "
                  "caption (1-2 sentences in Simplified Chinese: scene, activity, setting, how many "
                  "people), tags (8-15 short Chinese and English synonyms), is_slide (true if the main "
                  "subject is a presentation slide, whiteboard, screen or document), slide_text (all "
                  "legible text on any slide/whiteboard/screen, verbatim; empty string if none). "
                  f"Example json: {JSON_EXAMPLE}")
        d = self.chat([
            {"role": "system", "content": system},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + _jpeg_b64(path)}},
                {"type": "text", "text": PROMPT + " Reply in json."},
            ]},
        ], required=["caption", "tags"])
        tags = d.get("tags") or []
        return {"caption": str(d.get("caption", "")),
                "tags": [str(t) for t in tags] if isinstance(tags, list) else [str(tags)],
                "is_slide": bool(d.get("is_slide", False)),
                "slide_text": str(d.get("slide_text") or "")}


class FakeCaptioner:
    """Dev/test stand-in: uses the file and folder names as the 'description'."""

    def describe(self, path: str) -> dict:
        p = Path(path)
        words = [w for w in re.split(r"[\s_\-./\\]+", f"{p.parent.name} {p.stem}") if w]
        slide = any(w.lower() in ("ppt", "slide", "slides") for w in words)
        return {"caption": " ".join(words), "tags": words, "is_slide": slide,
                "slide_text": " ".join(words) if slide else ""}


def make_captioner(cfg):
    if cfg.captions == "off":
        return None
    if cfg.captions == "fake":
        return FakeCaptioner()
    if cfg.captions == "claude":
        return ClaudeCaptioner(cfg.caption_model)
    return OpenAICaptioner(cfg.captions, cfg.caption_model)   # deepseek / qwen / openai


class CaptionWorker:
    """Captions photos that don't have a caption yet, a few at a time in parallel."""

    def __init__(self, db, captioner, workers: int = 4):
        self.db, self.captioner = db, captioner
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="caption")
        self.status = {"state": "idle", "done": 0, "failed": 0, "last_error": None}

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="captioner").start()

    def _one(self, row):
        try:
            d = self.captioner.describe(row["path"])
            self.db.set_caption(row["id"], d["caption"], d.get("tags", []),
                                d.get("slide_text", ""), bool(d.get("is_slide")))
            self.status["done"] += 1
        except Exception as e:
            self.db.caption_failed(row["id"], str(e)[:200])
            self.status["failed"] += 1
            self.status["last_error"] = str(e)[:200]

    def _loop(self):
        while True:
            rows = self.db.uncaptioned(limit=16, max_tries=MAX_TRIES)
            if not rows:
                self.status["state"] = "idle"
                time.sleep(3)
                continue
            self.status["state"] = "captioning"
            list(self.pool.map(self._one, rows))
