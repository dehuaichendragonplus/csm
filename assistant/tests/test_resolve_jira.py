"""「我的 Jira」上的「已解决」按钮：流转工单、从列表去掉、不碰别人的单"""
import time
import unittest
from unittest import mock

from test_inplace_mode import Base, autorun
from test_jira_transitions import BUB3_WORKFLOW, FakeJiraWorkflow

import server  # noqa: E402


class TestResolveJira(Base):
    def setUp(self):
        super().setUp()
        mine = [{"key": "BUB3-1", "status": "处理中"}, {"key": "BUB3-2", "status": "处理中"}]
        for p in (mock.patch.dict(server.data, {"jira": {"mine": mine, "mine_total": 60, "qa": [{"key": "BUB3-9"}]}}),
                  mock.patch.dict(server._resolved_here, clear=True),
                  mock.patch.dict(autorun._reassign_checked, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def click(self, key, wf, reassigned=""):
        with mock.patch.object(autorun, "jira_call", wf.call), \
                mock.patch.object(autorun, "jira_reassigned_to", return_value=reassigned):
            return server.auto_api("resolve_jira", {"key": key})

    def keys(self):
        return [i["key"] for i in server.data["jira"]["mine"]]

    def test_resolves_and_leaves_list(self):
        autorun._reassign_checked["t1"] = time.time()
        self.task("t1", self.root, source="jira", ref="BUB3-1", status="review")
        wf = FakeJiraWorkflow("处理中", BUB3_WORKFLOW)
        ok, res = self.click("BUB3-1", wf)
        self.assertTrue(ok, res)
        self.assertEqual(wf.status, "已解决")
        self.assertEqual([p for m, p, _ in wf.calls if m != "GET"], ["/rest/api/2/issue/BUB3-1/transitions"])
        self.assertEqual(self.keys(), ["BUB3-2"])
        self.assertEqual(server.data["jira"]["mine_total"], 59)
        self.assertEqual(server.data["jira"]["qa"], [{"key": "BUB3-9"}])
        self.assertNotIn("t1", autorun._reassign_checked, "关联任务下一轮立刻复查关闭")

    def test_not_mine_or_reassigned_untouched(self):
        for key, who in (("BUB3-9", ""), ("", ""), ("BUB3-1", "同事")):
            wf = FakeJiraWorkflow("处理中", BUB3_WORKFLOW)
            ok, res = self.click(key, wf, who)
            self.assertFalse(ok, key)
            self.assertEqual(wf.calls, [])
        self.assertEqual(self.keys(), ["BUB3-1", "BUB3-2"])

    def test_failure_keeps_issue(self):
        wf = FakeJiraWorkflow("处理中", {"处理中": []})
        ok, res = self.click("BUB3-1", wf)
        self.assertFalse(ok)
        self.assertIn("没找到「已解决」流转", res["msg"])
        self.assertEqual(self.keys(), ["BUB3-1", "BUB3-2"])

    def test_stale_search_does_not_bring_it_back(self):
        items = [{"key": "BUB3-1"}, {"key": "BUB3-2"}]
        server._resolved_here["BUB3-1"] = 1000
        self.assertEqual(server.drop_resolved_here(items, 60, 990), ([{"key": "BUB3-2"}], 59))
        self.assertEqual(server.drop_resolved_here(items, 60, 1005), ([{"key": "BUB3-2"}], 59))
        self.assertEqual(server.drop_resolved_here(items, 60, 1300), (items, 60), "之后被重新打开的照常显示")


if __name__ == "__main__":
    unittest.main()
