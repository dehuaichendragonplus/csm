"""Jira 状态流转单元测试（对齐 jira-dev skill：动态查 transitions、支持两步流转、校验流转后状态、避免多传 resolution）"""
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
import autorun  # noqa: E402


class FakeJiraWorkflow:
    """模拟 Jira Server REST API 状态机。"""

    def __init__(self, status, transitions_by_status, issue_type="故障", assignee=None, reporter=None,
                 auto_assign_reporter_on_resolve=False, sticky_status=False):
        self.status = status
        self.transitions_by_status = transitions_by_status
        self.issue_type = issue_type
        self.assignee = assignee or {"name": "dehuai.chen", "displayName": "Dehuai Chen"}
        self.reporter = reporter or {"name": "chao.guo", "displayName": "郭超"}
        self.auto_assign_reporter_on_resolve = auto_assign_reporter_on_resolve
        self.sticky_status = sticky_status
        self.calls = []
        self.comments = []
        self.assign_puts = []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and "/transitions" in path:
            return {"transitions": self.transitions_by_status.get(self.status, [])}
        if method == "GET" and "/rest/api/2/issue/" in path:
            return {"fields": {
                "status": {"name": self.status},
                "issuetype": {"name": self.issue_type},
                "assignee": dict(self.assignee),
                "reporter": dict(self.reporter),
            }}
        if method == "POST" and path.endswith("/comment"):
            self.comments.append((body or {}).get("body", ""))
            return {"id": str(len(self.comments))}
        if method == "POST" and path.endswith("/transitions"):
            tid = str(((body or {}).get("transition") or {}).get("id"))
            trs = self.transitions_by_status.get(self.status, [])
            tr = next((x for x in trs if str(x["id"]) == tid), None)
            if not tr:
                raise RuntimeError(f"非法 transition id={tid}（当前状态 {self.status}）")
            # 模拟 BUB3/RM2：未在屏幕上的字段被传入就报错
            sent_fields = (body or {}).get("fields") or {}
            allowed_fields = tr.get("fields") or {}
            for k in sent_fields:
                if k not in allowed_fields:
                    raise RuntimeError(f"Field '{k}' cannot be set.")
            for k, meta in allowed_fields.items():
                if meta.get("required") and not meta.get("hasDefaultValue") and k not in sent_fields:
                    raise RuntimeError(f"Field '{k}' is required.")
            if not self.sticky_status:
                self.status = tr["to"]["name"]
                if self.auto_assign_reporter_on_resolve and self.status == "已解决":
                    self.assignee = dict(self.reporter)
            return {}
        if method == "PUT" and path.endswith("/assignee"):
            self.assign_puts.append((body or {}).get("name"))
            self.assignee = {"name": (body or {}).get("name"), "displayName": (body or {}).get("name")}
            return {}
        raise AssertionError(f"未预期请求: {method} {path}")


BUB3_WORKFLOW = {
    "开放": [
        {"id": "11", "name": "开始任务", "to": {"name": "处理中"}, "fields": {}},
        {"id": "401", "name": "关闭任务", "to": {"name": "已关闭"}, "fields": {"resolution": {"required": True, "allowedValues": []}}},
    ],
    "重新打开": [
        {"id": "451", "name": "开始任务", "to": {"name": "处理中"}, "fields": {}},
    ],
    "处理中": [
        {"id": "141", "name": "解决问题", "to": {"name": "已解决"}, "fields": {}},
        {"id": "391", "name": "关闭任务", "to": {"name": "已关闭"}, "fields": {
            "summary": {"required": True}, "resolution": {"required": True}, "issuetype": {"required": True}
        }},
    ],
    "已解决": [
        {"id": "351", "name": "重新打开", "to": {"name": "重新打开"}, "fields": {}},
        {"id": "381", "name": "QA验收", "to": {"name": "QA Review"}, "fields": {}},
        {"id": "441", "name": "关闭任务", "to": {"name": "已关闭"}, "fields": {"resolution": {"required": True, "allowedValues": []}}},
    ],
}


class TestJiraTransitions(unittest.TestCase):
    def test_open_to_resolved_two_steps_without_resolution(self):
        wf = FakeJiraWorkflow("开放", BUB3_WORKFLOW, auto_assign_reporter_on_resolve=True)
        with mock.patch.object(autorun, "jira_call", side_effect=wf.call):
            res = autorun.jira_resolve_issue("BUB3-111")
        self.assertTrue(res["ok"])
        self.assertEqual(res["from_status"], "开放")
        self.assertEqual(res["to_status"], "已解决")
        self.assertEqual(res["steps"], ["开始任务", "解决问题"])
        self.assertEqual(res["assignee_name"], "chao.guo")
        self.assertEqual(wf.status, "已解决")
        self.assertIn("开放 → 开始任务 → 解决问题 → 已解决", res["detail"])

    def test_reopened_to_resolved_two_steps(self):
        wf = FakeJiraWorkflow("重新打开", BUB3_WORKFLOW)
        with mock.patch.object(autorun, "jira_call", side_effect=wf.call):
            res = autorun.jira_resolve_issue("FOODF1-27")
        self.assertEqual(res["steps"], ["开始任务", "解决问题"])
        self.assertEqual(wf.status, "已解决")

    def test_in_progress_to_resolved_one_step(self):
        wf = FakeJiraWorkflow("处理中", BUB3_WORKFLOW)
        with mock.patch.object(autorun, "jira_call", side_effect=wf.call):
            res = autorun.jira_resolve_issue("BUB3-111")
        self.assertEqual(res["steps"], ["解决问题"])
        self.assertEqual(wf.status, "已解决")

    def test_already_resolved_or_closed_is_noop(self):
        for st in ("已解决", "QA Review", "已关闭"):
            wf = FakeJiraWorkflow(st, BUB3_WORKFLOW)
            with mock.patch.object(autorun, "jira_call", side_effect=wf.call):
                res = autorun.jira_resolve_issue("BUB3-111")
            self.assertTrue(res["already"])
            self.assertEqual(res["steps"], [])

    def test_required_resolution_bug_vs_task(self):
        allowed = [
            {"id": "10000", "name": "完成"},
            {"id": "10004", "name": "已修复"},
        ]
        wf_map = {"处理中": [{"id": "5", "name": "Resolve Issue", "to": {"name": "Resolved"},
                             "fields": {"resolution": {"required": True, "allowedValues": allowed}}}]}
        bug = FakeJiraWorkflow("处理中", wf_map, issue_type="故障")
        with mock.patch.object(autorun, "jira_call", side_effect=bug.call):
            autorun.jira_resolve_issue("TEST-1")
        post_bug = [b for m, p, b in bug.calls if m == "POST" and p.endswith("/transitions")][0]
        self.assertEqual(post_bug["fields"]["resolution"]["id"], "10004")

        task = FakeJiraWorkflow("处理中", wf_map, issue_type="任务")
        with mock.patch.object(autorun, "jira_call", side_effect=task.call):
            autorun.jira_resolve_issue("TEST-2")
        post_task = [b for m, p, b in task.calls if m == "POST" and p.endswith("/transitions")][0]
        self.assertEqual(post_task["fields"]["resolution"]["id"], "10000")

    def test_missing_unknown_required_field_raises(self):
        wf_map = {"处理中": [{"id": "5", "name": "解决问题", "to": {"name": "已解决"},
                             "fields": {"customfield_999": {"required": True, "name": "根因分类"}}}]}
        wf = FakeJiraWorkflow("处理中", wf_map)
        with mock.patch.object(autorun, "jira_call", side_effect=wf.call):
            with self.assertRaises(RuntimeError) as ctx:
                autorun.jira_resolve_issue("TEST-3")
        self.assertIn("根因分类", str(ctx.exception))

    def test_verify_detects_unchanged_status(self):
        wf = FakeJiraWorkflow("处理中", BUB3_WORKFLOW, sticky_status=True)
        with mock.patch.object(autorun, "jira_call", side_effect=wf.call):
            with self.assertRaises(RuntimeError) as ctx:
                autorun.jira_resolve_issue("BUB3-111")
        self.assertIn("未变为「已解决」", str(ctx.exception))

    def test_start_issue_open_reopened_and_resolved(self):
        wf_open = FakeJiraWorkflow("开放", BUB3_WORKFLOW)
        with mock.patch.object(autorun, "jira_call", side_effect=wf_open.call):
            ok, msg = autorun.jira_start_issue("BUB3-111")
        self.assertTrue(ok)
        self.assertEqual(wf_open.status, "处理中")
        self.assertIn("开放 → 开始任务 → 处理中", msg)

        wf_reopen = FakeJiraWorkflow("重新打开", BUB3_WORKFLOW)
        with mock.patch.object(autorun, "jira_call", side_effect=wf_reopen.call):
            ok, msg = autorun.jira_start_issue("FOODF1-27")
        self.assertTrue(ok)
        self.assertEqual(wf_reopen.status, "处理中")
        self.assertIn("重新打开 → 开始任务 → 处理中", msg)

        wf_ip = FakeJiraWorkflow("处理中", BUB3_WORKFLOW)
        with mock.patch.object(autorun, "jira_call", side_effect=wf_ip.call):
            ok, msg = autorun.jira_start_issue("BUB3-111")
        self.assertTrue(ok)
        self.assertIn("已是「处理中」", msg)

        # 默认（自动开工）不重开已解决；显式打回/重做（allow_reopen=True）会重开并进入处理中
        wf_res_no = FakeJiraWorkflow("已解决", BUB3_WORKFLOW)
        with mock.patch.object(autorun, "jira_call", side_effect=wf_res_no.call):
            ok, _ = autorun.jira_start_issue("BUB3-111", allow_reopen=False)
        self.assertFalse(ok)
        self.assertEqual(wf_res_no.status, "已解决")

        wf_res_yes = FakeJiraWorkflow("已解决", BUB3_WORKFLOW)
        with mock.patch.object(autorun, "jira_call", side_effect=wf_res_yes.call):
            ok, msg = autorun.jira_start_issue("BUB3-111", allow_reopen=True)
        self.assertTrue(ok)
        self.assertEqual(wf_res_yes.status, "处理中")
        self.assertIn("已解决 → 重新打开 → 开始任务 → 处理中", msg)

        # 已关闭 / QA Review 即使 allow_reopen=True 也不自动流转
        for blocked in ("已关闭", "QA Review"):
            wf_blk = FakeJiraWorkflow(blocked, BUB3_WORKFLOW)
            with mock.patch.object(autorun, "jira_call", side_effect=wf_blk.call):
                ok, _ = autorun.jira_start_issue("BUB3-111", allow_reopen=True)
            self.assertFalse(ok)
            self.assertEqual(wf_blk.status, blocked)

    def test_feedback_triggers_jira_start_with_reopen(self):
        tid = "t_jira_fb"
        with tempfile.TemporaryDirectory() as wt:
            autorun.S["tasks"][tid] = {
                "id": tid, "source": "jira", "ref": "BUB3-888", "title": "BUB3-888 打回",
                "project": "BubbleWord3", "repo": wt, "worktree": wt, "base_branch": "main",
                "status": "review", "applied": {}, "meta": {}, "session_id": "s1",
            }
            called = []

            class SyncThread:
                def __init__(self, target, daemon=True):
                    self._target = target

                def start(self):
                    self._target()

            try:
                with mock.patch.object(autorun, "_try_jira_start", side_effect=lambda t, i, reason="开工", allow_reopen=False: called.append((i, reason, allow_reopen))), \
                     mock.patch.object(autorun, "run_round"), \
                     mock.patch.object(autorun, "learn_from"), \
                     mock.patch.object(autorun, "save"), \
                     mock.patch.object(autorun.threading, "Thread", SyncThread):
                    ok, _ = autorun.feedback(tid, "这里还要改一下")
                self.assertTrue(ok)
                self.assertEqual(called, [(tid, "打回修改", True)])
            finally:
                autorun.S["tasks"].pop(tid, None)

    def test_redo_triggers_jira_start_with_reopen(self):
        tid = "t_jira_redo"
        with tempfile.TemporaryDirectory() as repo:
            missing_wt = os.path.join(repo, "gone-wt")
            autorun.S["tasks"][tid] = {
                "id": tid, "source": "jira", "ref": "BUB3-889", "title": "BUB3-889 重做",
                "project": "BubbleWord3", "repo": repo, "worktree": missing_wt,
                "branch": "claude/auto-redo", "base_branch": "main",
                "status": "done", "applied": {"merge": "1", "push": "1", "jira": "1"},
                "meta": {}, "session_id": "s2",
            }
            called = []

            class SyncThread:
                def __init__(self, target, daemon=True):
                    self._target = target

                def start(self):
                    self._target()

            def fake_git(args, cwd, timeout=120, env=None):
                if args[:2] == ["rev-parse", "--abbrev-ref"]:
                    return True, "main"
                if args[:2] == ["rev-parse", "HEAD"]:
                    return True, "deadbeef"
                return True, ""

            try:
                with mock.patch.object(autorun, "_try_jira_start", side_effect=lambda t, i, reason="开工", allow_reopen=False: called.append((i, reason, allow_reopen))), \
                     mock.patch.object(autorun, "git", side_effect=fake_git), \
                     mock.patch.object(autorun, "dirty_map", return_value={}), \
                     mock.patch.object(autorun.compilecheck, "mirror_links"), \
                     mock.patch.object(autorun, "run_round"), \
                     mock.patch.object(autorun, "learn_from"), \
                     mock.patch.object(autorun, "save"), \
                     mock.patch.object(autorun.threading, "Thread", SyncThread):
                    ok, _ = autorun.redo(tid, "漏了境界校验")       # 这里的仓库是假的（git 被桩掉），重做会转到主仓库模式
                self.assertTrue(ok)
                self.assertEqual(called, [(tid, "打回重做", True)])
                self.assertIsNone(autorun.S["tasks"][tid].get("jira_comment_at"))
                self.assertIsNone(autorun.S["tasks"][tid].get("jira_started_at"))
            finally:
                autorun.S["tasks"].pop(tid, None)

    def test_apply_jira_failure_stays_review_and_retry_no_dup_comment(self):
        tid = "t_jira_retry"
        autorun.S["tasks"][tid] = {
            "id": tid, "source": "jira", "ref": "BUB3-999", "title": "BUB3-999 测试",
            "project": "BubbleWord3", "repo": "/tmp", "base_branch": "main",
            "status": "review", "applied": {"merge": "12-21 15:00:00", "push": "12-21 15:00:01"},
            "pushed_sha": "abc1234", "meta": {"reopen": {"assign_back": "chao.guo"}},
            "final": {"jira_comment": "【修复说明】已修复"},
        }
        try:
            wf_fail = FakeJiraWorkflow("处理中", BUB3_WORKFLOW, sticky_status=True)
            with mock.patch.object(autorun, "jira_call", side_effect=wf_fail.call), \
                 mock.patch.object(autorun.agent, "notify"), \
                 mock.patch.object(autorun, "save"), \
                 mock.patch.object(autorun, "cleanup_worktree"):
                ok, msg = autorun.apply(tid, {"jira": True})
            self.assertFalse(ok)
            self.assertIn("未变为「已解决」", msg)
            self.assertEqual(autorun.S["tasks"][tid]["status"], "review")
            self.assertNotIn("jira", autorun.S["tasks"][tid]["applied"])
            self.assertEqual(wf_fail.comments, [], "没流转成功就不发评论")

            # 重试成功：补发一次评论；工作流已自动转回提单人时不再多调一次 PUT assignee
            wf_ok = FakeJiraWorkflow("处理中", BUB3_WORKFLOW, auto_assign_reporter_on_resolve=True)
            with mock.patch.object(autorun, "jira_call", side_effect=wf_ok.call), \
                 mock.patch.object(autorun.agent, "notify"), \
                 mock.patch.object(autorun, "save"), \
                 mock.patch.object(autorun, "cleanup_worktree"):
                ok2, _ = autorun.apply(tid, {"jira": True})
            self.assertTrue(ok2)
            self.assertEqual(len(wf_ok.comments), 1)
            self.assertEqual(wf_ok.assign_puts, [])
            self.assertEqual(autorun.S["tasks"][tid]["status"], "done")
            self.assertIn("jira", autorun.S["tasks"][tid]["applied"])
        finally:
            autorun.S["tasks"].pop(tid, None)

    def test_apply_comments_after_resolved(self):
        """评论通知带的是评论那一刻的工单状态：必须先流转再评论，否则钉钉会在「已解决」之后又收到一条「处理中」"""
        tid = "t_jira_order"
        autorun.S["tasks"][tid] = {
            "id": tid, "source": "jira", "ref": "MX11-1", "title": "MX11-1 测试", "project": "MergeX11", "repo": "/tmp",
            "base_branch": "main", "status": "review", "applied": {"merge": "x", "push": "x"}, "pushed_sha": "abc1234",
            "meta": {}, "final": {"jira_comment": "【修复说明】已修复"},
        }
        wf = FakeJiraWorkflow("处理中", BUB3_WORKFLOW, auto_assign_reporter_on_resolve=True)
        seen, fail = [], [True]

        def call(method, path, body=None):
            if method == "POST" and path.endswith("/comment"):
                seen.append(wf.status)
                if fail[0]:
                    raise OSError("网络错误")
            return wf.call(method, path, body)

        try:
            with mock.patch.object(autorun, "jira_call", side_effect=call), \
                 mock.patch.object(autorun.agent, "notify"), \
                 mock.patch.object(autorun, "save"), \
                 mock.patch.object(autorun, "cleanup_worktree"):
                ok, _ = autorun.apply(tid, {"jira": True})
                t = autorun.S["tasks"][tid]
                self.assertFalse(ok)
                self.assertEqual(t["status"], "review")
                # 已流转、评论没发出去：不能被当成「在别处解决」关掉，要留着重试
                autorun._reassign_checked.clear()
                with mock.patch.dict(autorun.HOOKS, {"jira_assigned": lambda k: False}):
                    autorun.check_reassigned()
                self.assertEqual(t["status"], "review")
                fail[0] = False
                ok, msg = autorun.apply(tid, {"jira": True})
            self.assertTrue(ok, msg)
            self.assertEqual(seen, ["已解决", "已解决"])
            self.assertEqual(len(wf.comments), 1)
        finally:
            autorun.S["tasks"].pop(tid, None)


if __name__ == "__main__":
    unittest.main()
