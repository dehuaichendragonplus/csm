"""自动合并 / 推送之后：设为 L2 的动作仍要停在待审核；任务真正结束时需求自动标记已处理"""
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
import autorun  # noqa: E402
import cardapprove  # noqa: E402
import server  # noqa: E402

LEVELS = {"merge": "L1", "push": "L1", "jira": "L1", "reply": "L2", "rebuild": "L1"}


class SyncThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.run = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self.run()


class ReviewGateBase(unittest.TestCase):
    def setUp(self):
        self.handled, self.replied, self.merged = [], [], []
        self.tid = "t_gate"
        self.t = autorun.S["tasks"][self.tid] = {
            "id": self.tid, "source": "req", "ref": "m1", "title": "关闭音效后仍有声音", "project": "P",
            "repo": "/tmp", "base_branch": "main", "branch": "claude/auto-x", "worktree": "",
            "status": "review", "applied": {}, "commits": "abc fix", "rounds": [{}], "finished": "12-22 10:09:58",
            "meta": {"ids": ["m1", "m2"]}, "final": {"status": "done", "summary": "修好了", "reply_draft": "已处理：修好了"},
        }

        def merge(repo, branch, msg):
            self.merged.append(branch)
            return True, "ok"

        def reply(ids, text):
            self.replied.append((ids, text))
            return True, "已发送"
        hooks = {"reply_send": reply, "mark_handled": self.handled.append}
        for p in (mock.patch.dict(autorun.HOOKS, hooks),
                  mock.patch.dict(autorun.S["settings"], {"levels": dict(LEVELS)}),
                  mock.patch.object(autorun, "git", return_value=(True, "main")),
                  mock.patch.object(autorun, "merge_task_branch", side_effect=merge),
                  mock.patch.object(autorun, "save"),
                  mock.patch.object(autorun.agent, "notify"),
                  mock.patch.object(autorun, "learn_from")):
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(autorun, "cleanup_worktree")
        self.cleanup = p.start()
        self.addCleanup(p.stop)
        self.addCleanup(autorun.S["tasks"].pop, self.tid, None)

    def auto(self):
        return autorun.apply(self.tid, {"merge": True, "push": True}, auto=True)


class TestReviewGate(ReviewGateBase):
    def test_auto_merge_keeps_review_when_reply_needs_confirm(self):
        old = cardapprove.round_key(self.t)
        ok, _ = self.auto()
        self.assertTrue(ok)
        self.assertEqual(self.t["status"], "review")
        self.assertEqual(set(self.t["applied"]), {"merge", "push"})
        self.cleanup.assert_not_called()          # worktree 要留着，才能打回接着改
        self.assertEqual(self.handled, [])
        self.assertNotEqual(cardapprove.round_key(self.t), old)   # 审批卡片要按剩余动作重发

    def test_confirm_reply_closes_and_marks_handled(self):
        self.auto()
        ok, _ = autorun.apply(self.tid, {"reply": True})
        self.assertTrue(ok)
        self.assertEqual(self.t["status"], "done")
        self.assertEqual(len(self.replied), 1)
        self.assertEqual(self.handled, [["m1", "m2"]])

    def test_finish_without_reply_also_marks_handled(self):
        self.auto()
        ok, _ = autorun.apply(self.tid, {})
        self.assertTrue(ok)
        self.assertEqual(self.t["status"], "done")
        self.assertEqual(self.replied, [])
        self.assertEqual(self.handled, [["m1", "m2"]])

    def test_nothing_left_to_confirm_finishes_directly(self):
        autorun.S["settings"]["levels"]["reply"] = "L3"
        self.auto()
        self.assertEqual(self.t["status"], "done")
        self.assertEqual(self.handled, [["m1", "m2"]])

    def test_jira_all_l1_still_finishes(self):
        self.t.update(source="jira", ref="A-1")
        self.auto()
        self.assertEqual(self.t["status"], "done")
        self.assertEqual(self.handled, [])

    def test_mark_handled_failure_does_not_break_task(self):
        with mock.patch.dict(autorun.HOOKS, {"mark_handled": mock.Mock(side_effect=OSError("x"))}):
            ok, _ = autorun.apply(self.tid, {"merge": True})
        self.assertTrue(ok)
        self.assertEqual(self.t["status"], "done")

    def test_feedback_after_merge_merges_new_commits_again(self):
        self.auto()
        self.t["worktree"] = tempfile.mkdtemp()
        with mock.patch.object(autorun, "run_round"), mock.patch.object(autorun.threading, "Thread", SyncThread):
            ok, _ = autorun.feedback(self.tid, "还有一处没改")
        self.assertTrue(ok)
        self.assertEqual(self.t["applied"], {})
        self.assertEqual(set(self.t["applied_history"][0]["applied"]), {"merge", "push"})
        self.t.update(status="review", worktree="")
        self.auto()
        self.assertEqual(len(self.merged), 2)

    def test_reject_after_merge_says_code_stays(self):
        self.auto()
        ok, msg = autorun.reject(self.tid)
        self.assertTrue(ok)
        self.assertIn("不会自动回滚", msg)

    def test_card_offers_finish_without_reply(self):
        self.auto()
        _, msgs = cardapprove.build_card(self.t, "n")
        comps = {c["id"]: c for c in msgs[2]["updateComponents"]["components"]}
        self.assertIn("b_approve", comps)
        self.assertIn("不回群", comps["bl_approve"]["text"])
        self.assertIn("b_approve_reply", comps)
        self.assertIn("推送", comps["applied"]["text"])


class TestMarkHandled(unittest.TestCase):
    def test_keeps_existing_timestamp(self):
        saved = {}
        with mock.patch.object(server, "load_json", return_value={"handled": {"m1": "12-21 12:37"}}), \
             mock.patch.object(server, "save_json", side_effect=lambda p, st: saved.update(st)), \
             mock.patch.object(server, "collect_messages") as refresh:
            server.mark_req_handled(["m1", "m2"])
        self.assertEqual(saved["handled"]["m1"], "12-21 12:37")
        self.assertIn("m2", saved["handled"])
        refresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()
