#!/usr/bin/env python3
"""钉钉项目需求监控（dws 实时消息订阅版，跨平台纯标准库）。

用钉钉官方 dws 的个人事件订阅拿到每一条完整消息：
  dws event +listen-im --kind all-group / all-direct / at-me  （NDJSON）
所有配置、日志与事件均落在 CSM_ASSISTANT_DATA 下，与安装目录完全隔离。
"""
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DASHBOARD_DIR = os.path.join(HERE, "dashboard")
if DASHBOARD_DIR not in sys.path:
    sys.path.insert(0, DASHBOARD_DIR)

import platform_compat

DATA_DIR = platform_compat.default_data_dir()
TEMPLATE_CFG = os.path.join(HERE, "templates", "config.default.json")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
LOG_DIR = os.path.join(DATA_DIR, "logs")
MSG_LOG = os.path.join(LOG_DIR, "messages.log")
SEEN_FILE = os.path.join(LOG_DIR, "seen_ids.json")
EVENTS_FILE = os.path.join(LOG_DIR, "events.jsonl")
REQ_MD = os.path.join(DATA_DIR, "需求记录.md")

KINDS = ["all-group", "all-direct", "at-me"]
RESTART_BACKOFF = [60, 120, 300, 600]

NOISE_PREVIEW = re.compile(r"^\[(动画表情|表情|语音|图片|文件|视频|链接|卡片|位置|撤回|红包)\]")
MEDIA_RE = re.compile(r"\[图片\s+mediaId=[^\]]+\]")
AT_RE = re.compile(r"@([^\s@]{1,20})")
URL_RE = re.compile(r"https?://\S+")

events = queue.Queue()
conv_names = {}
conv_lock = threading.Lock()
last_conv_refresh = 0.0
me_name = ""
procs = []
_dws_bin = None


def log(msg):
    print(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}", flush=True)


def dws_exe():
    global _dws_bin
    if not _dws_bin:
        _dws_bin = platform_compat.find_executable("dws") or "dws"
    return _dws_bin


def load_config():
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.isfile(CONFIG_FILE) and os.path.isfile(TEMPLATE_CFG):
        try:
            with open(TEMPLATE_CFG, encoding="utf-8") as src, open(CONFIG_FILE, "w", encoding="utf-8") as dst:
                dst.write(src.read())
        except OSError:
            pass
    default = {
        "interval_seconds": 20,
        "reopen_window": True,
        "my_names": [],
        "ignore_chats": [],
        "ignore_senders": [],
        "keywords": ["需求", "修改", "修复", "bug", "BUG", "配置", "活动", "关卡", "资源", "打包", "发版"],
        "strong_keywords": ["需求", "提需求", "紧急", "加急", "jira", "Jira", "deadline"],
    }
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            default.update(raw)
    except Exception:
        pass
    return default


def match_text(text):
    body = text.split("\n[转发]")[0].split("\n[引用]")[0]
    body = re.sub(r"\[图片\s+mediaId=[^\]]+\]", " ", body)
    return URL_RE.sub(" ", body)


def kw_in(k, text):
    if re.fullmatch(r"[A-Za-z]{1,4}", k):
        return re.search(r"(?<![A-Za-z0-9])" + re.escape(k) + r"(?![A-Za-z0-9])", text) is not None
    return k in text


def classify(chat, sender, text, unread, cfg, my_names):
    if any(k in chat for k in cfg.get("ignore_chats") or []):
        return False, "忽略会话"
    if sender and any(s == sender or s in sender for s in cfg.get("ignore_senders") or []):
        return False, "忽略发送者"
    if sender and sender in my_names:
        return False, "自己发的"
    if NOISE_PREVIEW.match(text):
        return False, "系统提示"
    mentioned = any(f"@{n}" in text for n in my_names)
    at_all = "@所有人" in text
    is_direct = not sender
    body = match_text(text)
    strong = [k for k in cfg.get("strong_keywords") or [] if kw_in(k, body)]
    hits = [k for k in cfg.get("keywords") or [] if kw_in(k, body)]
    if not body.strip() and not mentioned:
        return False, "仅图片/链接"
    at_others = [a for a in AT_RE.findall(body) if a not in my_names and a != "所有人"]
    if not is_direct and at_others and not mentioned and not at_all:
        return False, f"@他人({at_others[0]})"
    if at_all and not mentioned:
        if len(hits) + 2 * len(strong) >= 2:
            return True, f"@所有人 + 关键词:{','.join((strong + hits)[:4])}"
        return False, "@所有人 公告"
    if strong:
        return True, f"强关键词:{','.join(strong)}"
    if mentioned and my_names and (hits or len(text) > len(my_names[0]) + 6 or text.strip().endswith(tuple(f"@{n}" for n in my_names))):
        return True, "被@" + (f" + 关键词:{','.join(hits[:4])}" if hits else "")
    if is_direct and unread and hits:
        return True, f"单聊 + 关键词:{','.join(hits[:4])}"
    if len(hits) >= 2 and unread:
        return True, f"群聊多关键词:{','.join(hits[:4])}"
    return False, "未命中"


def notify(chat, sender, text, reason):
    short = text if len(text) <= 60 else text[:60] + "…"
    sub = f"{chat}" + (f" · {sender}" if sender else "")
    platform_compat.emit_notification("钉钉项目需求", f"{sub}：{short}", category="req")


def append_req(chat, sender, text, reason):
    os.makedirs(DATA_DIR, exist_ok=True)
    line = f"- **{datetime.now():%Y-%m-%d %H:%M}** [{chat}] {sender or '单聊'}：{text} （{reason}）\n"
    try:
        with open(REQ_MD, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def refresh_conversations(force=False):
    global last_conv_refresh
    if not force and time.time() - last_conv_refresh < 600:
        return
    last_conv_refresh = time.time()
    try:
        p = platform_compat.run_utf8(
            [dws_exe(), "chat", "+chat-list", "--types", "group,p2p", "--page-all",
             "--page-size", "100", "--page-limit", "50", "-f", "json"],
            timeout=180,
        )
        chats = json.loads(p.stdout or "{}").get("chats", [])
    except Exception as ex:
        log(f"会话列表读取失败: {str(ex)[:200]}")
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
        with open(os.path.join(LOG_DIR, "server.pid"), encoding="utf-8") as f:
            pid = int(f.read().strip())
        return platform_compat.is_process_alive(pid)
    except Exception:
        return False


def get_me():
    try:
        p = platform_compat.run_utf8([dws_exe(), "auth", "status", "-f", "json"], timeout=60)
        return json.loads(p.stdout or "{}").get("user_name", "")
    except Exception:
        return ""


def listener(kind):
    fails = 0
    while True:
        log(f"启动订阅 {kind}")
        try:
            proc = subprocess.Popen(
                platform_compat.wrap_cmd_for_windows([dws_exe(), "event", "+listen-im", "--kind", kind, "-f", "ndjson"]),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=platform_compat.build_utf8_env(),
                **platform_compat.popen_kwargs_new_group(),
            )
        except Exception as ex:
            log(f"启动订阅 {kind} 失败: {ex}")
            time.sleep(RESTART_BACKOFF[min(fails, len(RESTART_BACKOFF) - 1)])
            fails += 1
            continue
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
        platform_compat.terminate_process_tree(pr, timeout=5.0)
    log("已停止")
    sys.exit(0)


def claim_pid(force=False):
    """登记自己的进程号。重启时 App 和自启服务会各起一个监听，后起的改写了号又退出，
    留下失效的号，别处就以为监听停了（2026-12-29）；所以运行中发现登记的进程没了就换成自己。"""
    path = os.path.join(LOG_DIR, "monitor.pid")
    try:
        with open(path, encoding="utf-8") as f:
            ok = platform_compat.is_process_alive(int(f.read().strip()))
    except (OSError, ValueError):
        ok = False
    if force or not ok:
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        except OSError:
            pass


def main():
    global me_name
    signal.signal(signal.SIGTERM, shutdown)
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, shutdown)
    os.makedirs(LOG_DIR, exist_ok=True)
    claim_pid(force=True)
    cfg = load_config()
    me_name = get_me()
    my_names = [n for n in [me_name] + list(cfg.get("my_names") or []) if n]
    log(f"dws 监控启动，当前账号：{me_name or '未知'}")
    refresh_conversations(force=True)
    for k in KINDS:
        threading.Thread(target=listener, args=(k,), daemon=True).start()

    seen = load_seen()
    seen_set = set(seen)
    at_me_ids = set()
    pending = {}
    pid_checked = time.time()

    while True:
        if time.time() - pid_checked >= 5:
            pid_checked = time.time()
            claim_pid()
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
                pending[mid] = (pending[mid][0], kind, ev)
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
            if mentioned and my_names and not any(f"@{n}" in text for n in my_names):
                text = f"@{my_names[0]} " + text
            ok, reason = classify(chat, "" if is_direct else sender, text, 1, cfg, my_names)
            if is_direct and sender and any(s in sender for s in cfg.get("ignore_senders") or []):
                ok, reason = False, "忽略发送者"
            if is_direct and sender and sender in my_names:
                ok, reason = False, "自己发的"
            flat = text.replace("\n", " ⏎ ")
            rec = {
                "t": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "create_time": ev.get("create_time"),
                "message_id": mid,
                "conversation_id": ev.get("conversation_id"),
                "kind": kind,
                "chat": chat,
                "sender": sender,
                "sender_odid": ev.get("sender_open_dingtalk_id") or "",
                "quoted_sender": (ev.get("quoted_message") or {}).get("sender") or "",
                "content": text,
                "mentioned": mentioned,
                "is_req": ok,
                "reason": reason,
            }
            with open(EVENTS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            with open(MSG_LOG, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%F %T}\t{'需求' if ok else '-'}\t{chat}\t{sender}\t{flat}\t{reason}\n")
            if ok:
                log(f"★ 需求 [{chat}] {sender}: {flat[:120]}  ({reason})")
                if not dashboard_alive():
                    notify(chat, sender, flat, reason)
                append_req(chat, sender, flat, reason)
            if len(seen) > 5000:
                seen = seen[-3000:]
                seen_set = set(seen)
            with open(SEEN_FILE, "w", encoding="utf-8") as f:
                json.dump(seen, f)


if __name__ == "__main__":
    main()
