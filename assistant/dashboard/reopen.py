"""QA 打回自动续做。

两个来源：
1. Jira：指派给我的单从「已解决 / QA Review」被打回（→ Reopened 等），等 QA 写完评论（SETTLE_MIN 分钟）后，
   收集打回意见（打回后的评论 + 附件名）、我上次的修复说明、QA 同期发给我的钉钉消息、上次自主任务的改动，
   作为「返工」任务派给自主引擎；完成后 Jira 评论用【返工处理说明】并指派回打回的人。
2. 钉钉：已完成的需求任务，同一需求下又有追加消息，AI 判断是不是「没改好 / 还要改」，是就派返工任务。

只处理当前指派给我的 Jira 单（硬规则）。项目在自动派活白名单里且打开了 auto_reopen 才自动派，否则只提醒 + 面板上一键续做。
"""
import json
import re
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import agent
import autorun

SETTLE_MIN = 5
SCAN_EVERY = 300
RESOLVED = {"resolved", "已解决", "qa review"}
DONE_STATES = RESOLVED | {"closed", "已关闭", "done", "完成"}
FMT = "%Y-%m-%d %H:%M:%S"
HOOKS = {}
_last = {"scan": 0, "error": None}


def S():
    return autorun.S.setdefault("reopens", {})


def jtime(s):
    """Jira 时间 2026-11-19T03:13:00.000+0800 → 本地时间字符串"""
    try:
        s = re.sub(r"\.\d+", "", s)
        s = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", s)
        return datetime.fromisoformat(s).astimezone().strftime(FMT)
    except ValueError:
        return s[:19].replace("T", " ")


def search(jql, fields, expand="", n=30):
    q = {"jql": jql, "fields": fields, "maxResults": n}
    if expand:
        q["expand"] = expand
    return autorun.jira_call("GET", "/rest/api/2/search?" + urllib.parse.urlencode(q)).get("issues", [])


def last_reopen(issue):
    """最后一次「已解决 / QA Review → 其他非完成状态」的流转；返回 (history_id, 时间, 作者显示名, 作者账号, 上一次解决时间)"""
    resolved_at, found = None, None
    for h in (issue.get("changelog") or {}).get("histories") or []:
        for it in h.get("items") or []:
            if it.get("field") != "status":
                continue
            fr, to = (it.get("fromString") or "").lower(), (it.get("toString") or "").lower()
            if to in RESOLVED:
                resolved_at = jtime(h["created"])
            if fr in RESOLVED and to not in DONE_STATES:
                a = h.get("author") or {}
                found = (h["id"], jtime(h["created"]), a.get("displayName") or "", a.get("name") or a.get("key") or "", resolved_at)
    return found


def collect(issue, ro):
    """打回意见：打回前后的评论（谁、什么时候、说了什么）、附件、我上次的修复说明"""
    _, at, who, _, resolved_at = ro
    me = HOOKS["me_jira"]()
    f = issue["fields"]
    comments = (f.get("comment") or {}).get("comments") or []
    mine, qa = None, []
    for c in comments:
        t = jtime(c["created"])
        a = (c.get("author") or {}).get("displayName") or ""
        if a in me and t <= at:
            mine = {"when": t, "body": c.get("body") or ""}
        if a not in me and t >= (resolved_at or at):
            qa.append({"when": t, "who": a, "body": c.get("body") or ""})
    atts = [{"when": jtime(x["created"]), "name": x.get("filename"), "who": (x.get("author") or {}).get("displayName")}
            for x in f.get("attachment") or [] if jtime(x["created"]) >= (resolved_at or at)]
    return mine, qa, atts


def ding_msgs(who, since):
    """打回人同期发给我的钉钉消息（单聊 / @我 / 引用我），QA 常在钉钉里补截图和说明"""
    me = HOOKS["me_name"]()
    out = []
    for e in HOOKS["recent_messages"](60 * 24 * 3):
        if e.get("when", "") < since or e.get("sender") != who:
            continue
        if e.get("kind") == "all-direct" or str(e.get("mentioned")) == "True" or e.get("quoted_sender") == me:
            out.append(f'[{e["when"][5:16]}] {e.get("chat")}：{(e.get("clean_content") or e.get("content") or "")[:300]}')
    return out[-10:]


def prev_task(source, ref):
    ts = [t for t in autorun.S["tasks"].values() if t["source"] == source and t["ref"] == ref]
    return max(ts, key=lambda t: t["created"]) if ts else None


def prev_block(p):
    if not p:
        return ""
    fin = p.get("final") or {}
    _, patch = autorun.git(["log", "-p", "--no-merges", "-n", "5", p.get("kept_branch") or p["branch"]], p["repo"]) if p.get("branch") else (False, "")
    return ("\n上次自主任务（" + p["id"] + "）的处理：\n"
            f"- 结论：{fin.get('summary') or ''}\n- 改动点：" + "；".join(fin.get("changes") or []) + "\n"
            f"- 提交：\n{(p.get('commits') or '').strip()[:800]}\n"
            + (f"- 上次的 diff（节选）：\n```diff\n{patch[:6000]}\n```\n" if patch else ""))


REWORK_RULES = """
这是一次**返工**：上次的修复没有通过 QA 验收，被打回了。
1. 先把上面的打回意见逐条看懂，对照上次的修复找出没解决的真正原因，不要重复上次的思路；
2. 在当前 worktree 里修改并提交（当前代码已包含上次合并进主分支的修复）；
3. jira_comment 用「【返工处理说明】」开头，先引用打回意见（如「针对 XX 的反馈『…』」），再写原因、改动、需要 QA 重点验证的点；
4. 打回意见只有视频 / 图片、看不出具体问题时，用 jira MCP 拉附件看；仍判断不了就 status=need_info，在 questions 里写清要 QA 补什么。
"""


def build_context(key, issue, ro, mine, qa, atts, dmsgs, prev):
    _, at, who, _, resolved_at = ro
    item = next((i for i in (HOOKS["snapshot"]().get("jira") or {}).get("mine") or [] if i["key"] == key), None)
    if not item:
        return None
    spec = HOOKS["build_jira_ctx"](key, [item])
    ctx = spec["context"] + f"\n\n## 打回信息\n{who} 在 {at[5:16]} 把这个单打回（上次解决：{(resolved_at or '?')[5:16]}）。\n"
    if qa:
        ctx += "打回前后的评论：\n" + "\n".join(f'- [{c["when"][5:16]}] {c["who"]}：{c["body"][:800]}' for c in qa) + "\n"
    else:
        ctx += "Jira 上没有写打回意见（可能在钉钉里说的，见下方钉钉消息；或看附件）。\n"
    if atts:
        ctx += "打回后新增的附件：" + "、".join(f'{a["name"]}（{a["who"]}）' for a in atts) + "\n"
    if dmsgs:
        ctx += f"{who} 同期在钉钉发给我的消息（可能和这个单有关，自行判断）：\n" + "\n".join(dmsgs) + "\n"
    if mine:
        ctx += f"\n我上次的修复说明（{mine['when'][5:16]}）：\n{mine['body'][:1500]}\n"
    ctx += prev_block(prev) + REWORK_RULES
    spec.update(context=ctx, title=f"【返工】{spec['title']}")
    spec["meta"] = {**(spec.get("meta") or {}), "reopen": {"who": who, "at": at, "assign_back": ro[3], "prev": prev and prev["id"],
                                                           "comments": qa[-3:], "attachments": [a["name"] for a in atts]}}
    return spec


def scan():
    """扫描被打回的 Jira 单"""
    st = autorun.S["settings"]
    issues = search('assignee = currentUser() AND status changed FROM ("Resolved", "QA Review") AFTER -7d ORDER BY updated DESC',
                    "summary,status,comment,attachment,project", expand="changelog")
    first = autorun.S.get("reopen_baseline") is None
    now = datetime.now()
    for issue in issues:
        key, f = issue["key"], issue["fields"]
        if (f.get("status") or {}).get("name", "").lower() in DONE_STATES:
            continue
        ro = last_reopen(issue)
        if not ro:
            continue
        eid = f"{key}:{ro[0]}"
        with autorun.lock:
            if eid in S():
                continue
            if first and ro[1] < (now - timedelta(hours=2)).strftime(FMT):     # 首次启用：老的打回只记下，不处理
                S()[eid] = {"id": eid, "key": key, "who": ro[2], "at": ro[1], "state": "old", "summary": f.get("summary")}
                continue
        if ro[1] > (now - timedelta(minutes=SETTLE_MIN)).strftime(FMT):
            continue        # 刚打回：等 QA 把评论 / 附件写完
        if not HOOKS["jira_assigned"](key):
            with autorun.lock:
                S()[eid] = {"id": eid, "key": key, "who": ro[2], "at": ro[1], "state": "not_mine", "summary": f.get("summary")}
            continue
        mine, qa, atts = collect(issue, ro)
        dmsgs = ding_msgs(ro[2], ro[4] or ro[1])
        prev = prev_task("jira", key)
        spec = build_context(key, issue, ro, mine, qa, atts, dmsgs, prev)
        if not spec:
            continue
        rec = {"id": eid, "key": key, "who": ro[2], "at": ro[1], "summary": f.get("summary"), "spec": spec,
               "comment": (qa[-1]["body"][:300] if qa else ""), "prev": prev and prev["id"], "state": "pending",
               "found": now.strftime(FMT), "project": spec["project"]}
        auto = st.get("auto_reopen", True) and spec["project"] in set(st["projects"]) and not st["paused"]
        with autorun.lock:
            S()[eid] = rec
            autorun.S["baseline"].setdefault("auto_jira", None)
            if autorun.S["baseline"].get("auto_jira") is not None and key not in autorun.S["baseline"]["auto_jira"]:
                autorun.S["baseline"]["auto_jira"].append(key)      # 不要再被普通 Jira 自动派活当新单接一次
            autorun.save()
        autorun.ledger("-", "reopen_found", True, f'{key} 被 {ro[2]} 打回：{rec["comment"][:80] or "（无评论）"}')
        if auto:
            start(eid, auto=True)
        else:
            agent.notify("Claude - QA 打回", f"{key} 被 {ro[2]} 打回", (rec["comment"] or "Jira 上没写意见")[:90],
                         f"Claude 请确认：{ro[2]}打回了{key}，要不要续做")
    with autorun.lock:
        if first:
            autorun.S["reopen_baseline"] = now.strftime(FMT)
        autorun.save()


def start(eid, auto=False):
    with autorun.lock:
        rec = S().get(eid)
        if not rec or rec.get("state") not in ("pending",):
            return False, "这条打回已经处理过了", None
        sp = rec["spec"]
    if not HOOKS["jira_assigned"](rec["key"]):
        return False, "这个单现在没指派给你，不处理", None
    ok, msg, tid = autorun.create_task("jira", rec["key"], sp["title"], sp["project"], sp["repo"], sp["context"], sp["meta"], auto=auto)
    with autorun.lock:
        if ok:
            rec.update(state="started", task=tid)
        autorun.save()
    autorun.ledger(tid or "-", "reopen_start", ok, f'{rec["key"]}：{msg}')
    if ok:
        agent.notify("Claude - QA 打回，已自动续做" if auto else "Claude - 已开始返工", f'{rec["key"]} 被 {rec["who"]} 打回',
                     (rec.get("comment") or "")[:90] or "带上打回意见和上次的改动续做",
                     f'Claude 任务完成：{rec["who"]}打回了{rec["key"]}，已经开始返工' if auto else None)
    return ok, msg, tid


def dismiss(eid):
    with autorun.lock:
        rec = S().get(eid)
        if not rec:
            return False, "找不到"
        rec["state"] = "dismissed"
        autorun.save()
    return True, "已忽略"


# ---------- 钉钉：已完成需求的追加消息 ----------

JUDGE_PROMPT = """用户（{me}）之前处理完了一个钉钉群需求，并回复了处理结果。之后同一需求下又有新消息。
判断新消息是不是在说**上次没改好 / 有问题 / 还要改**（返工），而不是「好的 / 收到 / 谢谢」、闲聊、或者提一个毫不相关的新需求。

需求：{title}
上次的处理结论：{summary}
新消息：
{lines}

只输出一个 JSON：{{"rework": true/false, "reason": "一句话", "ask": "如果要返工，用一两句话写清楚要改什么"}}"""


def judge_req(t, msgs):
    st = autorun.S["settings"]
    conv = (t.get("meta") or {}).get("conversation_id") or ""
    if conv:      # 只有原需求所在会话里的追加消息才可能是打回；别的群里的话多半是另一个项目/另一件事
        other = [m for m in msgs if m.get("conversation_id") and m["conversation_id"] != conv]
        msgs = [m for m in msgs if m not in other]
        if other:
            autorun.ledger(t["id"], "reopen_judge_skip", True,
                           "不是原需求所在群，不按返工处理：" + "；".join(f'{m.get("chat") or ""}·{m["sender"]}' for m in other)[:200])
        if not msgs:
            return
    lines = "\n".join(f'[{m["when"][5:16]}] {m["sender"]}：{m["content"][:300]}' for m in msgs)
    ok, out, _, cost = agent.call_claude(JUDGE_PROMPT.format(me=HOOKS["me_name"](), title=t["title"],
                                                             summary=(t.get("final") or {}).get("summary") or "", lines=lines),
                                         autorun.HERE, tools=False, timeout=120, purpose="reopen")
    m = re.search(r"\{.*\}", out or "", re.S)
    try:
        r = json.loads(m.group(0)) if (ok and m) else {}
    except ValueError:
        r = {}
    autorun.ledger(t["id"], "reopen_judge", ok, f'{"返工" if r.get("rework") else "不是返工"}：{r.get("reason") or ""}（${cost or 0:.3f}）')
    if not r.get("rework"):
        return
    eid = f'req:{t["id"]}:{msgs[-1]["message_id"]}'
    ctx = (t["context"] + "\n\n## 返工\n上次已经处理完并回复了群里，之后群里又说：\n" + lines + f"\n\n要改的：{r.get('ask') or ''}\n"
           + prev_block(t) + REWORK_RULES.replace("jira_comment 用「【返工处理说明】」开头", "reply_draft 先说明这次针对反馈改了什么"))
    spec = {"title": "【返工】" + t["title"], "project": t["project"], "repo": t["repo"], "context": ctx,
            "meta": {**t["meta"], "ids": list(t["meta"].get("ids") or []), "reopen": {"who": msgs[-1]["sender"], "at": msgs[-1]["when"],
                                                                                      "prev": t["id"], "comments": [{"who": m["sender"], "when": m["when"], "body": m["content"]} for m in msgs[-3:]]}}}
    rec = {"id": eid, "key": t["title"][:40], "who": msgs[-1]["sender"], "at": msgs[-1]["when"], "summary": t["title"], "spec": spec,
           "comment": r.get("ask") or msgs[-1]["content"][:200], "prev": t["id"], "state": "pending", "found": autorun.now(),
           "project": t["project"], "source": "req", "ref": t["ref"]}
    with autorun.lock:
        S()[eid] = rec
        autorun.save()
    if st.get("auto_reopen", True) and t["project"] in set(st["projects"]) and not st["paused"]:
        ok, msg, tid = autorun.create_task("req", t["ref"], spec["title"], t["project"], t["repo"], ctx, spec["meta"], auto=True)
        with autorun.lock:
            if ok:
                rec.update(state="started", task=tid)
            autorun.save()
        autorun.ledger(tid or "-", "reopen_start", ok, f'需求返工：{msg}')
        agent.notify("Claude - 需求被打回，已自动续做", t["title"][:40], (r.get("ask") or "")[:90],
                     f'Claude 任务完成：{rec["who"]}说需求还要改，已经开始返工')
    else:
        agent.notify("Claude - 需求被打回", t["title"][:40], (r.get("ask") or "")[:90], f'Claude 请确认：{rec["who"]}说需求还要改，要不要续做')


def start_any(eid):
    rec = S().get(eid) or {}
    if rec.get("source") == "req":
        with autorun.lock:
            if rec.get("state") != "pending":
                return False, "这条打回已经处理过了", None
        sp = rec["spec"]
        ok, msg, tid = autorun.create_task("req", rec["ref"], sp["title"], sp["project"], sp["repo"], sp["context"], sp["meta"])
        with autorun.lock:
            if ok:
                rec.update(state="started", task=tid)
            autorun.save()
        return ok, msg, tid
    return start(eid)


def payload():
    with autorun.lock:
        items = []
        for r in S().values():
            if r.get("state") not in ("pending", "started"):
                continue
            it = {k: v for k, v in r.items() if k != "spec"}
            cs = (((r.get("spec") or {}).get("meta") or {}).get("reopen") or {}).get("comments") or []
            it["said"] = (cs[-1].get("body") or "")[:200] if cs else ""      # 打回人的原话（面板上直接看到 QA 说了什么）
            items.append(it)
    items.sort(key=lambda r: r.get("at") or "", reverse=True)
    return {"items": items[:20], "last_scan": _last["scan"] and datetime.fromtimestamp(_last["scan"]).strftime("%H:%M"),
            "error": _last["error"]}


def loop():
    while True:
        try:
            scan()      # 关了自动续做也扫：打回照样进面板 + 提醒，只是不自动派
            _last.update(scan=time.time(), error=None)
        except Exception as ex:
            _last["error"] = repr(ex)[:200]
            autorun.ledger("-", "reopen_scan", False, ex)
        time.sleep(SCAN_EVERY)


def init(**hooks):
    HOOKS.update(hooks)
    threading.Thread(target=loop, daemon=True).start()
