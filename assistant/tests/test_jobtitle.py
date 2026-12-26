import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ["CSM_ASSISTANT_DATA"] = os.environ.get("CSM_ASSISTANT_DATA", "") if "csm-test-data-" in os.environ.get("CSM_ASSISTANT_DATA", "") else tempfile.mkdtemp()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import jobtitle  # noqa: E402
import refine  # noqa: E402
import workprofile  # noqa: E402

PLANNER = {"user_id": "u1", "title": "系统策划", "dept_name": "策划"}


class TestRole(unittest.TestCase):
    def test_titles(self):
        for title, role in (("系统策划", "策划"), ("技术策划", "策划"), ("U3D前端", "程序"), ("服务器开发", "程序"),
                            ("UI设计", "美术"), ("技术美术", "美术"), ("QA", "QA"), ("测试开发", "QA"),
                            ("投放", "运营"), ("管理", ""), ("", "")):
            self.assertEqual(jobtitle.role_of(title), role, title)

    def test_priority(self):
        self.assertEqual(jobtitle.my_role(PLANNER), "策划")
        self.assertEqual(jobtitle.my_role({"title": "管理", "dept_name": "程序"}), "程序")
        self.assertEqual(jobtitle.my_role({"dept_name": "程序"}, "MergeTM2 也归我\n我是系统策划"), "策划")
        self.assertEqual(jobtitle.my_role({"dept_name": "程序"}, "策划的事别派给我"), "程序")
        self.assertEqual(jobtitle.my_role({}), "")


class TestPlannerProfile(unittest.TestCase):
    """策划不能被写成程序"""

    def test_render_uses_own_role(self):
        d = {"repos": [], "memory": "", "role": "策划", "job": "系统策划（部门：策划）"}
        txt = workprofile.render(d)
        self.assertIn("主动接：我负责项目内的玩法", txt)
        self.assertNotIn("不接：策划", txt)
        self.assertIn("工种：系统策划", txt)

    def test_unknown_role_is_not_programmer(self):
        self.assertNotIn("程序", workprofile.render({"repos": [], "memory": ""}))

    def test_prompt(self):
        p = workprofile.distill_prompt("张三", "", role="策划", job="系统策划", notes="兼管活动排期")
        self.assertIn("钉钉通讯录登记：系统策划", p)
        self.assertIn("兼管活动排期", p)
        self.assertNotIn("不接：策划", p)

    def test_role_change_redistills_at_once(self):
        c = {"text": "x", "version": workprofile.PROMPT_VERSION, "at": 1000, "role": "程序"}
        self.assertIn("策划", workprofile.redistill_reason(c, [], [], now=1001, role="策划"))
        self.assertEqual(workprofile.redistill_reason(c, [], [], now=1001, role="程序"), "")

    def test_reskin_rule_only_for_programmer(self):
        e = {"chat": "MergeX11", "content": "[文件] 主界面.psd", "sender": "美术"}
        with mock.patch.object(refine, "PROJECT_OF", lambda *a: "MergeX11"), \
             mock.patch.object(refine, "PROJECTS", lambda: ["MergeX11"]):
            for prof, want in ((PLANNER, ""), ({"dept_name": "程序"}, "MergeX11")):
                with mock.patch.object(workprofile.identity, "load_profile", return_value=prof):
                    self.assertEqual(refine.ui_reskin(e), want)


class TestTitles(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(jobtitle, "TITLES_FILE", os.path.join(tempfile.mkdtemp(), "t.json"))
        p.start()
        self.addCleanup(p.stop)

    def _dws(self, rows, code=0):
        out = subprocess.CompletedProcess([], code, json.dumps({"success": code == 0, "result": rows}), "")
        return mock.patch.multiple(jobtitle.platform_compat, find_executable=mock.Mock(return_value="dws"),
                                   run_utf8=mock.Mock(return_value=out))

    def test_same_name_needs_id(self):
        rows = [{"name": "邓豪", "openDingTalkId": "a", "title": "系统策划"},
                {"name": "邓豪", "openDingTalkId": "b", "title": "QA"}]
        with self._dws(rows):
            self.assertEqual(jobtitle.search_title("邓豪", "a"), "系统策划")
            self.assertEqual(jobtitle.search_title("邓豪"), "")  # 重名又没有 id：不下结论

    def test_failure_not_cached_and_override(self):
        with self._dws([], code=1):
            self.assertEqual(jobtitle.ensure_titles([("邓豪", "a")]), {})
        with self._dws([{"name": "邓豪", "openDingTalkId": "a", "title": "系统策划"}]):
            jobtitle.ensure_titles([("邓豪", "a")])
        txt = workprofile.render({"repos": [], "memory": "人物：邓豪｜QA｜BubbleWord3\n人物：小龙｜机器人｜MergeX11"})
        self.assertIn("人物：邓豪｜系统策划｜BubbleWord3", txt)
        self.assertIn("人物：小龙｜机器人｜MergeX11", txt)


if __name__ == "__main__":
    unittest.main()
