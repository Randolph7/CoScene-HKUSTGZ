import json
import tempfile
import unittest
from pathlib import Path

from agent.phase1.recall import Recall
from agent.phase1.runtime import Agent, ALERT, TOOLS, message


def tool(name, heartbeat=True, **args):
    args["request_heartbeat"] = heartbeat
    return {"id": "call_1", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class FakeCloud:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.contexts = []
        self.summaries = []

    def complete(self, messages, tools):
        assert tools == TOOLS
        self.contexts.append(messages)
        return next(self.responses)

    def summarize(self, messages):
        self.summaries.append(json.loads(messages[1]["content"]))
        return f"摘要 {len(self.summaries)}"


class PhaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"
        self.store = Recall(self.path)
        self.addCleanup(self.store.close)

    def test_edits_restart_and_yield(self):
        append = tool("working_context_append", text="地点：广州")
        replace = tool("working_context_replace", False, old="广州", new="香港")
        cloud = FakeCloud(("", [append]), ("", [replace]))
        self.assertEqual(Agent(self.store, cloud).chat("记下来"), "已更新工作记忆。")
        self.assertEqual(len(cloud.contexts), 2)
        self.assertIn("广州", cloud.contexts[1][1]["content"])
        self.assertTrue(cloud.contexts[1][2]["content"].startswith("Recursive Summary"))
        self.store.close()
        reopened = Recall(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.state()["working"], "地点：香港")
        self.assertEqual([row[2]["role"] for row in reopened.active()],
                         ["user", "assistant", "tool", "assistant", "tool"])

    def test_paged_chinese_and_exclude_current_query(self):
        with self.store.db:
            for index in range(7):
                self.store.add([message("user", f"上周拍了海边日落{index}")])
        cloud = FakeCloud(("", [tool("recall_search", query="海边", page=1)]),
                          ("", [tool("recall_search", False, query="海边", page=2)]))
        reply = Agent(self.store, cloud).chat("查询海边")
        self.assertIn("第 2 页", reply)
        self.assertNotIn("has_more", reply)
        second = json.loads(self.store.active()[-1][2]["content"])
        first = json.loads(cloud.contexts[1][-1]["content"])
        self.assertEqual((len(first["items"]), first["has_more"]), (5, True))
        self.assertEqual((len(second["items"]), second["has_more"]), (2, False))
        self.assertEqual(len({row["id"] for row in first["items"] + second["items"]}), 7)
        with self.assertRaises(ValueError):
            self.store.search("海边", 0, 10)

    def test_repair_invalid_arguments_and_large_working_block(self):
        broken = tool("working_context_append")
        broken["function"]["arguments"] = "{"
        cloud = FakeCloud(("", [broken]), ("", [tool("working_context_append", text="a" * 1025)]),
                          ("", [tool("working_context_append", text="修正")]), ("成功", []))
        self.assertEqual(Agent(self.store, cloud).chat("记下来"), "成功")
        self.assertIn("1024", cloud.contexts[2][-1]["content"])
        self.assertEqual(self.store.state()["working"], "修正")

    def test_alert_page_out_preserves_batches_and_originals(self):
        cloud = FakeCloud()
        agent = Agent(self.store, cloud, window_bytes=12000)
        with self.store.db:
            for index in range(10):
                self.store.add([message("user", "蓝天" * 120)])
        agent.manage()
        agent.manage()
        self.assertEqual(sum(row[2]["content"] == ALERT for row in self.store.active()), 1)
        for index in range(24):
            with self.store.db:
                self.store.add([dict(role="assistant", content=None,
                                     tool_calls=[tool("recall_search", page=1, query="蓝天")]),
                                dict(role="tool", tool_call_id="call_1", content="z" * 650)])
            agent.manage()
        self.assertGreaterEqual(len(cloud.summaries), 2)
        self.assertEqual(cloud.summaries[1]["previous"], "摘要 1")
        for batch in cloud.summaries:
            self.assertNotEqual(batch["messages"][-1]["role"], "assistant")
        self.assertNotEqual(self.store.active()[0][2]["role"], "tool")
        self.assertEqual(len(json.loads(self.store.search("蓝天", 1, 99))["items"]), 5)
        self.assertLess(agent.size(self.store.active()), agent.window)

    def test_failed_summary_does_not_advance_cursor(self):
        with self.store.db:
            for index in range(14):
                self.store.add([message("user", "x" * 850)])
        cloud = FakeCloud()
        cloud.summarize = lambda messages: ""
        with self.assertRaises(ValueError):
            Agent(self.store, cloud, 12000).manage()
        self.assertEqual(self.store.state()["cursor"], 0)

    def test_loop_bound_and_single_input_guard(self):
        cloud = FakeCloud(("", [tool("unknown")]))
        agent = Agent(self.store, cloud, max_steps=1)
        with self.assertRaises(ValueError):
            agent.chat("a" * 20000)
        self.assertFalse(self.store.active())
        with self.assertRaises(RuntimeError):
            agent.chat("测试")
        self.assertEqual(len(cloud.contexts), 1)

    def test_explicit_yield_and_stop_on_false(self):
        cloud = FakeCloud(("", [tool("yield", False, reply="结果")]),
                          ("", [tool("working_context_replace", False, old="none", new="ok")]))
        agent = Agent(self.store, cloud)
        self.assertEqual(agent.chat("回答"), "结果")
        self.assertIn("唯一", agent.chat("修改"))
        self.assertEqual(len(cloud.contexts), 2)
