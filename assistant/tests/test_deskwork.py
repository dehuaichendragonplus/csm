"""「桌面处理」按钮：打开草稿 → 认出会话 → 处理中 → 待确认 → 结束，并和自主任务队列互相让位"""
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_inplace_mode as tim  # noqa: E402
from test_inplace_mode import autorun  # noqa: E402
import deskwork  # noqa: E402
import server  # noqa: E402


class DeskBase(tim.Base):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.root, "home")
        os.makedirs(os.path.join(self.home, ".claude", "sessions"))
        self.open_now = True
        self.jira = mock.Mock()
        self.handled = mock.Mock()
        for p in (mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}),
                  mock.patch.object(autorun, "ledger"), mock.patch.object(autorun, "_try_jira_start", self.jira),
                  mock.patch.object(deskwork, "STATE_FILE", os.path.join(self.root, "deskwork.json")),
                  mock.patch.object(deskwork.threading, "Thread", tim.SyncThread),
                  mock.patch.dict(deskwork.HOOKS, {"still_open": lambda i: self.open_now, "mark_handled": self.handled}),
                  mock.patch.dict(autorun.HOOKS, {"desk_hold": deskwork.hold_reason}),
                  mock.patch.dict(deskwork.S, {"items": {}})):
            p.start()
            self.addCleanup(p.stop)

    def begin_desk(self, source="jira", ref="BUB3-120", project="P", ids=None):
        did = deskwork.new_id()
        deskwork.begin(did, source, ref, ref + " 标题", project, "", ids)
        return deskwork.S["items"][did]

    def send(self, i, sid="s-1", typ="user", entrypoint="claude-desktop"):
        """用户在桌面端点了发送：会话记录里出现带跟踪编号的消息（工作目录可能是桌面版自己建的 worktree）"""
        d = os.path.join(self.home, ".claude", "projects", "-some-worktree")
        os.makedirs(d, exist_ok=True)
        text = "请处理" + deskwork.tag_line(i["id"])
        content = [{"type": "text", "text": text}] if typ == "user" else [{"type": "tool_result", "content": text}]
        self.log = os.path.join(d, sid + ".jsonl")
        with open(self.log, "w") as f:
            f.write(json.dumps({"type": "user", "entrypoint": entrypoint, "message": {"content": content}}) + "\n")

    def session(self, status, sid="s-1"):
        with open(os.path.join(self.home, ".claude", "sessions", "1.json"), "w") as f:
            json.dump({"pid": os.getpid(), "sessionId": sid, "status": status, "entrypoint": "claude-desktop",
                       "statusUpdatedAt": 1}, f)

    def rest(self, i, secs=300):
        """会话停下来 secs 秒了"""
        self.session("idle")
        old = time.time() - secs
        os.utime(self.log, (old, old))
        i["active_ts"] = old


class TestFlow(DeskBase):
    def test_draft_to_working_to_confirm_and_back(self):
        i = self.begin_desk()
        deskwork.tick()
        self.assertEqual(i["status"], "opened", "草稿还没发送")
        self.jira.assert_not_called()
        self.send(i)
        self.session("busy")
        deskwork.tick()
        self.assertEqual(i["status"], "working")
        self.jira.assert_called_once()
        self.assertEqual(self.jira.call_args.args[0]["ref"], "BUB3-120")
        old = time.time() - 900
        os.utime(self.log, (old, old))
        deskwork.tick()
        self.assertEqual(i["status"], "working", "长时间没写记录但会话还在忙")
        self.rest(i)
        deskwork.tick()
        self.assertEqual(i["status"], "confirm")
        self.session("busy")
        deskwork.tick()
        self.assertEqual(i["status"], "working", "接着聊会回到处理中")
        self.jira.assert_called_once()

    def test_marker_in_tool_output_or_engine_session_is_not_a_match(self):
        i = self.begin_desk()
        self.send(i, typ="tool")
        deskwork.tick()
        self.assertEqual(i["status"], "opened")
        self.send(i, entrypoint="sdk-cli")
        deskwork.tick()
        self.assertEqual(i["status"], "opened")

    def test_closes_itself_when_ticket_is_resolved(self):
        i = self.begin_desk()
        self.send(i)
        self.session("busy")
        deskwork.tick()
        self.open_now = False
        deskwork.tick()
        self.assertEqual(i["status"], "working", "会话还在收尾")
        self.rest(i)
        deskwork.tick()
        self.assertEqual(i["status"], "closed")
        self.assertEqual(deskwork.payload()["items"], [])

    def test_unknown_ticket_state_asks_instead_of_closing(self):
        i = self.begin_desk()
        self.send(i)
        deskwork.tick()
        self.open_now = None
        self.rest(i)
        deskwork.tick()
        self.assertEqual(i["status"], "confirm")

    def test_finish_requirement_marks_it_handled(self):
        i = self.begin_desk("req", "m1", ids=["m1", "m2"])
        self.assertTrue(deskwork.finish(i["id"])[0])
        self.handled.assert_called_once_with(["m1", "m2"])
        self.assertFalse(deskwork.finish(i["id"])[0])

    def test_unsent_draft_stops_showing_but_is_still_recognised(self):
        i = self.begin_desk()
        i["opened_ts"] -= deskwork.OPENED_HOLD_SECS + 1
        self.assertEqual(deskwork.payload()["items"], [])
        self.send(i)
        deskwork.tick()
        self.assertEqual(i["status"], "working")

    def test_state_survives_restart(self):
        i = self.begin_desk()
        deskwork.S["items"] = {}
        deskwork.load()
        self.assertEqual(deskwork.S["items"][i["id"]]["ref"], "BUB3-120")


class TestQueue(DeskBase):
    def queued(self, tid, ref, project="P"):
        repo = os.path.join(self.root, tid)
        os.makedirs(repo)
        return self.task(tid, repo, source="jira", ref=ref, project=project)

    def test_same_ticket_waits_and_is_cancelled_when_done(self):
        t = self.queued("k1", "BUB3-120")
        i = self.begin_desk()
        self.assertIn("桌面端", autorun.wait_reason(t))
        self.assertIsNone(autorun.pick_next())
        deskwork.finish(i["id"])
        self.assertEqual(t["status"], "cancelled")

    def test_untrack_resumes_queue(self):
        t = self.queued("k2", "BUB3-120")
        i = self.begin_desk()
        deskwork.finish(i["id"], done=False)
        self.assertEqual(t["status"], "queued")
        self.assertEqual(autorun.pick_next()["id"], "k2")

    def test_project_is_held_only_while_working(self):
        t, other = self.queued("k3", "BUB3-119"), self.queued("k4", "X-1", project="Q")
        i = self.begin_desk()
        self.assertEqual(autorun.wait_reason(t), "", "草稿没发送不挡别的单")
        self.send(i)
        deskwork.tick()
        self.assertIn("依次处理", autorun.wait_reason(t))
        self.assertEqual(autorun.wait_reason(other), "")
        self.rest(i)
        deskwork.tick()
        self.assertEqual(autorun.wait_reason(t), "")


class TestWaiting(DeskBase):
    """等待定稿的需求被我拿到桌面端处理后：不再花钱研判，也不能再派一个重复的任务"""
    def rounds(self, ids=("w1",)):
        items = [{"message_id": m, "when": "2026-12-20 10:00:00", "ai": {"title": "x"}, "chat": "群"} for m in ids]
        hooks = {"req_discussion": lambda it: ([], "2026-12-20 10:00:00"), "transcript_text": lambda m: "", "root": "/tmp",
                 "desk_covers": deskwork.covers}
        with mock.patch.dict(autorun.HOOKS, hooks), mock.patch.object(autorun, "save"), \
                mock.patch.object(autorun, "dispatch_waiting") as disp, \
                mock.patch.object(autorun.agent, "call_claude", return_value=(True, '{"ready": true}', None, 0)) as ai:
            autorun.check_waiting({"w1": items}, lambda k, i: None)
        return ai.call_count, disp.call_count

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(autorun.S["waiting"], {"w1": {"root": "w1", "project": "P", "chat": "群", "title": "x", "state": "settling",
                                                          "first_seen": time.strftime("%Y-%m-%d %H:%M:%S")}}, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def test_paused_while_on_desktop_and_resumed_when_untracked(self):
        i = self.begin_desk("req", "w1", ids=["w1"])
        for status in ("opened", "working", "confirm"):
            i["status"] = status
            self.assertEqual(self.rounds(), (0, 0), status)
        autorun.S["waiting"]["w1"]["first_seen"] = "2026-12-01 10:00:00"
        self.assertEqual(self.rounds(), (0, 0))
        self.assertIn("w1", autorun.S["waiting"], "处理期间不算过期")
        autorun.S["waiting"]["w1"]["first_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
        deskwork.finish(i["id"], done=False)
        self.assertEqual(self.rounds(), (1, 1))

    def test_matches_after_requirements_are_merged(self):
        self.begin_desk("req", "w0", ids=["w0", "w2"])
        self.assertEqual(self.rounds(("w1", "w2")), (0, 0))
        self.assertEqual(self.rounds(("w1", "w3")), (1, 1))


class TestButton(DeskBase):
    def setUp(self):
        super().setUp()
        self.urls = []
        for p in (mock.patch.object(server.agent, "open_desktop", side_effect=lambda u: self.urls.append(u) or True),
                  mock.patch.object(server, "me_name", return_value="我"),
                  mock.patch.object(server, "repo_path_of", return_value=self.root),
                  mock.patch.dict(server.data, {"jira": {"mine": [{"key": "BUB3-120", "summary": "动画", "url": "http://x/BUB3-120",
                                                                    "mapped_project": "P"}]}})):
            p.start()
            self.addCleanup(p.stop)

    def test_click_opens_draft_with_marker_and_tracks(self):
        self.assertTrue(server.handle_jira("BUB3-120")[0])
        i = deskwork.find("jira", "BUB3-120")
        self.assertEqual(i["status"], "opened")
        self.assertIn(i["id"], urllib.parse.unquote(self.urls[0]))
        self.assertTrue(server.desk_still_open(i))

    def test_click_on_reviewed_task_resumes_its_session(self):
        repo = self.make_repo()
        t = self.begin("b1", repo, source="jira", ref="BUB3-120")
        t.update(status="review", session_id="sess-b1")
        self.assertTrue(server.handle_jira("BUB3-120")[0])
        self.assertIn("resume", self.urls[0])
        self.assertEqual(t["status"], "desktop")
        self.assertIsNone(deskwork.find("jira", "BUB3-120"))

    def test_click_while_engine_is_running_is_refused(self):
        self.task("b2", self.root, source="jira", ref="BUB3-120", status="running")
        ok, msg = server.handle_jira("BUB3-120")
        self.assertFalse(ok)
        self.assertIn("冲突", msg)
        self.assertEqual(self.urls, [])


if __name__ == "__main__":
    unittest.main()
