"""钉钉需求的 AI 研判与提炼（由 server.py 调用）

流程：
  1. 规则粗筛（monitor.classify，读取时重算，规则改了历史消息也跟着更新）
  2. 候选 = 规则命中 ∪ @我 ∪ 别人发给我的单聊 ∪ 项目群里带关键词且没 @他人 的消息
  3. 每 20 秒把还没研判的候选按批（≤12 条，带同会话上文）交给 `claude -p`，
     判定是不是需要我处理的需求，并提炼成「标题 / 要点 / 我要做什么 / 优先级 / 截止」
  4. 结果存 ai_reqs.json；AI 确认的新需求弹横幅（用提炼后的标题）
  AI 不可用（如 CLI 未登录）时退回规则结果，并对规则命中的新消息照常通知。
"""
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta

import agent
import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA_DIR = platform_compat.default_data_dir()
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import monitor_dws as base  # noqa: E402

EVENTS = os.path.join(DATA_DIR, "logs", "events.jsonl")
STORE = os.path.join(DATA_DIR, "ai_reqs.json")
LOOKBACK_DAYS = 3
BATCH = 12
NOTIFY_WINDOW_MIN = 30  # 只对这么久以内的消息弹通知，避免补研判历史时刷屏

lock = threading.Lock()
verdicts = {}  # message_id -> verdict
status = {"state": "starting", "msg": "", "at": None, "pending": 0}
_cfg = base.load_config()
_me = []


def load():
    global verdicts
    try:
        with open(STORE, encoding="utf-8") as f:
            verdicts = json.load(f)
    except Exception:
        verdicts = {}


def save():
    tmp = STORE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(verdicts, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STORE)


def set_me(names):
    global _me
    _me = [n for n in names if n]


# 由 server 注入：我负责的项目列表、文本归属项目
PROJECTS = lambda: []
PROJECT_OF = lambda *t: ""
UI_RE = re.compile(r"psd|psb|figma|效果图|设计稿|换皮|换界面|界面替换|替换界面|ui\s*替换|替换\s*ui|切图|还原.{0,6}界面|界面.{0,6}还原|新界面|改版界面", re.I)


def ui_reskin(e):
    """我负责项目里的 PSD/效果图换界面需求：返回项目名，否则空"""
    text = base.match_text(e.get("content") or "")
    if not UI_RE.search(text):
        return ""
    p = PROJECT_OF(e.get("chat") or "", e.get("content") or "")
    return p if p and p in (PROJECTS() or []) else ""


def player_fault(e):
    """我负责项目里机器人推送的玩家反馈故障卡片：返回 (项目名, 反馈类型)，否则 None"""
    f = base.player_fault(e.get("content") or "")
    if not f:
        return None
    p = PROJECT_OF(f[0], e.get("chat") or "")
    return (p, f[1]) if p and p in (PROJECTS() or []) else None


def my_aliases():
    """我的名字及去掉姓的叫法（未配置身份时返回空列表，绝不硬编码他人）"""
    out = []
    for n in (_me or []):
        n = str(n or "").strip()
        if not n:
            continue
        out.append(n)
        if len(n) == 3:
            out.append(n[1:])
    return out


def addressed_to_me(e):
    """群消息是否明确指向我：@我、正文点名、引用了我的消息。单聊一律算。"""
    if e.get("kind") == "all-direct" or e.get("mentioned"):
        return True
    text = e.get("content") or ""
    names = my_aliases()
    if any(f"@{n}" in text for n in names):
        return True
    m = re.search(r"\[引用\]\s*([^:：\s]+)\s*[:：]", text)
    if m and m.group(1) in names:
        return True
    return any(n in base.match_text(text) for n in names)


def rule_eval(e):
    """用当前规则重算一条消息：(是否规则命中, 原因, 是否候选)"""
    kind, sender, text, chat = e.get("kind"), e.get("sender") or "", e.get("content") or "", e.get("chat") or ""
    is_direct = kind == "all-direct"
    me = list(_me or [])
    fault = player_fault(e)
    if fault:
        # 玩家反馈的游戏故障不会 @ 任何人，但属于我负责项目的线上问题，需要排查跟进
        return True, f"玩家反馈·{fault[1]}（{fault[0]}）", True
    if not is_direct and not addressed_to_me(e):
        # 群里没 @我、没点名、没引用我：不是我要处理的（我负责项目的换界面需求除外）
        if sender not in me and ui_reskin(e):
            return True, f"PSD/换界面需求（{ui_reskin(e)}）", True
        return False, "群聊未指向我", False
    if is_direct and sender in me:
        return False, "自己发的", False
    if is_direct and any(s in sender for s in _cfg["ignore_senders"]):
        return False, "忽略发送者", False
    if e.get("mentioned") and not any(f"@{n}" in text for n in me):
        text = f"@{me[0]} " + text
    ok, reason = base.classify(chat, "" if is_direct else sender, text, 1, _cfg, me)
    if not ok and reason not in ("忽略会话", "系统提示") and ui_reskin(e):
        return True, f"PSD/换界面需求（{ui_reskin(e)}）", True
    if ok:
        return True, reason, True
    if reason in ("忽略会话", "忽略发送者", "自己发的", "系统提示", "仅图片/链接", "@所有人 公告") or reason.startswith("@他人"):
        return False, reason, False
    body = base.match_text(text)
    cand = bool(e.get("mentioned")) or is_direct or any(base.kw_in(k, body) for k in _cfg["keywords"])
    return False, reason, cand


def recent_events():
    if not os.path.exists(EVENTS):
        return []
    since = (datetime.now() - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    out = []
    with open(EVENTS, encoding="utf-8") as f:
        for line in f.readlines()[-8000:]:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if (e.get("create_time") or e.get("t") or "")[:10] >= since:
                out.append(e)
    return out


def clean(text, n=600):
    t = base.MEDIA_RE.sub("[图片]", text or "")
    t = re.sub(r"\n{2,}", "\n", t).strip()
    return t if len(t) <= n else t[:n] + "…"


def build_prompt(batch, context, open_reqs=None):
    me = _me[0] if _me else "我"
    items = []
    for e in batch:
        ctx = "\n".join(f"    [{c.get('create_time', '')[11:16]}] {c.get('sender') or ''}：{clean(c.get('content'), 160)}"
                        for c in context.get(e["message_id"], []))
        items.append(f"""- id: {e['message_id']}
  会话: {e.get('chat')}（{'单聊' if e.get('kind') == 'all-direct' else '群聊'}）
  发送者: {e.get('sender')}
  时间: {e.get('create_time')}
  是否@我: {'是' if e.get('mentioned') else '否'}
  同会话上文:
{ctx or '    （无）'}
  消息原文:
    {clean(e.get('content')).replace(chr(10), chr(10) + '    ')}""")
    return f"""你在帮「{me}」筛选钉钉消息。{me}正在跟进多个项目的日常协作任务（需求、问题修复、配置、资源、出包、排期等）。
判断下面每条消息是否是**需要{me}本人去处理/跟进/回复确认的工作需求**，并把真正的需求提炼出来。

判定标准：
- 是需求：有人要{me}做某事、改某处、出包/提审/部署、修 bug、给东西、确认方案、评估工时；或项目决策直接落到{me}的工作上（如「去掉 SDK 重新提审」）。
- 不是需求：闲聊、通知/播报、别人之间的对话（没让{me}做事）、{me}自己发出的请求、仅是信息同步且无需{me}动作、测试通过之类的结果反馈、纯图片无上下文。
- 结合同会话上文理解指代（如「那就这个吧」）。同一件事的多条消息，后面的用 merge_into 指向最早那条的 id。
- {me}负责这些项目的 UI 换皮：{"、".join(PROJECTS() or []) or "（无）"}。这些项目里凡是「按 PSD/PSB/效果图/设计稿 换界面、替换 UI、还原新界面、美术给了切图要上」的消息，即使没 @{me}、没点名，也算{me}的需求（is_req=true），todo 写清是哪个界面、素材在哪。单纯讨论美术风格、美术之间对稿不算。
- 机器人推送的「玩家反馈 · 服务名 · 游戏故障」类卡片（玩家报 bug/故障/充值异常），只要属于上面这些项目，即使没 @{me}，也算{me}需要排查跟进的问题（is_req=true），title 写「项目 + 玩家反馈的现象」，todo 写清玩家ID、设备/地区和需要排查的点。
- 如果某条消息是下面「已有的待处理需求」中某一条的补充、追问、范围调整或决策，**且仍然是要{me}去做的**，is_req 设为 true，merge_into 填那条需求的 id。
- 动作的执行人必须是{me}：群里的泛泛提醒（「记得…」「大家注意…」）、明显是让别人做的事、{me}只是被抄送知会的，一律 is_req=false。拿不准执行人是不是{me}时判 false。

只输出一个 JSON 数组，不要任何其他文字。每条消息一个对象：
{{"id": "...", "is_req": true/false, "confidence": 0~1,
  "title": "≤20 字的需求标题（动宾结构，如「RoomMatch2 去 SDK 重新提审美国」）",
  "summary": "1~2 句说清要做什么、范围、约束",
  "todo": ["{me}需要做的具体动作，1~4 条"],
  "project": "项目名（不确定留空）",
  "priority": "高/中/低",
  "due": "截止时间（原文有才填，否则空）",
  "merge_into": "同一件事中更早那条的 id，没有就空",
  "owner": "这件事该谁去做（人名）",
  "why": "≤15 字判定理由"}}
is_req 为 false 时 title/summary/todo 可留空。

已有的待处理需求（近 3 天，可作为 merge_into 目标）：
{chr(10).join(f"- id: {r['id']} | {r['chat']} | {r['title']}" for r in (open_reqs or [])) or '（无）'}

消息列表：
{chr(10).join(items)}
"""


def parse_json_array(text):
    m = re.search(r"\[.*\]", text or "", re.S)
    if not m:
        raise ValueError("AI 未返回 JSON：" + (text or "")[:200])
    return json.loads(m.group(0))


def root_of(mid, vs=None):
    """沿 merge_into 链找到需求的根消息 id"""
    vs = vs if vs is not None else verdicts
    seen = set()
    while mid in vs and vs[mid].get("merge_into") and vs[mid]["merge_into"] in vs and mid not in seen:
        seen.add(mid)
        mid = vs[mid]["merge_into"]
    return mid


def open_reqs(evs):
    """已研判为需求的根消息，供新消息合并"""
    by_id = {e["message_id"]: e for e in evs}
    out = []
    for mid, v in verdicts.items():
        if v.get("is_req") and not v.get("merge_into") and mid in by_id:
            m = v.get("merged") or v
            out.append({"id": mid, "chat": by_id[mid].get("chat"), "title": m.get("title") or ""})
    return out[-40:]


def consolidate_prompt(items):
    msgs = "\n".join(f"[{e.get('create_time', '')[5:16]}] {e.get('sender') or ''}（{e.get('chat')}）：{clean(e.get('content'), 500)}"
                     for e in items)
    me = _me[0] if _me else "我"
    return f"""下面几条钉钉消息已判定为同一个需求（按时间排序）。请把它们合并成**一个**需要{me}处理的需求，以最新的决策为准（前面被推翻的方案不要写成待办）。
只输出一个 JSON 对象，不要其他文字：
{{"title": "≤20 字的需求标题", "summary": "2~3 句：最终要做什么、范围、约束", "todo": ["{me}要做的具体动作，2~6 条"],
  "priority": "高/中/低", "due": "截止时间（原文有才填）", "project": "项目名"}}

消息：
{msgs}
"""


def consolidate(evs):
    """对有子消息的需求，用全部消息重新提炼一份合并后的需求；子消息变化才重算"""
    by_id = {e["message_id"]: e for e in evs}
    groups = {}
    for mid, v in list(verdicts.items()):
        if v.get("is_req") and mid in by_id:
            groups.setdefault(root_of(mid), []).append(mid)
    for root, ids in groups.items():
        if len(ids) < 2 or root not in verdicts:
            continue
        ids = sorted(ids, key=lambda i: by_id[i].get("create_time") or "")
        if (verdicts[root].get("merged") or {}).get("ids") == ids:
            continue
        ok, text, _, _ = agent.call_claude(consolidate_prompt([by_id[i] for i in ids]), HERE, tools=False,
                                           timeout=300, model="sonnet")
        if not ok:
            raise RuntimeError(text)
        m = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        m["ids"] = ids
        m["at"] = datetime.now().strftime("%m-%d %H:%M")
        with lock:
            verdicts[root]["merged"] = m
            save()
        return True  # 一次只做一组，下一轮继续
    return False


def candidates():
    evs = recent_events()
    by_conv = {}
    out = []
    for e in evs:
        by_conv.setdefault(e.get("conversation_id"), []).append(e)
        ok, reason, cand = rule_eval(e)
        e["rule_req"], e["rule_reason"], e["candidate"] = ok, reason, cand
        if cand:
            out.append(e)
    context = {}
    for e in out:
        conv = by_conv.get(e.get("conversation_id"), [])
        i = next((k for k, c in enumerate(conv) if c.get("message_id") == e["message_id"]), 0)
        context[e["message_id"]] = conv[max(0, i - 6):i]
    return out, context


def notify_req(e, v=None):
    created = (e.get("create_time") or "")[:19]
    try:
        if datetime.now() - datetime.strptime(created, "%Y-%m-%d %H:%M:%S") > timedelta(minutes=NOTIFY_WINDOW_MIN):
            return
    except ValueError:
        return
    who = f'{e.get("chat")} · {e.get("sender") or ""}'
    if v:
        agent.notify(f'Claude - 新需求（{v.get("priority") or "中"}）', who, v.get("title") or "",
                     f'Claude 请确认：{e.get("sender") or e.get("chat")} 提了需求，{v.get("title") or ""}')
    else:
        agent.notify("Claude - 钉钉项目需求", who, clean(e.get("content"), 80).replace("\n", " "),
                     f'Claude 请确认：{e.get("chat")} 有新需求')


def notify_update(e, v):
    """已有需求收到补充、追问或范围调整时的横幅"""
    created = (e.get("create_time") or "")[:19]
    try:
        if datetime.now() - datetime.strptime(created, "%Y-%m-%d %H:%M:%S") > timedelta(minutes=NOTIFY_WINDOW_MIN):
            return
    except ValueError:
        return
    root = verdicts.get(root_of(e["message_id"])) or {}
    title = (root.get("merged") or {}).get("title") or root.get("title") or v.get("title") or ""
    who = f'{e.get("chat")} · {e.get("sender") or ""}'
    agent.notify("Claude - 需求有更新", who,
                 (f"【{title}】" if title else "") + clean(e.get("content"), 70).replace("\n", " "),
                 f'Claude 请确认：{e.get("sender") or e.get("chat")} 更新了需求{("，" + title) if title else ""}')


def _whoami():
    import subprocess
    try:
        p = subprocess.run(["dws", "auth", "status", "-f", "json"], capture_output=True, text=True, timeout=60)
        return json.loads(p.stdout).get("user_name", "")
    except Exception:
        return ""


def loop():
    load()
    set_me([_whoami()] + _cfg.get("my_names", []))
    notified = set(verdicts.keys())  # 启动前已研判过的不再通知
    first = True
    backoff_until = 0
    while True:
        try:
            cands, context = candidates()
            todo = [e for e in cands if e["message_id"] not in verdicts]
            with lock:
                status["pending"] = len(todo)
            if first:  # 启动时历史候选只研判、不通知
                notified |= {e["message_id"] for e in cands}
                first = False
            if todo and time.time() >= backoff_until:
                batch = sorted(todo, key=lambda e: e.get("create_time") or "")[:BATCH]
                with lock:
                    status.update(state="running", msg=f"研判中 {len(batch)} 条")
                ok, text, _, _ = agent.call_claude(build_prompt(batch, context, open_reqs(cands)), HERE, tools=False, timeout=300,
                                                   model="sonnet")
                if not ok:
                    raise RuntimeError(text)
                res = {r.get("id"): r for r in parse_json_array(text) if isinstance(r, dict)}
                now = datetime.now().strftime("%m-%d %H:%M")
                with lock:
                    for e in batch:
                        v = res.get(e["message_id"]) or {"is_req": e["rule_req"], "fallback": True,
                                                          "why": "AI 未返回，沿用规则"}
                        v["at"] = now
                        verdicts[e["message_id"]] = v
                    save()
                    status.update(state="ok", msg="", at=now, pending=max(0, len(todo) - len(batch)))
                for e in batch:
                    v = verdicts.get(e["message_id"])
                    if v and v.get("is_req") and e["message_id"] not in notified:
                        if v.get("merge_into"):
                            notify_update(e, v)
                        else:
                            notify_req(e, v)
                    notified.add(e["message_id"])
                continue  # 还有积压就马上下一批
            if time.time() >= backoff_until and consolidate(cands):
                continue
            if time.time() < backoff_until:  # AI 不可用：规则命中的新消息照常通知
                for e in cands:
                    if e["rule_req"] and e["message_id"] not in notified:
                        notify_req(e)
                        notified.add(e["message_id"])
        except Exception as ex:
            backoff_until = time.time() + 300
            with lock:
                status.update(state="error", msg=str(ex)[:300], at=datetime.now().strftime("%m-%d %H:%M"))
        time.sleep(20)


def snapshot():
    with lock:
        return dict(verdicts), dict(status)
