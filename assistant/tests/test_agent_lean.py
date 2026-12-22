"""轻量启动：纯文本 AI 调用不加载 MCP 和用户设置，不可用时退回常规方式"""
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import agent  # noqa: E402
import discovery  # noqa: E402

OK = mock.Mock(stdout='{"result": "ok"}', stderr="")


def err(text):
    return mock.Mock(stdout="", stderr=text)


class TestLeanCall(unittest.TestCase):
    def setUp(self):
        self.run = mock.Mock(return_value=OK)
        for p in (mock.patch.object(agent, "_lean_off", False),
                  mock.patch.object(agent.platform_compat, "find_executable", return_value="claude"),
                  mock.patch.object(agent.platform_compat, "run_utf8", self.run)):
            p.start()
            self.addCleanup(p.stop)

    def cmds(self):
        return [c.args[0] for c in self.run.call_args_list]

    def test_text_calls_are_lean_and_tool_calls_are_not(self):
        agent.call_claude("x", ".", tools=False)
        agent.call_claude("x", ".")                        # 深度分析要读项目设置
        agent.call_claude("x", ".", tools=True, lean=True)  # 识图：用 Read，但不需要设置
        lean = ["--strict-mcp-config" in c for c in self.cmds()]
        self.assertEqual(lean, [True, False, True])
        self.assertFalse(any("--effort" in c for c in self.cmds()))
        self.assertIn("Read", self.cmds()[2])

    def test_falls_back_once_then_remembers(self):
        self.run.side_effect = [err("error: unknown option '--setting-sources'"), OK, OK]
        self.assertEqual(agent.call_claude("x", ".", tools=False, effort="low")[:2], (True, "ok"))
        self.assertEqual(agent.call_claude("y", ".", tools=False)[:2], (True, "ok"))
        self.assertEqual(["--strict-mcp-config" in c for c in self.cmds()], [True, False, False])
        self.assertNotIn("--effort", self.cmds()[1])

    def test_login_in_user_settings_falls_back(self):
        self.run.side_effect = [mock.Mock(stdout='{"is_error": true, "result": "Not logged in"}', stderr=""), OK]
        self.assertTrue(agent.call_claude("x", ".", tools=False)[0])

    def test_really_logged_out_does_not_disable_lean(self):
        self.run.return_value = err("Not logged in")
        self.assertFalse(agent.call_claude("x", ".", tools=False)[0])
        self.assertFalse(agent._lean_off)

    def test_other_failures_are_not_retried(self):
        for bad in (subprocess.TimeoutExpired("claude", 60), err("rate limit reached")):
            self.run.reset_mock()
            self.run.side_effect = [bad]
            self.assertFalse(agent.call_claude("x", ".", tools=False)[0])
            self.assertEqual(self.run.call_count, 1)

    def test_discovery_parses_result_and_gets_no_secrets(self):
        self.run.return_value = mock.Mock(stdout='{"result": "{\\"repos\\": [{\\"path\\": \\"/tmp/a\\", \\"project\\": \\"P\\"}]}"}', stderr="")
        with mock.patch.dict(os.environ, {"JIRA_API_TOKEN": "secret"}):
            out = discovery._ai_assign([{"name": "P"}], [{"path": "/tmp/a"}], None)
        self.assertEqual([v["project"] for v in out.values()], ["P"])
        self.assertIn("--strict-mcp-config", self.cmds()[0])
        self.assertNotIn("JIRA_API_TOKEN", self.run.call_args.kwargs["base_env"])


if __name__ == "__main__":
    unittest.main()
