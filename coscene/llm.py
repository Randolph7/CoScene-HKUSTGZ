"""Natural-language question -> structured search plan.

One LLM call turns "去年夏天在海边的照片，树莓派上的" into
{semantic_query: "a photo at the beach", date_from: "2025-06-01", date_to: "2025-09-01", nodes: ["pi"]}.
Providers: DeepSeek (default) or any OpenAI-compatible API, Claude, or Ollama (fully local)."""
from __future__ import annotations

import json
from datetime import date

import httpx

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string",
                  "description": "One short sentence, in the user's language, saying what you will search for."},
        "semantic_query": {"type": "string",
                           "description": "English CLIP-style caption of the visual content, e.g. "
                                          "'a dog running on the beach at sunset'. Empty if the question "
                                          "has no visual content (only dates/devices/people)."},
        "keywords": {"type": "array", "items": {"type": "string"},
                     "description": "3-10 short keywords for the visible content or slide text, in BOTH "
                                    "Simplified Chinese and English, including synonyms "
                                    "(e.g. ['蛋糕','cake','生日','birthday']). Each is matched as a "
                                    "substring against photo captions and slide text, so keep them short "
                                    "(1-4 Chinese characters or 1-2 English words). Empty if none."},
        "date_from": {"type": "string", "description": "Inclusive start date YYYY-MM-DD, or empty."},
        "date_to": {"type": "string", "description": "Exclusive end date YYYY-MM-DD, or empty."},
        "nodes": {"type": "array", "items": {"type": "string"},
                  "description": "Device names the user restricted the search to, chosen from the list "
                                 "provided. Empty means all devices."},
        "use_selfie": {"type": "boolean",
                       "description": "True if the user means photos of themselves ('me', '我', '我的照片') "
                                      "and a selfie is attached."},
    },
    "required": ["reply", "semantic_query", "keywords", "date_from", "date_to", "nodes", "use_selfie"],
    "additionalProperties": False,
}

SYSTEM = """You turn a person's question about their photo library into a search plan.
The photos are spread across several devices at an event (laptops, a Raspberry Pi). Every photo has
a short Chinese caption, Chinese/English tags and, for slides or whiteboards, the transcribed text.
Search matches your keywords as substrings against that text, plus optional face matching.

Rules:
- keywords: what should be visible or written in the photo, in Chinese AND English with synonyms.
  For a slide ("讲梯度下降的那页"), use the words likely printed on it ("梯度下降", "gradient descent").
- semantic_query: the same content as one English caption (used by nodes that run CLIP).
  Drop words about time, devices or the person themselves - those go in the other fields.
- Resolve relative dates ("last summer", "去年", "上个月") against today's date given below.
- Only fill nodes with names from the device list given below.
- Keep reply to one sentence in the language the user wrote in."""


def _user_msg(question: str, devices: list[str], has_selfie: bool) -> str:
    return (f"Today: {date.today().isoformat()}\nDevices: {', '.join(devices)}\n"
            f"Selfie attached: {'yes' if has_selfie else 'no'}\n\nQuestion: {question}")


PLAN_EXAMPLE = json.dumps({
    "reply": "帮你找去年夏天树莓派上海边的照片", "semantic_query": "a person at the beach",
    "keywords": ["海边", "beach", "沙滩", "sea"], "date_from": "2025-06-01", "date_to": "2025-09-01",
    "nodes": ["pi"], "use_selfie": False}, ensure_ascii=False)


class Planner:
    def __init__(self, cfg):
        self.cfg = cfg
        self.client = None
        if cfg.llm == "anthropic":
            import anthropic
            self.client = anthropic.Anthropic()   # ANTHROPIC_API_KEY or `ant auth login` profile
        elif cfg.llm in ("deepseek", "qwen", "openai"):
            from .openai_compat import ChatJSON
            self.client = ChatJSON(cfg.llm, cfg.llm_model)

    @property
    def enabled(self) -> bool:
        return self.cfg.llm != "off"

    def plan(self, question: str, devices: list[str], has_selfie: bool) -> dict:
        msg = _user_msg(question, devices, has_selfie)
        if self.cfg.llm == "anthropic":
            plan = json.loads(self._claude(msg))
        elif self.cfg.llm == "ollama":
            plan = json.loads(self._ollama(msg))
        elif self.client is not None:     # OpenAI-compatible JSON mode (DeepSeek, Qwen, ...)
            fields = ", ".join(PLAN_SCHEMA["properties"])
            plan = self.client([
                {"role": "system", "content": f"{SYSTEM}\n\nAnswer in json with exactly these keys: "
                                              f"{fields}. Example json: {PLAN_EXAMPLE}"},
                {"role": "user", "content": msg},
            ], required=["keywords"], max_tokens=1000)
        else:
            raise RuntimeError("LLM disabled")
        for k, default in (("reply", ""), ("semantic_query", ""), ("keywords", []), ("date_from", ""),
                           ("date_to", ""), ("nodes", []), ("use_selfie", False)):
            plan.setdefault(k, default)
        plan["nodes"] = [n for n in plan.get("nodes", []) if n in devices]
        return plan

    def _claude(self, msg: str) -> str:
        resp = self.client.beta.messages.create(
            model=self.cfg.llm_model,
            max_tokens=4000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": PLAN_SCHEMA}},
            messages=[{"role": "user", "content": msg}],
        )
        if resp.stop_reason == "refusal":
            raise RuntimeError("The model declined this request")
        return next(b.text for b in resp.content if b.type == "text")

    def _ollama(self, msg: str) -> str:
        r = httpx.post(f"{self.cfg.ollama_url}/api/chat", timeout=120, trust_env=False, json={
            "model": self.cfg.llm_model, "stream": False, "format": PLAN_SCHEMA,
            "options": {"temperature": 0},
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": msg}],
        })
        r.raise_for_status()
        return r.json()["message"]["content"]
