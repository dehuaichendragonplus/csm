"""记一条：一段描述交给 AI 拆成事项，核对后批量添加"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import promises  # noqa: E402
import server  # noqa: E402


def later(**kw):
    return (datetime.now() + timedelta(**kw)).strftime("%Y-%m-%d %H:%M")


class TestPromiseCompose(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ai = mock.Mock()
        hooks = {"me_name": lambda: "刘伟", "recent_messages": lambda m: [
            {"sender": "陈志强", "chat": "美术群", "kind": "group"}, {"sender": "刘伟", "chat": "陈志强", "kind": "all-direct"}]}
        for p in (mock.patch.object(promises, "STATE_FILE", os.path.join(self.tmp.name, "promises.json")),
                  mock.patch.dict(promises.S, {"items": {}}),
                  mock.patch.dict(promises.HOOKS, hooks, clear=True),
                  mock.patch.object(promises.agent, "call_claude", self.ai),
                  mock.patch.object(server, "my_projects", return_value=["FoodF1"])):
            p.start()
            self.addCleanup(p.stop)

    def reply(self, *items):
        self.ai.return_value = (True, "```json\n" + json.dumps({"items": list(items)}, ensure_ascii=False) + "\n```", "s", 0.01)

    def test_compose_returns_items_without_saving(self):
        due = later(hours=5)
        self.reply({"dir": "out", "what": "导出 iOS 证书", "to": "陈志强", "due": due, "due_note": "“下午”按 18:00", "project": "FoodF1"},
                   {"dir": "in", "what": "关卡配置表", "to": "小王", "due": later(days=2), "project": "不存在的项目"})
        ok, res = server.promise_api("compose", {"text": "下午把证书给志强，小王后天给配置表", "dir": "out"})
        self.assertTrue(ok)
        self.assertEqual(res["items"][0], {"dir": "out", "what": "导出 iOS 证书", "to": "陈志强", "due": due,
                                           "due_note": "“下午”按 18:00", "project": "FoodF1"})
        self.assertEqual((res["items"][1]["dir"], res["items"][1]["project"]), ("in", ""))
        self.assertEqual(promises.S["items"], {})
        prompt = self.ai.call_args.args[0]
        self.assertIn("最近联系人：陈志强\n", prompt)       # 不含自己
        self.assertIn("最近的群：美术群\n", prompt)         # 单聊不算群
        self.assertFalse(self.ai.call_args.kwargs["tools"])

    def test_missing_past_or_bad_due_falls_back_to_24h(self):
        self.reply({"what": "a"}, {"what": "b", "due": "2020-01-01 10:00", "due_note": "x"}, {"what": "c", "due": "明天"})
        _, items = promises.compose("三件事", "in")
        for it in items:
            self.assertEqual(it["dir"], "in")              # AI 没给方向时跟随入口
            left = promises.parse_due(it["due"]) - datetime.now()
            self.assertTrue(timedelta(hours=23, minutes=58) < left <= timedelta(hours=24))
        self.assertIn("没提到时间", items[0]["due_note"])
        self.assertIn("已过", items[1]["due_note"])

    def test_compose_failures_are_reported(self):
        self.assertFalse(promises.compose("  ")[0])
        self.assertFalse(promises.compose("字" * 2001)[0])
        self.ai.assert_not_called()
        self.ai.return_value = (False, "未检测到本机 claude CLI", None, None)
        ok, res = server.promise_api("compose", {"text": "x"})
        self.assertFalse(ok)
        self.assertIn("claude CLI", res["msg"])
        for bad in ("不是 JSON", '{"items": "x"}', '{"items": ["x", {"what": ""}]}', '{"items": []}'):
            self.ai.return_value = (True, bad, None, 0)
            self.assertFalse(promises.compose("x")[0], bad)

    def test_text_with_braces_does_not_break_prompt(self):
        self.reply({"what": "a"})
        self.assertTrue(promises.compose("把 {config} 发出去")[0])
        self.assertIn("把 {config} 发出去", self.ai.call_args.args[0])

    def test_add_many_keeps_original_words(self):
        text = "下午把证书给志强，小王后天给配置表"
        ok, res = server.promise_api("add", {"text": text, "items": [
            {"dir": "out", "what": "导出证书", "to": "陈志强", "due": "2030-01-02T18:00", "project": "FoodF1"},
            {"dir": "in", "what": "配置表", "to": "小王", "due": "2030-01-03 18:00", "project": "别人的项目"}]})
        self.assertTrue(ok, res)
        self.assertEqual(res["msg"], "已添加 2 条")
        out, wait = promises.payload("out")["open"][0], promises.payload("in")["open"][0]
        self.assertEqual((out["due"], out["project"], out["excerpt"]), ("2030-01-02 18:00:00", "FoodF1", text))
        self.assertIsNone(wait["project"])
        self.assertEqual(server.promise_detail(out["id"])[1]["source_text"], text)
        with open(promises.STATE_FILE, encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["items"]), 2)

    def test_add_is_all_or_nothing(self):
        good = {"what": "a", "to": "b", "due": "2030-01-02 18:00"}
        for bad in ({"what": ""}, {"what": "x", "dir": "in"}, {"what": "x", "due": "明天"}):
            self.assertFalse(server.promise_api("add", {"items": [good, bad]})[0], bad)
        for bad in (None, [], ["x"]):
            self.assertFalse(server.promise_api("add", {"items": bad})[0], bad)
        self.assertEqual(promises.S["items"], {})

    def test_add_with_empty_due_and_to(self):
        self.assertTrue(server.promise_api("add", {"items": [{"what": "整理文档"}]})[0])
        it = promises.payload("out")["open"][0]
        self.assertEqual((it["to"], it["excerpt"]), ("自己", ""))
        self.assertTrue(23 * 60 < promises.minutes_to(it["due"]) <= 24 * 60)


if __name__ == "__main__":
    unittest.main()
