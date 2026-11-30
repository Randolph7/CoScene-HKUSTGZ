"""记忆层：滚动摘要 + 结构化事实。

设计取舍：
  * 不引入向量库 —— CM0 上跑不动，也装不上依赖
  * 用"摘要压缩久远对话 + 事实表记住稳定信息"来替代语义检索
  * 每 N 轮触发一次整理，代价是额外的 API 调用，但换来长期记忆
"""
from __future__ import annotations

import re
import time

import llm

SUMMARY_TRIGGER = 10       # 累计多少条新对话后压缩一次
FACT_TRIGGER = 6           # 累计多少条新对话后抽一次事实
SUMMARY_MAX_CHARS = 200
MAX_FACTS = 30

SUMMARY_PROMPT = (
    "你在维护一段长期记忆。下面是【旧的摘要】和【新的对话片段】。"
    "把它们合并成一段不超过 120 字的中文摘要，只保留对以后有用的事实："
    "用户的身份、偏好、正在做的事、约定过的事情。"
    "不要寒暄，不要评价，第三人称陈述，直接输出摘要正文。"
)

FACT_PROMPT = (
    "从下面的对话里抽取**用户明确说过的、以后还可能用到的稳定事实**，"
    "每行一条，格式为 key=value，key 用简短中文（如 姓名、专业、偏好、目标）。"
    "只抽取用户说的，不要抽取助手的推测。"
    "如果没有任何值得记的，只输出一行：无"
)


def init(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS summaries (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ts        REAL    NOT NULL,
            upto_turn INTEGER NOT NULL,
            text      TEXT    NOT NULL
        );
        CREATE TABLE IF NOT EXISTS facts (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_ts REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    """)
    conn.commit()


# ---------------------------------------------------------------- 读取状态
def _meta(conn, key: str, default: int = 0) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return int(row[0]) if row else default


def _set_meta(conn, key: str, value: int) -> None:
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))
    conn.commit()


def current_summary(conn) -> str:
    row = conn.execute("SELECT text FROM summaries ORDER BY id DESC LIMIT 1").fetchone()
    return row[0] if row else ""


def all_facts(conn) -> dict[str, str]:
    return dict(conn.execute("SELECT key, value FROM facts").fetchall())


# ---------------------------------------------------------------- 注入上下文
def build_context(conn, base_prompt: str, recent_turns: list[dict],
                  user_text: str) -> list[dict]:
    """拼装：系统提示 + 事实 + 摘要 + 最近原文 + 本轮输入。"""
    blocks = [base_prompt]

    facts = all_facts(conn)
    if facts:
        lines = "\n".join(f"- {k}：{v}" for k, v in facts.items())
        blocks.append(f"【你记得关于用户的稳定信息】\n{lines}")

    summary = current_summary(conn)
    if summary:
        blocks.append(f"【更早对话的摘要】\n{summary}")

    messages = [{"role": "system", "content": "\n\n".join(blocks)}]
    messages += recent_turns
    messages.append({"role": "user", "content": user_text})
    return messages


# ---------------------------------------------------------------- 整理
def _collect(conn, after_turn: int) -> list[tuple[int, str, str]]:
    return conn.execute(
        "SELECT id, role, content FROM turns WHERE id > ? ORDER BY id", (after_turn,)
    ).fetchall()


def _ask(prompt: str, body: str, max_tokens: int = 400) -> str:
    msgs = [{"role": "system", "content": prompt},
            {"role": "user", "content": body}]
    try:
        return "".join(llm.stream_chat(msgs, temperature=0.2)).strip()
    except llm.LLMError:
        return ""


def _make_summary(conn, rows: list[tuple[int, str, str]]) -> None:
    dialog = "\n".join(f"{'用户' if r == 'user' else '助手'}：{c}" for _, r, c in rows)
    old = current_summary(conn)
    body = f"【旧摘要】\n{old or '（无）'}\n\n【新对话】\n{dialog}"
    text = _ask(SUMMARY_PROMPT, body)
    if not text:
        return
    text = text[:SUMMARY_MAX_CHARS]
    conn.execute("INSERT INTO summaries(ts, upto_turn, text) VALUES(?,?,?)",
                 (time.time(), rows[-1][0], text))
    conn.commit()


def _make_facts(conn, rows: list[tuple[int, str, str]]) -> int:
    """返回新写入/更新的条数。0 表示这轮没有可记的事实。"""
    dialog = "\n".join(f"{'用户' if r == 'user' else '助手'}：{c}" for _, r, c in rows)
    text = _ask(FACT_PROMPT, dialog, max_tokens=300)
    if not text or text.strip() == "无":
        return 0
    written = 0
    for line in text.splitlines():
        line = line.strip().lstrip("-• ").strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip()[:20], value.strip()[:80]
        if not key or not value:
            continue
        conn.execute(
            "INSERT INTO facts(key,value,updated_ts) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ts=excluded.updated_ts",
            (key, value, time.time()))
        written += 1
    conn.commit()
    _trim_facts(conn)
    return written


def _trim_facts(conn) -> None:
    total = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
    if total <= MAX_FACTS:
        return
    conn.execute(
        "DELETE FROM facts WHERE key IN ("
        "  SELECT key FROM facts ORDER BY updated_ts ASC LIMIT ?)",
        (total - MAX_FACTS,))
    conn.commit()


def consolidate(conn) -> list[str]:
    """在主循环里调用：攒够量就压缩摘要 / 抽取事实。返回发生了什么的描述。"""
    events: list[str] = []

    last_sum = _meta(conn, "last_summary_turn", 0)
    rows = _collect(conn, last_sum)
    if len(rows) >= SUMMARY_TRIGGER:
        if _make_summary(conn, rows):
            _set_meta(conn, "last_summary_turn", rows[-1][0])
            events.append("已更新摘要")

    last_fact = _meta(conn, "last_fact_turn", 0)
    rows = _collect(conn, last_fact)
    if len(rows) >= FACT_TRIGGER:
        written = _make_facts(conn, rows)
        _set_meta(conn, "last_fact_turn", rows[-1][0])
        if written:
            events.append(f"已更新事实 +{written}")

    return events
