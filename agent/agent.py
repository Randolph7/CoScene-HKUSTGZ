#!/usr/bin/env python3
"""CardputerZero 上的随身对话 Agent。

能力：
  1. 人机对话（算力走云端 API，本地不做推理）
  2. 每轮对话落到 SQLite —— 后续 agent memory 的地基

用法：
    ~/agent/run.sh            进入对话（自动读取 ~/.agent/env）
    python3 agent.py --clear  清空记忆
    python3 agent.py --stats  查看记忆统计
    python3 agent.py --offline 不联网的回声模式
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

import llm
import memory
import tools

APP_DIR = os.path.expanduser("~/.agent")
DB_PATH = os.path.join(APP_DIR, "memory.db")
CONTEXT_TURNS = 12          # 每次请求带多少轮历史
SHOW_TIMING = bool(os.environ.get("AGENT_TIMING"))
USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def dim(text: str) -> str:
    return f"\033[2m{text}\033[0m" if USE_COLOR else text

SYSTEM_PROMPT = (
    "你是 CardputerZero 上的随身助手，运行在一台巴掌大的口袋 Linux 电脑上。"
    "说话简短、直接、口语化，像身边的朋友，不要罗列要点除非对方要求。"
    "屏幕很小，尽量控制在三句话以内；需要展开时先问一句再展开。"
    "不确定的事情直接说不确定，不要编造。"
    "你能调用 search_photos 在局域网照片网里检索照片和幻灯片。"
    "工具返回的 photo_id 是照片编号，不是“第几张”；回答时说“编号 3 的那张”，"
    "并优先按 rank 描述相关性。"
    "【硬规则】只要用户问某张照片或幻灯片“写了什么 / 讲了什么 / 什么内容 / 那页 / 那张 / 它”，"
    "就必须先调用 photo_detail 读出文字，严禁凭常识回答。"
    "回答照片内容时只能依据工具返回的文字，不要补充幻灯片上没有的内容；"
    "如果工具返回为空，就直说“这页没识别出文字”。"
)


# ---------------------------------------------------------------- 存储
def open_db() -> sqlite3.Connection:
    os.makedirs(APP_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS turns (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            ts      REAL    NOT NULL,
            role    TEXT    NOT NULL,
            content TEXT    NOT NULL
        )""")
    conn.commit()
    memory.init(conn)
    return conn


def load_history(conn: sqlite3.Connection, limit: int = CONTEXT_TURNS) -> list[dict]:
    rows = conn.execute(
        "SELECT role, content FROM turns ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [{"role": r, "content": c} for r, c in reversed(rows)]


def save_turn(conn: sqlite3.Connection, role: str, content: str) -> None:
    conn.execute(
        "INSERT INTO turns(ts, role, content) VALUES(?,?,?)",
        (time.time(), role, content),
    )
    conn.commit()


# ---------------------------------------------------------------- 展示
def reply_offline(user_text: str) -> str:
    return f"（离线模式）我收到了：{user_text}"


def stream_reply(conn: sqlite3.Connection, user_text: str) -> str:
    messages = memory.build_context(conn, SYSTEM_PROMPT, load_history(conn), user_text)

    parts: list[str] = []
    t0 = time.time()
    ttft = None
    try:
        # 最多两轮：先决定要不要调工具，拿到结果后再生成最终回答
        for _round in range(3):
            calls: list[dict] = []
            for ev in llm.stream_events(messages, tools=tools.SCHEMA):
                if ev["type"] == "text":
                    if ttft is None:
                        ttft = time.time() - t0
                    parts.append(ev["text"])
                    sys.stdout.write(ev["text"])
                    sys.stdout.flush()
                elif ev["type"] == "tool_calls":
                    calls = ev["calls"]
            if not calls:
                break

            messages.append({"role": "assistant", "content": None, "tool_calls": calls})
            for call in calls:
                name = call["function"]["name"]
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                print(dim(f"  · 调用 {name}({args.get('query', args)})"), flush=True)
                result = tools.dispatch(name, args)
                print(dim(f"  · 返回 {result[:120]}"), flush=True)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
    except llm.LLMError as e:
        sys.stdout.write(f"\n[出错了] {e}\n")
        return ""
    except KeyboardInterrupt:
        sys.stdout.write("\n[已中断]\n")
    sys.stdout.write("\n")

    reply = "".join(parts).strip()
    if SHOW_TIMING and reply:
        total = time.time() - t0
        first = ttft if ttft is not None else total
        usage = llm.state.get("usage") or {}
        extra = ""
        if usage:
            extra = f" · {usage.get('prompt_tokens', '?')}+{usage.get('completion_tokens', '?')} tok"
        print(dim(f"  ⟨首字 {first:.2f}s · 共 {total:.2f}s{extra}⟩"))

    if reply:
        save_turn(conn, "user", user_text)
        save_turn(conn, "assistant", reply)
        events = memory.consolidate(conn)
        if events:
            print(dim("  · " + " / ".join(events)))
    return reply


# ---------------------------------------------------------------- 命令
def cmd_clear() -> None:
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
        print("记忆已清空。")
    else:
        print("本来就没有记忆。")


def cmd_stats() -> None:
    if not os.path.exists(DB_PATH):
        print("还没有对话记录。")
        return
    conn = open_db()
    total, first, last = conn.execute(
        "SELECT COUNT(*), MIN(ts), MAX(ts) FROM turns").fetchone()
    conn.close()
    if not total:
        print("还没有对话记录。")
        return
    span = (last - first) / 86400 if first else 0
    print(f"共 {total} 条记录，跨 {span:.1f} 天")
    print(f"数据库：{DB_PATH}")


def cmd_memory() -> None:
    if not os.path.exists(DB_PATH):
        print("还没有记忆。")
        return
    conn = open_db()
    facts = memory.all_facts(conn)
    summary = memory.current_summary(conn)
    conn.close()
    print("【事实】")
    if facts:
        for k, v in facts.items():
            print(f"  {k} = {v}")
    else:
        print("  （无）")
    print("【摘要】")
    print("  " + (summary or "（无）"))


# ---------------------------------------------------------------- 主循环
def main() -> int:
    args = sys.argv[1:]
    if "--clear" in args:
        cmd_clear()
        return 0
    if "--stats" in args:
        cmd_stats()
        return 0
    if "--memory" in args:
        cmd_memory()
        return 0

    offline = "--offline" in args
    conn = open_db()

    if not offline:
        try:
            llm.check_config()
        except llm.LLMError as e:
            print(f"[配置不完整] {e}")
            print("先用 --offline 验证交互链路，或补上 Key 后重试。\n")
            offline = True

    print("━" * 24)
    print(" CardputerZero 助手")
    print(f" 模型：{'离线回声' if offline else llm.api_model()}")
    print(" exit 退出 / Ctrl-C 打断")
    print("━" * 24)

    while True:
        try:
            user_text = input("\n你 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not user_text:
            continue
        if user_text.lower() in {"exit", "quit", "退出"}:
            break

        print("助手 > ", end="", flush=True)
        if offline:
            text = reply_offline(user_text)
            print(text)
            save_turn(conn, "user", user_text)
            save_turn(conn, "assistant", text)
        else:
            stream_reply(conn, user_text)

    conn.close()
    print("再见。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
