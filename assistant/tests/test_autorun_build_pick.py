"""auto_build 白名单跳过日志与 update_settings 基线重置行为测试"""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ["CSM_ASSISTANT_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import autorun  # noqa: E402


class TestAutorunBuildPick(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_state = autorun.STATE_FILE
        self._orig_ledger = autorun.LEDGER
        self._orig_s = json.loads(json.dumps(autorun.S))
        self._orig_hooks = dict(autorun.HOOKS)
        autorun.STATE_FILE = os.path.join(self.tmp.name, "autorun.json")
        autorun.LEDGER = os.path.join(self.tmp.name, "ledger.jsonl")
        autorun.S["settings"].update({
            "auto_req": False,
            "auto_jira": False,
            "auto_build": False,
            "auto_res": False,
            "projects": [],
        })
        autorun.S["baseline"] = {}

    def tearDown(self):
        autorun.STATE_FILE = self._orig_state
        autorun.LEDGER = self._orig_ledger
        autorun.S.clear()
        autorun.S.update(self._orig_s)
        autorun.HOOKS.clear()
        autorun.HOOKS.update(self._orig_hooks)
        self.tmp.cleanup()

    def _read_ledger(self):
        if not os.path.exists(autorun.LEDGER):
            return []
        with open(autorun.LEDGER, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_update_settings_resets_baseline_only_on_enable(self):
        autorun.S["baseline"]["auto_build"] = ["bubble_word3/Android#166"]
        # False -> True: 应重置基线为 None
        autorun.update_settings({"auto_build": True})
        self.assertIsNone(autorun.S["baseline"]["auto_build"])

        # True -> True（保存其他设置顺带提交）：不应重置基线
        autorun.S["baseline"]["auto_build"] = ["bubble_word3/Android#167"]
        autorun.update_settings({"auto_build": True, "daily_budget": 30})
        self.assertEqual(autorun.S["baseline"]["auto_build"], ["bubble_word3/Android#167"])

        # 关闭后再次打开：应重新重置基线
        autorun.update_settings({"auto_build": False})
        self.assertEqual(autorun.S["baseline"]["auto_build"], ["bubble_word3/Android#167"])
        autorun.update_settings({"auto_build": True})
        self.assertIsNone(autorun.S["baseline"]["auto_build"])

    def test_update_settings_dedupes_projects_whitelist(self):
        autorun.update_settings({"projects": [" BubbleWord3 ", "", "MergeX11", "BubbleWord3"]})
        self.assertEqual(autorun.S["settings"]["projects"], ["BubbleWord3", "MergeX11"])

    def test_pick_builds_logs_skip_when_not_in_whitelist(self):
        autorun.S["baseline"]["auto_build"] = []
        b = {
            "key": "bubble_word3/BubbleWord3_Android_Debug",
            "job": "BubbleWord3_Android_Debug",
            "number": "167",
            "project": "BubbleWord3",
        }
        pool = {f'{b["key"]}#{b["number"]}': [b]}

        # 1) 空白名单
        with patch.object(autorun, "create_build_task") as mock_create:
            autorun.pick_builds(pool, set())
            mock_create.assert_not_called()
        entries = [e for e in self._read_ledger() if e["action"] == "build_skip"]
        self.assertEqual(len(entries), 1)
        self.assertIn("未配置白名单项目", entries[0]["detail"])
        self.assertIn("BubbleWord3_Android_Debug #167", entries[0]["detail"])

        # 2) 白名单非空但不包含该项目
        b2 = dict(b, number="168")
        with patch.object(autorun, "create_build_task") as mock_create:
            autorun.pick_builds({f'{b2["key"]}#{b2["number"]}': [b2]}, {"MergeX11"})
            mock_create.assert_not_called()
        entries = [e for e in self._read_ledger() if e["action"] == "build_skip"]
        self.assertEqual(len(entries), 2)
        self.assertIn("项目 BubbleWord3 不在白名单", entries[1]["detail"])

        # 3) 白名单包含该项目 → 正常派单
        b3 = dict(b, number="169")
        autorun.HOOKS["repo_path_of"] = lambda p: "/tmp/BubbleWord3"
        with patch.object(autorun, "create_build_task") as mock_create:
            autorun.pick_builds({f'{b3["key"]}#{b3["number"]}': [b3]}, {"BubbleWord3"})
            mock_create.assert_called_once_with(b3, "BubbleWord3", "/tmp/BubbleWord3", auto=True)


if __name__ == "__main__":
    unittest.main()
