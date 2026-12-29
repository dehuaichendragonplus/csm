"""钉钉监听：同一时间只有一个实例订阅、订阅丢了能发现并重建、断档能补收且不重复。

2026-12-29 事故：App 和自启服务各起一个监听，同一账号的同一事件在服务端只有一份订阅，
自启服务那份退出时把它取消了，留下的监听进程活着却再也收不到消息。
这里用假的 dws 重现服务端的这个特性，全程不碰真的 dws 和正在运行的助手。
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import monitor_dws as m  # noqa: E402

FAKE_DWS = r'''#!@PY@
import fcntl, json, os, signal, sys, time
D = os.environ["FAKE_DWS"]; a = sys.argv[1:]
KEYS = {"all-group": "user_im_message_receive_group_all", "all-direct": "user_im_message_receive_o2o_all", "at-me": "user_im_message_receive_at"}
def edit(fn):
    with open(D + "/lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try: subs = json.load(open(D + "/subs.json"))
        except OSError: subs = []
        out = fn(subs)
        json.dump(subs, open(D + "/subs.json", "w"))
        return out
def act(s):
    with open(D + "/actions.log", "a") as f: f.write(s + "\n")
def rows():
    try: return [json.loads(x) for x in open(D + "/history.jsonl", encoding="utf-8")]
    except OSError: return []
if a[:2] == ["event", "+listen-im"]:
    kind = a[a.index("--kind") + 1]; key = KEYS[kind]
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))  # 只记一下：在处理函数里拿锁，打断的正好是持锁的 edit 就会锁死自己
    def bye():
        time.sleep(float(os.environ.get("FAKE_SLOW") or 0))
        edit(lambda s: s.remove(key) if key in s else None); act("cancel " + kind); os._exit(0)
    edit(lambda s: None if key in s else s.append(key)); act("subscribe " + kind)
    n = len(rows())
    print("[event] ready event_key=" + key, file=sys.stderr, flush=True)
    while True:
        if stop and not os.environ.get("FAKE_HANG"): bye()
        time.sleep(0.05); all_ = rows(); on = edit(lambda s: key in s)
        for r in all_[n:]:
            hit = r["singleChat"] if kind == "all-direct" else not r["singleChat"] and (kind == "all-group" or "@陈小明" in r["content"])
            if on and hit:
                print(json.dumps({"message_id": r["openMessageId"], "conversation_id": r["openConversationId"], "create_time": r["createTime"],
                                  "sender": r["sender"], "content": r["content"]}, ensure_ascii=False), flush=True)
        n = len(all_)
elif a[:2] == ["event", "status"]:
    act("status"); s = edit(lambda s: list(s))
    print(json.dumps({"identity": {}, "bus": {}, "subscriptions": [{"event_key": k, "status": "active"} for k in s]}))
elif a[:3] == ["chat", "message", "list-all"]:
    act("list-all")
    if os.path.exists(D + "/history_down"): print('{"error":{"message":"network"}}'); sys.exit(5)
    start = a[a.index("--start") + 1]
    ms = [r for r in rows() if r["createTime"] >= start]
    print(json.dumps({"success": True, "result": {"hasMore": False, "conversationMessagesList": [{"messages": ms}]}}, ensure_ascii=False))
elif a[:2] == ["auth", "status"]: print('{"user_name": "陈小明", "authenticated": true}')
else: print("{}")
'''

DRIVER = r'''
import sys
sys.path.insert(0, @ROOT@)
import monitor_dws as m
m._dws_bin = @FAKE@
m.platform_compat.emit_notification = lambda *a, **k: open(@NOTE@, "a").write(str(a[1]) + "\n")
m.RESTART_BACKOFF = [1, 1]
for k, v in dict(CHECK_FIRST=@CHECK@, CHECK_EVERY=@CHECK@, READY_SETTLE=0.3, READY_WAIT=6, FILL_RETRY=[1, 1], LOCK_POLL=0.2, REDO_WAIT=0.2, STOP_WAIT=3, SETTLED=0.5).items():
    setattr(m, k, v)
m.main()
'''


def stamp(ago=0):
    return (datetime.now() - timedelta(seconds=ago)).strftime("%Y-%m-%d %H:%M:%S")


@unittest.skipIf(os.name == "nt", "假 dws 用到 fcntl 和 POSIX 信号")
class ListenerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.data, self.fake = os.path.join(tmp.name, "data"), os.path.join(tmp.name, "fake")
        os.makedirs(os.path.join(self.data, "logs"))
        os.makedirs(self.fake)
        self.exe = os.path.join(tmp.name, "dws")
        with open(self.exe, "w", encoding="utf-8") as f:
            f.write(FAKE_DWS.replace("@PY@", sys.executable))
        os.chmod(self.exe, 0o755)
        self.procs = []
        self.addCleanup(self.stop_all)

    def start(self, check=600, **env):
        code = DRIVER
        for k, v in {"@ROOT@": repr(ROOT), "@FAKE@": repr(self.exe), "@NOTE@": repr(self.fake + "/notes"), "@CHECK@": str(check)}.items():
            code = code.replace(k, v)
        p = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "CSM_ASSISTANT_DATA": self.data, "FAKE_DWS": self.fake, **env},
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        self.procs.append(p)
        return p

    def stop_all(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
                p.communicate()

    def read(self, path):
        try:
            with open(path, encoding="utf-8") as f:
                return f.read().splitlines()
        except OSError:
            return []

    def set_subs(self, keys):
        """和假 dws 用同一把锁，不然它读完还没写回时改的会被盖掉"""
        import fcntl
        with open(self.fake + "/lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            with open(self.fake + "/subs.json", "w") as f:
                json.dump(keys, f)

    def actions(self, prefix=""):
        return [x for x in self.read(self.fake + "/actions.log") if x.startswith(prefix)]

    def subs(self):
        try:
            return json.loads("".join(self.read(self.fake + "/subs.json")) or "[]")
        except ValueError:  # 正好写到一半
            return []

    def events(self):
        return [json.loads(x) for x in self.read(os.path.join(self.data, "logs", "events.jsonl"))]

    def got(self):
        return [e["message_id"] for e in self.events()]

    def until(self, cond, what, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return
            time.sleep(0.05)
        self.fail(f"等不到：{what}\n动作 {self.actions()}\n订阅 {self.subs()}\n收到 {self.got()}\n状态 {m.read_state(self.data)}")

    def send(self, mid, content="改个需求", ago=0, direct=False, sender="小王", **kw):
        with open(self.fake + "/history.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"openMessageId": mid, "openConversationId": "c1", "createTime": stamp(ago), "sender": sender, "content": content,
                                "singleChat": direct, **kw}, ensure_ascii=False) + "\n")

    def log_event(self, mid, ago):
        with open(os.path.join(self.data, "logs", "events.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": stamp(ago), "create_time": stamp(ago), "message_id": mid, "conversation_id": "c1", "kind": "all-group",
                                "chat": "核心群", "sender": "小王", "content": "旧消息"}, ensure_ascii=False) + "\n")

    def ready(self):
        self.until(lambda: len(self.subs()) == 3, "三路订阅")

    # ---------- 单实例 ----------
    def test_second_instance_never_touches_the_subscription(self):
        """事故重现：后起的那个退出后，先起的仍要收得到消息"""
        self.start()
        self.ready()
        second = self.start()
        time.sleep(1.5)
        self.assertEqual(len(self.actions("subscribe")), 3)
        second.terminate()
        second.communicate(timeout=15)
        self.assertEqual((self.actions("cancel"), len(self.subs())), ([], 3))
        self.assertEqual(self.read(os.path.join(self.data, "logs", "monitor.pid")), [str(self.procs[0].pid)])
        self.send("after")
        self.until(lambda: "after" in self.got(), "后起的退出后仍能收到消息")

    def test_standby_takes_over_and_fills_the_gap(self):
        first = self.start()
        self.ready()
        self.send("a")
        self.until(lambda: "a" in self.got(), "第一条")
        second = self.start()
        time.sleep(0.5)
        first.terminate()
        first.communicate(timeout=20)
        self.send("gap")
        self.until(lambda: "gap" in self.got() and len(self.subs()) == 3, "接手并补收")
        self.assertEqual(self.read(os.path.join(self.data, "logs", "monitor.pid")), [str(second.pid)])

    def test_waits_for_slow_cancel_of_killed_instance(self):
        """App 只等 2.5 秒就强杀监听，它的 dws 子进程可能还在取消订阅：等它们退完再订阅，否则新订阅会被晚到的取消带走"""
        first = self.start(FAKE_SLOW="2")
        self.ready()
        self.start()
        os.killpg(first.pid, signal.SIGTERM)
        time.sleep(0.5)
        os.killpg(first.pid, signal.SIGKILL)
        self.until(lambda: len(self.actions("subscribe")) == 6, "新实例订阅")
        time.sleep(2.5)
        acts = [x.split()[0] for x in self.actions() if x.startswith(("sub", "can"))]
        self.assertEqual(acts, ["subscribe"] * 3 + ["cancel"] * 3 + ["subscribe"] * 3)
        self.assertEqual(len(self.subs()), 3)

    # ---------- 自检 ----------
    def test_lost_subscription_is_rebuilt_and_filled(self):
        """进程都活着，服务端订阅没了：自检发现、只重建缺的那路、把漏的补回来"""
        self.start(check=1.5)
        self.ready()
        self.until(lambda: m.read_state(self.data).get("last_ok"), "首次自检通过")
        self.set_subs([m.EVENT_KEYS["all-direct"], m.EVENT_KEYS["at-me"]])
        self.send("lost", "订阅没了时说的")
        self.until(lambda: "lost" in self.got() and len(self.subs()) == 3, "重建并补收")
        row = next(e for e in self.events() if e["message_id"] == "lost")
        self.assertTrue(row["backfill"])
        self.assertEqual(self.actions("subscribe")[3:], ["subscribe all-group"])
        self.until(lambda: m.read_state(self.data).get("missing") == [], "状态恢复")
        self.assertTrue([x for x in self.read(os.path.join(self.data, "logs", "monitor.log")) if "订阅丢失：群消息" in x])

    def test_hung_process_is_replaced(self):
        """旧进程卡住、请它退也不退：强制结束，不然这一路永远重建不了"""
        self.start(check=1.5, FAKE_HANG="1")
        self.ready()
        self.until(lambda: m.read_state(self.data).get("last_ok"), "首次自检通过")
        kids = m.read_state(self.data)["children"]
        self.addCleanup(lambda: [os.kill(p, signal.SIGKILL) for p in kids + m.read_state(self.data)["children"] if m.our_listener(p)])
        self.set_subs([m.EVENT_KEYS["all-direct"], m.EVENT_KEYS["at-me"]])
        self.until(lambda: len(self.subs()) == 3, "换掉卡住的进程")
        self.assertEqual(self.actions("subscribe")[3:], ["subscribe all-group"])

    # ---------- 补收 ----------
    def test_fill_after_restart_without_duplicates(self):
        self.log_event("old", 3600)
        self.send("old", ago=3600)
        self.send("miss2", "@陈小明 看一下配置", ago=60)
        self.send("miss1", "第一条", ago=120)
        self.send("dm", "单聊的需求", ago=30, direct=True, quotedMessage={"sender": "陈小明", "content": "原话"})
        self.start()
        self.until(lambda: len(self.got()) >= 4, "补收三条")
        self.send("live")
        self.until(lambda: "live" in self.got(), "实时")
        time.sleep(2.5)
        self.assertEqual(self.got(), ["old", "miss1", "miss2", "dm", "live"])  # 按时间补，各一条
        by = {e["message_id"]: e for e in self.events()}
        self.assertEqual((by["miss2"]["mentioned"], by["dm"]["kind"], by["miss1"]["kind"]), (True, "all-direct", "all-group"))
        self.assertIn("[引用] 陈小明: 原话", by["dm"]["content"])
        self.assertTrue(by["miss1"]["backfill"])
        self.assertNotIn("backfill", by["live"])
        self.assertEqual(len([x for x in self.read(self.fake + "/notes") if "补收" in x]), 1)  # 合成一条通知
        self.assertIsNone(m.read_state(self.data).get("gap"))

    def test_fresh_install_does_not_pull_history(self):
        self.send("ancient", ago=600)
        self.start()
        self.ready()
        time.sleep(1.5)
        self.assertEqual((self.got(), self.actions("list-all")), ([], []))

    def test_failed_fill_is_retried_even_across_restart(self):
        self.log_event("old", 900)
        self.send("miss", ago=600)
        open(self.fake + "/history_down", "w").close()
        p = self.start()
        self.until(lambda: self.actions("list-all"), "尝试补收")
        self.send("live")
        self.until(lambda: "live" in self.got(), "补收失败不影响实时消息")
        p.terminate()
        p.communicate(timeout=20)
        os.remove(self.fake + "/history_down")
        self.start()
        self.until(lambda: "miss" in self.got(), "重启后仍记得那段空档")


class StatusTest(unittest.TestCase):
    def check(self, out, code=0):
        with mock.patch.object(m.platform_compat, "run_utf8", return_value=subprocess.CompletedProcess([], code, out, "")):
            return m.missing_kinds()

    def test_reads_what_the_server_still_has(self):
        full = [{"event_key": k, "status": "active"} for k in m.EVENT_KEYS.values()]
        card = {"event_key": "user_card_action_triggered", "status": "active"}
        self.assertEqual(self.check(json.dumps({"identity": {}, "subscriptions": full + [card]})), [])
        # 事故当时：只剩卡片回调，本地 consumer 都还在
        live = {"live": {"consumers": [{"event_types": [k]} for k in m.EVENT_KEYS.values()]}}
        self.assertEqual(self.check(json.dumps({"identity": {}, "bus": live, "subscriptions": [card]})), m.KINDS)
        self.assertEqual(self.check(json.dumps({"identity": {}, "subscriptions": None})), m.KINDS)
        live["live"]["consumers"].pop()
        self.assertEqual(self.check(json.dumps({"identity": {}, "bus": live, "subscriptions": full})), ["at-me"])

    def test_unknown_is_not_lost(self):
        """查询本身失败时不能当成订阅丢了去重建"""
        self.assertIsNone(self.check('{"error": {"message": "connection refused"}}', 5))
        self.assertIsNone(self.check("不是 JSON"))
        with mock.patch.object(m.platform_compat, "run_utf8", side_effect=subprocess.TimeoutExpired("dws", 30)):
            self.assertIsNone(m.missing_kinds())


class PanelTest(unittest.TestCase):
    def test_panel_shows_lost_subscription(self):
        """面板的健康检查也不能只看进程号"""
        import health
        ok = {"level": "ok", "detail": ""}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(health, "DATA_DIR", d), \
                mock.patch.multiple(health, _check_dws_auth=lambda: ok, _check_jira=lambda *a: ok, _check_claude_cli=lambda: ok):
            os.makedirs(os.path.join(d, "logs"))
            for missing, level in (([], "ok"), (["all-group"], "error")):
                with open(os.path.join(d, "logs", m.STATE_NAME), "w") as f:
                    json.dump({"missing": missing}, f)
                health.run_checks(lambda: True, {}, "", None, [])
                row = next(c for c in health.payload()["checks"] if c["key"] == "monitor")
                self.assertEqual(row["level"], level)
        self.assertIn("群消息", row["detail"])


class LogTest(unittest.TestCase):
    def test_no_token_in_log(self):
        with mock.patch("builtins.print") as p:
            m.log('失败 {"access_token": "abc123"} https://x/?ticket=qwe&a=1')
        self.assertNotRegex(p.call_args[0][0], "abc123|qwe")
        self.assertIn("a=1", p.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
