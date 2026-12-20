"""claude_cmd()：会话在项目目录启动、改动锁在 worktree、项目 MCP 放行、旧任务兼容"""
import json
import os
import sys
import tempfile
import unittest

os.environ["CSM_ASSISTANT_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import autorun  # noqa: E402


def _split(cmd):
    """把命令行拆成 cwd 无关的几部分：--add-dir 列表、allowed、denied"""
    add_dirs = [cmd[i + 1] for i, x in enumerate(cmd) if x == "--add-dir"]
    a = cmd.index("--allowedTools")
    d = cmd.index("--disallowedTools")
    m = cmd.index("--model")
    return add_dirs, cmd[a + 1:d], cmd[d + 1:m]


class ClaudeCmdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "Work", "MergeX11")              # 钉钉助手登记的主仓库
        self.mcp_dir = os.path.join(self.tmp, "Documents", "MergeX11")      # funplay MCP 挂的目录
        self.wt = os.path.join(self.tmp, "Application Support", "worktrees", "MergeX11", "122003290960")
        for d in (self.repo, self.mcp_dir, self.wt):
            os.makedirs(d)
        self.claude_json = os.path.join(self.tmp, ".claude.json")
        with open(self.claude_json, "w", encoding="utf-8") as f:
            json.dump({"projects": {
                self.mcp_dir: {"mcpServers": {"funplay-mergex11": {"type": "http", "url": "http://127.0.0.1:8675/"},
                                              "serena": {"command": "serena"}}},
                self.repo: {"mcpServers": {}},
            }}, f)

    def task(self, **kw):
        t = {"id": "122003290960", "repo": self.repo, "worktree": self.wt, "branch": "claude/auto-122003290960",
             "repo_meta": {"path": self.repo, "claude_cwd": self.mcp_dir}}
        t.update(kw)
        return t

    def test_mergex11_new_task(self):
        t = self.task()
        t["claude_cwd"] = autorun.resolve_claude_cwd(t)
        self.assertEqual(autorun.claude_cwd_of(t), self.mcp_dir)
        cmd = autorun.claude_cmd(t, "p", claude_json=self.claude_json)
        add_dirs, allowed, denied = _split(cmd)
        self.assertIn(self.wt, add_dirs)
        self.assertIn(self.repo, add_dirs)
        self.assertNotIn(self.mcp_dir, add_dirs)       # 已是 cwd，不重复挂
        # 项目 MCP 放行
        self.assertIn("mcp__funplay-mergex11__*", allowed)
        self.assertIn("mcp__serena__*", allowed)
        self.assertIn("mcp__serena__replace_content", denied)   # 能直接写盘的 serena 工具禁用
        # 裸 git 写操作禁用，只放行 git -C <worktree>
        for c in ("add", "commit", "rm", "mv"):
            self.assertIn(f"Bash(git {c}:*)", denied)
            self.assertNotIn(f"Bash(git {c}:*)", allowed)
            self.assertIn(f'Bash(git -C "{self.wt}" {c}:*)', allowed)   # 路径含空格，带引号形式
            self.assertIn(f"Bash(git -C {self.wt} {c}:*)", allowed)
        self.assertIn(f'Bash(git -C "{self.wt}" status:*)', allowed)
        self.assertIn("Bash(git status:*)", allowed)
        self.assertIn(f'Bash(git -C "{self.wt}" push:*)', denied)
        self.assertIn(f'Bash(git -C "{self.wt}" commit --no-verify:*)', denied)
        # Edit/Write 只允许 worktree，主仓库和启动目录禁止写
        wt_p = self.wt.lstrip("/")
        self.assertIn(f"Edit(//{wt_p}/**)", allowed)
        self.assertIn(f"Write(//{self.mcp_dir.lstrip('/')}/**)", denied)
        self.assertIn(f"Edit(//{self.repo.lstrip('/')}/**)", denied)
        self.assertFalse(any(x.startswith("Edit(") for x in allowed if wt_p not in x))
        # 提示词：工作目录是主仓库（只读），git 用 -C
        rules = autorun.workspace_rules(t)
        self.assertIn(self.mcp_dir, rules)
        self.assertIn(f'git -C "{self.wt}" commit', rules)
        self.assertIn("只读", autorun.wt_hint(t))

    def test_default_cwd_is_repo(self):
        t = self.task(repo_meta={"path": self.repo})
        self.assertEqual(autorun.resolve_claude_cwd(t), self.repo)
        t = self.task(repo_meta={"path": self.repo, "claude_cwd": os.path.join(self.tmp, "nope")})
        self.assertEqual(autorun.resolve_claude_cwd(t), self.repo)   # 配置目录不存在 → 回退主仓库
        t["claude_cwd"] = self.repo
        add_dirs, allowed, denied = _split(autorun.claude_cmd(t, "p", claude_json=self.claude_json))
        self.assertEqual(add_dirs[:1], [self.wt])
        self.assertNotIn(self.repo, add_dirs)
        self.assertFalse(any(x.startswith("mcp__funplay") for x in allowed))
        self.assertIn("Bash(git commit:*)", denied)

    def test_permission_mode_is_auto(self):
        cmd = autorun.claude_cmd(self.task(repo_meta={"path": self.repo}), "p", claude_json=self.claude_json)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "auto")

    def test_missing_cwd_injects_mcp_config(self):
        """配置的启动目录已不在磁盘上（~/.claude.json 的 key 是旧路径）：cwd 回退主仓库，MCP 用 --mcp-config 注入"""
        gone = os.path.join(self.tmp, "Moved", "MergeX11")
        with open(self.claude_json, "w", encoding="utf-8") as f:
            json.dump({"projects": {gone: {"mcpServers": {"funplay-mergex11": {"type": "http", "url": "http://127.0.0.1:8675/"}}}}}, f)
        t = self.task(repo_meta={"path": self.repo, "claude_cwd": gone})
        t["claude_cwd"] = autorun.resolve_claude_cwd(t)
        self.assertEqual(t["claude_cwd"], self.repo)
        cmd = autorun.claude_cmd(t, "p", claude_json=self.claude_json)
        _, allowed, denied = _split(cmd)
        self.assertIn("mcp__funplay-mergex11__*", allowed)
        cfg = cmd[cmd.index("--mcp-config") + 1]
        with open(cfg, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["mcpServers"]["funplay-mergex11"]["url"], "http://127.0.0.1:8675/")
        self.assertIn("Bash(git commit:*)", denied)

    def test_legacy_task_keeps_worktree_cwd(self):
        t = self.task()      # 没有 claude_cwd 字段
        self.assertEqual(autorun.claude_cwd_of(t), self.wt)
        self.assertTrue(autorun.legacy_cwd(t))
        cmd = autorun.claude_cmd(t, "p", resume="sess-1", claude_json=self.claude_json)
        add_dirs, allowed, denied = _split(cmd)
        self.assertEqual(cmd[-2:], ["--resume", "sess-1"])
        self.assertIn(self.repo, add_dirs)
        self.assertNotIn(self.wt, add_dirs)
        self.assertIn("Bash(git commit:*)", allowed)
        self.assertNotIn("Bash(git commit:*)", denied)
        self.assertNotIn("--mcp-config", cmd)
        self.assertFalse(any(x.startswith("mcp__funplay") for x in allowed))
        self.assertIn("当前工作目录", autorun.workspace_rules(t))
        self.assertEqual(autorun.wt_hint(t), "")

    def test_desktop_last_write_uses_actual_cwd(self):
        home = os.path.join(self.tmp, "home")
        old = os.environ.get("HOME")
        os.environ["HOME"] = home
        try:
            t = self.task(claude_cwd=self.mcp_dir, session_id="abc")
            enc = autorun.re.sub(r"[^A-Za-z0-9]", "-", self.mcp_dir)
            d = os.path.join(home, ".claude", "projects", enc)
            os.makedirs(d)
            with open(os.path.join(d, "other.jsonl"), "w") as f:
                f.write("{}")
            self.assertEqual(autorun._desktop_last_write(t), 0)      # 别的会话不算
            with open(os.path.join(d, "abc.jsonl"), "w") as f:
                f.write("{}")
            self.assertGreater(autorun._desktop_last_write(t), 0)
            legacy = self.task(session_id="abc")
            ld = os.path.join(home, ".claude", "projects", autorun.re.sub(r"[^A-Za-z0-9]", "-", self.wt))
            os.makedirs(ld)
            with open(os.path.join(ld, "x.jsonl"), "w") as f:
                f.write("{}")
            self.assertGreater(autorun._desktop_last_write(legacy), 0)
        finally:
            if old is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old


if __name__ == "__main__":
    unittest.main()
