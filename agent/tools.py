"""Agent 可调用的工具。

目前两个，都转发给局域网里的 CoScene 节点：

  search_photos(query)      按内容检索，返回排好序的照片编号
  photo_detail(photo_id)    读取某张照片识别出的文字（OCR）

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

if __package__:
    from . import lan_peer
else:
    import lan_peer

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
    },
    {
        "type": "function",
        "function": {
            "name": "photo_detail",
            "description": (
                "读取某一张照片或幻灯片里识别出来的文字。"
                "当用户问'那页写了什么'、'念一下内容'、'具体讲讲'时，"
                "先用 search_photos 拿到 photo_id，再用这个工具看内容。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "photo_id": {"type": "integer", "description": "照片编号，来自 search_photos 的结果"}
                },
                "required": ["photo_id"],
            },
        },
    },
]


def node_url() -> str:
    if os.environ.get("AGENT_NODE_PEER"):
        return lan_peer.node_url()
    return (os.environ.get("AGENT_NODE_URL") or "http://127.0.0.1:8765").rstrip("/")


def _open(request, timeout):
    if os.environ.get("AGENT_NODE_PEER"):
        return lan_peer.direct.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def _get_json(path: str, timeout: int = 15) -> dict:
    with _open(f"{node_url()}{path}", timeout=timeout) as resp:
        return json.load(resp)


def search_photos(query: str, limit: int = 5) -> str:
    data = urllib.parse.urlencode({"q": query}).encode("utf-8")
    req = urllib.request.Request(
        f"{node_url()}/api/search",
        data=data,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with _open(req, timeout=30) as resp:
        payload = json.load(resp)

    results = payload.get("results", [])
    items = [
        {"rank": i + 1, "photo_id": r.get("photo_id"),
         "score": round(float(r.get("score", 0)), 3), "kind": r.get("kind")}
        for i, r in enumerate(results[:limit])
    ]
    # 把前两条的实际文字一并带回。否则模型很容易凭常识编造内容——
    # 实测中它会在没调 photo_detail 的情况下描述并不存在的要点。
    for item in items[:2]:
        try:
            meta = _get_json(f"/api/photo/{item['photo_id']}/meta")
            text = (meta.get("ocr_text") or meta.get("slide_text") or "").strip()
            if text:
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                item["text"] = "\n".join(lines)[:300]
        except Exception:
            pass

    return json.dumps(
        {"query": query, "total": len(results), "returned": len(items), "items": items},
        ensure_ascii=False,
    )


def photo_detail(photo_id: int) -> str:
    meta = _get_json(f"/api/photo/{int(photo_id)}/meta")
    text = (meta.get("ocr_text") or meta.get("slide_text") or "").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return json.dumps(
        {
            "photo_id": meta.get("id"),
            "name": meta.get("name"),
            "text": "\n".join(lines)[:600],
            "empty": not bool(lines),
        },
        ensure_ascii=False,
    )


def dispatch(name: str, args: dict) -> str:
    args = args or {}
    try:
        if name == "search_photos":
            query = str(args.get("query", "")).strip()
            if not query:
                return "错误：query 不能为空"
            return search_photos(query)
        if name == "photo_detail":
            pid = args.get("photo_id")
            if pid is None:
                return "错误：缺少 photo_id"
            return photo_detail(int(pid))
    except Exception as exc:                       # 网络/节点问题都要回给模型，别让它猜
        return f"调用 {name} 失败：{type(exc).__name__}: {exc}"
    return f"未知工具：{name}"
