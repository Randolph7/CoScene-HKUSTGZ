"""Minimal client for OpenAI-compatible Chat Completions APIs (DeepSeek, Qwen/DashScope, Ollama ...).

Uses JSON mode (`response_format: json_object`), which DeepSeek and most compatible providers
support, and validates the reply ourselves: JSON mode only guarantees *some* JSON object, and
DeepSeek documents that an invalid generation can come back as blank content."""
from __future__ import annotations

import json
import os

import httpx

PRESETS = {
    # provider: (base_url, api-key env var, default model)
    "deepseek": ("https://api.deepseek.com", "DEEPSEEK_API_KEY", "deepseek-flash"),
    "qwen": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY", "qwen-vl-max"),
    "openai": (os.environ.get("COSCENE_API_BASE", ""), "COSCENE_API_KEY", ""),
}


class ChatJSON:
    def __init__(self, provider: str, model: str = "", base_url: str = ""):
        base, key_env, default_model = PRESETS[provider]
        self.base = (base_url or base).rstrip("/")
        self.model = model or default_model
        self.key = os.environ.get(key_env, "")
        self.key_env = key_env
        if not self.base or not self.model:
            raise ValueError(f"{provider}: set COSCENE_API_BASE and a model name")

    def __call__(self, messages: list[dict], required: list[str], max_tokens: int = 2000,
                 retries: int = 2) -> dict:
        if not self.key:
            raise RuntimeError(f"no API key: set {self.key_env}")
        last = None
        for _ in range(retries + 1):
            r = httpx.post(
                f"{self.base}/chat/completions", timeout=120,
                headers={"Authorization": f"Bearer {self.key}"},
                json={"model": self.model, "messages": messages, "max_tokens": max_tokens,
                      "response_format": {"type": "json_object"}, "stream": False},
            )
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
            content = (r.json()["choices"][0]["message"].get("content") or "").strip()
            try:
                data = json.loads(content)
                missing = [k for k in required if k not in data]
                if not missing:
                    return data
                last = f"missing keys {missing}"
            except json.JSONDecodeError:
                last = f"not JSON: {content[:80]!r}"
        raise RuntimeError(f"bad model output ({last})")
