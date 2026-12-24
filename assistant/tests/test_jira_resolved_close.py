"""工单已在别处（桌面端 / 别的 AI）解决：排队、待审、出错的自主任务自动关闭，没合并的代码不丢"""
import json
import os
import unittest
from unittest import mock

from test_inplace_mode import Base, autorun, g, read, write

import server  # noqa: E402


class TestCloseResolved(Base):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.root, "home")
        os.makedirs(os.path.join(self.home, ".claude", "sessions"))
        for p in (mock.patch.dict(os.environ, {"HOME": self.home}),
                  mock.patch.dict(autorun.HOOKS, {"jira_assigned": lambda k: False})):
            p.start()
            self.addCleanup(p.stop)

    def check(self, status="已解决", assignee="qa"):
        def call(method, path, body=None):
            self.assertEqual(method, "GET")       # 只查询，不改工单
            if path.endswith("/myself"):
                return {"name": "me"}
            if status is None:
                raise OSError("网络错误")
            return {"fields": {"status": {"name": status}, "assignee": {"name": assignee, "displayName": assignee}}}
        autorun._reassign_checked.clear()
        autorun._jira_self.clear()
        with mock.patch.object(autorun, "jira_call", side_effect=call):
            autorun.check_reassigned()

    def reviewed(self, tid, **kw):
        """主仓库停在任务分支上、已有一个没合并的提交"""
        repo = self.make_repo(tid)
        t = self.task(tid, repo, source="jira", ref="ABC-1")
        autorun.inplace_begin(t)
        write(repo, "a.cs", "class A { int fix; }\n")
        g(["add", "a.cs"], repo)
        g(["commit", "-m", "fix"], repo)
        t.update({"status": "review", **kw})
        return repo, t

    def session(self, repo, status):
        with open(os.path.join(self.home, ".claude", "sessions", "1.json"), "w", encoding="utf-8") as f:
            json.dump({"pid": 1, "sessionId": "other", "cwd": repo, "status": status, "entrypoint": "claude-desktop"}, f)
        return mock.patch.object(autorun, "_pid_matches", return_value=True)

    def test_waiting_and_error_tasks_are_closed(self):
        for st in ("awaiting", "queued", "error"):
            t = self.task("w-" + st, self.root, source="jira", ref="ABC-1", status=st)
            self.check()
            self.assertEqual(t["status"], "cancelled", st)
            self.assertIn("已解决", t["error"])

    def test_review_closed_and_unmerged_commit_kept(self):
        repo, t = self.reviewed("r1")
        for st in ("QA Review",):
            self.check(st)
        self.assertEqual(t["status"], "cancelled")
        self.assertEqual(g(["branch", "--show-current"], repo), "main")
        self.assertFalse(autorun.branch_exists(repo, "claude/auto-r1"))
        self.assertIn("int fix", g(["show", "claude/keep-r1:a.cs"], repo))
        self.assertIn("wip", read(repo, "mine.cs"))        # 用户没提交的改动原样保留
        self.assertFalse(t["holds_repo"])

    def test_merged_branch_leaves_no_backup(self):
        repo, t = self.reviewed("r2")
        g(["branch", "-f", "main", "claude/auto-r2"], repo)
        self.check()
        self.assertEqual(t["status"], "cancelled")
        self.assertFalse(autorun.branch_exists(repo, "claude/keep-r2"))

    def test_uncommitted_work_stays_in_place(self):
        repo, t = self.reviewed("r3")
        write(repo, "new.cs", "class New {}\n")
        self.check()
        self.assertEqual(t["status"], "cancelled")
        self.assertIn("New", read(repo, "new.cs"))
        self.assertEqual(g(["stash", "list"], repo), "")

    def test_card_closes_at_once_but_branch_waits_for_session(self):
        """有会话正在主仓库里干活：任务立刻关掉不再挂着，分支等会话空闲后才切走"""
        repo, t = self.reviewed("r4", status="error")
        with self.session(repo, "busy"):
            self.check()
            autorun.finish_pending_cleanup()
            self.assertEqual(t["status"], "cancelled")
            self.assertEqual(g(["branch", "--show-current"], repo), "claude/auto-r4")
            other = self.task("next", repo)
            self.assertIn("自动切回 main", autorun.repo_wait_reason(other))
        with self.session(repo, "idle"):
            autorun.finish_pending_cleanup()
        self.assertEqual(g(["branch", "--show-current"], repo), "main")
        self.assertTrue(autorun.branch_exists(repo, "claude/keep-r4"))
        self.assertNotIn("cleanup_pending", t)
        self.assertEqual(autorun.repo_wait_reason(other), "")

    def test_manual_switch_before_cleanup_keeps_commit(self):
        repo, t = self.reviewed("r5")
        with self.session(repo, "busy"):
            self.check()
            g(["checkout", "main"], repo)
            self.assertIsNone(autorun.repo_holder(repo))
        self.assertTrue(autorun.branch_exists(repo, "claude/keep-r5"))
        self.assertFalse(autorun.branch_exists(repo, "claude/auto-r5"))

    def test_open_issue_or_failed_query_left_alone(self):
        for st in ("处理中", None):
            t = self.task("o1", self.root, source="jira", ref="ABC-1", status="queued")
            self.check(st, assignee="me")
            self.assertEqual(t["status"], "queued")

    def test_engine_own_transition_is_not_interrupted(self):
        t = self.task("e1", self.root, source="jira", ref="ABC-1", status="review", applied={"jira": "x"})
        self.check()
        self.assertEqual(t["status"], "review")

    def test_reassigned_error_task_untouched(self):
        t = self.task("e2", self.root, source="jira", ref="ABC-1", status="error")
        self.check("处理中")
        self.assertEqual(t["status"], "error")

    def test_dirty_worktree_not_removed(self):
        repo = self.make_repo("wt")
        wt = os.path.join(self.root, "wt1")
        g(["worktree", "add", "-b", "claude/auto-d1", wt], repo)
        write(wt, "x.cs", "class X {}\n")
        t = self.task("d1", repo, source="jira", ref="ABC-1", status="review", worktree=wt, branch="claude/auto-d1")
        self.check()
        self.assertEqual(t["status"], "cancelled")
        self.assertIn("X", read(wt, "x.cs"))


class TestMineList(unittest.TestCase):
    def test_done_and_in_review_issues_hidden(self):
        items = [{"key": "A-1", "status": "处理中"}, {"key": "A-2", "status": "QA Review"}, {"key": "A-3", "status": "已解决"}]
        left, total = server.drop_done_mine(items, 60)
        self.assertEqual([i["key"] for i in left], ["A-1"])
        self.assertEqual(total, 58)


if __name__ == "__main__":
    unittest.main()
