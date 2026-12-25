"""审查出的 9 个高危问题的回归测试：
重做基线、钩子拦提交、纯诊断任务通过、误判改派、结论缺失、子进程凭证、Jenkins 地址、仓库校验项、周报记录归属"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
import agent  # noqa: E402
import autorun  # noqa: E402
import jenkins  # noqa: E402
import myweekly  # noqa: E402
import platform_compat  # noqa: E402
import repo_policy  # noqa: E402

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}


def g(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=GIT_ENV).stdout.strip()


def commit_file(repo, name, text, msg):
    with open(os.path.join(repo, name), "w", encoding="utf-8") as f:
        f.write(text)
    g(["add", "."], repo)
    g(["commit", "-m", msg], repo)


class SyncThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.run = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self.run()


class EngineBase(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(autorun.agent, "notify"), mock.patch.object(autorun, "learn_from"),
                  mock.patch.object(autorun, "_try_jira_start")):
            p.start()
            self.addCleanup(p.stop)

    def task(self, tid, **kw):
        t = {"id": tid, "source": "manual", "ref": tid, "title": "测试任务", "project": "P", "repo": "/tmp",
             "status": "review", "applied": {}, "commits": "x fix", "rounds": [{}], "costs": [], "log": [], "context": "",
             "meta": {}, "final": {"status": "done", "summary": "ok"}, "created_ts": time.time()}
        t.update(kw)
        autorun.S["tasks"][tid] = t
        self.addCleanup(autorun.S["tasks"].pop, tid, None)
        return t


class TestRedoBase(EngineBase):
    def test_redo_build_task_rebuilds_from_build_branch(self):
        """构建修复任务打回重做：worktree 必须基于构建分支，不能把本地当前分支的提交推到构建分支"""
        root = tempfile.mkdtemp()
        origin, repo = os.path.join(root, "origin.git"), os.path.join(root, "repo")
        g(["init", "--bare", "-b", "release", origin], root)
        g(["init", "-b", "release", repo], root)
        commit_file(repo, "a.txt", "release\n", "release 基线")
        g(["remote", "add", "origin", origin], repo)
        g(["push", "origin", "release"], repo)
        g(["checkout", "-b", "dev"], repo)
        commit_file(repo, "wip.txt", "半成品\n", "dev：还没准备发版的功能")
        wt = os.path.join(root, "wt", "b1")
        t = self.task("b1", source="build", repo=repo, status="done", worktree=wt, branch="claude/auto-b1",
                      base_branch="release", applied={"push": "x"}, session_id="s", meta={"remote_branch": "release"})

        def fake_round(tid, prompt, resume, label):
            commit_file(wt, "fix.txt", "fix\n", "fix: 构建修复")
            t.update(status="review", commits="x fix", finished=autorun.now())
        with mock.patch.object(autorun, "run_round", side_effect=fake_round), \
                mock.patch.object(autorun.threading, "Thread", SyncThread):
            ok, _ = autorun.redo("b1", "构建还是失败，再看看")
            self.assertTrue(ok)
            self.assertEqual(t["base_branch"], "release")
            with mock.patch.dict(autorun.S["settings"]["levels"], {"push": "L2"}):
                ok, msg = autorun.apply("b1", {"push": True})
        self.assertTrue(ok, msg)
        log = g(["log", "--format=%s", "release"], origin)
        self.assertIn("fix: 构建修复", log)
        self.assertNotIn("dev：", log)


class TestHookBlockedLeftovers(EngineBase):
    def test_apply_stops_when_leftover_commit_is_blocked(self):
        """通过时补提交被仓库钩子拦下：不能继续合并并删 worktree，否则没提交的改动就丢了"""
        root = tempfile.mkdtemp()
        repo, wt = os.path.join(root, "repo"), os.path.join(root, "wt")
        g(["init", "-b", "main", repo], root)
        commit_file(repo, "a.txt", "1\n", "init")
        base = g(["rev-parse", "HEAD"], repo)
        g(["worktree", "add", "-b", "claude/auto-h1", wt, base], repo)
        commit_file(wt, "fix.txt", "第一处\n", "fix: 第一处")
        hook = os.path.join(repo, ".git", "hooks", "pre-commit")
        with open(hook, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho '请先补充变更说明' >&2\nexit 1\n")
        os.chmod(hook, os.stat(hook).st_mode | stat.S_IEXEC)
        with open(os.path.join(wt, "desktop_fix.txt"), "w", encoding="utf-8") as f:
            f.write("桌面端续改、还没提交\n")
        t = self.task("h1", repo=repo, worktree=wt, branch="claude/auto-h1", base_branch="main", base_sha=base)
        ok, msg = autorun.apply("h1", {"merge": True})
        self.assertFalse(ok)
        self.assertIn("变更说明", msg)
        self.assertEqual(t["status"], "review")
        self.assertEqual(t["applied"], {})
        self.assertTrue(os.path.isfile(os.path.join(wt, "desktop_fix.txt")))
        self.assertFalse(os.path.exists(os.path.join(repo, "fix.txt")))      # 没合并

    def test_stale_block_flag_is_cleared_once_everything_is_committed(self):
        root = tempfile.mkdtemp()
        repo = os.path.join(root, "repo")
        g(["init", "-b", "main", repo], root)
        commit_file(repo, "a.txt", "1\n", "init")
        t = self.task("h2", worktree=repo, commit_blocked="上一轮被钩子拦下")
        autorun.commit_leftovers(t)
        self.assertFalse(t.get("commit_blocked"))


class TestDiagnoseOnlyApply(EngineBase):
    def test_env_build_card_can_trigger_rebuild(self):
        """环境类构建失败的诊断卡片没有 worktree / 基线分支，点通过也要能重触发构建"""
        t = self.task("e1", source="build", ref="F/J#3", rounds=[],
                      meta={"build_key": "F/J", "job": "J", "number": "3", "job_url": "http://x/job/J", "params": {},
                            "diagnose_only": True}, final={"status": "env", "summary": "环境问题"})
        with mock.patch.object(autorun.jenkins, "trigger") as trig, mock.patch.object(autorun, "save"):
            ok, msg = autorun.apply("e1", {"rebuild": True})
        self.assertTrue(ok, msg)
        trig.assert_called_once()
        self.assertEqual(t["status"], "done")

    def test_unexpected_error_does_not_leave_task_applying(self):
        t = self.task("e2", source="build", meta={"diagnose_only": True, "job_url": "http://x"})
        with mock.patch.object(autorun.jenkins, "trigger", side_effect=KeyError("boom")), mock.patch.object(autorun, "save"):
            ok, _ = autorun.apply("e2", {"rebuild": True})
        self.assertFalse(ok)
        self.assertEqual(t["status"], "review")


class TestReassignedCheck(EngineBase):
    def run_check(self, reassigned_to):
        autorun._reassign_checked.clear()
        with mock.patch.dict(autorun.HOOKS, {"jira_assigned": lambda k: False}), \
                mock.patch.object(autorun, "jira_reassigned_to", return_value=reassigned_to), \
                mock.patch.object(autorun, "cleanup_worktree") as cw, mock.patch.object(autorun, "save"):
            autorun.check_reassigned()
        return cw

    def test_not_in_list_but_still_mine_is_left_alone(self):
        """工单只是不在「我的未解决」列表里（被解决 / 超出 50 条 / 查询失败）：不算改派，任务不动"""
        t = self.task("j1", source="jira", ref="ABC-1", status="review", worktree="/tmp/wt-j1")
        cw = self.run_check("")
        self.assertEqual(t["status"], "review")
        cw.assert_not_called()

    def test_review_task_keeps_worktree_even_if_reassigned(self):
        t = self.task("j2", source="jira", ref="ABC-2", status="review", worktree="/tmp/wt-j2")
        cw = self.run_check("李四")
        self.assertEqual(t["status"], "review")
        cw.assert_not_called()
        self.assertEqual(t.get("reassigned_to"), "李四")

    def test_queued_task_is_cancelled_when_really_reassigned(self):
        t = self.task("j3", source="jira", ref="ABC-3", status="queued")
        self.run_check("李四")
        self.assertEqual(t["status"], "cancelled")

    def test_lookup_only_trusts_explicit_other_assignee(self):
        issue = {"fields": {"assignee": {"name": "lisi", "displayName": "李四"}}}
        with mock.patch.object(autorun, "jira_call", side_effect=[{"name": "me", "key": "me"}, issue]):
            autorun._jira_self.clear()
            self.assertEqual(autorun.jira_reassigned_to("ABC-1"), "李四")
        with mock.patch.object(autorun, "jira_call", return_value={"fields": {"assignee": {"name": "me"}}}):
            self.assertEqual(autorun.jira_reassigned_to("ABC-1"), "")
        with mock.patch.object(autorun, "jira_call", return_value={"fields": {"assignee": None}}):
            self.assertEqual(autorun.jira_reassigned_to("ABC-1"), "")
        with mock.patch.object(autorun, "jira_call", side_effect=OSError("网络错误")):
            self.assertEqual(autorun.jira_reassigned_to("ABC-1"), "")


class TestParseFinal(unittest.TestCase):
    def test_missing_conclusion_is_not_treated_as_done(self):
        v = autorun.parse_final("我改了一半，但有个问题需要你确认：用方案 A 还是 B？")
        self.assertNotEqual(v["status"], "done")
        self.assertTrue(v["questions"])
        self.assertIn("方案 A", v["summary"])

    def test_broken_json_is_not_treated_as_done(self):
        v = autorun.parse_final('```json\n{"status": "done", "summary": "x",}\n```')
        self.assertNotEqual(v["status"], "done")

    def test_blank_output_does_not_crash(self):
        self.assertNotEqual(autorun.parse_final("\n  \n")["status"], "done")
        self.assertNotEqual(autorun.parse_final(None)["status"], "done")

    def test_valid_conclusion_is_kept(self):
        v = autorun.parse_final('说明\n```json\n{"status": "done", "summary": "修好了"}\n```')
        self.assertEqual(v, {"status": "done", "summary": "修好了"})

    def test_wrong_field_types_are_normalized(self):
        # Claude 偶尔把「需要验证」写成一整段话：不归一的话审批弹窗打不开、钉钉卡片会一个字一行
        v = autorun.parse_final('```json\n{"status": "need_info", "summary": ["改了 A", "改了 B"], "verify": "编译过了\\n\\n真机没验证",'
                                ' "changes": [1, {"file": "a.cs"}, "", null], "questions": null}\n```')
        self.assertEqual(v["verify"], ["编译过了", "真机没验证"])
        self.assertEqual(v["summary"], "改了 A\n改了 B")
        self.assertEqual(v["changes"], ["1", '{"file": "a.cs"}'])
        self.assertEqual(v["questions"], [])

    def test_saved_task_with_wrong_types_is_repaired_on_load(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "autorun.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"settings": {}, "tasks": {"t1": {"id": "t1", "status": "review", "final": {"verify": "真机没验证"}},
                                                     "t2": {"id": "t2", "status": "review", "final": None}}}, f)
            with mock.patch.object(autorun, "STATE_FILE", path), mock.patch.object(autorun, "S", {}), mock.patch.object(autorun, "save"):
                autorun.load()
                self.assertEqual(autorun.S["tasks"]["t1"]["final"]["verify"], ["真机没验证"])


class Captured(Exception):
    pass


class TestChildEnv(unittest.TestCase):
    SECRETS = {"JIRA_API_TOKEN": "t", "JIRA_PERSONAL_TOKEN": "p", "JENKINS_TOKEN": "j", "MCP_JENKINS_API_TOKEN": "m",
               "CLAUDECODE": "1", "KEEP_ME": "y"}

    def check(self, env):
        """只比对变量名：断言失败时不能把整个环境（含真实凭证）打进日志"""
        leaked = sorted(k for k in self.SECRETS if k != "KEEP_ME" and k in env)
        self.assertEqual(leaked, [])
        self.assertEqual(env.get("KEEP_ME"), "y")
        self.assertEqual(env.get("PYTHONUTF8"), "1")

    def test_filtered_base_stays_filtered(self):
        with mock.patch.dict(os.environ, self.SECRETS):
            self.check(platform_compat.build_utf8_env(base=agent.child_env()))
            self.check(platform_compat.build_utf8_env({"X": "1"}, base=agent.child_env()))
            self.assertTrue("JIRA_API_TOKEN" in platform_compat.build_utf8_env())     # 不传基底：照旧继承当前环境
            self.assertTrue("JIRA_API_TOKEN" in platform_compat.build_utf8_env({"X": "1"}))

    def test_claude_calls_get_no_secrets(self):
        """真实调用路径：轻量调用（agent.call_claude）和自主任务（autorun.run_round）起的 claude 进程"""
        seen = []

        def grab(*a, **kw):
            seen.append(kw["env"])
            raise Captured()

        def grab_run(*a, **kw):
            seen.append(kw["env"])
            return subprocess.CompletedProcess(a, 0, "{}", "")
        with mock.patch.dict(os.environ, self.SECRETS), \
                mock.patch.object(platform_compat, "find_executable", return_value="/usr/bin/true"):
            with mock.patch.object(platform_compat.subprocess, "run", side_effect=grab_run):
                agent.call_claude("hi", None, tools=False)
                agent.claude_status()
            t = {"id": "env1", "worktree": tempfile.mkdtemp(), "repo": "/tmp", "meta": {}, "rounds": [], "log": []}
            with mock.patch.dict(autorun.S["tasks"], {"env1": t}), \
                    mock.patch.object(autorun, "claude_cmd", return_value=["true"]), \
                    mock.patch.object(autorun.subprocess, "Popen", side_effect=grab):
                with self.assertRaises(Captured):
                    autorun.run_round("env1", "p", None, "执行")
        self.assertEqual(len(seen), 3)
        for env in seen:
            self.check(env)


class TestJenkinsJobUrl(unittest.TestCase):
    CFG = {"url": "https://jenkins.example.com/ci", "auth": "Basic xxx"}
    B = {"folder": "MyGame", "job": "Android Debug"}

    def url(self, u):
        with mock.patch.object(jenkins, "cfg", return_value=self.CFG):
            return jenkins.job_url({**self.B, "url": u})

    def test_foreign_host_is_never_used(self):
        want = "https://jenkins.example.com/ci/job/MyGame/job/Android%20Debug"
        for u in ("http://evil.example.net/x", "https://jenkins.example.com.evil.net/ci/job/a",
                  "https://jenkins.example.com:8443/ci/job/a", "http://jenkins.example.com/ci/job/a",
                  "https://jenkins.example.com/other/job/a", "https://user@jenkins.example.com/ci/job/a"):
            self.assertEqual(self.url(u), want, u)

    def test_same_server_url_is_kept(self):
        self.assertEqual(self.url("https://jenkins.example.com/ci/job/MyGame/job/sub/job/X/"),
                         "https://jenkins.example.com/ci/job/MyGame/job/sub/job/X")
        self.assertEqual(self.url(""), "https://jenkins.example.com/ci/job/MyGame/job/Android%20Debug")


class TestRepoChecksFollowType(unittest.TestCase):
    def test_legacy_checks_left_over_from_another_type_are_reset(self):
        """旧数据：仓库从 art / level 改成 code 后 checks 没跟着变，编译检查被静默关掉"""
        for stale in (["unity_meta"], ["unity_meta", "json_valid"], ["json_valid"]):
            n = repo_policy.normalize_repo({"path": "/tmp/r", "type": "code", "checks": stale})
            self.assertEqual(n["checks"], ["compile_cs"], stale)
            self.assertTrue(repo_policy.should_run_compile_check(n, True))
        n = repo_policy.normalize_repo({"path": "/tmp/r", "type": "art", "checks": ["compile_cs"]})
        self.assertEqual(n["checks"], ["unity_meta"])

    def test_type_change_resets_checks(self):
        art = repo_policy.normalize_repo({"path": "/tmp/r", "type": "art"})
        changed = repo_policy.normalize_repo({**art, "type": "code"})       # 前端改类型时把旧字段原样带回
        self.assertEqual(changed["checks"], ["compile_cs"])
        self.assertEqual(repo_policy.normalize_repo(changed), changed)     # 再归一化不变

    def test_custom_checks_of_same_type_are_kept(self):
        n = repo_policy.normalize_repo({"path": "/tmp/r", "type": "code", "checks": ["compile_cs", "json_valid"]})
        self.assertEqual(n["checks"], ["compile_cs", "json_valid"])
        self.assertEqual(repo_policy.normalize_repo(n)["checks"], ["compile_cs", "json_valid"])


class TestWeeklyRecordOwner(unittest.TestCase):
    CFG = {"base_id": "b", "report_table": "t", "fields": {"title": "T", "content": "C", "cycle": "Y"}}

    def rec(self, rid, person, content, uid="u-other"):
        return {"recordId": rid, "cells": {"T": {"value": [f"{person} * 12.21-12.27"] if person else []},
                                           "C": {"markdown": content}, "Y": {"linkedRecordIds": ["cyc1"]},
                                           "ClK5Fkd": [{"userId": uid}]}}

    def find(self, records, me="张三", my_uid="u-me"):
        with mock.patch.object(myweekly.weekly, "dws", return_value={"records": records}), \
                mock.patch.object(myweekly.identity, "load_profile", return_value={"user_id": my_uid}):
            return myweekly._find_live(self.CFG, "cyc1", me)

    def test_colleague_record_mentioning_me_is_not_mine(self):
        recs = [self.rec("r1", "李四", "配合张三完成打包"), self.rec("r2", "张三", "我的周报", "u-me")]
        self.assertEqual(self.find(recs)["recordId"], "r2")
        self.assertIsNone(self.find(recs[:1]))

    def test_name_prefix_is_not_a_match(self):
        self.assertIsNone(self.find([self.rec("r1", "张三丰", "别人的周报")]))

    def test_untitled_record_falls_back_to_creator(self):
        self.assertEqual(self.find([self.rec("r1", "", "刚建的", "u-me")])["recordId"], "r1")
        self.assertIsNone(self.find([self.rec("r1", "", "刚建的", "u-other")]))

    def test_submit_refuses_without_real_name(self):
        for me in ("", "我"):
            ok, msg = myweekly.submit(self.CFG, {"my_drafts": {}}, "cyc1", me, {"content": "x"})
            self.assertFalse(ok)
            self.assertIn("姓名", msg)


if __name__ == "__main__":
    unittest.main()
