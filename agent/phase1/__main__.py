"""Run from the agent directory with python3 -m phase1."""
import argparse
import os
import sys
from pathlib import Path


def limit_memory():
    if sys.platform.startswith("linux"):
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = min(value for value in (soft, hard, 180 * 1024 * 1024)
                    if value != resource.RLIM_INFINITY)
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


class Cloud:
    def __init__(self):
        import llm
        llm.check_config()
        self.client = llm

    def complete(self, messages, tools):
        pieces, calls = [], []
        for event in self.client.stream_events(messages, tools=tools, temperature=0.2):
            if event["type"] == "text":
                pieces.append(event["text"])
            elif event["type"] == "tool_calls":
                calls = event["calls"]
        return "".join(pieces), calls

    def summarize(self, messages):
        return "".join(self.client.stream_chat(messages, temperature=0.1))


def main():
    limit_memory()
    os.umask(0o077)
    from .recall import Recall
    from .runtime import Agent
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path.home() / ".agent" / "phase1.db")
    parser.add_argument("--window-bytes", type=int, default=24000)
    parser.add_argument("--stats", action="store_true")
    parser.add_argument("prompt", nargs="?")
    options = parser.parse_args()
    if not 12000 <= options.window_bytes <= 131072:
        parser.error("window-bytes 必须在 12000 和 131072 之间")
    if options.db.resolve() == (Path.home() / ".agent" / "memory.db").resolve():
        parser.error("请使用独立的 Phase 1 数据库")
    model = Cloud()
    options.db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(str(options.db) + ".lock", "a") as lock:
        if sys.platform.startswith("linux"):
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = Recall(options.db)
        try:
            agent = Agent(store, model, options.window_bytes)
            if options.prompt is not None:
                print(agent.chat(options.prompt))
            else:
                while True:
                    try:
                        text = input("你 > " if sys.stdin.isatty() else "")
                    except EOFError:
                        break
                    if text.strip() == "/quit":
                        break
                    if text.strip():
                        print(agent.chat(text), flush=True)
            if options.stats and sys.platform.startswith("linux"):
                import resource
                print("peak_rss_kib =", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                      "cursor =", store.state()["cursor"], file=sys.stderr)
        finally:
            store.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        sys.exit(f"{type(error).__name__}: {error}")
