"""主仓库模式：需求 / Jira / 手动任务直接在项目主仓库开任务分支修改、验证，通过后合并回主干"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
import autorun  # noqa: E402

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
REAL_POPEN = subprocess.Popen


def g(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=GIT_ENV).stdout.strip()


def write(repo, rel, text):
    full = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)


def read(repo, rel):
    with open(os.path.join(repo, rel), encoding="utf-8") as f:
        return f.read()


def only_claude(fake):
    return lambda cmd, *a, **kw: fake if cmd == ["true"] else REAL_POPEN(cmd, *a, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(autorun.agent, "notify"), mock.patch.object(autorun, "save"),
                  mock.patch.object(autorun, "_try_jira_start"), mock.patch.object(autorun, "learn_from"),
                  mock.patch.dict(os.environ, GIT_ENV),
                  mock.patch.dict(autorun.S["settings"], {"inplace": True, "compile_check": False}),
                  mock.patch.dict(autorun.S["settings"]["levels"], {k: "L2" for k in autorun.ACTIONS})):
            p.start()
            self.addCleanup(p.stop)
        self.root = os.path.realpath(tempfile.mkdtemp())

    def make_repo(self, name="repo"):
        """main 上有一个提交；工作区里留着用户没提交的改动：改过的 mine.cs 和没跟踪的 notes.txt"""
        repo = os.path.join(self.root, name)
        g(["init", "-b", "main", repo], self.root)
        write(repo, "a.cs", "class A {}\n")
        write(repo, "mine.cs", "class Mine {}\n")
        g(["add", "."], repo)
        g(["commit", "-m", "init"], repo)
        write(repo, "mine.cs", "class Mine { int wip; }\n")
        write(repo, "notes.txt", "我自己的笔记\n")
        return repo

    def task(self, tid, repo, **kw):
        t = {"id": tid, "source": "manual", "ref": tid, "title": "测试任务 " + tid, "project": "P", "repo": repo,
             "repo_meta": {"path": repo, "type": "code"}, "status": "queued", "applied": {}, "rounds": [], "costs": [],
             "tokens": [], "log": [], "created_ts": time.time(), "context": "把 a.cs 改一下", "meta": {}}
        t.update(kw)
        autorun.S["tasks"][tid] = t
        self.addCleanup(autorun.S["tasks"].pop, tid, None)
        return t

    def begin(self, tid, repo, **kw):
        """派活并开工（Claude 那一轮不真跑）"""
        t = self.task(tid, repo, **kw)
        with mock.patch.object(autorun, "run_round") as rr:
            autorun.start_task(tid)
        self.assertIsNone(t.get("error"), t.get("error"))
        rr.assert_called_once()
        return t

    def claude_commit(self, repo, rel="a.cs", text="class A { int fixed; }\n", msg="fix: 修复"):
        write(repo, rel, text)
        g(["add", "--", rel], repo)
        g(["commit", "-m", msg], repo)
        return g(["rev-parse", "HEAD"], repo)


class TestWhichTasks(Base):
    def test_only_requirement_jira_manual_tasks_work_in_main_repo(self):
        for src, expect in (("req", True), ("jira", True), ("manual", True), ("build", False), ("res", False)):
            self.assertEqual(autorun.use_inplace({"source": src}), expect, src)

    def test_can_be_switched_off(self):
        with mock.patch.dict(autorun.S["settings"], {"inplace": False}):
            self.assertFalse(autorun.use_inplace({"source": "req"}))


class TestBegin(Base):
    def test_task_branch_is_opened_in_the_main_repo_itself(self):
        repo = self.make_repo()
        base = g(["rev-parse", "HEAD"], repo)
        t = self.begin("p1", repo)
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "claude/auto-p1")
        self.assertEqual(len(g(["worktree", "list"], repo).splitlines()), 1, "不应该再建独立 worktree")
        self.assertTrue(t["inplace"])
        self.assertTrue(t["holds_repo"])
        self.assertEqual(t["worktree"], repo)
        self.assertEqual(t["claude_cwd"], repo)
        self.assertEqual((t["base_branch"], t["base_sha"]), ("main", base))

    def test_users_uncommitted_changes_stay_where_they_are(self):
        repo = self.make_repo()
        t = self.begin("p2", repo)
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")
        self.assertEqual(read(repo, "notes.txt"), "我自己的笔记\n")
        self.assertEqual(sorted(t["pre_dirty"]), ["mine.cs", "notes.txt"])
        self.assertEqual(g(["stash", "list"], repo), "")

    def test_refuses_detached_head(self):
        repo = self.make_repo()
        g(["checkout", "--detach"], repo)
        t = self.task("p3", repo)
        with mock.patch.object(autorun, "run_round") as rr:
            autorun.start_task("p3")
        rr.assert_not_called()
        self.assertEqual(t["status"], "error")
        self.assertIn("游离", t["error"])
        self.assertFalse(t.get("holds_repo"))


class TestRulesForClaude(Base):
    def test_prompt_says_edit_and_verify_in_main_repo(self):
        repo = self.make_repo()
        t = self.begin("r1", repo)
        p = autorun.build_prompt(t)
        self.assertIn(repo, p)
        self.assertIn("claude/auto-r1", p)
        self.assertNotIn("只能读", p)
        self.assertNotIn("无法运行 Unity", p)
        self.assertIn("验证", p)
        self.assertIn("mine.cs", p, "要告诉 Claude 哪些文件是用户没提交的改动")
        self.assertIn("need_info", p)

    def test_permissions_allow_editing_main_repo_and_project_mcp(self):
        repo = self.make_repo()
        t = self.begin("r2", repo)
        cj = os.path.join(self.root, "claude.json")
        with open(cj, "w") as f:
            json.dump({"projects": {repo: {"mcpServers": {"funplay-x": {}, "serena": {}}}}}, f)
        cmd = autorun.claude_cmd(t, "p", claude_json=cj)
        allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
        denied = cmd[cmd.index("--disallowedTools") + 1:cmd.index("--model")]
        posix = repo.lstrip("/")
        self.assertIn(f"Edit(//{posix}/**)", allowed)
        self.assertNotIn(f"Edit(//{posix}/**)", denied)
        self.assertIn("Bash(git commit:*)", allowed)
        self.assertIn("mcp__funplay-x__*", allowed)
        self.assertNotIn("mcp__serena__replace_content", denied, "主仓库就是工作副本，不用再拦直接写盘的 MCP 工具")
        for bad in ("Bash(git add -A:*)", "Bash(git commit -a:*)", "Bash(git stash:*)", "Bash(git checkout:*)",
                    "Bash(git push:*)", "Bash(git restore:*)"):
            self.assertIn(bad, denied)


class TestQueueOnSameRepo(Base):
    def test_second_task_waits_until_first_releases_the_repo(self):
        repo = self.make_repo()
        other = self.make_repo("other")
        t1 = self.begin("q1", repo)
        t1["status"] = "review"
        t2 = self.task("q2", repo, created_ts=time.time() + 1)
        t3 = self.task("q3", other, created_ts=time.time() + 2)
        self.assertIn("测试任务 q1", autorun.wait_reason(t2))
        self.assertEqual(autorun.wait_reason(t3), "")
        self.assertEqual(autorun.pick_next()["id"], "q3", "别的仓库的任务不该被挡住")
        self.assertTrue(t2.get("wait_reason"))
        t3["status"] = "done"
        with mock.patch.object(autorun, "ledger"):
            autorun.reject("q1")
        self.assertEqual(autorun.wait_reason(t2), "")
        self.assertEqual(autorun.pick_next()["id"], "q2")
        self.assertFalse(t2.get("wait_reason"))

    def test_start_race_puts_task_back_in_queue(self):
        repo = self.make_repo()
        self.begin("q4", repo)
        t2 = self.task("q5", repo)
        with mock.patch.object(autorun, "run_round") as rr:
            autorun.start_task("q5")
        rr.assert_not_called()
        self.assertEqual(t2["status"], "queued")
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "claude/auto-q4")


class TestNoAutoCommitOfUserWork(Base):
    def test_engine_does_not_commit_leftovers_in_main_repo(self):
        repo = self.make_repo()
        t = self.begin("c1", repo)
        head = self.claude_commit(repo)
        write(repo, "left.txt", "Claude 漏提交的\n")
        autorun.commit_leftovers(t)
        self.assertEqual(g(["rev-parse", "HEAD"], repo), head)
        self.assertIn("?? left.txt", g(["status", "--porcelain"], repo))
        self.assertIn(" M mine.cs", subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout)

    def test_report_separates_new_leftovers_from_users_own(self):
        repo = self.make_repo()
        t = self.begin("c2", repo)
        self.claude_commit(repo)
        self.assertEqual(autorun.inplace_report(t), {"new": [], "changed": [], "committed": [], "lost": []})
        write(repo, "left.txt", "x\n")
        write(repo, "mine.cs", "class Mine { int wip; int more; }\n")
        rep = autorun.inplace_report(t)
        self.assertEqual(rep["new"], ["left.txt"])
        self.assertEqual(rep["changed"], ["mine.cs"])

    def test_report_flags_users_file_committed_or_reverted_by_task(self):
        repo = self.make_repo()
        t = self.begin("c3", repo)
        g(["add", "--", "mine.cs"], repo)
        g(["commit", "-m", "把用户的也提交了"], repo)
        os.remove(os.path.join(repo, "notes.txt"))
        rep = autorun.inplace_report(t)
        self.assertEqual(rep["committed"], ["mine.cs"])
        self.assertEqual(rep["lost"], ["notes.txt"])
        checks = autorun.inplace_checks(t)
        self.assertTrue(checks and all(not c["ok"] for c in checks))
        self.assertTrue(any("mine.cs" in c["detail"] for c in checks))

    def test_clean_run_adds_no_failing_check(self):
        repo = self.make_repo()
        t = self.begin("c4", repo)
        self.claude_commit(repo)
        self.assertEqual([c for c in autorun.inplace_checks(t) if not c["ok"]], [])


class TestRound(Base):
    def test_round_reviews_only_committed_changes_and_warns_about_leftovers(self):
        repo = self.make_repo()
        t = self.task("n1", repo)
        test = self

        class FakeProc:
            def communicate(self, timeout=None):
                test.claude_commit(repo)                       # Claude 在主仓库的任务分支上提交
                write(repo, "debug.log.txt", "没提交的\n")
                return json.dumps({"result": '好了\n```json\n{"status": "done", "summary": "ok"}\n```',
                                   "total_cost_usd": 0.1, "session_id": "s1"}), ""
        seen = {}

        def popen(cmd, *a, **kw):
            if cmd == ["true"]:
                seen["cwd"] = kw.get("cwd")
                seen["branch"] = g(["rev-parse", "--abbrev-ref", "HEAD"], repo)
                return FakeProc()
            return REAL_POPEN(cmd, *a, **kw)
        with mock.patch.object(autorun.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(autorun, "claude_cmd", return_value=["true"]), \
                mock.patch.object(autorun.repo_policy, "run_repo_checks", return_value=[]):
            autorun.start_task("n1")
        self.assertEqual(seen, {"cwd": repo, "branch": "claude/auto-n1"}, "Claude 要在主仓库、任务分支上跑")
        self.assertEqual(t["status"], "review", t.get("error"))
        self.assertEqual(len(t["commits"].splitlines()), 1)
        patch = autorun.diff_text("n1")
        self.assertIn("int fixed", patch)
        self.assertNotIn("wip", patch, "用户没提交的改动不能混进审核的 diff")
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "claude/auto-n1", "审核期间主仓库停在任务分支")
        bad = [c for c in t["repo_checks"] if not c["ok"]]
        self.assertTrue(any("debug.log.txt" in c["detail"] for c in bad), t["repo_checks"])
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")

    def test_round_refuses_to_run_when_main_repo_is_on_another_branch(self):
        repo = self.make_repo()
        t = self.begin("n2", repo)
        g(["checkout", "-b", "feature/x"], repo)
        with self.assertRaises(RuntimeError) as cm:
            autorun.inplace_enter(t)
        self.assertIn("feature/x", str(cm.exception))


class TestApprove(Base):
    def reviewable(self, tid, repo):
        t = self.begin(tid, repo)
        self.claude_commit(repo)
        t.update(status="review", commits="abc fix", final={"status": "done", "summary": "ok"})
        return t

    def test_merge_fast_forward_switches_back_without_touching_files(self):
        repo = self.make_repo()
        t = self.reviewable("m1", repo)
        head = g(["rev-parse", "HEAD"], repo)
        before = os.stat(os.path.join(repo, "a.cs")).st_mtime_ns
        with mock.patch.object(autorun, "ledger"):
            ok, msg = autorun.apply("m1", {"merge": True})
        self.assertTrue(ok, msg)
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "main")
        self.assertEqual(g(["rev-parse", "main"], repo), head)
        self.assertEqual(os.stat(os.path.join(repo, "a.cs")).st_mtime_ns, before, "快进合并不该重写文件（否则 Unity 会重新导入）")
        self.assertEqual(read(repo, "a.cs"), "class A { int fixed; }\n")
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")
        self.assertEqual(g(["status", "--porcelain"], repo).split(), ["M", "mine.cs", "??", "notes.txt"])
        self.assertEqual(g(["branch", "--list", "claude/auto-m1"], repo), "")
        self.assertEqual(t["status"], "done")
        self.assertFalse(t["holds_repo"])

    def test_merge_when_base_branch_moved(self):
        repo = self.make_repo()
        t = self.reviewable("m2", repo)
        side = os.path.join(self.root, "side")
        g(["worktree", "add", side, "main"], repo)           # 别人往 main 上又提交了一次
        write(side, "other.cs", "class Other {}\n")
        g(["add", "."], side)
        g(["commit", "-m", "别的提交"], side)
        g(["worktree", "remove", "--force", side], repo)
        with mock.patch.object(autorun, "ledger"):
            ok, msg = autorun.apply("m2", {"merge": True})
        self.assertTrue(ok, msg)
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "main")
        self.assertEqual(read(repo, "a.cs"), "class A { int fixed; }\n")
        self.assertEqual(read(repo, "other.cs"), "class Other {}\n")
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")
        self.assertEqual(t["status"], "done")

    def test_merge_refuses_when_main_repo_is_elsewhere(self):
        repo = self.make_repo()
        t = self.reviewable("m3", repo)
        g(["checkout", "-b", "feature/y"], repo)
        with mock.patch.object(autorun, "ledger"):
            ok, msg = autorun.apply("m3", {"merge": True})
        self.assertFalse(ok)
        self.assertIn("feature/y", msg)
        self.assertEqual(t["status"], "review")

    def test_approve_does_not_sweep_users_new_edits_into_the_merge(self):
        """审核期间主仓库停在任务分支，用户可能接着改别的文件：通过时不能把这些一起提交、合并、推送"""
        repo = self.make_repo()
        self.reviewable("m4", repo)
        write(repo, "user_new.cs", "class UserNew {}\n")
        with mock.patch.object(autorun, "ledger"):
            ok, msg = autorun.apply("m4", {"merge": True})
        self.assertTrue(ok, msg)
        self.assertEqual(g(["log", "--oneline", "main"], repo).count("\n") + 1, 2)
        self.assertIn("?? user_new.cs", g(["status", "--porcelain"], repo))

    def test_feedback_after_merge_goes_back_onto_task_branch(self):
        repo = self.make_repo()
        t = self.reviewable("m5", repo)
        with mock.patch.object(autorun, "ledger"):
            self.assertTrue(autorun.inplace_merge(t)[0])
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "main")
        self.assertFalse(t["holds_repo"])
        autorun.inplace_enter(t)
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "claude/auto-m5")
        self.assertTrue(t["holds_repo"])


class TestPushWhenRemoteMoved(Base):
    """推送时远端基线分支已经前进（有人推过，或任务分支已在远端通过合并请求合入）"""
    def setUp(self):
        super().setUp()
        p = mock.patch.object(autorun, "ledger")
        self.ledger = p.start()
        self.addCleanup(p.stop)

    def reviewable(self, tid):
        repo, origin = self.make_repo(), os.path.join(self.root, "origin.git")
        g(["init", "--bare", "-b", "main", origin], self.root)
        g(["remote", "add", "origin", origin], repo)
        g(["push", "-u", "origin", "main"], repo)
        other = os.path.join(self.root, "other")
        g(["clone", origin, other], self.root)
        t = self.begin(tid, repo)
        self.claude_commit(repo)
        t.update(status="review", commits="abc fix", final={"status": "done", "summary": "ok"})
        return t, repo, origin, other

    def merge_on_remote(self, t, repo, other):
        """任务分支推上去，在远端用合并请求合进 main"""
        g(["push", "origin", t["branch"]], repo)
        g(["fetch", "origin"], other)
        g(["merge", "--no-ff", "-m", "合并请求 #1", "origin/" + t["branch"]], other)
        g(["push", "origin", "main"], other)
        return g(["rev-parse", "HEAD"], other)

    def remote_commit(self, other, rel, text):
        write(other, rel, text)
        g(["add", "."], other)
        g(["commit", "-m", "同事的提交"], other)
        g(["push", "origin", "main"], other)

    def test_plain_push_still_works(self):
        t, repo, origin, _ = self.reviewable("q0")
        ok, msg = autorun.apply("q0", {"merge": True, "push": True})
        self.assertTrue(ok, msg)
        self.assertEqual(g(["rev-parse", "main"], origin), g(["rev-parse", "main"], repo))

    def test_already_merged_on_remote_counts_as_pushed(self):
        t, repo, origin, other = self.reviewable("q1")
        remote = self.merge_on_remote(t, repo, other)
        ok, msg = autorun.apply("q1", {"merge": True, "push": True})
        self.assertTrue(ok, msg)
        self.assertEqual(t["status"], "done")
        self.assertEqual(g(["rev-parse", "main"], origin), remote, "远端已经有了，不该再多推一个提交")
        self.assertEqual(g(["rev-parse", "main"], repo), remote, "本地基线分支要跟上远端")
        self.assertTrue(remote.startswith(t["pushed_sha"]))
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")

    def test_already_merged_but_users_edits_block_fast_forward(self):
        """远端已经有任务的提交，只是你没提交的改动挡住了本地快进：不算推送失败，也不动你的改动"""
        t, repo, origin, other = self.reviewable("q2")
        self.merge_on_remote(t, repo, other)
        self.remote_commit(other, "mine.cs", "class Mine { int theirs; }\n")
        local = g(["rev-parse", "HEAD"], repo)
        ok, msg = autorun.apply("q2", {"merge": True, "push": True})
        self.assertTrue(ok, msg)
        self.assertIn("落后", msg)
        self.assertEqual(g(["rev-parse", "main"], repo), local)
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")
        self.assertTrue(g(["rev-parse", "main"], origin).startswith(t["pushed_sha"]))

    def test_remote_has_other_commits_merges_then_pushes(self):
        t, repo, origin, other = self.reviewable("q3")
        self.remote_commit(other, "other.cs", "class Other {}\n")
        ok, msg = autorun.apply("q3", {"merge": True, "push": True})
        self.assertTrue(ok, msg)
        self.assertEqual(g(["rev-parse", "main"], origin), g(["rev-parse", "main"], repo))
        self.assertEqual(g(["show", "main:a.cs"], origin), "class A { int fixed; }")
        self.assertEqual(g(["show", "main:other.cs"], origin), "class Other {}")
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")

    def test_conflict_with_remote_stops_cleanly_and_can_be_retried(self):
        t, repo, origin, other = self.reviewable("q4")
        self.remote_commit(other, "a.cs", "class A { int theirs; }\n")
        remote = g(["rev-parse", "main"], origin)
        ok, msg = autorun.apply("q4", {"merge": True, "push": True})
        self.assertFalse(ok)
        self.assertIn("a.cs", msg)
        self.assertEqual(t["status"], "review")
        self.assertIn("merge", t["applied"])
        self.assertNotIn("push", t["applied"])
        self.assertEqual(g(["rev-parse", "main"], origin), remote)
        self.assertEqual(autorun.repo_op_in_progress(repo), "", "冲突要回滚干净")
        self.assertEqual(read(repo, "a.cs"), "class A { int fixed; }\n")
        g(["checkout", "--", "mine.cs"], repo)               # 用户手动解决冲突后再点一次通过
        g(["merge", "-X", "ours", "-m", "手动合并", "origin/main"], repo)
        ok, msg = autorun.apply("q4", {"merge": True, "push": True})
        self.assertTrue(ok, msg)

    def test_other_push_errors_are_reported_without_git_hints(self):
        t, repo, origin, _ = self.reviewable("q5")
        hook = os.path.join(origin, "hooks", "pre-receive")
        os.makedirs(os.path.dirname(hook), exist_ok=True)
        with open(hook, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho '分支受保护' >&2\nexit 1\n")
        os.chmod(hook, 0o755)
        ok, msg = autorun.apply("q5", {"merge": True, "push": True})
        self.assertFalse(ok)
        self.assertIn("分支受保护", msg)
        self.assertNotIn("hint:", msg)
        self.assertEqual(t["status"], "review")


class TestAbandon(Base):
    def test_reject_switches_back_and_keeps_users_work(self):
        repo = self.make_repo()
        t = self.begin("j1", repo)
        self.claude_commit(repo)
        write(repo, "tmp_debug.cs", "class Tmp {}\n")          # Claude 没提交的残留
        t["status"] = "review"
        with mock.patch.object(autorun, "ledger"):
            ok, msg = autorun.reject("j1")
        self.assertTrue(ok, msg)
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "main")
        self.assertEqual(g(["branch", "--list", "claude/auto-j1"], repo), "")
        self.assertEqual(read(repo, "a.cs"), "class A {}\n", "任务的改动要随分支一起退掉")
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")
        self.assertEqual(read(repo, "notes.txt"), "我自己的笔记\n")
        self.assertFalse(os.path.exists(os.path.join(repo, "tmp_debug.cs")), "放弃后主干工作区不该留着任务期间的残留")
        self.assertIn("j1", g(["stash", "list"], repo), "残留要存进 stash，能取回")
        self.assertIn("stash", msg)
        self.assertEqual(t["status"], "rejected")
        self.assertFalse(t["holds_repo"])

    def test_cancel_running_task_restores_main_repo(self):
        repo = self.make_repo()
        t = self.begin("j2", repo)
        write(repo, "a.cs", "class A { int half; }\n")         # 跑到一半、还没提交
        with mock.patch.object(autorun, "ledger"):
            autorun.cancel("j2")
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "main")
        self.assertEqual(read(repo, "a.cs"), "class A {}\n")
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")
        self.assertEqual(t["status"], "cancelled")

    def test_cleanup_never_deletes_the_main_repo(self):
        """旧数据里 worktree 字段可能就等于主仓库：清理时绝不能把主仓库目录删掉"""
        repo = self.make_repo()
        t = self.task("j3", repo, worktree=repo, branch="claude/auto-j3", base_branch="main")
        autorun.cleanup_worktree(t)
        self.assertTrue(os.path.isfile(os.path.join(repo, "a.cs")))
        self.assertTrue(os.path.isdir(os.path.join(repo, ".git")))

    def test_stale_hold_is_released_once_user_switches_back(self):
        repo = self.make_repo()
        t = self.begin("j4", repo)
        t["status"] = "rejected"                               # 放弃时没能切回（比如有冲突），仓库还停在任务分支
        t2 = self.task("j5", repo)
        self.assertTrue(autorun.wait_reason(t2))
        g(["checkout", "main"], repo)                          # 用户手动切回
        self.assertEqual(autorun.wait_reason(t2), "")
        self.assertFalse(t["holds_repo"])


class TestWorktreeTaskWhileRepoIsHeld(Base):
    def test_worktree_task_does_not_base_on_another_tasks_branch(self):
        """主仓库停在别的任务分支上时，走独立 worktree 的任务要以原来的分支为基线，不能把没审核的改动带进去"""
        repo = self.make_repo()
        main = g(["rev-parse", "main"], repo)
        self.begin("w1", repo)
        self.claude_commit(repo)
        with mock.patch.dict(autorun.S["settings"], {"inplace": False}):
            t2 = self.task("w2", repo)
            self.assertEqual(autorun.task_base(t2), ("main", main))


class TestRedo(Base):
    def test_redo_after_done_reopens_task_branch_on_latest_main(self):
        repo = self.make_repo()
        t = self.begin("d1", repo)
        self.claude_commit(repo)
        t.update(status="review", commits="abc fix", final={"status": "done", "summary": "ok"}, session_id="s1")
        with mock.patch.object(autorun, "ledger"):
            self.assertTrue(autorun.apply("d1", {"merge": True})[0])
        merged = g(["rev-parse", "main"], repo)
        with mock.patch.object(autorun, "ledger"), mock.patch.object(autorun, "run_round") as rr, \
                mock.patch.object(autorun.threading, "Thread", SyncThread):
            ok, msg = autorun.redo("d1", "还有一处没改对")
        self.assertTrue(ok, msg)
        rr.assert_called_once()
        self.assertIn("主仓库", rr.call_args[0][1])
        self.assertNotIn("worktree", rr.call_args[0][1])
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "claude/auto-d1")
        self.assertEqual(t["base_sha"], merged)
        self.assertTrue(t["holds_repo"])
        self.assertEqual(len(g(["worktree", "list"], repo).splitlines()), 1)


class TestRedoUpgradesOldWorktreeTasks(Base):
    def old_task(self, tid, repo, cwd):
        return self.task(tid, repo, source="req", status="rejected", branch="claude/auto-" + tid, base_branch="main",
                         base_sha=g(["rev-parse", "HEAD"], repo), session_id="s-old", claude_cwd=cwd,
                         worktree=os.path.join(self.root, "gone-worktree", tid), meta={"ids": ["m1"]})

    def redo(self, tid):
        with mock.patch.object(autorun, "ledger"), mock.patch.object(autorun, "run_round") as rr, \
                mock.patch.object(autorun.threading, "Thread", SyncThread):
            ok, msg = autorun.redo(tid, "在主仓库里改了再验证")
        self.assertTrue(ok, msg)
        rr.assert_called_once()
        return rr.call_args[0]

    def test_redo_of_old_task_moves_into_main_repo_and_keeps_session(self):
        """旧模式下做完 / 放弃的任务再打回重做：转到主仓库任务分支上，原会话接着用，并把作废的旧规则说清楚"""
        repo = self.make_repo()
        t = self.old_task("u1", repo, cwd=repo)
        _, prompt, resume, _ = self.redo("u1")
        self.assertEqual(g(["rev-parse", "--abbrev-ref", "HEAD"], repo), "claude/auto-u1")
        self.assertEqual(len(g(["worktree", "list"], repo).splitlines()), 1)
        self.assertTrue(t["inplace"])
        self.assertEqual(t["worktree"], repo)
        self.assertEqual(resume, "s-old")
        self.assertIn("作废", prompt)
        self.assertIn("直接在主仓库里改", prompt)
        self.assertIn("验证", prompt)
        self.assertIn("mine.cs", prompt)
        self.assertEqual(read(repo, "mine.cs"), "class Mine { int wip; }\n")

    def test_session_started_inside_old_worktree_cannot_be_resumed(self):
        repo = self.make_repo()
        t = self.old_task("u2", repo, cwd=os.path.join(self.root, "gone-worktree", "u2"))
        _, prompt, resume, _ = self.redo("u2")
        self.assertIsNone(resume)
        self.assertEqual(t["old_sessions"], ["s-old"])
        self.assertIn("把 a.cs 改一下", prompt, "开新会话要带上完整的需求上下文")
        self.assertTrue(t["inplace"])

    def test_build_task_redo_stays_in_worktree(self):
        self.assertFalse(autorun.use_inplace({"source": "build", "meta": {"remote_branch": "release"}}))


class SyncThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.run = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self.run()


class TestDesktopResumeDetection(Base):
    def test_signature_ignores_users_uncommitted_edits(self):
        """审核期间用户在主仓库里改自己的东西，不能被当成「桌面端续改」而自动重跑一轮 Claude"""
        repo = self.make_repo()
        t = self.begin("s1", repo)
        self.claude_commit(repo)
        sig = autorun._wt_sig(t)
        self.assertTrue(sig)
        write(repo, "mine.cs", "class Mine { int wip; int again; }\n")
        write(repo, "scratch.txt", "x\n")
        self.assertEqual(autorun._wt_sig(t), sig)
        self.claude_commit(repo, "b.cs", "class B {}\n", "fix: 续改")
        self.assertNotEqual(autorun._wt_sig(t), sig)

    def test_only_the_tasks_own_session_counts(self):
        """主仓库目录下还有用户自己的 Claude 会话：只认本任务的会话记录"""
        repo = self.make_repo()
        t = self.begin("s2", repo)
        t["session_id"] = "mine-sess"
        home = os.path.join(self.root, "home")
        d = os.path.join(home, ".claude", "projects", "".join(c if c.isalnum() else "-" for c in repo))
        os.makedirs(d)
        write(d, "someone-else.jsonl", "{}\n")
        with mock.patch.object(autorun.os.path, "expanduser", side_effect=lambda p: p.replace("~", home, 1)):
            self.assertEqual(autorun._desktop_last_write(t), 0)
            write(d, "mine-sess.jsonl", "{}\n")
            self.assertGreater(autorun._desktop_last_write(t), 0)


if __name__ == "__main__":
    unittest.main()
