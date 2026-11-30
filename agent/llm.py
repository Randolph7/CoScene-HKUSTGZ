"""OpenAI 兼容 Chat Completions 的最小流式客户端（纯标准库，无第三方依赖）。

支持两件事：
  * 纯文本流式输出（记忆整理用）
  * 流式 + function calling（Agent 主循环用）

环境变量：
    AGENT_API_BASE / COSCENE_API_BASE   默认 https://api.deepseek.com
    AGENT_API_KEY  / DEEPSEEK_API_KEY / COSCENE_API_KEY
    AGENT_MODEL                         默认 deepseek-chat
    AGENT_MAX_TOKENS                    默认 800
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

state: dict = {"model": None, "usage": None}


class LLMError(RuntimeError):
    """可直接展示给用户的错误。"""


def api_base() -> str:
    return (os.environ.get("AGENT_API_BASE")
            or os.environ.get("COSCENE_API_BASE")
            or "https://api.deepseek.com").rstrip("/")


def api_key() -> str:
    return (os.environ.get("AGENT_API_KEY")
            or os.environ.get("DEEPSEEK_API_KEY")
            or os.environ.get("COSCENE_API_KEY")
            or "")


def api_model() -> str:
    return os.environ.get("AGENT_MODEL") or "deepseek-chat"


def max_tokens() -> int:
    try:
        return int(os.environ.get("AGENT_MAX_TOKENS", "800"))
    except ValueError:
        return 800


def check_config() -> None:
    if not api_key():
        raise LLMError(
            "未配置 API Key。请先执行：\n"
            "    echo 'AGENT_API_KEY=sk-xxxx' > ~/.agent/env && chmod 600 ~/.agent/env\n"
            "（也支持 DEEPSEEK_API_KEY / COSCENE_API_KEY）")


def _post(payload: dict, timeout: int):
    req = urllib.request.Request(
        f"{api_base()}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key()}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
    )
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise LLMError(f"接口返回 HTTP {e.code}：{detail}") from None
    except urllib.error.URLError as e:
        raise LLMError(f"网络不通：{e.reason}") from None


def stream_events(messages: list[dict], tools: list[dict] | None = None,
                  temperature: float = 0.7, timeout: int = 90):
    """产出事件：
         {"type": "text", "text": "..."}          文本增量
         {"type": "tool_calls", "calls": [...]}   本轮要调用的工具（完整参数）
    """
    check_config()
    payload = {
        "model": api_model(),
        "messages": messages,
        "stream": True,
        "temperature": temperature,
        "max_tokens": max_tokens(),
    }
    if tools:
        payload["tools"] = tools

    pending: dict[int, dict] = {}

    with _post(payload, timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if chunk == "[DONE]":
                break
            try:
                obj = json.loads(chunk)
            except json.JSONDecodeError:
                continue

            if obj.get("model"):
                state["model"] = obj["model"]
            if obj.get("usage"):
                state["usage"] = obj["usage"]

            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}

            if delta.get("content"):
                yield {"type": "text", "text": delta["content"]}

            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = pending.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["arguments"] += fn["arguments"]

    if pending:
        calls = []
        for idx in sorted(pending):
            slot = pending[idx]
            calls.append({
                "id": slot["id"] or f"call_{idx}",
                "type": "function",
                "function": {"name": slot["name"], "arguments": slot["arguments"] or "{}"},
            })
        yield {"type": "tool_calls", "calls": calls}


def stream_chat(messages: list[dict], temperature: float = 0.7, timeout: int = 90):
    """只要文本增量的简化接口（记忆整理用）。"""
    for ev in stream_events(messages, tools=None, temperature=temperature, timeout=timeout):
        if ev["type"] == "text":
            yield ev["text"]
