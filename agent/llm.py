"""OpenAI 兼容 Chat Completions 的最小流式客户端（纯标准库，无第三方依赖）。

环境变量：
    AGENT_API_BASE / COSCENE_API_BASE   默认 https://api.deepseek.com
    AGENT_API_KEY  / DEEPSEEK_API_KEY / COSCENE_API_KEY
    AGENT_MODEL                         默认 deepseek-chat
    AGENT_MAX_TOKENS                    默认 800，控制回复长度与成本
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

# 运行时状态：接口实际返回的模型名、token 用量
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
    """启动时先检查，避免用户聊到一半才发现没配 key。"""
    if not api_key():
        raise LLMError(
            "未配置 API Key。请先执行：\n"
            "    echo 'AGENT_API_KEY=sk-xxxx' > ~/.agent/env && chmod 600 ~/.agent/env\n"
            "（也支持 DEEPSEEK_API_KEY / COSCENE_API_KEY）")


def stream_chat(messages: list[dict], temperature: float = 0.7,
                timeout: int = 90):
    """逐块产出模型输出的文本增量。"""
    check_config()
    body = json.dumps({
        "model": api_model(),
        "messages": messages,
        "stream": True,
        "temperature": temperature,
        "max_tokens": max_tokens(),
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{api_base()}/chat/completions",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key()}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
    )

    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise LLMError(f"接口返回 HTTP {e.code}：{detail}") from None
    except urllib.error.URLError as e:
        raise LLMError(f"网络不通：{e.reason}") from None

    with resp:
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                return
            try:
                obj = json.loads(payload)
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
            chunk = delta.get("content")
            if chunk:
                yield chunk
