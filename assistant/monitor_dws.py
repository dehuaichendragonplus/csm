#!/usr/bin/env python3
"""钉钉项目需求监控（dws 实时消息订阅版）

用钉钉官方 dws 的个人事件订阅拿到每一条完整消息：
  dws event +listen-im --kind all-group / all-direct / at-me  （NDJSON）
不再依赖钉钉主窗口，也不会漏掉连发的消息、不截断。
判定规则、忽略名单、关键词沿用 monitor.py 与 config.json。
"""
import json
import os
import queue
import signal
import sys
import subprocess
import threading
import time
from datetime import datetime

import monitor as base  # 复用 classify / notify / append_req / load_config

HERE = base.HERE
LOG_DIR = os.path.join(HERE, "logs")
MSG_LOG = os.path.join(LOG_DIR, "messages.log")
SEEN_FILE = os.path.join(LOG_DIR, "seen_ids.json")
EVENTS_FILE = os.path.join(LOG_DIR, "events.jsonl")  # 供监控后台读取的结构化消息
KINDS = ["all-group", "all-direct", "at-me"]
RESTART_BACKOFF = [60, 120, 300, 600]  # 订阅进程退出后的重启间隔（秒），避免触发 dws 订阅保护

events = queue.Queue()
conv_names = {}
conv_lock = threading.Lock()
last_conv_refresh = 0.0
me_name = ""
procs = []


def log(msg):
    print(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}", flush=True)


def refresh_conversations(force=False):
    """拉取会话列表，建立 openConversationId -> 会话名 映射（最多 10 分钟一次）"""
    global last_conv_refresh
    if not force and time.time() - last_conv_refresh < 600:
        return
    last_conv_refresh = time.time()
    p = subprocess.run(["dws", "chat", "+chat-list", "--types", "group,p2p", "--page-all",
                        "--page-size", "100", "--page-limit", "50", "-f", "json"],
                       capture_output=True, text=True, timeout=180)
    try:
        chats = json.loads(p.stdout).get("chats", [])
    except Exception:
        log(f"会话列表读取失败: {p.stderr.strip()[:200]}")
        return
    with conv_lock:
        for c in chats:
            if c.get("openConversationId"):
                conv_names[c["openConversationId"]] = c.get("name") or ""
    log(f"会话映射已刷新：{len(conv_names)} 个会话")


def chat_name(cid, kind, sender):
    with conv_lock:
        n = conv_names.get(cid)
    if n is None and kind != "all-direct":
        refresh_conversations()
        with conv_lock:
            n = conv_names.get(cid)
    if kind == "all-direct":
        return n or sender or "单聊"
    return n or cid


def dashboard_alive():
    try:
        with open(os.path.join(HERE, "dashboard", "server.pid")) as f:
            os.kill(int(f.read().strip()), 0)
        return True
    except Exception:
        return False


def get_me():
    p = subprocess.run(["dws", "auth", "status", "-f", "json"], capture_output=True, text=True, timeout=60)
    try:
        return json.loads(p.stdout).get("user_name", "")
    except Exception:
        return ""


def listener(kind):
    """常驻一个 +listen-im 订阅；退出后退避重启"""
    fails = 0
    while True:
        log(f"启动订阅 {kind}")
        proc = subprocess.Popen(["dws", "event", "+listen-im", "--kind", kind, "-f", "ndjson"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        procs.append(proc)

        def pump_err():
            for line in proc.stderr:
                line = line.strip()
                if "[event] ready" in line:
                    log(f"订阅就绪 {kind}")
                elif any(k in line for k in ("error", "Error", "denied", "failed", "reconnect")):
                    log(f"[{kind}] {line[:300]}")
        threading.Thread(target=pump_err, daemon=True).start()

        got = False
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            got = True
            events.put((kind, ev))
        code = proc.wait()
        if proc in procs:
            procs.remove(proc)
        fails = 0 if got else fails + 1
        wait = RESTART_BACKOFF[min(fails, len(RESTART_BACKOFF) - 1)]
        log(f"订阅 {kind} 已退出(code={code})，{wait}s 后重启")
        time.sleep(wait)


def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def shutdown(signum, frame):
    log("收到停止信号，正在取消订阅…")
    for pr in list(procs):
        pr.terminate()  # SIGTERM：dws 会干净退出并取消本次订阅
    for pr in list(procs):
        try:
            pr.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pr.kill()
    log("已停止")
    sys.exit(0)


def main():
    global me_name
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    os.makedirs(LOG_DIR, exist_ok=True)
    cfg = base.load_config()
    me_name = get_me()
    my_names = [n for n in [me_name] + cfg["my_names"] if n]
    log(f"dws 监控启动，当前账号：{me_name or '未知'}")
    refresh_conversations(force=True)
    for k in KINDS:
        threading.Thread(target=listener, args=(k,), daemon=True).start()

    seen = load_seen()
    seen_set = set(seen)
    at_me_ids = set()
    pending = {}  # message_id -> (首次到达时间, kind, ev)；等 at-me 事件到齐再判定

    while True:
        try:
            kind, ev = events.get(timeout=1)
            mid = ev.get("message_id") or ev.get("event_id")
            if kind == "at-me":
                at_me_ids.add(mid)
                if mid not in pending and mid not in seen_set:
                    pending[mid] = (time.time(), kind, ev)
            elif mid not in seen_set and mid not in pending:
                pending[mid] = (time.time(), kind, ev)
            elif mid in pending and pending[mid][1] == "at-me":
                pending[mid] = (pending[mid][0], kind, ev)  # 用带会话类型的那份
        except queue.Empty:
            pass

        now = time.time()
        for mid in [m for m, (t, _, _) in pending.items() if now - t >= 2]:
            _, kind, ev = pending.pop(mid)
            seen.append(mid)
            seen_set.add(mid)
            sender = ev.get("sender") or ""
            text = (ev.get("content") or "").strip()
            for fm in ev.get("forward_messages") or []:
                text += f"\n[转发] {fm.get('sender') or ''}: {fm.get('content') or ''}"
            if ev.get("quoted_message"):
                q = ev["quoted_message"]
                text += f"\n[引用] {q.get('sender') or ''}: {q.get('content') or ''}"
            is_direct = kind == "all-direct"
            chat = chat_name(ev.get("conversation_id", ""), kind, sender)
            mentioned = mid in at_me_ids
            if mentioned and not any(f"@{n}" in text for n in my_names) and my_names:
                text = f"@{my_names[0]} " + text  # 让 classify 识别「被@」
            # classify 用「无发送者前缀」识别单聊，这里按会话类型传参
            ok, reason = base.classify(chat, "" if is_direct else sender, text, 1, cfg, my_names)
            if is_direct and sender and any(s in sender for s in cfg["ignore_senders"]):
                ok, reason = False, "忽略发送者"
            if is_direct and sender and sender in my_names:
                ok, reason = False, "自己发的"
            flat = text.replace("\n", " ⏎ ")
            rec = {"t": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "create_time": ev.get("create_time"),
                   "message_id": mid, "conversation_id": ev.get("conversation_id"), "kind": kind,
                   "chat": chat, "sender": sender, "sender_odid": ev.get("sender_open_dingtalk_id") or "",
                   "quoted_sender": (ev.get("quoted_message") or {}).get("sender") or "",
                   "content": text, "mentioned": mentioned,
                   "is_req": ok, "reason": reason}
            with open(EVENTS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            with open(MSG_LOG, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%F %T}\t{'需求' if ok else '-'}\t{chat}\t{sender}\t{flat}\t{reason}\n")
            if ok:
                log(f"★ 需求 [{chat}] {sender}: {flat[:120]}  ({reason})")
                if not dashboard_alive():  # 后台在跑时由它在 AI 研判后通知，避免重复和误报
                    base.notify(chat, sender, flat, reason)
                base.append_req(chat, sender, flat, reason)
            if len(seen) > 5000:
                seen = seen[-3000:]
                seen_set = set(seen)
            with open(SEEN_FILE, "w", encoding="utf-8") as f:
                json.dump(seen, f)


if __name__ == "__main__":
    main()
