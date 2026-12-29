"""网关和监控会话不抢任务：共用登记、让出与占位、watch 输出网关群消息。"""
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import triage  # noqa: E402
from gateway import GatewayService, claims, compat, restart  # noqa: E402
from gateway.claims import Tasks, is_progress  # noqa: E402
from gateway.executor import ExecutionResult  # noqa: E402
from gateway.projects import ProjectRegistry  # noqa: E402
from gateway.transport import GatewayMessage  # noqa: E402
from test_gateway import FakeInbound, FakeOutbound, _make_projects, _MultiLiveExecutor  # noqa: E402
from test_gateway_features import _wait  # noqa: E402

ME = "陈小明"
PROGRESS = "@陈小明 \n\n[Claude] 📌 **MergeX11 进度 10:00**\n\n引导修好了"


def child(code, *args):
    return subprocess.Popen([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1])\n" + code, os.path.dirname(HERE), *args],
                            stdout=subprocess.PIPE, stdin=subprocess.PIPE, text=True)


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.src, self.paths = _make_projects(self.dir)
        self.tasks = Tasks(os.path.join(self.dir, "triage_tasks.json"))
        self.x11 = self.paths["MergeX11"]

    def service(self, **cfg):
        self.ex, self.ob = _MultiLiveExecutor(), FakeOutbound()
        svc = GatewayService(os.path.join(self.dir, "gateway"), inbound=FakeInbound([]), outbound=self.ob, executor=self.ex,
                             owner_loader=lambda _b: {"user_id": "owner_1", "user_name": ME}, route_ai_call=None)
        svc.update_config({"group_id": "cid_gw", "sender_mode": "webhook", "project_sources": [self.src], "scan_sibling_repos": False,
                           "default_cwd": self.dir, "route_media_hold_sec": 0, **cfg})
        self.addCleanup(svc.stop)
        return svc

    def say(self, svc, mid, text, quote=""):
        svc.handle_message(GatewayMessage(mid, "cid_gw", "owner_1", ME, text, 100.0, quoted_text=quote), text)

    def told(self, word):
        return any(word in x["markdown"] for x in self.ob.sent)

    def rows(self, **kw):
        return [x for x in self.tasks.all() if all(x.get(k) == v for k, v in kw.items())]

    def finish(self, i=0, **kw):
        self.ex.sessions[i]._on_result(ExecutionResult(**{"ok": True, "text": "好了", "session_id": "s1", **kw}))


class GatewaySideTest(Base):
    def test_yields_to_monitor_task(self):
        svc = self.service()
        self.assertEqual(svc.tasks.path, self.tasks.path)
        self.tasks.add(["old"], "MergeX11", "sess", "修引导")
        self.tasks.beat()
        self.say(svc, "m1", "x11 引导再改下")
        self.assertTrue(_wait(lambda: self.told("已转给正在做的会话")))
        self.assertEqual(self.ex.sessions, [])
        got = self.rows(status="handoff")[0]
        self.assertEqual((got["refs"], got["project"], got["cwd"], got["text"]), (["m1"], "MergeX11", self.x11, "x11 引导再改下"))
        self.say(svc, "m2", "foodflow 传送带看下")  # 别的项目没人在做，照旧
        self.assertTrue(_wait(lambda: len(self.ex.sessions) == 1))
        self.assertEqual(self.rows(owner="gateway")[0]["project"], "FoodFlow1")

    def test_claims_then_releases(self):
        svc = self.service()
        self.tasks.beat()
        for i, (kw, want) in enumerate([({}, "done"), ({"ok": False, "error": "坏了"}, "error")]):
            self.say(svc, f"m{i}", "x11 修一下引导")
            self.assertTrue(_wait(lambda: self.ex.sessions and len(self.ex.sessions[0].sent) == i + 1))
            row = self.tasks.open("MergeX11")[0]
            self.assertEqual((row["owner"], row["refs"], row["status"]), ("gateway", [f"m{i}"], "open"))
            self.assertEqual(self.tasks.add([f"m{i}"], "MergeX11", "sess")["status"], "taken")
            self.assertEqual(self.tasks.close(f"m{i}"), [])  # 监控会话关不掉网关的占位
            self.finish(**kw)
            self.assertTrue(_wait(lambda: not self.tasks.open()))
            self.assertEqual(self.tasks.records(f"m{i}")[0]["result"], want)

    def test_follow_up_joins_gateway_session(self):
        """网关自己在做的项目，监控会话来登记只能排队；用户补充的话仍进网关那个会话"""
        svc = self.service()
        self.tasks.beat()
        self.say(svc, "m1", "x11 修一下引导")
        self.assertTrue(_wait(lambda: self.ex.sessions and self.ex.sessions[0].sent))
        self.assertEqual(self.tasks.add(["j1"], "MergeX11", "sess")["status"], "queued")
        self.say(svc, "m2", "x11 引导按钮也改")
        self.assertTrue(_wait(lambda: len(self.ex.sessions[0].sent) == 2))
        self.finish()
        self.assertEqual(self.rows(owner="gateway")[0]["status"], "open")  # 还有一条没做完
        self.finish()
        self.assertTrue(_wait(lambda: self.rows(owner="gateway")[0]["status"] == "closed"))
        self.assertEqual(self.tasks.add(["j1"], "MergeX11", "sess")["status"], "open")

    def test_monitor_offline(self):
        svc = self.service()
        self.tasks.add(["old"], "MergeX11", "sess", "修引导")
        self.say(svc, "m1", "x11 引导再改下")
        self.assertTrue(_wait(lambda: len(self.ex.sessions) == 1))
        self.assertEqual(self.rows(status="handoff"), [])

    def test_progress_quote_goes_to_monitor(self):
        svc = self.service()
        svc._approval_open["ap-000001"] = {"id": "ap-000001", "project": "MergeX11", "reason": "推送"}
        self.tasks.beat()
        self.say(svc, "m1", "可以", quote=PROGRESS)  # 不能被当成审批口令
        self.assertNotIn("decided", svc._approval_open["ap-000001"])
        got = self.rows(status="handoff")[0]
        self.assertEqual((got["refs"], got["project"]), (["m1"], "MergeX11"))
        self.assertIn("引导修好了", got["quote"])
        self.assertTrue(self.told("已转给监控会话"))
        self.say(svc, "m2", "/status", quote=PROGRESS)
        self.say(svc, "m3", "允许 ap-000001", quote=PROGRESS)
        self.assertEqual(len(self.rows(status="handoff")), 1)
        with mock.patch.object(claims.Tasks, "listening", return_value=False):
            self.say(svc, "m4", "x11 继续", quote=PROGRESS)
            self.assertTrue(_wait(lambda: len(self.ex.sessions) == 1))

    def test_progress_mark(self):
        self.assertTrue(is_progress(PROGRESS))
        self.assertTrue(is_progress("📌 **各项目进度**"))
        for s in ("", "📌 已固定到 **X**", "📌 当前固定：**X**", "[Claude] **【X】**\n\n📌 说明", "看下 📌 **这个**"):
            self.assertFalse(is_progress(s), s)

    def test_console_choice_and_task_command_do_not_yield(self):
        svc = self.service()
        self.tasks.add(["old"], "MergeX11", "sess", "修引导")
        self.tasks.beat()
        svc.send_from_ui("看下日志", sync_to_group=False, target_cwd=self.x11)
        self.assertTrue(_wait(lambda: len(self.ex.sessions) == 1))
        self.finish()
        self.say(svc, "m1", "/task x11 跑一遍检查")
        self.assertTrue(_wait(lambda: self.tasks.records("m1") and self.tasks.records("m1")[0]["status"] == "closed"))
        self.assertEqual(self.rows(status="handoff"), [])

    def test_failed_start_stop_and_abnormal_exit_release(self):
        svc = self.service()
        with mock.patch.object(self.ex, "open_session", side_effect=RuntimeError("起不来")):
            self.say(svc, "m1", "x11 修一下引导")
            self.assertTrue(_wait(lambda: self.tasks.records("m1") and not self.tasks.open()))
        self.assertEqual(self.tasks.records("m1")[0]["result"], "failed")
        self.say(svc, "m2", "x11 修一下引导")
        self.assertTrue(_wait(lambda: len(self.ex.sessions) == 1 and svc._slot_busy(self.x11)))
        svc._handle_live_exit(self.x11, 1, "崩了")
        self.assertTrue(_wait(lambda: not self.tasks.open()))
        self.assertEqual(self.tasks.records("m2")[0]["result"], "error")
        self.say(svc, "m3", "x11 修一下引导")
        self.assertTrue(_wait(lambda: len(self.ex.sessions) == 2 and svc._slot_busy(self.x11)))
        self.say(svc, "m4", "/stop x11")
        self.assertTrue(_wait(lambda: not self.tasks.open()))
        self.assertEqual(self.tasks.records("m3")[0]["result"], "stopped")

    def test_restart_keeps_source_and_respects_monitor(self):
        svc = self.service()
        self.say(svc, "m1", "x11 修一下引导")
        self.assertTrue(_wait(lambda: svc._slot_busy(self.x11) and svc.store.get_kv("inflight")))
        svc.stop()
        self.assertEqual(self.tasks.open(), [])
        svc2 = self.service()
        svc2._resume_inflight()
        self.assertTrue(_wait(lambda: len(self.ex.sessions) == 1))
        self.assertEqual(self.tasks.open("MergeX11")[0]["refs"], ["m1"])
        self.assertTrue(_wait(lambda: svc2._slot_busy(self.x11) and svc2.store.get_kv("inflight")))
        svc2.stop()
        self.tasks.beat()
        self.tasks.add(["m1"], "MergeX11", "sess")  # 停机期间监控会话接走了
        self.service()._resume_inflight()
        self.assertTrue(_wait(lambda: self.rows(status="handoff")))
        self.assertEqual(self.ex.sessions, [])

    def test_unclaimed_handoff_is_taken_back(self):
        svc = self.service()
        self.tasks.add(["old"], "MergeX11", "sess", "修引导")
        self.tasks.beat()
        self.say(svc, "m1", "x11 引导再改下")
        self.assertTrue(_wait(lambda: self.rows(status="handoff")))
        svc._claims_tick()
        self.assertEqual(self.ex.sessions, [])  # 刚转过去，等它领
        with mock.patch.object(claims, "HANDOFF_SEC", -1):
            svc._claims_tick()
            self.assertEqual(self.ex.sessions, [])  # 还在听
            with mock.patch.object(claims.Tasks, "listening", return_value=False):
                svc._claims_tick()
                self.assertTrue(_wait(lambda: len(self.ex.sessions) == 1))
                svc._claims_tick()
        self.assertEqual(self.rows(owner="gateway")[0]["refs"], ["m1"])
        self.assertEqual(len(self.ex.sessions), 1)

    def test_registry_trouble_never_drops_message(self):
        svc = self.service()
        with mock.patch.object(claims.Tasks, "claim", side_effect=TimeoutError("占用")):
            self.say(svc, "m1", "x11 修一下引导")
            self.assertTrue(_wait(lambda: len(self.ex.sessions) == 1))


class LockTest(Base):
    GRAB = """
from gateway.claims import Tasks
t = Tasks(sys.argv[2]); who, n = sys.argv[3], int(sys.argv[4])
iid, lock = t.join()
print("ready", flush=True); sys.stdin.readline()
for i in range(n):
    if who == "gw":
        print(i, t.claim(iid, f"P{i}", f"/p{i}", [f"m{i}"], "x"), flush=True)
    else:
        print(i, t.add([f"m{i}"], f"P{i}", "sess%d" % i)["status"], flush=True)
sys.stdin.readline()
"""

    def test_two_sides_race(self):
        """两个进程同时抢同一批：每个项目只有一方拿到，登记也不会互相覆盖"""
        self.tasks.beat()
        n = 60
        ps = [child(self.GRAB, self.tasks.path, w, str(n)) for w in ("gw", "mon")]
        for p in ps:
            p.stdout.readline()
        for p in ps:
            p.stdin.write("\n")
            p.stdin.flush()
        got = [[p.stdout.readline().split()[1] for _ in range(n)] for p in ps]
        for i, (gw, mon) in enumerate(zip(*got)):
            self.assertIn((gw, mon), {("mine", "taken"), ("monitor", "open")}, i)
            self.assertEqual(len([x for x in self.tasks.open(f"P{i}")]), 1)
        for p in ps:
            p.communicate("\n", timeout=10)

    def test_killed_gateway_claim_is_void(self):
        p = child(self.GRAB, self.tasks.path, "gw", "1")
        p.stdout.readline()
        p.stdin.write("\n")
        p.stdin.flush()
        self.assertIn("mine", p.stdout.readline())
        self.assertTrue(self.tasks.gateway_alive())
        self.assertEqual(self.tasks.add(["j"], "P0", "s")["status"], "queued")
        p.kill()
        p.communicate()
        self.assertFalse(self.tasks.gateway_alive())
        self.assertEqual([x["refs"] for x in self.tasks.open("P0")], [["j"]])
        self.assertEqual(self.tasks.add(["j"], "P0", "s")["status"], "open")
        self.assertEqual(self.rows(owner="gateway")[0]["result"], "crashed")
        self.assertEqual(os.listdir(os.path.join(self.dir, "claims")), [])

    def test_two_gateways_same_message(self):
        a, la = self.tasks.join()
        b, lb = self.tasks.join()
        self.assertEqual(self.tasks.claim(a, "P", "/p", ["m"], "x"), "mine")
        self.assertEqual(self.tasks.claim(b, "P", "/p", ["m"], "x"), "other")
        la.close()
        lb.close()

    def test_listening(self):
        self.assertFalse(self.tasks.listening())
        code = "from gateway.claims import Tasks\nt = Tasks(sys.argv[2]); t.beat(); print('ok', flush=True); sys.stdin.readline()"
        p = child(code, self.tasks.path)
        p.stdout.readline()
        at = lambda ago: compat.atomic_write_json(os.path.join(self.dir, "triage_watch.json"), {"at": time.time() - ago})  # noqa: E731
        self.assertTrue(self.tasks.listening())
        at(200)
        self.assertTrue(self.tasks.listening())  # 一圈转得久，但进程还拿着锁
        at(400)
        self.assertFalse(self.tasks.listening())  # 卡死
        p.kill()
        p.communicate()
        at(30)
        self.assertTrue(self.tasks.listening())  # 定时重挂的空当
        at(200)
        self.assertFalse(self.tasks.listening())


class WatchTest(Base):
    def setUp(self):
        super().setUp()
        self.put("profile.json", {"user_name": ME})
        self.gateway(True)
        self.put("triage_cursor.json", [])
        self.put("logs/listen_state.json", {"pid": os.getpid(), "checked_at": time.time(), "missing": []})
        self.put("logs/monitor.pid", os.getpid())
        self.events = []

    def put(self, name, data):
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def gateway(self, on):
        self.put("gateway/config.json", {"group_id": "cid_gw", "project_sources": [self.src], "enabled": on})

    def hear(self, mid, content, sender=ME, **kw):
        self.events.append({"message_id": mid, "content": content, "sender": sender, "kind": "all-group", "chat": "网关群", "conversation_id": "cid_gw",
                            "create_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **kw})
        with open(os.path.join(self.dir, "logs", "events.jsonl"), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in self.events)

    def watch(self, wait=0, loops=1, **kw):
        """跑 loops 圈，返回输出的行（带 msg / gateway_done 的）。wait：把等网关登记的时限改成多少秒。"""
        out, left = [], [loops]

        class Stop(Exception):
            pass

        def sleep(_):
            left[0] -= 1
            if not left[0]:
                raise Stop
        t = triage.Triage(self.dir, ai_call=lambda _p: "", registry=ProjectRegistry([self.src]))
        fake = mock.Mock(wraps=time, sleep=sleep)
        with mock.patch("builtins.print", side_effect=lambda x, **k: out.append(json.loads(x))), mock.patch.object(triage, "time", fake), \
                mock.patch.object(triage, "GATEWAY_WAIT_SEC", wait):
            try:
                triage.watch(t, os.path.join(self.dir, "triage_cursor.json"), **kw)
            except Stop:
                pass
        return [x for x in out if x.get("msg") or x.get("gateway_done")]

    def test_handoff_line_once(self):
        svc = self.service()
        self.tasks.add(["old"], "MergeX11", "sess-1", "修引导")
        self.tasks.beat()
        self.say(svc, "m1", "x11 引导再改下")
        self.assertTrue(_wait(lambda: self.rows(status="handoff")))
        self.hear("m1", "@Claude x11 引导再改下")
        got = self.watch(loops=3) + self.watch()  # 重挂也不再报
        self.assertEqual([x["msg"] for x in got], ["m1"])
        self.assertEqual((got[0]["handler"], got[0]["project"], got[0]["text"]), ("monitor", "MergeX11", "x11 引导再改下"))
        self.assertEqual(got[0]["open_tasks"][0]["session"], "sess-1")
        self.assertEqual(self.rows(refs=["m1"])[0]["status"], "handed")

    def test_handoff_without_event(self):
        """监听漏了这条消息，靠共用登记也能拿到"""
        self.tasks.beat()
        self.assertEqual(self.tasks.handoff("", ["m1"], "可以", quote=PROGRESS), "monitor")
        got = self.watch()
        self.assertEqual((got[0]["msg"], got[0]["handler"], got[0]["quote"]), ("m1", "monitor", PROGRESS))
        self.hear("m1", "可以")
        self.assertEqual(self.watch(), [])

    def test_output_failure_keeps_handoff(self):
        self.tasks.beat()
        self.tasks.handoff("", ["m1"], "可以")
        with self.assertRaises(BrokenPipeError):
            self.tasks.collect(mock.Mock(side_effect=BrokenPipeError))
        self.assertEqual([x["msg"] for x in self.watch()], ["m1"])

    def test_gateway_working(self):
        svc = self.service(enabled=True)
        self.hear("m1", "@Claude [图片消息](mediaId=abc) 注意：如需下载 x11 引导错位")
        self.assertEqual(self.watch(wait=60) if svc._claims_join() is None else None, [])  # 网关还在判断，先不下结论
        self.say(svc, "m1", "x11 修一下引导")
        self.assertTrue(_wait(lambda: self.tasks.records("m1")))
        got = self.watch(wait=60, loops=2)
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["handler"], got[0]["recorded"], got[0]["project"], got[0]["media"]), ("gateway", True, "MergeX11", ["图片"]))
        self.assertIn("x11 引导错位", got[0]["text"])
        self.assertEqual(self.tasks.add(["j1"], "MergeX11", "s")["status"], "queued")
        self.assertTrue(_wait(lambda: svc._slot_busy(self.x11)))
        self.finish()
        self.assertTrue(_wait(lambda: not self.rows(owner="gateway", status="open")))
        got = self.watch(loops=2)
        self.assertEqual([(x["gateway_done"], x["result"], x["next"]["refs"]) for x in got], [("MergeX11", "done", ["j1"])])

    def test_control_and_noise(self):
        self.hear("a", "@Claude 允许 ap-0000aa")
        self.hear("b", "@Claude 选 jc-0000bb 出整包")
        self.hear("c", "/status")
        self.hear("d", "收到", sender="Claude")
        self.hear("e", "📌 **进度**\n\n做完了")
        self.hear("f", "同意")
        svc = self.service(enabled=True)
        svc._claims_join()
        got = {x["msg"]: x for x in self.watch() + self.watch()}
        self.assertEqual({k: (v["handler"], v["kind"]) for k, v in got.items()},
                         {"a": ("gateway", "approval"), "c": ("gateway", "command"), "f": ("gateway", "approval")})

    def test_old_gateway(self):
        self.hear("m1", f"x11 继续\n[引用] Claude: {PROGRESS}", quoted_sender="Claude", backfill=True)
        got = self.watch(wait=60, host=mock.Mock(call=lambda _p: {"running": True}))  # 不会登记的旧版：不用干等
        self.assertEqual((got[0]["handler"], got[0]["recorded"], got[0]["project"], got[0]["text"]), ("gateway", False, "MergeX11", "x11 继续"))
        self.assertIn("旧版", got[0]["note"])
        self.assertIn("引导修好了", got[0]["quote"])
        self.assertTrue(got[0]["late"]["confirm_first"])

    def test_gateway_off_all_goes_to_monitor(self):
        """用户关掉网关：群里他说的每一句都归监控会话，贴一次 OK；以后再打开，网关补读到也不重做"""
        self.gateway(False)
        self.hear("a", "@Claude x11 引导再改下")
        self.hear("b", "允许 ap-0000aa")
        self.hear("c", "/restart")
        self.hear("d", "收到", sender="Claude")
        self.hear("e", "📌 **进度**\n\n做完了")
        acks = []
        react = lambda mid: acks.append(mid) or (True, "")  # noqa: E731
        got = self.watch(loops=2, react=react) + self.watch(react=react)
        self.assertEqual([(x["msg"], x["handler"], x.get("kind"), x["project"]) for x in got],
                         [("a", "monitor", None, "MergeX11"), ("b", "monitor", "approval", ""), ("c", "monitor", "command", "")])
        self.assertTrue(_wait(lambda: len(acks) == 3))
        svc = self.service(enabled=True)
        with mock.patch.object(svc, "_handle_command") as cmd:
            for mid, text in (("a", "x11 引导再改下"), ("c", "/restart")):
                self.say(svc, mid, text)
            cmd.assert_not_called()
        svc._react_async(lambda mid, _e: react(mid), "a", "OK")
        time.sleep(0.2)
        self.assertEqual((self.ex.sessions, sorted(acks)), ([], ["a", "b", "c"]))

    def test_ack_failure_retries_then_forgets(self):
        n = []
        bad = lambda: n.append(1) or (False, "网络波动")  # noqa: E731
        self.assertEqual(self.tasks.ack("m", bad, retry_after=0), "网络波动")
        self.assertEqual(len(n), 2)
        self.assertEqual(self.tasks.ack("m", lambda: (True, "")), "")
        self.assertEqual(self.tasks.ack("m", bad), "")  # 贴上了就不再贴
        self.assertEqual(len(n), 2)

    def test_ack_waits_out_a_network_drop(self):
        """断线一分钟左右也能贴上：隔 2、6、18、54 秒各试一次"""
        n, waits = [], []
        react = lambda: n.append(1) or (len(n) == 5, "网络波动")  # noqa: E731
        with mock.patch("gateway.claims.time.sleep", waits.append):
            self.assertEqual(self.tasks.ack("m", react, attempts=5), "")
        self.assertEqual(waits, [2, 6, 18, 54])

    def test_gateway_down_waits_then_monitor(self):
        """开着但没在跑：多半在重启，先等；一直没回来才归监控会话"""
        self.hear("a", "x11 引导再改下")
        self.assertEqual(self.watch(loops=2), [])
        with mock.patch.object(triage.GatewayState, "DOWN_SEC", 0):
            self.assertEqual([(x["msg"], x["handler"]) for x in self.watch(loops=2)], [("a", "monitor")])

    def test_gateway_switched_off_midway(self):
        svc = self.service(enabled=True)
        self.say(svc, "m1", "x11 修一下引导")
        self.assertTrue(_wait(lambda: svc._slot_busy(self.x11) and svc.store.get_kv("inflight")))
        svc.stop()
        self.assertEqual(self.watch(), [])  # 开关还开着：在重启，起来后自己续接
        self.gateway(False)
        got = self.watch(loops=2) + self.watch()
        self.assertEqual([(x["gateway_stopped"], x["refs"], x["text"]) for x in got], [("MergeX11", ["m1"], "x11 修一下引导")])
        svc2 = self.service(enabled=True)
        svc2._resume_inflight()  # 监控会话已经接走，不能再续接一遍
        time.sleep(0.2)
        self.assertEqual(self.ex.sessions, [])
        self.assertFalse(self.told("自动续接"))

    def test_decision_while_gateway_off(self):
        self.gateway(False)
        host = mock.Mock()
        host.call.return_value = {"ok": True, "sent_count": 1}
        r = triage.ask_decision(self.dir, "出包吗", "背景", ["出", "不出"], host=host)
        other = triage.ask_decision(self.dir, "合并吗", "", ["合", "不合"], host=host, owner="local_x")
        self.assertTrue(r["ok"] and other["ok"])
        path, body = host.call.call_args_list[0][0]
        self.assertEqual(path, "/api/gateway/send")
        self.assertIn("dtmd://", body["markdown"])
        svc = self.service(enabled=True)
        svc._scan_decisions()
        self.assertEqual(self.ob.sent, [])  # 已经直接发过，网关打开后不重发
        self.gateway(False)
        self.hear("a", f"@Claude 选 {r['id']} 出")
        self.hear("b", f"选 {r['id']} 不出")
        self.hear("c", f"{other['id']} 2")
        out = []
        with mock.patch.object(triage, "new_answers", side_effect=lambda *a, f=triage.new_answers: out.extend(f(*a)) or []):
            got = self.watch(loops=2)
        self.assertEqual([(x["decision"], x["choice"]) for x in out], [(r["id"], "出")])
        self.assertEqual([(x["msg"], x["kind"], x["decision"]) for x in got], [("b", "decision", r["id"])])
        self.assertEqual(triage.wait_answer(self.dir, other["id"], "local_x", timeout=1)["choice"], "不合")

    def test_wait_answer_without_watch(self):
        self.gateway(False)
        host = mock.Mock(call=mock.Mock(return_value={"ok": True, "sent_count": 1}))
        r = triage.ask_decision(self.dir, "合并吗", "", ["合", "不合"], host=host, owner="local_x")
        self.hear("a", f"选 {r['id']} 合", sender="小王")
        t = triage.Triage(self.dir, ai_call=lambda _p: "", registry=ProjectRegistry([self.src]))
        self.assertFalse(triage.wait_answer(self.dir, r["id"], "local_x", timeout=0.1, interval=0, t=t)["ok"])  # 别人说的不算
        self.hear("b", f"选 {r['id']} 合")
        self.assertEqual(triage.wait_answer(self.dir, r["id"], "local_x", timeout=1, t=t)["choice"], "合")

    def test_decision_send_failure_is_withdrawn(self):
        self.gateway(False)
        r = triage.ask_decision(self.dir, "出包吗", "", ["出", "不出"], host=mock.Mock(call=mock.Mock(return_value={"ok": False, "msg": "没配置"})))
        self.assertIn("没配置", r["msg"])
        self.assertEqual(triage.decision.rows(triage.decision_dir(self.dir)), [])


class RestartTest(Base):
    AT = "2026-12-29 20:00:10"

    def log(self, *lines):
        return "\n".join(f"[{self.AT}] {x}" for x in lines)

    def verdict(self, *lines, build=True, late=5):
        at = time.mktime(time.strptime(self.AT, "%Y-%m-%d %H:%M:%S"))
        return restart.verdict(self.log(*lines), build=build, since=at, boot=at + late)

    def test_verdict(self):
        self.assertEqual(self.verdict("开始 build"), (None, ""))
        self.assertEqual(self.verdict("build 完成并通过校验", "已替换（旧包备份在 x）", "运行中 OK（后台 pid=1）"), (True, ""))
        self.assertEqual(self.verdict("运行中 OK", build=False), (True, ""))
        for lines, late, why in ((("build 完成并通过校验", "运行中 OK"), 5, "没换上新版"), (("已替换", "运行中 OK"), -60, "旧进程"),
                                 (("已替换", "⚠ 8787 上的后台不是新启动的进程", "运行中 OK"), 5, "旧进程"), (("已替换", "启动失败，回滚旧包"), 5, "换回旧版"),
                                 (("build 失败，见 x；不重启",), 5, "打包失败")):
            done, got = self.verdict(*lines, late=late)
            self.assertIs(done, False, lines)
            self.assertIn(why, got)
        denied = "/bin/bash: /x/rebuild.sh: Operation not permitted\n[脚本结束] 126"
        self.assertIn("Operation not permitted", restart.verdict(denied, build=True, since=0)[1])

    def pending(self, svc, text, ago=60):
        svc.store.set_kv("restart_pending", {"ts": time.time() - ago, "build": "build", "reply_to": ""})
        with open(os.path.join(svc.data_dir, "restart.log"), "w", encoding="utf-8") as f:
            f.write(text)

    def test_gateway_back_without_new_version_is_not_done(self):
        """2026-12-29 误报：脚本断在换包之前，网关由自启服务拉起来就报了「重启完成」"""
        svc = self.service()
        self.pending(svc, "[2026-12-29 19:29:57] build 完成并通过校验")
        self.assertTrue(svc._report_restart_done())
        self.assertEqual(self.ob.sent, [])
        os.utime(os.path.join(svc.data_dir, "restart.log"), (time.time() - 9999,) * 2)
        svc.store.set_kv("restart_pending", {"ts": time.time() - 1200, "build": "build"})
        self.assertFalse(svc._report_restart_done())
        self.assertTrue(self.told("重启没成功") and self.told("build 完成并通过校验"))
        self.assertFalse(self.told("已重启完成"))
        self.assertFalse(svc.store.get_kv("restart_pending"))

    def test_done_reported_once(self):
        svc = self.service()
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(restart.BOOT - 1))
        self.pending(svc, f"[{now}] 已替换\n[{now}] 运行中 OK")
        self.assertFalse(svc._report_restart_done())
        self.assertFalse(svc._report_restart_done())
        self.assertEqual([x["title"] for x in self.ob.sent], ["重启完成"])

    @unittest.skipIf(os.name == "nt", "只支持 macOS")
    def test_command_reports_script_failure(self):
        svc = self.service()
        script = os.path.join(self.dir, "s.sh")
        with open(script, "w") as f:
            f.write("echo 'cannot read: Operation not permitted'; exit 126\n")
        svc.update_config({"restart_script": script})
        with mock.patch("sys.platform", "darwin"), mock.patch.object(restart.subprocess, "run", return_value=mock.Mock(returncode=5)):  # launchd 用不了就退回子进程
            self.say(svc, "m1", "/restart")
        self.assertTrue(_wait(lambda: self.told("Operation not permitted"), 8))
        self.assertFalse(svc.store.get_kv("restart_pending"))

    @unittest.skipIf(os.name == "nt", "只支持 macOS")
    def test_launchd_job_never_reruns(self):
        with mock.patch.object(restart.subprocess, "run", return_value=mock.Mock(returncode=0)) as run, mock.patch.object(restart.subprocess, "Popen") as child, \
                mock.patch.dict(os.environ, {"SOME_TOKEN": "x"}):
            self.assertEqual(restart.launch(["/bin/bash", "/x/s.sh", "1"], os.path.join(self.dir, "r.log"), self.dir), "launchd")
        child.assert_not_called()
        self.assertEqual([c[0][0][1] for c in run.call_args_list], ["bootout", "bootstrap"])
        with open(os.path.join(self.dir, "restart.plist"), "rb") as f:
            p = plistlib.load(f)
        self.assertEqual((p["ProgramArguments"][0], p["ProgramArguments"][-3:]), (sys.executable, ["/bin/bash", "/x/s.sh", "1"]))
        self.assertNotIn("KeepAlive", p)
        self.assertNotIn("SOME_TOKEN", p["EnvironmentVariables"])


if __name__ == "__main__":
    unittest.main()
