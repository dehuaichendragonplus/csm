"""承诺跟踪：我在钉钉里答应别人的事（「稍等」「我重新弄一下」「明天给你」「下午出包」…），
记成带截止时间的待办，到期前提醒（桌面横幅 + 语音 + 钉钉卡片），做完自动 / 手动闭环。

流程：我发的消息 → 规则初筛 → sonnet 批量判定（是不是承诺、答应了什么、对谁、截止时间）
     → 之后同会话的新消息交给 sonnet 判断是否已兑现（发了文件 / 说了「好了」/ 对方确认）
     → 到期前 REMIND_BEFORE 分钟提醒，逾期每 2 小时再提醒，最多 3 次。
"""
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

import agent
import media
import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(platform_compat.default_data_dir(), "promises.json")
CATALOG = "https://dingtalk.com/card/a2ui/catalogs/public/catalog.json"
REMIND_BEFORE = 30          # 分钟
OVERDUE_EVERY = 120         # 逾期后每隔多少分钟再提醒
MAX_REMINDS = 3
FMT = "%Y-%m-%d %H:%M:%S"

PROMISE_RE = re.compile(
    r"我来|我(去|先|这边)?(看|查|改|弄|处理|跟进|安排|搞|试|问|整理|补|出|传|发|提|对|修)(一?下|看)?|稍等|等(我|下|一下)|晚点|待会|一会|"
    r"马上|回头|明天|今天|今晚|下午|上午|中午|周[一二三四五六日天]|下周|稍后|尽快|弄一下|处理一下|改一下|看一下|重新弄|"
    r"出(个|一?下)?包|发(给)?你|给你|搞定|帮你|我这边|收到|好的.{0,4}(我|马上)")

# 「等别人的事」：别人答应我的 / 我托别人办的
ASK_RE = re.compile(r"帮(我|忙)|麻烦|能不能|能否|可以.{0,12}[吗么]|辛苦|看(一?下|看)|提供|发(我|一下|下)|给我|确认(一?下)?|"
                    r"什么时候|啥时候|多久|尽快|急|今天.{0,6}(能|可以)|有空|跟进|处理(一?下)|改(一?下)|补(一?下)|出(个|一?下)?包")
WAIT_EVERY = 120            # 超时后每隔多少分钟提醒一次

S = {"items": {}, "baseline": None, "checked": {}, "wbaseline": None}
lock = threading.RLock()
HOOKS = {}


def now():
    return datetime.now().strftime(FMT)


def load():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                S.update(json.load(f))
        except ValueError:
            pass


def save():
    with lock:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(S, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)


def ledger(*a):
    if HOOKS.get("ledger"):
        HOOKS["ledger"](*a)


def body_of(e):
    txt = (e.get("content") or "")
    main, _, quoted = txt.partition("[引用]")
    return main.strip(), quoted.strip()


def candidates(msgs, me):
    out = []
    for e in msgs:
        if (e.get("sender") or "") != me or (e.get("chat") or "") == me:
            continue
        main, _ = body_of(e)
        if not main or main.startswith(("[文件]", "[图片]", "🤖")) or len(main) > 300:
            continue
        if PROMISE_RE.search(main):
            out.append(e)
    return out


def wait_candidates(msgs, me):
    out = []
    for e in msgs:
        sender, chat = e.get("sender") or "", e.get("chat") or ""
        if chat == me:
            continue
        main, quoted = body_of(e)
        if not main or main.startswith(("[文件]", "[图片]", "🤖")) or len(main) > 300:
            continue
        if sender == me:
            if ASK_RE.search(main):
                out.append(("ask", e))
        else:
            to_me = (e.get("kind") == "all-direct" or str(e.get("mentioned")) == "True"
                     or e.get("quoted_sender") == me or quoted.startswith(me))
            if to_me and PROMISE_RE.search(main):
                out.append(("their", e))
    return out


EXTRACT_PROMPT = """你在帮用户（{me}）跟踪他在钉钉里**答应别人要做的事**。
下面是他发出的几条消息，每条带上前后文。判断每条是不是一个「承诺」：他自己表示接下来要去做某件具体的事（给东西、改东西、出包、查问题、回复对方…）。

不算承诺：
- 陈述已完成的事（「已经上传了」「已处理」）、提问、闲聊、确认收到但没答应做事；
- 让别人做事；对可行性的评估（「至少要 2 天」「今天出不来」）不算，除非他明确答应会做；
- 只是「你看一下呢」「试试这个」这类交付本身。

截止时间（due）按消息发出时间推断：
- 「稍等 / 马上 / 等一下」→ +30 分钟；「我看下 / 我弄一下 / 我重新弄」→ +1 小时；「晚点 / 待会 / 回头」→ +3 小时；
- 「今天 / 今晚」→ 当天 21:00；「下午」→ 当天 18:00；「明天」→ 次日 18:00；「周X」→ 那天 18:00；
- 有明确时间按明确时间；都没有 → +24 小时。

另外判断：在给出的「之后的消息」里，这个承诺是否**已经兑现**（他发了对应的文件 / 说了已弄好 / 对方确认可以了）。

消息：
{items}

只输出一个 JSON：{{"results": [{{"id": "...", "is_promise": true/false, "what": "答应做什么（15 字内，动宾短语）",
"to": "对谁（人名或群）", "due": "YYYY-MM-DD HH:MM:SS", "done": true/false, "done_evidence": "兑现的依据（没有就空）",
"confidence": 0~1}}]}}"""

WAIT_PROMPT = """你在帮用户（{me}）跟踪**他在等别人交付的东西**。下面每条消息带前后文，分两类：
- type=their：别人发给他（或在群里回他）的消息，看是不是对方**答应给他做 / 给他东西**（「我晚点发你」「明天给你」「我看下」「好的我改」）；
- type=ask：他发出的消息，看是不是**托别人办一件具体的事、并在等对方交付**（「麻烦 @X 提供下配置」「帮我看下这个崩溃」「美术图什么时候能给」）。

不算：闲聊、只是通知、对方已经当场交付了（发了文件/链接/结论）、问一个当场就答复了的问题、他让别人「看一下」只是知会、对方只回了「收到」但没答应做任何事（type=their 时）。
等的事必须有一个明确的「对方」（具体的人）。

截止时间 due（按消息发出时间推断）：
- 对方说了时间按对方说的；「稍等 / 马上」→ +30 分钟；「我看下 / 我弄一下」→ +1 小时；「晚点 / 待会」→ +3 小时；
- 「今天」→ 当天 21:00；「下午」→ 当天 18:00；「明天」→ 次日 18:00；
- type=ask 且对方没给时间：带「急 / 尽快」→ +2 小时；否则 +1 天（遇周末顺延到下周一 18:00）。

另外判断：在「之后的消息」里，对方是否**已经交付**（发了对应的东西 / 说弄好了 / 给了结论），或者这件事已经不需要了。

消息：
{items}

只输出一个 JSON：{{"results": [{{"id": "...", "is_wait": true/false, "what": "在等什么（15 字内，名词短语，如「关卡配置表」「崩溃原因」）",
"who": "在等谁（人名）", "due": "YYYY-MM-DD HH:MM:SS", "done": true/false, "dropped": true/false, "done_evidence": "交付的依据（没有就空）",
"confidence": 0~1}}]}}"""

WDONE_PROMPT = """你在帮用户（{me}）跟踪他在等别人交付的东西。
对每一条，看之后同一会话里的消息，判断对方是否已经交付：发了对应的文件 / 链接 / 结论、说弄好了、他自己确认收到了；或者这件事已经不需要了。
拿不准就判 false。

{items}

只输出一个 JSON：{{"results": [{{"id": "...", "done": true/false, "dropped": true/false, "evidence": "依据（简短）"}}]}}"""

DONE_PROMPT = """你在帮用户（{me}）跟踪他答应别人的事是否已经兑现。
对每个承诺，看承诺之后同一会话里的消息，判断是否已经做到了：他发了对应的东西 / 说了弄好了 / 对方确认好了 / 事情已经不需要了。
拿不准就判 false。

{items}

只输出一个 JSON：{{"results": [{{"id": "...", "done": true/false, "dropped": true/false, "evidence": "依据（简短）"}}]}}"""


def _json(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        return json.loads(m.group(0)) if m else {}
    except ValueError:
        return {}


def context_of(e, before=6, after_minutes=None):
    """承诺消息前几条 + 之后（到现在或 after_minutes）同会话的消息"""
    when = e["when"][:19]
    since = (datetime.strptime(when, FMT) - timedelta(hours=6)).strftime(FMT)
    msgs, _ = HOOKS["chat_transcript"](e.get("conversation_id"), since, 400, None)
    pre = [m for m in msgs if (m.get("when") or m.get("create_time") or "")[:19] < when][-before:]
    post = [m for m in msgs if (m.get("when") or m.get("create_time") or "")[:19] > when][:30]
    return pre, post


def fmt_msgs(ms):
    return "\n".join(f'  [{(m.get("when") or m.get("create_time") or "")[5:16]}] {m.get("sender") or ""}：'
                     f'{(m.get("clean_content") or m.get("content") or "")[:200]}' for m in ms) or "  （无）"


def extract(cands, me):
    if not cands:
        return []
    blocks = []
    for e in cands:
        pre, post = context_of(e)
        main, quoted = body_of(e)
        blocks.append(f'### id={e["message_id"]}\n会话：{e.get("chat")}（{"单聊" if e.get("kind") == "all-direct" else "群聊"}）\n'
                      f'发出时间：{e["when"][:19]}\n消息：{main}\n' + (f"引用的消息：{quoted[:200]}\n" if quoted else "")
                      + f"之前的消息：\n{fmt_msgs(pre)}\n之后的消息：\n{fmt_msgs(post)}")
    ok, out, _, cost = agent.call_claude(EXTRACT_PROMPT.format(me=me, items="\n\n".join(blocks)), HERE, tools=False,
                                         timeout=300, purpose="promises")
    ledger("-", "promise_extract", ok, f"{len(cands)} 条候选，${cost or 0:.3f}")
    return (_json(out).get("results") or []) if ok else []


def odid_of(name, conv=None):
    """从最近的消息里找某人的 openDingTalkId（催办时 @ 他）"""
    best = ""
    for e in reversed(HOOKS["recent_messages"](60 * 24 * 7)):
        if e.get("sender") == name and e.get("sender_odid"):
            if e.get("conversation_id") == conv:
                return e["sender_odid"]
            best = best or e["sender_odid"]
    return best


def scan_waits():
    """扫描新消息，提取「等别人的事」"""
    me = HOOKS["me_name"]()
    cands = wait_candidates(HOOKS["recent_messages"](60 * 48), me)
    with lock:
        if S.get("wbaseline") is None:
            S["wbaseline"] = []
        seen = set(S["wbaseline"]) | {i["mid"] for i in S["items"].values() if i.get("dir") == "in"}
        new = [(t, e) for t, e in cands if e["message_id"] not in seen]
        S["wbaseline"] = (S["wbaseline"] + [e["message_id"] for _, e in new])[-3000:]
        save()
    if not new:
        return 0
    blocks = []
    for t, e in new:
        pre, post = context_of(e)
        main, quoted = body_of(e)
        blocks.append(f'### id={e["message_id"]} type={t}\n会话：{e.get("chat")}（{"单聊" if e.get("kind") == "all-direct" else "群聊"}）\n'
                      f'发送人：{e.get("sender")}　发出时间：{e["when"][:19]}\n消息：{main}\n' + (f"引用的消息：{quoted[:200]}\n" if quoted else "")
                      + f"之前的消息：\n{fmt_msgs(pre)}\n之后的消息：\n{fmt_msgs(post)}")
    added = 0
    for i in range(0, len(blocks), 12):
        ok, out, _, cost = agent.call_claude(WAIT_PROMPT.format(me=me, items="\n\n".join(blocks[i:i + 12])), HERE, tools=False,
                                             timeout=300, purpose="promises")
        ledger("-", "wait_extract", ok, f"{len(blocks[i:i + 12])} 条候选，${cost or 0:.3f}")
        by_id = {e["message_id"]: (t, e) for t, e in new}
        for r in (_json(out).get("results") or []) if ok else []:
            t, e = by_id.get(r.get("id"), (None, None))
            if not e or not r.get("is_wait") or float(r.get("confidence") or 0) < 0.6 or not r.get("who") or r.get("who") == me:
                continue
            with lock:   # 同一会话、同一个人、30 分钟内：算同一件事（「给我一下」+「马上」）
                dup = any(i.get("dir") == "in" and i.get("conv") == e.get("conversation_id") and i.get("to") == r["who"]
                          and abs((datetime.strptime(i["when"], FMT) - datetime.strptime(e["when"][:19], FMT)).total_seconds()) < 1800
                          for i in S["items"].values())
            if dup:
                continue
            main, quoted = body_of(e)
            due = r.get("due") or (datetime.strptime(e["when"][:19], FMT) + timedelta(hours=24)).strftime(FMT)
            closed = r.get("done") or r.get("dropped")
            pid = uuid.uuid4().hex[:8]
            item = {"id": pid, "dir": "in", "type": t, "mid": e["message_id"], "conv": e.get("conversation_id"),
                    "chat": e.get("chat"), "kind": e.get("kind"), "to": r["who"], "what": r.get("what") or main[:20],
                    "text": main[:300], "quoted": quoted[:200], "when": e["when"][:19], "due": due,
                    "who_odid": e.get("sender_odid") if t == "their" else "",
                    "status": ("done" if r.get("done") else "dropped") if closed else "open",
                    "evidence": r.get("done_evidence") or "", "reminds": 0, "last_remind": None, "nudges": [],
                    "created": now(), "project": e.get("project")}
            if closed:
                item["closed"], item["closed_by"] = now(), "auto"
            with lock:
                S["items"][pid] = item
                save()
            ledger("-", "wait_add", True, f'等 {item["to"]}：{item["what"]}（截止 {due[5:16]}）' + ("，已交付" if r.get("done") else ""))
            added += 1
    return added


def nudge_text(it):
    """催办话术：引用原消息发出，卡片 / 面板上先给你看"""
    if it.get("type") == "their":
        return f"{it['to']}，你之前说的{it['what']}现在怎么样了？方便的话同步下进度～"
    return f"{it['to']}，之前麻烦你的{it['what']}有进展了吗？有需要我这边配合的可以说～"


def nudge(pid, text=None):
    with lock:
        it = S["items"].get(pid)
        if not it or it.get("dir") != "in":
            return False, "找不到这条等待事项"
        if it["status"] not in ("open", "snoozed"):
            return False, "这件事已经闭环了"
        if any(n.get("state") == "unknown" for n in it.get("nudges", [])[-1:]):
            return False, "上一次催办回执未知，先去群里确认是否已送达，不重发"
        if not it.get("mid"):
            return False, "手动记的事项没有原消息，没法引用催办"
        text = (text or nudge_text(it)).strip()
        n = len(it.get("nudges", []))
    ok, state, detail = HOOKS["send_nudge"](it, text, f"nudge-{pid}-{n}")
    with lock:
        it.setdefault("nudges", []).append({"t": now(), "text": text, "state": state})
        if ok:
            it.update(status="open", due=(datetime.now() + timedelta(hours=4)).strftime(FMT), reminds=0, last_remind=None)
        save()
    ledger("-", "wait_nudge", ok, f'催 {it["to"]}：{text[:60]}（{state}）' + ("" if ok else f" {detail[:120]}"))
    if ok:
        return True, f"已发出催办（{state}），4 小时后还没动静会再提醒你"
    return False, ("回执未知，先去群里确认是否已送达，不会自动重发" if state == "unknown" else f"发送失败：{detail[:150]}")


def scan():
    """扫描我新发的消息，提取承诺"""
    me = HOOKS["me_name"]()
    msgs = HOOKS["recent_messages"](60 * 48)
    cands = candidates(msgs, me)
    with lock:
        if S["baseline"] is None:       # 第一次：只回看最近 48 小时，之后只看新的
            S["baseline"] = []
        seen = set(S["baseline"]) | {i["mid"] for i in S["items"].values()}
        new = [e for e in cands if e["message_id"] not in seen]
        S["baseline"] = (S["baseline"] + [e["message_id"] for e in new])[-3000:]
        save()
    if not new:
        return 0
    by_id = {e["message_id"]: e for e in new}
    added = 0
    for r in extract(new, me):
        e = by_id.get(r.get("id"))
        if not e or not r.get("is_promise") or float(r.get("confidence") or 0) < 0.6:
            continue
        main, quoted = body_of(e)
        due = r.get("due") or (datetime.strptime(e["when"][:19], FMT) + timedelta(hours=24)).strftime(FMT)
        pid = uuid.uuid4().hex[:8]
        item = {"id": pid, "dir": "out", "mid": e["message_id"], "conv": e.get("conversation_id"), "chat": e.get("chat"),
                "kind": e.get("kind"), "to": r.get("to") or e.get("chat"), "what": r.get("what") or main[:20],
                "text": main[:300], "quoted": quoted[:200], "when": e["when"][:19], "due": due,
                "status": "done" if r.get("done") else "open", "evidence": r.get("done_evidence") or "",
                "reminds": 0, "last_remind": None, "created": now(), "project": e.get("project")}
        if item["status"] == "done":
            item["closed"], item["closed_by"] = now(), "auto"
        with lock:
            S["items"][pid] = item
            save()
        ledger("-", "promise_add", True, f'{item["what"]} → {item["to"]}（截止 {due[5:16]}）' + ("，已兑现" if r.get("done") else ""))
        added += 1
    return added


def check_done():
    """未完成的承诺：会话里有新消息就让 AI 判断是否已兑现"""
    me = HOOKS["me_name"]()
    todo = []
    with lock:
        opens = [i for i in S["items"].values() if i["status"] in ("open", "snoozed")]
    for it in opens:
        _, last = HOOKS["chat_transcript"](it["conv"], it["when"], 1, None)
        if not last or last <= S["checked"].get(it["id"], it["when"]):
            continue
        pre, post = context_of({"when": it["when"], "conversation_id": it["conv"]})
        if post:
            todo.append((it, post, last))
    if not todo:
        return
    res = {}
    outs = [x for x in todo if x[0].get("dir", "out") == "out"]
    ins = [x for x in todo if x[0].get("dir") == "in"]
    if outs:
        blocks = [f'### id={it["id"]}\n会话：{it["chat"]}\n承诺（{it["when"][5:16]}）：{it["text"]}\n答应：{it["what"]} → {it["to"]}\n'
                  f"之后的消息：\n{fmt_msgs(post)}" for it, post, _ in outs]
        ok, out, _, cost = agent.call_claude(DONE_PROMPT.format(me=me, items="\n\n".join(blocks)), HERE, tools=False,
                                             timeout=300, purpose="promises")
        ledger("-", "promise_check", ok, f"{len(outs)} 条，${cost or 0:.3f}")
        res.update({r.get("id"): r for r in (_json(out).get("results") or [])} if ok else {})
    if ins:
        blocks = [f'### id={it["id"]}\n会话：{it["chat"]}\n原消息（{it["when"][5:16]}，{"对方答应" if it.get("type") == "their" else "他托对方"}）：{it["text"]}\n'
                  f'在等：{it["to"]} 的 {it["what"]}\n之后的消息：\n{fmt_msgs(post)}' for it, post, _ in ins]
        ok, out, _, cost = agent.call_claude(WDONE_PROMPT.format(me=me, items="\n\n".join(blocks)), HERE, tools=False,
                                             timeout=300, purpose="promises")
        ledger("-", "wait_check", ok, f"{len(ins)} 条，${cost or 0:.3f}")
        res.update({r.get("id"): r for r in (_json(out).get("results") or [])} if ok else {})
    with lock:
        for it, _, last in todo:
            S["checked"][it["id"]] = last
            r = res.get(it["id"]) or {}
            if r.get("done") or r.get("dropped"):
                it.update(status="done" if r.get("done") else "dropped", closed=now(), closed_by="auto",
                          evidence=r.get("evidence") or "")
                ledger("-", "wait_close" if it.get("dir") == "in" else "promise_close", True,
                       f'{it["what"]}：{("已交付" if it.get("dir") == "in" else "已兑现") if r.get("done") else "不需要了"}（{it["evidence"][:60]}）')
        save()


def minutes_to(ts):
    return (datetime.strptime(ts, FMT) - datetime.now()).total_seconds() / 60


def remind():
    with lock:
        items = [i for i in S["items"].values() if i["status"] in ("open", "snoozed")]
    for it in items:
        left = minutes_to(it["due"])
        if it["reminds"] >= MAX_REMINDS:
            continue
        if it.get("dir") == "in":
            remind_wait(it, left)
            continue
        if it["reminds"] == 0 and left > REMIND_BEFORE:
            continue
        if it["last_remind"] and (datetime.now() - datetime.strptime(it["last_remind"], FMT)).total_seconds() / 60 < OVERDUE_EVERY:
            continue
        if datetime.strptime(it["created"], FMT) > datetime.now() - timedelta(minutes=1) and left < -60:
            continue        # 刚导入就早已逾期的旧承诺：只进面板，不打扰
        overdue = left < 0
        head = f'{"已逾期" if overdue else "快到期"}：{it["what"]}'
        sub = f'答应 {it["to"]}，截止 {it["due"][5:16]}' + (f"（超时 {int(-left)} 分钟）" if overdue else f"（还剩 {int(left)} 分钟）")
        agent.notify("Claude - 承诺提醒", head, sub, f"Claude 请确认：你答应{it['to']}的{it['what']}{'已经超时了' if overdue else '快到时间了'}")
        if HOOKS.get("send_card"):
            HOOKS["send_card"](it, head, sub)
        with lock:
            it["reminds"] += 1
            it["last_remind"] = now()
            save()
        ledger("-", "promise_remind", True, f"{head}；{sub}")


def remind_wait(it, left):
    if left > 0:
        return
    if it["last_remind"] and (datetime.now() - datetime.strptime(it["last_remind"], FMT)).total_seconds() / 60 < WAIT_EVERY:
        return
    if datetime.strptime(it["created"], FMT) > datetime.now() - timedelta(minutes=1) and left < -60:
        return
    head = f'{it["to"]} 还没给：{it["what"]}'
    m = int(-left)
    sub = f'期望 {it["due"][5:16]}，已超时 ' + (f"{m // 60} 小时 {m % 60} 分钟" if m >= 60 else f"{m} 分钟") + (f'，已催过 {len(it["nudges"])} 次' if it.get("nudges") else "")
    agent.notify("Claude - 等待提醒", head, sub, f"Claude 请确认：{it['to']}的{it['what']}还没给，要不要催一下")
    if HOOKS.get("send_wait_card"):
        HOOKS["send_wait_card"](it, head, sub, nudge_text(it))
    with lock:
        it["reminds"] += 1
        it["last_remind"] = now()
        save()
    ledger("-", "wait_remind", True, f"{head}；{sub}")


def act(pid, op, minutes=None):
    with lock:
        it = S["items"].get(pid)
        if not it:
            return False, "找不到这条承诺"
        if op == "done":
            it.update(status="done", closed=now(), closed_by="me")
        elif op == "drop":
            it.update(status="dropped", closed=now(), closed_by="me")
        elif op == "snooze":
            base = max(datetime.now(), datetime.strptime(it["due"], FMT))
            if minutes == "tomorrow":     # 推迟到「截止日 / 今天」的下一天上午 10 点，只往后推
                d = (base + timedelta(days=1)).replace(hour=10, minute=0, second=0)
            else:
                d = base + timedelta(minutes=int(minutes or 60))
            it.update(status="snoozed", due=d.strftime(FMT), reminds=0, last_remind=None)
        elif op == "reopen":
            it.update(status="open", closed=None, closed_by=None)
        else:
            return False, "未知操作"
        save()
    ledger("-", ("wait_" if it.get("dir") == "in" else "promise_") + op, True, it["what"])
    if it.get("dir") == "in" and op == "done":
        return True, "已标记收到"
    return True, {"done": "已标记完成", "drop": "不再跟踪", "snooze": f"已推迟到 {it['due'][5:16]}",
                  "reopen": "已重新打开"}[op]


def add_manual(what, to, due, direction="out"):
    if not what:
        return False, "写一下答应做什么"
    try:
        due = datetime.strptime(due.strip()[:19] if len(due.strip()) > 16 else due.strip() + ":00", FMT).strftime(FMT)
    except ValueError:
        return False, "截止时间格式应为 YYYY-MM-DD HH:MM"
    pid = uuid.uuid4().hex[:8]
    with lock:
        S["items"][pid] = {"id": pid, "dir": direction, "nudges": [], "mid": None, "conv": None, "chat": to, "kind": "manual", "to": to, "what": what,
                           "text": what, "quoted": "", "when": now(), "due": due, "status": "open", "evidence": "",
                           "reminds": 0, "last_remind": None, "created": now(), "project": None}
        save()
    return True, "已添加"


def payload(direction="out"):
    with lock:
        items = sorted([dict(i) for i in S["items"].values() if i.get("dir", "out") == direction], key=lambda i: i["due"])
    opens = [i for i in items if i["status"] in ("open", "snoozed")]
    closed = sorted([i for i in items if i["status"] in ("done", "dropped")], key=lambda i: i.get("closed") or "", reverse=True)[:15]
    for i in opens + closed:
        # 列表里直接露一行原话；手动记的事项原话就是标题，不重复显示
        i["excerpt"] = media.strip_media(i.get("text")).strip() if i.get("mid") else ""
    for i in opens:
        if direction == "in":
            i["nudge_draft"] = nudge_text(i)
    return {"open": opens, "closed": closed, "overdue": sum(1 for i in opens if minutes_to(i["due"]) < 0)}


def loop():
    while True:
        try:
            scan()
            scan_waits()
            check_done()
            remind()
        except Exception as ex:
            ledger("-", "promise_loop", False, repr(ex)[:300])
        time.sleep(120)


def init(**hooks):
    HOOKS.update(hooks)
    load()
    threading.Thread(target=loop, daemon=True).start()
