"""桌面端续接：续接期间任务是「桌面处理中」，会话真正做完后才重写结论、重新进待审"""
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_inplace_mode as tim  # noqa: E402
from test_inplace_mode import autorun  # noqa: E402
import cardapprove  # noqa: E402


class DesktopBase(tim.Base):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.root, "home")
        os.makedirs(os.path.join(self.home, ".claude", "sessions"))
        for p in (mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}),
                  mock.patch.object(autorun, "ledger")):
            p.start()
            self.addCleanup(p.stop)

    def review(self, tid, **kw):
        """一个做完了在待审的主仓库模式任务，本轮结束于 10 分钟前"""
        repo = self.make_repo(tid)
        t = self.begin(tid, repo)
        self.claude_commit(repo)
        end = time.time() - 600
        t.update(status="review", session_id="sess-" + tid, finished="12-23 10:00:00", finished_ts=end, round_ts=end - 60,
                 wt_sig=autorun._wt_sig(t), rounds=[{"label": "首轮"}], final={"status": "done", "summary": "ok"})
        t.update(kw)
        return t

    def session(self, t, status, pid=None, entrypoint="claude-desktop", since=1):
        """桌面版 Claude 登记的会话状态（~/.claude/sessions/<pid>.json）"""
        pid = pid or os.getpid()
        with open(os.path.join(self.home, ".claude", "sessions", f"{pid}.json"), "w") as f:
            json.dump({"pid": pid, "sessionId": t["session_id"], "cwd": t["repo"], "status": status,
                       "entrypoint": entrypoint, "statusUpdatedAt": since}, f)

    def talk(self, t, ago, entrypoint="claude-desktop", typ="assistant"):
        """往会话记录里追加一条 ago 秒前的消息"""
        d = os.path.join(self.home, ".claude", "projects", autorun.re.sub(r"[^A-Za-z0-9]", "-", t["claude_cwd"]))
        os.makedirs(d, exist_ok=True)
        ts = datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat().replace("+00:00", "Z")
        with open(os.path.join(d, t["session_id"] + ".jsonl"), "a") as f:
            f.write(json.dumps({"type": typ, "timestamp": ts, "entrypoint": entrypoint, "message": {}}) + "\n")

    def watch(self, t):
        with mock.patch.object(autorun, "feedback", return_value=(True, "")) as fb:
            autorun.watch_worktree(t)
        return fb


class TestEnterDesktop(DesktopBase):
    def test_takeover_moves_task_out_of_review(self):
        t = self.review("d1")
        with mock.patch.object(autorun.agent, "open_desktop", return_value=True):
            ok, _ = autorun.takeover("d1")
        self.assertTrue(ok)
        self.assertEqual(t["status"], "desktop")
        self.assertFalse(autorun.apply("d1", {"merge": True})[0], "续接期间不能被点通过")

    def test_failed_open_keeps_review(self):
        t = self.review("d2")
        with mock.patch.object(autorun.agent, "open_desktop", return_value=False):
            self.assertFalse(autorun.takeover("d2")[0])
        self.assertEqual(t["status"], "review")

    def test_takeover_of_finished_task_does_not_change_status(self):
        t = self.review("d3", status="done")
        with mock.patch.object(autorun.agent, "open_desktop", return_value=True):
            autorun.takeover("d3")
        self.assertEqual(t["status"], "done")

    def test_busy_session_is_detected_without_the_button(self):
        """直接在桌面端接着聊（没点按钮）也要转成桌面处理中"""
        t = self.review("d4")
        self.session(t, "busy")
        self.watch(t).assert_not_called()
        self.assertEqual(t["status"], "desktop")

    def test_engine_and_dead_sessions_do_not_count(self):
        t = self.review("d5")
        self.session(t, "busy", entrypoint="sdk-cli")
        self.watch(t)
        self.assertEqual(t["status"], "review")
        p = subprocess.Popen([sys.executable, "-c", ""])
        p.wait()
        os.remove(os.path.join(self.home, ".claude", "sessions", f"{os.getpid()}.json"))
        self.session(t, "busy", pid=p.pid)
        self.watch(t)
        self.assertEqual(t["status"], "review")

    def test_approve_is_refused_while_session_is_busy(self):
        """巡检还没来得及转状态时点了通过：不能把桌面端改到一半的东西合并掉"""
        t = self.review("d6")
        self.session(t, "busy")
        ok, msg = autorun.apply("d6", {"merge": True})
        self.assertFalse(ok)
        self.assertIn("桌面端", msg)
        self.assertEqual(t["status"], "desktop")


class TestFinishDesktop(DesktopBase):
    def desktop(self, tid, ago=1000, **kw):
        return self.review(tid, status="desktop", desktop_from="review", desktop_ts=time.time() - ago, **kw)

    def test_long_silence_while_busy_is_not_finished(self):
        """BUB3-116：跑长命令 / 子任务时记录十几分钟没动静，但会话还在忙，不能当成做完"""
        t = self.desktop("f1")
        self.talk(t, 400)
        self.session(t, "busy")
        self.watch(t).assert_not_called()
        self.assertEqual(t["status"], "desktop")

    def test_idle_session_with_new_work_goes_back_through_summary(self):
        t = self.desktop("f2")
        self.talk(t, 300)
        self.session(t, "idle")
        fb = self.watch(t)
        fb.assert_called_once()
        self.assertEqual(fb.call_args.kwargs["label"], "桌面续改后重新总结")

    def test_waits_a_moment_after_last_message(self):
        t = self.desktop("f3")
        self.talk(t, 30)
        self.session(t, "idle")
        self.watch(t).assert_not_called()
        self.assertEqual(t["status"], "desktop")

    def test_opened_but_unused_returns_to_review_without_rerun(self):
        t = self.desktop("f4", ago=autorun.DESKTOP_UNUSED_SECS + 5)
        self.talk(t, 700, entrypoint="sdk-cli")        # 引擎自己那一轮的记录不算桌面端对话
        rev = t.get("rev", 0)
        self.watch(t).assert_not_called()
        self.assertEqual(t["status"], "review")
        self.assertEqual(t.get("rev", 0), rev, "没有新内容，原来的审批卡片继续有效")

    def test_unused_error_task_returns_to_error(self):
        t = self.desktop("f5", ago=autorun.DESKTOP_UNUSED_SECS + 5)
        t["desktop_from"] = "error"
        self.watch(t)
        self.assertEqual(t["status"], "error")

    def test_commits_without_messages_also_count_as_work(self):
        t = self.desktop("f6")
        self.claude_commit(t["repo"], "b.cs", "class B {}\n", "fix: 续改")
        self.watch(t).assert_called_once()

    def test_manual_finish(self):
        t = self.desktop("f7", ago=5)
        self.talk(t, 3)
        self.session(t, "busy", since=77)
        with mock.patch.object(autorun, "feedback", return_value=(True, "")) as fb:
            self.assertTrue(autorun.takeover_done("f7")[0])
        fb.assert_called_once()
        t["status"], t["round_ts"] = "review", time.time()
        self.watch(t)
        self.assertEqual(t["status"], "review", "手动结束过的这一段忙碌不再把任务拉回桌面处理中")
        self.session(t, "busy", since=88)
        self.watch(t)
        self.assertEqual(t["status"], "desktop", "之后又开始新的一段，照常识别")

    def test_real_resummarize_from_desktop_runs_and_returns_to_review(self):
        t = self.desktop("f8")
        self.talk(t, 300)
        self.session(t, "idle")
        fake = mock.Mock(returncode=0)
        fake.communicate.return_value = (json.dumps({"result": '```json\n{"status":"done","summary":"新结论"}\n```',
                                                     "session_id": t["session_id"], "total_cost_usd": 0}), "")
        with mock.patch.object(autorun, "claude_cmd", return_value=["true"]), \
                mock.patch.object(autorun.subprocess, "Popen", side_effect=tim.only_claude(fake)), \
                mock.patch.object(autorun.threading, "Thread", tim.SyncThread):
            autorun.watch_worktree(t)
        self.assertEqual(t["status"], "review", t.get("error"))
        self.assertEqual(t["final"]["summary"], "新结论")
        self.watch(t).assert_not_called()
        self.assertEqual(t["status"], "review", "重写完结论后不应再次触发")

    def test_round_finishing_while_desktop_busy_stays_in_desktop(self):
        t = self.review("f9", status="running")
        self.session(t, "busy")
        fake = mock.Mock(returncode=0)
        fake.communicate.return_value = (json.dumps({"result": '```json\n{"status":"done","summary":"x"}\n```',
                                                     "session_id": t["session_id"]}), "")
        with mock.patch.object(autorun, "claude_cmd", return_value=["true"]), \
                mock.patch.object(autorun.subprocess, "Popen", side_effect=tim.only_claude(fake)), \
                mock.patch.object(autorun, "apply") as ap:
            autorun.run_round("f9", "p", t["session_id"], "续改")
        self.assertEqual(t["status"], "desktop", t.get("error"))
        ap.assert_not_called()

    def test_group_updates_during_desktop_are_kept_and_flushed_after(self):
        t = self.desktop("g1", ago=autorun.DESKTOP_UNUSED_SECS + 5)
        t.update(source="req", ref="m1", meta={"ids": ["m1"]})
        autorun.track_updates({"m1": [{"message_id": "m1"}, {"message_id": "m2", "content": "改成红色"}]})
        self.assertEqual(len(t["pending_updates"]), 1)
        autorun.flush_updates("g1")
        self.assertEqual(len(t["pending_updates"]), 1, "桌面端还在处理时不能把追加消息弄丢")
        with mock.patch.object(autorun.threading, "Thread", tim.SyncThread):
            fb = self.watch(t)
        fb.assert_called_once()
        self.assertIn("改成红色", fb.call_args.args[1])


class TestDesktopCard(DesktopBase):
    def setUp(self):
        super().setUp()
        self.sent = []
        cardapprove.ME.update(uid="u1", odid="od1")

        def fake_dws(args, timeout=60, stdin=None):
            self.sent.append(args)
            return True, {"data": {"bizId": f"biz-{len(self.sent)}"}}
        p = mock.patch.object(cardapprove, "dws", side_effect=fake_dws)
        p.start()
        self.addCleanup(p.stop)

    def sync(self, on=True):
        others = {k: v for k, v in autorun.S["tasks"].items() if not k.startswith("c")}
        self.assertEqual(others, {})
        with mock.patch.dict(autorun.S["settings"], {"card_approve": on}):
            cardapprove.sync_once()

    def test_card_is_marked_not_expired_and_usable_again_when_unused(self):
        t = self.review("c1")
        self.sync()
        nonce = t["card"]["nonce"]
        self.session(t, "busy")
        self.sync()
        self.assertEqual(t["status"], "desktop")
        self.assertIn("桌面端", " ".join(self.sent[-1]))
        n = len(self.sent)
        self.sync()
        self.assertEqual(len(self.sent), n, "同一段续接只标一次")
        body = {"operatorDTO": {"openDingTalkId": "od1"},
                "a2uiEvent": {"action": {"context": {"tid": "c1", "nonce": nonce, "op": "approve"}}}}
        with mock.patch.object(autorun, "apply") as ap:
            cardapprove.handle({"payload": {"body": body}})
        ap.assert_not_called()
        self.assertNotIn("已过期", " ".join(self.sent[-1]))
        self.assertFalse(t["card"].get("used"))
        self.session(t, "idle")
        t["desktop_ts"] = t["desktop_busy_ts"] = time.time() - autorun.DESKTOP_UNUSED_SECS - 5
        self.sync()
        self.assertEqual(t["status"], "review")
        self.assertEqual(t["card"]["nonce"], nonce)

    def test_status_is_tracked_even_when_card_approval_is_off(self):
        t = self.review("c2")
        self.session(t, "busy")
        self.sync(on=False)
        self.assertEqual(t["status"], "desktop")
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
