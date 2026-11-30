"""Agent 可调用的工具。

第一版只接一个：search_photos —— 把问题转发给局域网里的 CoScene 节点。
节点地址来自 AGENT_NODE_URL，默认本机 8765。

注意：`/api/search` 收的是 **表单编码**（不是 JSON），见 coscene/server.py 里
`async def api_search(q: str = Form(""), ...)`。发 JSON 会被解析成空查询，
然后静默退化成"按时间排序"，看起来像查到了、其实什么都没匹配。
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "search_photos",
            "description": (
                "在局域网的照片网里搜索照片或幻灯片。"
                "当用户问'找一下……的照片/图片/PPT/那页幻灯片'时调用。"
                "只传简短的内容关键词，不要传整句话。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "要搜索的内容关键词，例如 '注意力机制'、'反向传播'、'猫'",
                    }
                },
                "required": ["query"],
            },
        },
    }
]


def node_url() -> str:
    return (os.environ.get("AGENT_NODE_URL") or "http://127.0.0.1:8765").rstrip("/")


def search_photos(query: str, limit: int = 5) -> str:
    data = urllib.parse.urlencode({"q": query}).encode("utf-8")
    req = urllib.request.Request(
        f"{node_url()}/api/search",
        data=data,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.load(resp)

    results = payload.get("results", [])
    items = [
        {"rank": i + 1, "photo_id": r.get("photo_id"),
         "score": round(float(r.get("score", 0)), 3), "kind": r.get("kind")}
        for i, r in enumerate(results[:limit])
    ]
    return json.dumps(
        {"query": query, "total": len(results), "returned": len(items), "items": items},
        ensure_ascii=False,
    )


def dispatch(name: str, args: dict) -> str:
    if name == "search_photos":
        query = str((args or {}).get("query", "")).strip()
        if not query:
            return "错误：query 不能为空"
        try:
            return search_photos(query)
        except Exception as exc:                      # 网络/节点问题都要回给模型
            return f"检索失败：{type(exc).__name__}: {exc}"
    return f"未知工具：{name}"
