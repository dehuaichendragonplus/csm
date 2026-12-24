"""等确认开工的单子点「已处理」：不开工、需求移到已处理、不当成否定意见去提炼规则"""
import json
import os
import unittest
from unittest import mock

from test_inplace_mode import Base, autorun

import cardapprove  # noqa: E402
import server  # noqa: E402


class SyncThread:
    def __init__(self, target, args=(), kwargs=None, daemon=None):
        self.run = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self.run()


class TestStartHandled(Base):
    def setUp(self):
        super().setUp()
        self.state = os.path.join(self.root, "state.json")
        self.update = mock.Mock()
        for p in (mock.patch.object(server, "STATE", self.state), mock.patch.object(server, "collect_messages"),
                  mock.patch.dict(autorun.HOOKS, {"mark_handled": server.mark_req_handled}),
                  mock.patch.object(cardapprove, "update", self.update), mock.patch.object(server.threading, "Thread", SyncThread)):
            p.start()
            self.addCleanup(p.stop)

    def handled(self):
        if not os.path.exists(self.state):
            return set()
        with open(self.state, encoding="utf-8") as f:
            return set(json.load(f)["handled"])

    def test_req_closed_and_all_messages_marked(self):
        t = self.task("h1", self.root, source="req", ref="root", status="awaiting", meta={"ids": ["m2", "m3"]},
                      start_card={"biz": "b", "nonce": "n"})
        ok, res = server.auto_api("start_done", {"id": "h1"})
        self.assertTrue(ok, res)
        self.assertEqual(t["status"], "cancelled")
        self.assertEqual(self.handled(), {"root", "m2", "m3"}, "根消息不在 ids 里也要标上")
        autorun.learn_from.assert_not_called()
        self.assertEqual(t["start_card"]["used"], "s_done")
        self.assertIn("已处理", self.update.call_args[0][1])
        self.assertFalse(server.auto_api("start_done", {"id": "h1"})[0], "不能重复点")

    def test_jira_only_closes_task(self):
        t = self.task("h2", self.root, source="jira", ref="ABC-1", status="awaiting")
        with mock.patch.object(autorun, "jira_call") as call:
            ok, res = server.auto_api("start_done", {"id": "h2"})
        self.assertTrue(ok)
        call.assert_not_called()
        self.assertEqual((t["status"], self.handled()), ("cancelled", set()))
        self.assertIn("Jira 状态没有改动", res["msg"])

    def test_already_started_is_refused(self):
        t = self.task("h3", self.root, source="req", ref="r", status="running")
        self.assertFalse(server.auto_api("start_done", {"id": "h3"})[0])
        self.assertEqual((t["status"], self.handled()), ("running", set()))

    def test_go_and_no_still_mark_card(self):
        for tid, action, used in (("h4", "start_go", "s_go"), ("h5", "start_no", "s_no")):
            t = self.task(tid, self.root, source="req", ref=tid, status="awaiting", start_card={"biz": "b"})
            self.assertTrue(server.auto_api(action, {"id": tid})[0])
            self.assertEqual(t["start_card"]["used"], used)
        self.assertEqual(self.handled(), set())


if __name__ == "__main__":
    unittest.main()
