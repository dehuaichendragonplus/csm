#!/usr/bin/env python3
"""钉钉项目需求监控（dws 实时消息订阅版，跨平台纯标准库）。

用钉钉官方 dws 的个人事件订阅拿到每一条完整消息：
  dws event +listen-im --kind all-group / all-direct / at-me  （NDJSON）
所有配置、日志与事件均落在 CSM_ASSISTANT_DATA 下，与安装目录完全隔离。

同一账号的同一种事件在服务端只有一份订阅，谁退出谁就把它取消（2026-12-29 漏收事故），所以：
- 同一数据目录只有抢到 monitor.lock 的实例去订阅，其余待命，前一个退出后接手；
- 定期核对服务端是否还有三路订阅，缺了就重建那一路；
- 订阅断过的时段用历史消息补回来，补来的记录带 backfill 标记，按消息 ID 去重。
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
EVENT_KEYS = {"all-group": "user_im_message_receive_group_all", "all-direct": "user_im_message_receive_o2o_all",
              "at-me": "user_im_message_receive_at"}
KIND_NAMES = {"all-group": "群消息", "all-direct": "单聊", "at-me": "＠我"}
RESTART_BACKOFF = [60, 120, 300, 600]
LOCK_POLL = 2.0
STOP_WAIT = 15.0       # dws 退出前要联网取消订阅，实测单路要 5 秒以上，不能急着强杀
REDO_WAIT = 2.0        # 主动重建时不用等退避
CHECK_FIRST = 60       # 刚启动、刚重建后先核对一次，交接时出的问题都在这一分钟里
CHECK_EVERY = 300
CHECK_MAX = 1800       # 一直重建不好就放慢，免得触发 dws 的频率保护
SETTLED = 30           # 订阅就绪这么久以后服务端还查不到，才算丢了
READY_SETTLE = 3       # 三路都就绪后稍等再补收，和实时消息接上
READY_WAIT = 120       # 迟迟不能全部就绪时，先补一次再说
FILL_RETRY = [60, 300, 600, 1800]
FILL_MAX_SEC = 24 * 3600
FILL_OVERLAP = 120     # 两头多拉一点，靠消息 ID 去重
STATE_NAME = "listen_state.json"

NOISE_PREVIEW = re.compile(r"^\[(动画表情|表情|语音|图片|文件|视频|链接|卡片|位置|撤回|红包)\]")
MEDIA_RE = re.compile(r"\[图片\s+mediaId=[^\]]+\]")
AT_RE = re.compile(r"@([^\s@]{1,20})")
URL_RE = re.compile(r"https?://\S+")

events = queue.Queue()
conv_names = {}
conv_lock = threading.Lock()
last_conv_refresh = 0.0
me_name = ""
log_to_file = False                # 只有真正作为监听运行时才写文件，被别的模块导入时不写
procs = []
_dws_bin = None
_lock = None                       # 抢到的实例锁，进程活着就一直拿着
stopping = threading.Event()
guard = threading.RLock()          # 保护 procs / feeds / state；停止信号的处理也会用到，要可重入
feeds = {k: {"proc": None, "ready": 0.0, "redo": False} for k in KINDS}
state = {}
check = {"next": 0.0, "misses": 0}
fill = {"next": 0.0, "tried": 0.0, "fails": 0}
seen = []
seen_set = set()
at_me_ids = set()
pending = {}
last_event = 0.0
my_odid = ""
notice_convs = []                  # 「工作通知」会话：list-all 不返回它，要单独拉


MASK = r"\1***"
SECRET_RE = re.compile(r"(?i)((?:token|secret|ticket|password|authorization)\"?\s*[=:]\s*\"?)[^\s\",&]+")


def log(msg):
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {SECRET_RE.sub(MASK, str(msg))}"
    print(line, flush=True)
    if not log_to_file:
        return
    path = os.path.join(LOG_DIR, "monitor.log")  # 自启服务会丢掉标准输出，订阅出过什么事要留得下来
    try:
        if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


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


# ---------- 状态 ----------
def read_state(data_dir):
    """监听写下的自检结果，助手面板和 triage.py 用它判断订阅还在不在。"""
    try:
        with open(os.path.join(data_dir, "logs", STATE_NAME), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(**kw):
    with guard:
        state.update(kw)
        path = os.path.join(LOG_DIR, STATE_NAME)
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
            os.replace(path + ".tmp", path)
        except OSError as ex:
            log(f"监听状态写入失败: {ex}")


def names(kinds):
    return "、".join(KIND_NAMES.get(k, k) for k in kinds)


# ---------- 订阅 ----------
def listener(kind):
    fails = 0
    feed = feeds[kind]
    while not stopping.is_set():
        log(f"启动订阅 {kind}")
        try:
            with guard:
                if stopping.is_set():
                    return
                proc = subprocess.Popen(
                    platform_compat.wrap_cmd_for_windows([dws_exe(), "event", "+listen-im", "--kind", kind, "-f", "ndjson"]),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=platform_compat.build_utf8_env(),
                    **platform_compat.popen_kwargs_new_group(),
                )
                procs.append(proc)
                feed.update(proc=proc, ready=0.0)
                save_state(children=[p.pid for p in procs])
        except Exception as ex:
            log(f"启动订阅 {kind} 失败: {ex}")
            time.sleep(RESTART_BACKOFF[min(fails, len(RESTART_BACKOFF) - 1)])
            fails += 1
            continue

        def pump_err(proc=proc):
            for line in proc.stderr:
                line = line.strip()
                if "[event] ready" in line:
                    with guard:
                        if feed["proc"] is proc:
                            feed["ready"] = time.time()
                            check["next"] = min(check["next"], time.time() + CHECK_FIRST)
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
        with guard:
            if proc in procs:
                procs.remove(proc)
            redo = feed["redo"]
            feed.update(proc=None, ready=0.0, redo=False)
            save_state(children=[p.pid for p in procs])
        if stopping.is_set():
            return
        open_gap()
        fails = 0 if got or redo else fails + 1
        wait = REDO_WAIT if redo else RESTART_BACKOFF[min(fails, len(RESTART_BACKOFF) - 1)]
        log(f"订阅 {kind} 已退出(code={code})，{wait}s 后重启")
        time.sleep(wait)


def stop_procs(targets, timeout=None):
    """请 dws 正常退出，让它自己取消订阅。先一起发信号再一起等：逐个等的话，自己被强杀时后面几个还没收到信号。"""
    if platform_compat.is_windows():
        for pr in targets:
            platform_compat.terminate_process_tree(pr, timeout=5.0)
        return
    for pr in targets:
        try:
            os.killpg(pr.pid, signal.SIGTERM)
        except OSError:
            pass
    end = time.time() + (STOP_WAIT if timeout is None else timeout)
    while time.time() < end and any(platform_compat.is_process_alive(pr.pid) and pr.poll() is None for pr in targets):
        time.sleep(0.1)


def our_listener(pid):
    """这个进程号是不是监听起的 dws 订阅（防止进程号被别的程序重用）。"""
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(int(pid))], capture_output=True, text=True, timeout=10).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return "+listen-im" in out


def clear_leftovers(children, timeout=20.0):
    """上一个监听被强杀时，它的 dws 子进程可能还在取消订阅。等它们退完再订阅，不然新订阅会被晚到的取消带走。"""
    if platform_compat.is_windows():
        return  # Windows 是整棵进程树强制结束，不会留下还在取消的
    left = [p for p in children or [] if our_listener(p)]
    if not left:
        return
    log(f"等上一个监听留下的 {len(left)} 个订阅进程退出")
    for pid in left:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
    end = time.time() + timeout
    while left and time.time() < end:
        time.sleep(0.2)
        left = [p for p in left if our_listener(p)]
    if left:
        log(f"还有 {len(left)} 个没退出，先继续；订阅若被带走，自检会重建")


# ---------- 自检 ----------
def missing_kinds():
    """服务端或本地通道里缺了哪几路订阅；查询本身失败返回 None（不能当成丢了）。"""
    try:
        p = platform_compat.run_utf8([dws_exe(), "event", "status", "--format", "json"], timeout=30)
        d = json.loads(p.stdout or "")
    except Exception:
        return None
    if p.returncode != 0 or not isinstance(d, dict) or d.get("error") or "subscriptions" not in d:
        return None
    have = {x.get("event_key") for x in d["subscriptions"] or [] if x.get("status") in (None, "active")}
    consumers = ((d.get("bus") or {}).get("live") or {}).get("consumers")
    if isinstance(consumers, list):
        have &= {k for c in consumers for k in c.get("event_types") or []}
    return [k for k in KINDS if EVENT_KEYS[k] not in have]


def check_subs():
    """核对一次订阅；缺的重建。进程活着不代表收得到消息。"""
    now = time.time()
    lost = missing_kinds()
    if lost is None:
        check["next"] = now + CHECK_EVERY
        log("订阅自检没查成，下次再查")
        return
    save_state(checked_at=now, missing=lost)
    with guard:
        redo = [k for k in lost if feeds[k]["ready"] and now - feeds[k]["ready"] >= SETTLED]
        targets = [feeds[k]["proc"] for k in redo if feeds[k]["proc"]]
    if not lost:
        check.update(next=now + CHECK_EVERY, misses=0)
        if state.get("gap") is None and all(f["ready"] for f in feeds.values()):
            save_state(last_ok=now)
        return
    check["misses"] += 1
    check["next"] = now + min(CHECK_FIRST * 2 ** (check["misses"] - 1), CHECK_MAX)
    log(f"⚠ 订阅丢失：{names(lost)}（服务端已经没有，本地进程看不出来）" + ("，正在重建" if redo else "，等它自己重连"))
    open_gap()
    if redo:
        with guard:
            for k in redo:
                feeds[k].update(redo=True, ready=0.0)
        stop_procs(targets)
        for pr in targets:
            if pr.poll() is None and not platform_compat.is_windows():
                log(f"订阅进程 {pr.pid} 不肯退出，强制结束")  # 不结束它，这一路就一直等着，永远重建不了
                try:
                    os.killpg(pr.pid, signal.SIGKILL)
                except OSError:
                    pass


# ---------- 补收 ----------
def to_ts(text):
    try:
        return datetime.strptime((text or "")[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return 0.0


def open_gap():
    """记下「从什么时候起可能漏了消息」，落盘，直到补收成功才清掉。"""
    with guard:
        if state.get("gap") is not None:
            return
        now = time.time()
        if state.get("last_ok"):
            start = min(state["last_ok"], last_event or state["last_ok"])
        elif last_event:
            start = 0  # 第一次用上补收：之前有没有漏过不知道，把能补的都核对一遍
        else:
            start = state.get("started") or now  # 全新安装，不翻以前的消息
            if now - start < 5:
                return
        fill.update(next=now + READY_WAIT, fails=0)
        save_state(gap=max(start, now - FILL_MAX_SEC))


def fill_due(now):
    if state.get("gap") is None:
        return False
    ready = [f["ready"] for f in feeds.values()]
    if all(ready) and fill["tried"] <= max(ready):
        return now >= max(ready) + READY_SETTLE
    return now >= fill["next"]


def dws_json(*args, timeout=120):
    p = platform_compat.run_utf8([dws_exe(), *args, "-f", "json"], timeout=timeout)
    d = json.loads(p.stdout or "")
    if p.returncode != 0 or not isinstance(d, dict) or d.get("error") or d.get("success") is False:
        raise RuntimeError(str((d.get("error") if isinstance(d, dict) else "") or p.stderr or f"code={p.returncode}")[:200])
    return d


def fetch_history(start):
    """start 以来的全部消息，整理成和实时事件一样的字段，按时间排好。返回 (消息, 是否拉全)。"""
    since = datetime.fromtimestamp(start).strftime("%Y-%m-%d %H:%M:%S")
    r = dws_json("chat", "message", "list-all", "--start", since, "--limit", "100", "--page-all", "--page-limit", "50", "--no-reactions")
    r = r.get("result") if isinstance(r.get("result"), dict) else None
    if r is None or not isinstance(r.get("conversationMessagesList") or [], list):
        raise RuntimeError("历史消息的返回格式不认识")
    full = not r.get("hasMore")
    msgs = [x for c in r.get("conversationMessagesList") or [] for x in c.get("messages") or []]
    for cid in notice_convs:
        d = dws_json("chat", "message", "list", "--conversation-id", cid, "--time", since, "--direction", "newer",
                     "--limit", "50", "--page-all", "--page-limit", "20")
        full = full and not d.get("hasMore")
        msgs += d.get("messages") or []
    out = {}
    for x in msgs:
        mid = x.get("openMessageId") or x.get("messageId")
        if not mid or to_ts(x.get("createTime")) < int(start):
            continue
        kind = "all-direct" if x.get("singleChat") else "all-group"
        cid = x.get("openConversationId") or x.get("conversationId") or ""
        if kind == "all-group" and x.get("conversationTitle"):
            with conv_lock:
                conv_names.setdefault(cid, x["conversationTitle"])
        out[mid] = (kind, {
            "message_id": mid, "conversation_id": cid, "create_time": x.get("createTime"), "sender": x.get("sender"),
            "sender_open_dingtalk_id": x.get("senderOpenDingTalkId") or "", "content": x.get("content") or x.get("text") or "",
            "quoted_message": x.get("quotedMessage"), "at_ids": x.get("atOpenDingTalkIds") or [],
        })
    return sorted(out.values(), key=lambda v: v[1]["create_time"] or ""), full


def backfill(cfg, my_names):
    """把空档里的消息补进来。走和实时消息同一个 record，已经收过的一律跳过。"""
    now = time.time()
    with guard:
        ready = {k: f["ready"] for k, f in feeds.items()}
        fill["tried"] = now
        start = max(state["gap"], now - FILL_MAX_SEC) - FILL_OVERLAP
    try:
        rows, full = fetch_history(start)
    except Exception as ex:
        fill["next"] = time.time() + FILL_RETRY[min(fill["fails"], len(FILL_RETRY) - 1)]
        fill["fails"] += 1
        log(f"补收失败，稍后重试: {str(ex)[:200]}")
        save_state(fill_error=str(ex)[:200])
        return
    hits = []
    count = 0
    for kind, ev in rows:
        mid = ev["message_id"]
        if mid in seen_set or mid in pending:
            continue
        mentioned = kind != "all-direct" and (any(f"@{n}" in ev["content"] for n in my_names) or bool(my_odid) and my_odid in ev["at_ids"])
        count += 1
        if record(mid, kind, ev, mentioned, cfg, my_names, late=True):
            hits.append(ev)
    log(f"补收 {datetime.fromtimestamp(start):%m-%d %H:%M:%S} 以来的消息：新补 {count} 条，其中需求 {len(hits)} 条" + ("" if full else "；消息太多没拉全"))
    if hits and not dashboard_alive():
        platform_compat.emit_notification("钉钉项目需求", f"断线期间补收 {len(hits)} 条需求，最近一条：{(hits[-1]['content'] or '')[:60]}", category="req")
    with guard:
        done = all(ready.values()) and ready == {k: f["ready"] for k, f in feeds.items()}
        fill["next"] = time.time() + FILL_RETRY[min(fill["fails"], len(FILL_RETRY) - 1)]
        fill["fails"] = 0 if done else fill["fails"] + 1
        # 三路都通着才算补完；否则到 now 为止是齐的，剩下的等订阅恢复再补
        save_state(gap=None if done else now, fill_error="" if full else "消息太多，没补全", filled=count,
                   **({"last_ok": now} if done else {}))


def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def recent_log(tail=4_000_000):
    """日志末尾的消息：补收去重、定位上次收到的时间都靠它（seen_ids 只留几千条，写到一半被杀也可能缺）。"""
    out = []
    try:
        with open(EVENTS_FILE, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail))
            raw = f.read().decode("utf-8", "ignore")
    except OSError:
        return out
    for line in raw.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("message_id"):
            out.append(e)
    return out


def shutdown(signum, frame):
    log("收到停止信号，正在取消订阅…" if _lock else "待命中收到停止信号，没有订阅需要取消")
    stopping.set()
    with guard:
        targets = list(procs)
    stop_procs(targets)
    log("已停止")
    sys.exit(0)


def wait_turn():
    """抢实例锁。抢不到就待命：不订阅、不登记进程号，退出时也没有订阅可取消；前一个退出后接手。
    不能抢不到就退出：App 和自启服务交接时，先退出的往往正是占着锁的那个（2026-12-29）。"""
    global _lock
    told = False
    while _lock is None:
        _lock = platform_compat.try_lock(os.path.join(LOG_DIR, "monitor.lock"))
        if _lock is None:
            if not told:
                log("已有监听在运行，本实例待命，不订阅")
                told = True
            time.sleep(LOCK_POLL)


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


def record(mid, kind, ev, mentioned, cfg, my_names, late=False):
    """登记一条消息：判定、写日志、提醒。实时和补收都走这里。返回是否需求。"""
    global seen, seen_set, last_event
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
    if late:
        rec["backfill"] = True
    with open(EVENTS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with open(MSG_LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%F %T}\t{'需求' if ok else '-'}\t{chat}\t{sender}\t{flat}\t{reason}\n")
    last_event = max(last_event, to_ts(ev.get("create_time")))
    if ok:
        log(f"★ 需求 [{chat}] {sender}: {flat[:120]}  ({reason})" + ("（补收）" if late else ""))
        if not late and not dashboard_alive():  # 补收的合成一条提醒，见 backfill
            notify(chat, sender, flat, reason)
        append_req(chat, sender, flat, reason)
    if len(seen) > 5000:
        seen = seen[-3000:]
        seen_set = set(seen)
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen, f)
    return ok


def main():
    global log_to_file, me_name, my_odid, last_event, seen, seen_set, notice_convs
    signal.signal(signal.SIGTERM, shutdown)
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, shutdown)
    os.makedirs(LOG_DIR, exist_ok=True)
    log_to_file = True
    wait_turn()
    claim_pid(force=True)
    prev = read_state(DATA_DIR)
    clear_leftovers(prev.get("children"))
    save_state(**{k: prev[k] for k in ("last_ok", "gap") if prev.get(k)}, pid=os.getpid(), started=time.time(), children=[])
    cfg = load_config()
    me_name = get_me()
    my_names = [n for n in [me_name] + list(cfg.get("my_names") or []) if n]
    log(f"dws 监控启动，当前账号：{me_name or '未知'}")

    old = recent_log()
    seen = list(dict.fromkeys(load_seen() + [e["message_id"] for e in old]))[-5000:]
    seen_set = set(seen)
    last_event = max((to_ts(e.get("create_time")) for e in old), default=0.0)
    my_odid = next((e["sender_odid"] for e in reversed(old) if me_name and e.get("sender") == me_name and e.get("sender_odid")), "")
    notice_convs = list(dict.fromkeys(e["conversation_id"] for e in old if (e.get("chat") or "").startswith("工作通知") and e.get("conversation_id")))
    check["next"] = time.time() + READY_WAIT
    open_gap()
    if state.get("gap") is not None:
        fill["next"] = time.time() + READY_WAIT

    refresh_conversations(force=True)
    for k in KINDS:
        threading.Thread(target=listener, args=(k,), daemon=True).start()
    pid_checked = time.time()

    while True:
        if time.time() - pid_checked >= 5:
            pid_checked = time.time()
            claim_pid()
        if time.time() >= check["next"]:
            check_subs()
        if fill_due(time.time()):
            backfill(cfg, my_names)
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
            record(mid, kind, ev, mid in at_me_ids, cfg, my_names)


if __name__ == "__main__":
    main()
