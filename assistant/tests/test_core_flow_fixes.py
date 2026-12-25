"""核心流程（追加消息、等待队列、审批卡片、启动恢复、成本与时间、待审竞态）的回归测试"""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
import autorun  # noqa: E402
import cardapprove  # noqa: E402

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}


def g(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=GIT_ENV).stdout.strip()


class SyncThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.run = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self.run()


class Base(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(autorun.agent, "notify"), mock.patch.object(autorun, "save"),
                  mock.patch.object(autorun, "_try_jira_start")):
            p.start()
            self.addCleanup(p.stop)

    def task(self, tid, **kw):
        t = {"id": tid, "source": "req", "ref": "m1", "title": "测试需求", "project": "P", "repo": "/tmp",
             "base_branch": "main", "branch": "claude/auto-" + tid, "worktree": "", "status": "review", "applied": {},
             "commits": "abc fix", "rounds": [{}], "finished": "12-22 10:09:58", "context": "原始上下文",
             "meta": {"ids": ["m1"]}, "costs": [], "log": [], "created_ts": time.time(),
             "final": {"status": "done", "summary": "ok", "reply_draft": "已处理"}}
        t.update(kw)
        autorun.S["tasks"][tid] = t
        self.addCleanup(autorun.S["tasks"].pop, tid, None)
        return t


def msg(mid, text, when="2026-12-22 10:05:00"):
    return {"message_id": mid, "when": when, "sender": "甲", "content": text}


class TestTrackUpdates(Base):
    def test_update_while_awaiting_start_reaches_claude(self):
        """等我确认开工期间群里的追加消息：要并进上下文，开工后 Claude 才看得到"""
        t = self.task("a1", status="awaiting")
        autorun.track_updates({"m1": [msg("m1", "原需求", "2026-12-22 10:00:00"), msg("m9", "改成方案B")]})
        self.assertIn("方案B", t["context"])
        self.assertEqual(t["meta"]["ids"], ["m1", "m9"])
        autorun.agent.notify.assert_called()

    def test_ids_keep_order_with_lead_first(self):
        """回群引用的是 ids[0]、防重复记录也以它为键：追加消息不能把顺序打乱"""
        ids = ["msgROOT"] + [f"msg{i:04d}xyz" for i in range(12)]
        t = self.task("o1", status="running", ref="msgROOT", meta={"ids": list(ids)})
        autorun.track_updates({"msgROOT": [msg("msgNEW", "x"), msg("msgNEW2", "y")]})
        self.assertEqual(t["meta"]["ids"], ids + ["msgNEW", "msgNEW2"])


class TestReadyCheckRetry(Base):
    def run_rounds(self, results, n, advance=0):
        calls = []
        items = [{"message_id": "w1", "when": "2026-12-20 10:00:00", "ai": {"title": "x"}, "chat": "群"}]
        autorun.S["waiting"]["w1"] = {"root": "w1", "project": "P", "chat": "群", "title": "x",
                                      "first_seen": time.strftime("%Y-%m-%d %H:%M:%S"), "state": "settling"}
        self.addCleanup(autorun.S["waiting"].pop, "w1", None)
        hooks = {"req_discussion": lambda it: ([], "2026-12-20 10:00:00"), "transcript_text": lambda m: "",
                 "req_assigned": lambda it: True, "root": "/tmp"}

        def fake_claude(*a, **k):
            calls.append(1)
            return results[min(len(calls), len(results)) - 1]
        clock = [time.time()]
        with mock.patch.dict(autorun.HOOKS, hooks), mock.patch.object(autorun.agent, "call_claude", side_effect=fake_claude), \
                mock.patch.object(autorun, "dispatch_waiting") as disp, \
                mock.patch.object(autorun.time, "time", side_effect=lambda: clock[0]):
            for _ in range(n):
                autorun.check_waiting({"w1": items}, lambda k, i: None)
                clock[0] += advance
        return calls, disp

    def test_failed_check_is_retried_after_backoff(self):
        fail, ok = (False, "超时", None, 0), (True, '{"ready": true, "reason": "定了", "final": "按方案B"}', None, 0)
        calls, disp = self.run_rounds([fail, ok], 4, advance=3600)
        self.assertEqual(len(calls), 2)
        disp.assert_called_once()

    def test_failed_check_is_not_hammered(self):
        """研判一直失败时要退避，不能每轮巡检都调一次 Claude"""
        calls, disp = self.run_rounds([(False, "超时", None, 0)], 6, advance=20)
        self.assertEqual(len(calls), 1)
        self.assertEqual(autorun.S["waiting"]["w1"]["state"], "check_error")
        disp.assert_not_called()

    def test_not_ready_still_waits_for_new_message(self):
        calls, disp = self.run_rounds([(True, '{"ready": false, "reason": "还在讨论"}', None, 0)], 4, advance=3600)
        self.assertEqual(len(calls), 1)
        disp.assert_not_called()


class CardBase(Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.ok = True
        cardapprove.ME.update(uid="u1", odid="od1")

        def fake_dws(args, timeout=60, stdin=None):
            self.sent.append(args)
            return (True, {"data": {"bizId": f"biz-{len(self.sent)}"}}) if self.ok else (False, {"error": "超时"})
        for p in (mock.patch.object(cardapprove, "dws", side_effect=fake_dws), mock.patch.object(autorun, "ledger")):
            p.start()
            self.addCleanup(p.stop)

    def updates(self):
        return [a for a in self.sent if "update-a2ui-card" in a]

    @staticmethod
    def click(tid, nonce, op="approve", biz=None, key="tid"):
        body = {"operatorDTO": {"openDingTalkId": "od1"},
                "a2uiEvent": {"action": {"context": {key: tid, "nonce": nonce, "op": op}}}}
        if biz:
            body["bizInfoDTO"] = {"bizId": biz}
        return {"payload": {"body": body}}


class TestStaleCardClick(CardBase):
    def card(self, t):
        t["card"] = {"round": cardapprove.round_key(t), "nonce": "NEW", "biz": "biz-new", "sid": "auto-" + t["id"],
                     "specs": {"approve": {"label": "通过", "action": {}}}}

    def test_click_on_old_card_updates_that_card_only(self):
        t = self.task("k1")
        self.card(t)
        with mock.patch.object(autorun, "apply") as ap:
            cardapprove.handle(self.click("k1", "OLD", biz="biz-old"))
        ap.assert_not_called()
        ups = self.updates()
        self.assertEqual(len(ups), 1)
        self.assertIn("biz-old", ups[0])
        self.assertNotIn("biz-new", ups[0])
        self.assertIn("已过期", " ".join(ups[0]))
        self.assertFalse(t["card"].get("used"))

    def test_old_click_without_biz_leaves_latest_card_alone(self):
        t = self.task("k2")
        self.card(t)
        cardapprove.handle(self.click("k2", "OLD"))
        self.assertEqual(self.updates(), [])

    def test_click_on_current_card_after_status_change_marks_it_expired(self):
        t = self.task("k3", status="running")
        self.card(t)
        cardapprove.handle(self.click("k3", "NEW", biz="biz-new"))
        self.assertEqual(len(self.updates()), 1)
        self.assertIn("biz-new", self.updates()[0])

    def test_current_card_still_works(self):
        t = self.task("k4")
        self.card(t)
        with mock.patch.object(autorun, "apply", return_value=(True, "已执行")) as ap:
            cardapprove.handle(self.click("k4", "NEW", biz="biz-new"))
        ap.assert_called_once()

    def test_resend_remembers_old_card_buttons(self):
        """重发卡片时记下旧卡片的按钮，之后有人点旧卡片才能把它的按钮置灰"""
        t = self.task("k5")
        cardapprove.send(t)
        first = t["card"]["biz"]
        t["rev"] = 1
        cardapprove.send(t)
        self.assertNotEqual(t["card"]["biz"], first)
        self.sent.clear()
        cardapprove.handle(self.click("k5", "whatever", biz=first))
        self.assertIn(first, self.updates()[0])
        self.assertIn("updateComponents", " ".join(self.updates()[0]))

    def test_promise_old_card_click(self):
        it = {"id": "p1", "card": {"nonce": "NEW", "biz": "biz-new", "sid": "wait-p1", "specs": {}}}
        with mock.patch.dict(cardapprove.promises.S.setdefault("items", {}), {"p1": it}), \
                mock.patch.object(cardapprove.promises, "act") as act:
            cardapprove.handle(self.click("p1", "OLD", op="p_done", biz="biz-old", key="pid"))
        act.assert_not_called()
        self.assertEqual(len(self.updates()), 1)
        self.assertIn("biz-old", self.updates()[0])
        self.assertNotIn("biz-new", self.updates()[0])


class TestCardSendRetry(CardBase):
    def test_failed_send_is_retried_with_backoff(self):
        t = self.task("s1")
        self.ok = False
        clock = [1000.0]
        with mock.patch.object(cardapprove.time, "time", side_effect=lambda: clock[0]), \
                mock.patch.object(autorun, "watch_worktree"), mock.patch.dict(autorun.S["settings"], {"card_approve": True}):
            cardapprove.sync_once()
            self.assertIsNone(t["card"]["biz"])
            n = len(self.sent)
            cardapprove.sync_once()                  # 马上再巡检：还在退避里，不重发
            self.assertEqual(len(self.sent), n)
            clock[0] += 3600
            self.ok = True
            cardapprove.sync_once()                  # 退避过后重发成功
            self.assertTrue(t["card"]["biz"])
            n = len(self.sent)
            clock[0] += 3600
            cardapprove.sync_once()                  # 发成功后不再重复发
            self.assertEqual(len(self.sent), n)

    def test_one_bad_task_does_not_block_others(self):
        bad, good = self.task("s2", final={"status": "done", "summary": ["不是字符串"], "questions": 5}), self.task("s3")
        real = cardapprove.send

        def flaky(t):
            if t is bad:
                raise TypeError("卡片内容类型不对")
            return real(t)
        with mock.patch.object(cardapprove, "send", side_effect=flaky), mock.patch.object(autorun, "watch_worktree"), \
                mock.patch.dict(autorun.S["settings"], {"card_approve": True}):
            cardapprove.sync_once()
        self.assertTrue((good.get("card") or {}).get("biz"))

    def test_failed_start_card_is_retried(self):
        t = self.task("s4", status="awaiting", created="12-22 10:00:00")
        self.ok = False
        clock = [1000.0]
        with mock.patch.object(cardapprove.time, "time", side_effect=lambda: clock[0]), \
                mock.patch.object(autorun, "watch_worktree"), mock.patch.dict(autorun.S["settings"], {"card_approve": True}):
            cardapprove.send_start_card(t)
            self.assertIsNone(t["start_card"]["biz"])
            clock[0] += 3600
            self.ok = True
            cardapprove.sync_once()
        self.assertTrue(t["start_card"]["biz"])


class TestQuietHours(CardBase):
    def at(self, hm, day="2026-12-25", **st):
        """把当前时间固定在 hm，并套上免打扰设置（默认 22:00 到次日 09:00）"""
        st = {"card_approve": True, "quiet_on": True, "quiet_start": "22:00", "quiet_end": "09:00", **st}
        real, stack = autorun.in_quiet, contextlib.ExitStack()
        when = datetime.strptime(day + " " + hm, "%Y-%m-%d %H:%M")
        for p in (mock.patch.dict(autorun.S["settings"], st), mock.patch.object(autorun, "watch_worktree"),
                  mock.patch.object(autorun, "in_quiet", side_effect=lambda: real(when))):
            stack.enter_context(p)
        return stack

    def test_window(self):
        def q(hm, **kw):
            with self.at(hm, **kw):
                return autorun.in_quiet()
        self.assertEqual([q(h) for h in ("21:59", "22:00", "00:00", "08:59", "09:00")], [False, True, True, True, False])
        noon = {"quiet_start": "12:00", "quiet_end": "14:00"}
        self.assertEqual([q(h, **noon) for h in ("11:59", "12:00", "13:59", "14:00")], [False, True, True, False])
        self.assertFalse(q("23:00", quiet_on=False))
        self.assertFalse(q("22:00", quiet_end="22:00"))

    def test_review_card_waits_until_window_ends(self):
        t = self.task("q1")
        with self.at("23:00"):
            cardapprove.sync_once()
        self.assertEqual(self.sent, [])
        with self.at("09:00"):
            cardapprove.sync_once()
            cardapprove.sync_once()
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(t["card"]["biz"])

    def test_start_card_waits_until_window_ends(self):
        for on in (True, False):         # 开工确认卡片不受 card_approve 控制，补发也一样
            t = self.task("q2", status="awaiting", created="12-22 10:00:00")
            self.sent.clear()
            with self.at("23:00", card_approve=on):
                cardapprove.send_start_card(t)
                cardapprove.sync_once()
            self.assertEqual(self.sent, [])
            with self.at("09:00", card_approve=on):
                cardapprove.sync_once()
                cardapprove.sync_once()
            self.assertEqual(len(self.sent), 1)
            self.assertTrue(t["start_card"]["biz"])

    def test_handled_on_panel_is_not_sent_afterwards(self):
        t = self.task("q3", status="awaiting", created="12-22 10:00:00")
        with self.at("23:00"):
            cardapprove.send_start_card(t)
        t["status"] = "queued"
        with self.at("09:00"):
            cardapprove.sync_once()
        self.assertEqual(self.sent, [])

    def test_workday_and_holiday_use_their_own_settings(self):
        def q(day, hm, **kw):
            with self.at(hm, day=day, **{"quiet_rest": "all", **kw}):
                return autorun.in_quiet()
        self.assertFalse(q("2026-12-25", "12:00"))       # 周五
        self.assertTrue(q("2026-12-26", "12:00"))        # 周六
        self.assertTrue(q("2026-12-27", "23:59"))        # 周日深夜接周一凌晨，中间不能漏出来
        self.assertTrue(q("2026-12-28", "00:00"))
        self.assertFalse(q("2026-12-28", "09:00"))
        self.assertTrue(q("2027-01-01", "12:00"))        # 元旦（周五）
        self.assertFalse(q("2027-01-31", "12:00"))       # 周日，春节调休上班
        self.assertFalse(q("2026-12-26", "23:00", quiet_rest="off"))
        self.assertTrue(q("2026-12-25", "12:00", quiet_work="all"))
        own = {"quiet_rest": "window", "quiet_rest_start": "20:00", "quiet_rest_end": "11:00"}
        self.assertEqual([q("2026-12-26", h, **own) for h in ("10:59", "11:00", "20:00")], [True, False, True])
        self.assertFalse(q("2026-12-25", "20:00", **own))

    def test_holiday_table(self):
        """放假区间和调休日对得上：调休只会是周末，且不与放假重叠"""
        wd = autorun.workday
        self.assertEqual(set(wd.OFF), set(wd.WORK))
        self.assertTrue(all(d.weekday() >= 5 for d in wd._WORK))
        self.assertFalse(wd._WORK & wd._OFF)
        self.assertEqual([sum(d.year == y for d in wd._OFF) for y in (2026, 2027)], [33, 29])

    def test_settings_reject_bad_time(self):
        with mock.patch.dict(autorun.S["settings"]):
            autorun.update_settings({"quiet_on": True, "quiet_start": "23:30", "quiet_end": "25:00", "quiet_work": "x",
                                     "quiet_rest": "all"})
            self.assertEqual((autorun.S["settings"]["quiet_work"], autorun.S["settings"]["quiet_rest"]), ("window", "all"))
            st = autorun.S["settings"]
            self.assertEqual((st["quiet_on"], st["quiet_start"], st["quiet_end"]), (True, "23:30", "09:00"))


class TestRestartRecovery(unittest.TestCase):
    def test_diagnosing_task_is_released_on_restart(self):
        """诊断线程随进程没了：任务不能永远停在「诊断中」，否则同项目后续的资源接力 / 同一构建都被它挡住"""
        st = {"settings": {}, "tasks": {
            "d1": {"id": "d1", "source": "res", "project": "P", "status": "diagnosing", "meta": {}},
            "d2": {"id": "d2", "source": "build", "project": "P", "status": "diagnosing", "meta": {"build_key": "F/J"}},
            "r1": {"id": "r1", "source": "req", "status": "running", "meta": {}},
            "v1": {"id": "v1", "source": "req", "status": "review", "meta": {}}}}
        old = autorun.S
        self.addCleanup(setattr, autorun, "S", old)
        with open(autorun.STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f)
        self.addCleanup(os.remove, autorun.STATE_FILE)
        autorun.load()
        ts = autorun.S["tasks"]
        self.assertEqual([ts[k]["status"] for k in ("d1", "d2", "r1", "v1")], ["error", "error", "error", "review"])
        self.assertIn("诊断", ts["d1"]["error"])
        self.assertNotIn(ts["d1"]["status"], autorun.ACTIVE)


class TestCostAndTime(Base):
    def test_rule_learning_cost_counts_toward_today(self):
        t = self.task("c1")

        def fake_learn(project, title, tid, kind, text, on_done=None):
            on_done(True, ["新规则"], [], 0.37, "")
        before = autorun.today_cost()
        with mock.patch.object(autorun.rules, "learn", side_effect=fake_learn):
            autorun.learn_from(t, "打回修改意见", "这里要用对象池不要每次 new")
        self.assertAlmostEqual(autorun.today_cost() - before, 0.37)

    def test_finished_time_survives_new_year(self):
        real = datetime(2026, 12, 31, 23, 50).timestamp()
        with mock.patch.object(autorun, "datetime") as dt:
            dt.now.return_value = datetime(2027, 1, 1, 0, 10, 0)
            dt.strptime = datetime.strptime
            self.assertAlmostEqual(autorun._finished_ts({"finished": "12-31 23:50:00"}), real, delta=1)
            self.assertEqual(autorun._finished_ts({"finished": ""}), 0)
        with mock.patch.object(autorun, "datetime") as dt:      # 同一年内照常
            dt.now.return_value = datetime(2026, 12, 22, 12, 0, 0)
            dt.strptime = datetime.strptime
            self.assertAlmostEqual(autorun._finished_ts({"finished": "12-22 10:09:58"}),
                                   datetime(2026, 12, 22, 10, 9, 58).timestamp(), delta=1)
        self.assertEqual(autorun._finished_ts({"finished": "12-31 23:50:00", "finished_ts": 123.0}), 123.0)


REAL_POPEN = subprocess.Popen


def only_claude(fake):
    """只把 claude 进程换成假的（claude_cmd 被桩成 ["true"]），git 等其它子进程照常跑"""
    return lambda cmd, *a, **kw: fake if cmd == ["true"] else REAL_POPEN(cmd, *a, **kw)


class TestReviewOnlyAfterChecks(Base):
    def test_task_is_not_reviewable_while_checks_run(self):
        """一轮跑完要等仓库校验 / 编译做完才进「待审」：否则这几秒里审批卡片能发出去、能被点通过，和编译并发"""
        root = tempfile.mkdtemp()
        repo = os.path.join(root, "repo")
        g(["init", "-b", "main", repo], root)
        with open(os.path.join(repo, "a.cs"), "w") as f:
            f.write("class A {}\n")
        g(["add", "."], repo)
        g(["commit", "-m", "init"], repo)
        base = g(["rev-parse", "HEAD"], repo)
        with open(os.path.join(repo, "b.cs"), "w") as f:
            f.write("class B {}\n")
        g(["add", "."], repo)
        g(["commit", "-m", "fix"], repo)
        t = self.task("rv1", source="manual", status="running", repo=repo, worktree=repo, base_sha=base, rounds=[],
                      repo_meta={"path": repo, "type": "code"})
        seen = {}

        class FakeProc:
            def communicate(self, timeout=None):
                return json.dumps({"result": '改好了\n```json\n{"status": "done", "summary": "ok"}\n```',
                                   "total_cost_usd": 0.1, "session_id": "s"}), ""

        def checks(*a, **k):
            seen["checks"] = t["status"]
            return []

        def compile_check(*a, **k):
            seen["compile"] = t["status"]
            return {"status": "ok", "summary": "编译通过"}
        with mock.patch.object(autorun.subprocess, "Popen", side_effect=only_claude(FakeProc())), \
                mock.patch.object(autorun, "claude_cmd", return_value=["true"]), \
                mock.patch.object(autorun.repo_policy, "run_repo_checks", side_effect=checks), \
                mock.patch.object(autorun.compilecheck, "check", side_effect=compile_check), \
                mock.patch.dict(autorun.S["settings"], {"compile_check": True}), \
                mock.patch.dict(autorun.S["settings"]["levels"], {k: "L2" for k in autorun.ACTIONS}):
            autorun.run_round("rv1", "p", None, "执行")
        self.assertEqual(seen, {"checks": "running", "compile": "running"})
        self.assertEqual(t["status"], "review")
        self.assertEqual(t["compile"]["status"], "ok")
        self.assertFalse(t.get("note"))

    def test_cancel_during_checks_is_respected(self):
        root = tempfile.mkdtemp()
        repo = os.path.join(root, "repo")
        g(["init", "-b", "main", repo], root)
        with open(os.path.join(repo, "a.txt"), "w") as f:
            f.write("1\n")
        g(["add", "."], repo)
        g(["commit", "-m", "init"], repo)
        t = self.task("rv2", source="manual", status="running", repo=repo, worktree=repo, base_sha=g(["rev-parse", "HEAD"], repo),
                      rounds=[], repo_meta={"path": repo, "type": "config"})

        class FakeProc:
            def communicate(self, timeout=None):
                return json.dumps({"result": '```json\n{"status": "done", "summary": "ok"}\n```'}), ""

        def checks(*a, **k):
            t["status"] = "cancelled"
            return []
        with mock.patch.object(autorun.subprocess, "Popen", side_effect=only_claude(FakeProc())), \
                mock.patch.object(autorun, "claude_cmd", return_value=["true"]), \
                mock.patch.object(autorun.repo_policy, "run_repo_checks", side_effect=checks), \
                mock.patch.object(autorun, "apply") as ap:
            autorun.run_round("rv2", "p", None, "执行")
        self.assertEqual(t["status"], "cancelled")
        ap.assert_not_called()


class TestRejectAfterFeedback(Base):
    def test_reject_still_says_code_already_landed(self):
        """合并推送后打回续改、再放弃：之前那次合并推送还在主线上，提示里要说清楚"""
        t = self.task("x1", applied={"merge": "12-22 10:10:00", "push": "12-22 10:10:05"}, worktree=tempfile.mkdtemp())
        with mock.patch.object(autorun, "run_round"), mock.patch.object(autorun.threading, "Thread", SyncThread), \
                mock.patch.object(autorun, "ledger"), mock.patch.object(autorun, "cleanup_worktree"), \
                mock.patch.object(autorun, "learn_from"):
            autorun.feedback("x1", "再改一下")
            t["status"] = "review"
            ok, m = autorun.reject("x1")
        self.assertTrue(ok)
        self.assertIn("不会自动回滚", m)
        self.assertIn("合并", m)

    def test_plain_reject_message_unchanged(self):
        self.task("x2", worktree="")
        with mock.patch.object(autorun, "ledger"), mock.patch.object(autorun, "cleanup_worktree"):
            ok, m = autorun.reject("x2")
        self.assertEqual(m, "已放弃，worktree 和分支已删除")


if __name__ == "__main__":
    unittest.main()
