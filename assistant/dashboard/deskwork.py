"""「桌面处理」的状态跟踪：点按钮只是在桌面版 Claude 里开一份会话草稿，真正做没做、做完没有原来无从得知。

草稿里带一个跟踪编号，用户点发送后，会话记录（~/.claude/projects/*/*.jsonl）里就有它，据此认出是哪个会话：
  opened（待发送）→ working（桌面处理中，Jira 同时流转到处理中）→ confirm（会话空闲，待你确认）→ closed
confirm 之后又接着聊会回到 working；工单已不在我名下 / 需求已标记处理，会话空闲后自动结束，不用再确认。
只看会话状态，不调用 AI，没有额外花费。
同一张单排队中的自主任务先让位，等待定稿的需求也暂停研判和派活；working 期间同项目的自主任务也等着，免得两边同时改一份主仓库。
"""
import glob
import json
import os
import threading
import time
import uuid

import autorun
import platform_compat

STATE_FILE = os.path.join(platform_compat.default_data_dir(), "deskwork.json")
OPENED_HOLD_SECS = 1800      # 草稿这么久没发送：不再显示、不再挡自主任务（之后发送了照样能认出来）
OPENED_KEEP_SECS = 86400     # 一天没发送就不再找了
QUIET_SECS = 120             # 会话空闲这么久才算这一段做完
CLOSED_KEEP = 100
HEAD_BYTES = 1024 * 1024     # 首条消息在记录开头；带截图时会比较长
LIVE = ("opened", "working", "confirm")
STATUS_CN = {"opened": "桌面待发送", "working": "桌面处理中", "confirm": "桌面待确认"}

lock = threading.RLock()
S = {"items": {}}
HOOKS = {}       # server 注入：still_open(item) → True / False / None（不知道）、mark_handled(ids)


def load():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            S["items"] = json.load(f).get("items") or {}
    except (OSError, ValueError, AttributeError):
        pass


def save():
    with lock:
        closed = sorted((i for i in S["items"].values() if i["status"] not in LIVE), key=lambda i: i["opened_ts"])
        for i in closed[:-CLOSED_KEEP]:
            S["items"].pop(i["id"], None)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(S, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)


def new_id():
    return "desk-" + uuid.uuid4().hex[:12]


def tag_line(did):
    return f"\n跟踪编号：{did}（钉钉私人助手用它更新这条需求的状态，处理时不用理会）\n"


def _shown(i):
    return i["status"] in ("working", "confirm") or \
        (i["status"] == "opened" and time.time() - i["opened_ts"] < OPENED_HOLD_SECS)


def find(source, ref):
    """这条需求 / 工单正在跟踪的桌面处理"""
    return next((i for i in S["items"].values() if i["source"] == source and i["ref"] == ref and _shown(i)), None)


def covers(source, refs):
    """这些消息 / 工单里有没有正在桌面端处理的（需求合并后主消息可能变，所以对全部消息 id）"""
    refs = set(refs)
    return any(i["source"] == source and _shown(i) and refs & {i["ref"], *(i.get("ids") or [])} for i in list(S["items"].values()))


def begin(did, source, ref, title, project, repo, ids=None):
    """草稿已经打开：开始跟踪。同一条需求之前还没结束的跟踪由这次接替"""
    with lock:
        for i in S["items"].values():
            if i["source"] == source and i["ref"] == ref and i["status"] in LIVE:
                i.update(status="closed", closed=autorun.now(), result="重新打开了一个会话")
        S["items"][did] = {"id": did, "source": source, "ref": ref, "ids": list(ids or []), "title": title or ref,
                           "project": project or "", "repo": repo or "", "status": "opened",
                           "opened": autorun.now(), "opened_ts": time.time()}
        save()
    autorun.ledger("-", "desk_open", True, f"{ref} 桌面处理：已打开草稿 {did}")


def payload():
    with lock:
        items = [dict(i) for i in S["items"].values() if _shown(i)]
    return {"items": [{**{k: v for k, v in i.items() if k != "log_file"}, "label": STATUS_CN[i["status"]]} for i in items]}


def hold_reason(t):
    """排队中的自主任务要不要给桌面处理让位；不用让返回空串"""
    for i in list(S["items"].values()):
        if not _shown(i):
            continue
        if i["source"] == t.get("source") and i["ref"] == t.get("ref"):
            return f"你在桌面端处理这条（{STATUS_CN[i['status']]}），自主任务先不开工；处理完会自动取消，不跟踪了则恢复排队"
        if i["status"] == "working" and autorun.same_project(i, t):
            return f"等你在桌面端处理完同项目的「{i['title'][:30]}」，同一个项目依次处理"
    return ""


def _find_session(i):
    """在点按钮之后写过的会话记录里找带跟踪编号的那个，返回文件路径"""
    root = os.path.join(os.path.expanduser("~"), ".claude", "projects")
    tag = i["id"].encode()
    for f in glob.glob(os.path.join(glob.escape(root), "*", "*.jsonl")):
        try:
            if os.path.getmtime(f) < i["opened_ts"]:
                continue
            with open(f, "rb") as fh:
                head = fh.read(HEAD_BYTES)
        except OSError:
            continue
        if tag not in head:
            continue
        for ln in head.splitlines():
            if tag not in ln:
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            # 必须是人发的消息：别的会话查日志时，工具结果里也可能出现这个编号
            c = (r.get("message") or {}).get("content") if r.get("type") == "user" else None
            texts = [c] if isinstance(c, str) else [x.get("text") or "" for x in c or [] if isinstance(x, dict) and x.get("type") == "text"]
            if any(i["id"] in x for x in texts) and not str(r.get("entrypoint") or "").startswith("sdk"):
                return f
    return ""


def _close(i, result):
    with lock:
        i.update(status="closed", closed=autorun.now(), result=result)
        save()
    autorun.ledger("-", "desk_close", True, f"{i['ref']} 桌面处理结束：{result}")


def _drop_queued(i):
    """桌面端已经做完了：同一条需求还在排队 / 等开工确认的自主任务不用再做"""
    for t in list(autorun.S["tasks"].values()):
        if t["source"] == i["source"] and t["ref"] == i["ref"] and t["status"] in ("queued", "awaiting"):
            autorun.ledger(t["id"], "desk_done", True, "已在桌面端处理完，取消排队")
            autorun.cancel(t["id"])


def step(i):
    """推进一条跟踪，状态有变化返回 True"""
    if i["status"] == "opened":
        if time.time() - i["opened_ts"] > OPENED_KEEP_SECS:
            _close(i, "草稿一直没有发送")
            return True
        f = _find_session(i)
        if not f:
            return False
        with lock:
            i.update(status="working", log_file=f, session_id=os.path.splitext(os.path.basename(f))[0],
                     started=autorun.now(), active_ts=time.time())
            save()
        autorun.ledger("-", "desk_start", True, f"{i['ref']} 桌面端已开始处理")
        if i["source"] == "jira":
            threading.Thread(target=autorun._try_jira_start, args=({"ref": i["ref"]}, "-"),
                             kwargs={"reason": "桌面处理"}, daemon=True).start()
        return True
    try:
        wrote = os.path.getmtime(i["log_file"])
    except (OSError, KeyError):
        wrote = 0
    busy = autorun._desktop_session({"session_id": i.get("session_id"), "inplace": True})[0] == "busy"
    if busy:
        i["active_ts"] = time.time()
    quiet = not busy and time.time() - max(wrote, i.get("active_ts") or 0) >= QUIET_SECS
    if quiet and HOOKS.get("still_open") and HOOKS["still_open"](i) is False:
        _drop_queued(i)
        _close(i, "已处理完")
        return True
    want = "confirm" if quiet else "working"
    # 待确认之后只有会话真的又忙起来才算接着做：退出会话、改标题也会写记录
    if want == i["status"] or (i["status"] == "confirm" and not busy):
        return False
    with lock:
        i["status"] = want
        if want == "confirm":
            i["finished"] = autorun.now()
        save()
    return True


def finish(did, done=True):
    """done：确认处理完了；否则只是不再跟踪"""
    i = S["items"].get(did)
    if not i or i["status"] not in LIVE:
        return False, "这条桌面处理已经结束了"
    if not done:
        _close(i, "不再跟踪")
        return True, "已不再跟踪；排队中的自主任务会恢复"
    _drop_queued(i)
    _close(i, "已处理完")
    if i["source"] == "req" and HOOKS.get("mark_handled"):
        HOOKS["mark_handled"](i["ids"] or [i["ref"]])
        return True, "已完成，需求移到「已处理」"
    return True, "已完成；Jira 状态以工单为准，没流转的话请到工单里处理"


def tick():
    for i in list(S["items"].values()):
        if i["status"] in LIVE:
            try:
                step(i)
            except Exception as ex:      # 一条出问题不挡住别的
                autorun.ledger("-", "desk_track", False, f"{i['ref']}：{ex!r}"[:300])


def loop():
    while True:
        time.sleep(10)
        tick()


def init(**hooks):
    HOOKS.update(hooks)
    load()
    autorun.HOOKS["desk_hold"] = hold_reason
    autorun.HOOKS["desk_covers"] = covers
    threading.Thread(target=loop, daemon=True).start()
