"""钉钉卡片审批：自主任务进入待审 → 往「我和自己」的单聊发一张互动卡片，手机上点「通过 / 打回 / 放弃」即可推进。

- 发卡：dws aicard preview（只能发给当前登录用户本人，不会发给别人）；
- 收点击：dws event consume user_card_action_triggered 长连接；
- 安全：只认操作者 uid == 我本人；卡片带「轮次号」，任务又跑了一轮（打回 / 追加需求 / 编译修复）后旧卡片作废；
  「通过」执行的动作 = 电脑上审批弹窗默认勾选的那些（适用且未禁用 L3、未执行过），回群 / Jira 用 Claude 的草稿。
"""
import json
import re
import os
import subprocess
import threading
import time
import uuid

import agent
import autorun
import promises
import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = platform_compat.default_data_dir()
CARD_DIR = os.path.join(DATA_DIR, "autorun_cards")
CATALOG = "https://dingtalk.com/card/a2ui/catalogs/public/catalog.json"
EVENT_LOG = os.path.join(DATA_DIR, "logs", "card_events.jsonl")
ME = {"uid": None, "odid": None}
state = {"listener": "未启动", "last_event": None, "sent": 0, "handled": 0}
_lock = threading.Lock()


def dws(args, timeout=60, stdin=None):
    try:
        p = platform_compat.run_dws(args, timeout=timeout, input=stdin)
    except subprocess.TimeoutExpired:
        return False, {"error": "超时"}
    try:
        js = json.loads(p.stdout or "{}")
    except ValueError:
        js = {"raw": (p.stdout or p.stderr)[-500:]}
    return p.returncode == 0 and not js.get("error"), js


def me():
    """本人身份：userId 与 openDingTalkId（卡片回调里操作者只给 openDingTalkId）"""
    if not ME["odid"]:
        ok, js = dws(["contact", "user", "get-self"])
        try:
            m = js["result"][0]["orgEmployeeModel"]
            ME["uid"], ME["odid"] = str(m["userId"]), m["openDingTalkId"]
        except (KeyError, IndexError, TypeError):
            pass
    return ME


def round_key(t):
    return f'{t["id"]}:{len(t.get("rounds") or [])}:{t.get("finished") or ""}:{t.get("rev", 0)}'


def default_actions(t):
    p = autorun.approval_plan(t)
    return [a for a in autorun.ACTIONS if a in p["approve"] or (a == "reply" and p["reply"])]


GREEN = ("#16a34a", "#22c55e")


def button_block(rows):
    """rows: [[(op, label, action), ...], ...]，每行最多 2 个。返回 (组件列表, 按钮规格 {op: {label, action}})"""
    comps, specs, row_ids = [], {}, []
    for r, row in enumerate(rows):
        rid = f"brow{r}"
        row_ids.append(rid)
        comps.append({"id": rid, "component": "Row", "gap": 8, "children": [f"b_{op}" for op, _, _ in row]})
        for op, label, action in row:
            specs[op] = {"label": label, "action": action}
            comps += button_comps(op, specs[op])
    comps.insert(0, {"id": "btns", "component": "Column", "gap": 8, "children": row_ids})
    return comps, specs


def button_comps(op, spec, picked=None):
    """picked=None 正常可点；picked==op 绿色 ✓（选中）；否则灰色不可点"""
    b = {"id": f"b_{op}", "component": "Button", "child": f"bl_{op}", "action": spec["action"], "weight": 1}
    lbl = {"id": f"bl_{op}", "component": "Text", "text": spec["label"]}
    if picked is not None:
        if picked == op:
            lbl.update(text="✓ " + spec["label"], bold=True, customLightColor=GREEN[0], customDarkColor=GREEN[1])
        else:
            b["disabled"] = True
    return [b, lbl]


def _txt(cid, text, lines=6):
    return {"id": cid, "component": "Text", "text": text, "maxLine": lines}


def build_card(t, nonce):
    f = t.get("final") or {}
    sid = "auto-" + t["id"]
    acts = default_actions(t)
    names = autorun.ACTION_NAMES
    src = {"req": "钉钉需求", "jira": "Jira", "manual": "手动", "build": "构建失败", "res": "资源接力"}.get(t["source"], t["source"])
    ncommit = len([l for l in (t.get("commits") or "").splitlines() if l.strip()])
    cc = t.get("compile") or {}
    cc_txt = {"ok": "编译 ✅", "fail": "编译 ❌", "skip": "编译未检查"}.get(cc.get("status"), "")
    status = {"done": "做完了", "need_info": "需要你确认", "cannot": "处理不了"}.get(f.get("status"), "待审")
    comps = [{"id": "root", "component": "Column", "children": []}]
    kids = comps[0]["children"]

    def add(c):
        comps.append(c)
        kids.append(c["id"])

    add(_txt("title", f"🤖 {status}：{t['title'][:60]}", 2))
    add(_txt("meta", " · ".join(x for x in [t.get("project") or "", src, f"{ncommit} 个提交" if ncommit else "无提交", cc_txt] if x), 2))
    if f.get("summary"):
        add(_txt("summary", f["summary"][:300], 5))
    if f.get("changes"):
        add(_txt("changes", "改动：\n" + "\n".join("• " + c[:80] for c in f["changes"][:5]), 7))
    if cc.get("status") == "fail":
        add(_txt("ccerr", "编译错误：\n" + "\n".join(f'• {e["file"].split("/")[-1]}({e["line"]}) {e["code"]} {e["msg"][:50]}'
                                                  for e in (cc.get("new_errors") or [])[:4]), 6))
    if f.get("verify"):
        add(_txt("verify", "需要验证：\n" + "\n".join("• " + c[:80] for c in f["verify"][:3]), 5))
    if f.get("questions"):
        add(_txt("questions", "⚠ 待确认：\n" + "\n".join("• " + c[:80] for c in f["questions"][:3]), 5))
    base = [a for a in acts if a != "reply"]
    with_reply = "reply" in acts
    applied = [a for a in autorun.ACTIONS if (t.get("applied") or {}).get(a)]
    if applied:
        add(_txt("applied", "✅ 已自动执行：" + "、".join(names[a] for a in applied), 2))
    if with_reply:      # 回群要单独确认：卡片上先给出要发的原文，「通过」不带回群，只有点「通过并回群」才发
        draft = (f.get("reply_draft") or "").strip()
        add(_txt("draft", "回群内容预览：\n" + (draft[:400] if draft else "（空，需要先在电脑面板填写）"), 8))
    lines = []
    if base:
        lines.append("「通过」将执行：" + "、".join(names[a] for a in base) + ("（不回群）" if with_reply else ""))
    if with_reply:
        lines.append("「通过并回群」" + ("另外" if base else "将") + "执行：" + names["reply"])
    off = autorun.approval_plan(t)["off"]
    if off:
        lines.append("不会执行：" + "；".join(f"{autorun.authz.SHORT[a]}（{why}）" for a, why in off.items()))
    add(_txt("acts", "\n".join(lines) if lines else "没有可执行的动作（可以打回或放弃）", 5))
    add({"id": "fb", "component": "TextField", "label": "打回意见 / 放弃理由（选填）", "value": {"path": "/form/text"}})
    ev = lambda op, extra=None: {"event": {"name": "auto_" + op, "context": {"tid": t["id"], "nonce": nonce, "op": op, **(extra or {})}}}
    txt = {"text": {"path": "/form/text"}}
    # 合并 / 推送已自动做完、只剩回群时，也要能不回群直接结束
    ok_txt = "通过" if with_reply and base else "通过并执行" if base else "结束，不回群"
    ok_btns = ([("approve", ok_txt, ev("approve"))] if base or (applied and with_reply) else []) + \
              ([("approve_reply", "通过并回群", ev("approve_reply"))] if with_reply else [])
    rest = [("feedback", "打回修改", ev("feedback", txt)), ("reject", "放弃", ev("reject", txt))]
    rows = [ok_btns, rest] if ok_btns else [rest]
    bcomps, specs = button_block(rows)
    comps.extend(bcomps)
    kids.append("btns")
    SPECS[sid] = specs
    add(_txt("status", {"path": "/ui/status"}, 3))
    return sid, [
        {"version": "v1.0", "createSurface": {"surfaceId": sid, "catalogId": CATALOG}},
        {"version": "v1.0", "updateDataModel": {"surfaceId": sid, "path": "/", "value": {"form": {"text": ""}, "ui": {"status": ""}}}},
        {"version": "v1.0", "updateComponents": {"surfaceId": sid, "components": comps}},
    ]


OLD_CARDS_KEPT = 5


def _backoff(prev):
    """发送失败的退避：1 分钟起，逐次翻倍，最长 15 分钟"""
    n = (prev or {}).get("fails", 0) + 1
    return {"fails": n, "retry_at": time.time() + min(60 * 2 ** (n - 1), 900)}


def _due(c):
    return time.time() >= (c or {}).get("retry_at", 0)


def send(t):
    nonce = uuid.uuid4().hex[:10]
    sid, msgs = build_card(t, nonce)
    os.makedirs(CARD_DIR, exist_ok=True)
    path = os.path.join(CARD_DIR, t["id"] + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(msgs, f, ensure_ascii=False)
    ok, js = dws(["aicard", "preview", "--file", path, "--summary", f"待审：{t['title'][:40]}"], timeout=90)
    biz = ((js.get("data") or {}).get("bizId")) if ok else None
    specs = SPECS.pop(sid, {})
    with autorun.lock:
        prev = t.get("card") or {}
        if biz:
            if prev.get("biz"):      # 旧卡片还留在钉钉里、还能被点：记下它的按钮，之后有人点它才能在那张卡片上标「已过期」
                old = t.setdefault("card_old", [])
                old.append({"biz": prev["biz"], "sid": prev.get("sid") or sid, "specs": prev.get("specs") or {}})
                del old[:-OLD_CARDS_KEPT]
            t["card"] = {"round": round_key(t), "nonce": nonce, "biz": biz, "sid": sid, "sent": autorun.now(), "specs": specs,
                         "error": None}
        else:
            # 没发出去：不能记成「本轮已发」（round 不动），否则 sync_once 认为发过了，这一轮就再也没有卡片。
            # 上一张卡片的信息原样保留（它可能还会被点），只记失败次数和下次重试时间。
            t["card"] = {**prev, "biz": prev.get("biz"), **_backoff(prev),
                         "error": json.dumps(js, ensure_ascii=False)[:300]}
        autorun.save()
    autorun.ledger(t["id"], "card_send", bool(biz), "钉钉审批卡片已发到你的单聊" if biz
                   else f'{t["card"]["error"]}（第 {t["card"]["fails"]} 次失败，稍后自动重发）')
    state["sent"] += bool(biz)


LABELS = {"approve": "通过并执行", "approve_reply": "通过并回群", "feedback": "打回修改", "reject": "放弃", "p_done": "已完成",
          "p_snooze": "推迟 1 小时", "p_tomorrow": "推迟到明天", "p_drop": "不用跟了",
          "s_go": "确认开工", "s_no": "不做", "s_done": "已处理",
          "w_nudge": "帮我催一下", "w_done": "已收到", "w_tomorrow": "明天再说", "w_drop": "不用等了"}
SPECS = {}


def update(t, text, finish=True, pick=None, unlock=False, card=None):
    """写卡片底部状态行；pick=op 把点的那个按钮标绿（✓）、其他按钮置灰不可点；unlock=True 恢复全部按钮（执行失败可重试）。
    card：要更新的那张卡片（默认是任务当前的卡片）；点的是旧卡片时必须传被点的那张，不能把「已过期」写到最新卡片上。"""
    c = card or t.get("card") or {}
    if not c.get("biz"):
        return
    msg = [json.dumps({"version": "v1.0", "updateDataModel": {"surfaceId": c["sid"], "path": "/ui/status", "value": text}},
                      ensure_ascii=False)]
    specs = c.get("specs") or {}
    if specs and (pick or unlock):
        comps = []
        for op, spec in specs.items():
            comps += button_comps(op, spec, None if unlock else pick)
        msg.append(json.dumps({"version": "v1.0", "updateComponents": {"surfaceId": c["sid"], "components": comps}},
                              ensure_ascii=False))
    ok, js = dws(["chat", "message", "update-a2ui-card", "--biz-id", c["biz"], "--content", json.dumps(msg, ensure_ascii=False),
                  "--flow-status", "FINISH" if finish else "PROCESSING", "--a2ui-annotations", "[]"], timeout=60)
    return ok, js


def picked(op):
    return f"你点了「{LABELS.get(op, op)}」· {time.strftime('%m-%d %H:%M')}"


def send_promise(it, head, sub):
    """承诺提醒卡片：已完成 / 推迟 1 小时 / 推迟到明天 / 不用跟了"""
    if not autorun.S["settings"].get("card_approve", True):
        return
    nonce = uuid.uuid4().hex[:10]
    sid = "promise-" + it["id"]
    ctx = lambda op: {"pid": it["id"], "nonce": nonce, "op": op}
    bcomps, specs = button_block([[("p_done", "已完成", {"event": {"name": "p_done", "context": ctx("p_done")}}),
                                   ("p_drop", "不用跟了", {"event": {"name": "p_drop", "context": ctx("p_drop")}})],
                                  [("p_snooze", "推迟 1 小时", {"event": {"name": "p_snooze", "context": ctx("p_snooze")}}),
                                   ("p_tomorrow", "推迟到明天", {"event": {"name": "p_tomorrow", "context": ctx("p_tomorrow")}})]])
    comps = [{"id": "root", "component": "Column", "children": ["t", "m", "q", "btns", "status"]},
             _txt("t", "⏰ " + head, 2),
             _txt("m", sub, 2),
             _txt("q", f'你当时说（{it["when"][5:16]}，{it["chat"]}）：{it["text"][:120]}' + (f'\n对方：{it["quoted"][:80]}' if it.get("quoted") else ""), 5),
             *bcomps,
             _txt("status", {"path": "/ui/status"}, 2)]
    msgs = [{"version": "v1.0", "createSurface": {"surfaceId": sid, "catalogId": CATALOG}},
            {"version": "v1.0", "updateDataModel": {"surfaceId": sid, "path": "/", "value": {"ui": {"status": ""}}}},
            {"version": "v1.0", "updateComponents": {"surfaceId": sid, "components": comps}}]
    os.makedirs(CARD_DIR, exist_ok=True)
    path = os.path.join(CARD_DIR, "promise-" + it["id"] + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(msgs, f, ensure_ascii=False)
    ok, js = dws(["aicard", "preview", "--file", path, "--summary", head[:40]], timeout=90)
    biz = ((js.get("data") or {}).get("bizId")) if ok else None
    with promises.lock:
        it["card"] = {"nonce": nonce, "biz": biz, "sid": sid, "specs": specs}
        promises.save()


def send_start_card(t):
    """开工确认卡片：自动派的活（授权为「需确认」）先问你，点「确认开工」才执行"""
    if autorun.in_quiet():
        with autorun.lock:
            t["start_card"] = {**(t.get("start_card") or {}), "held": True}      # 没有 biz：时段结束后由 sync_once 补发
            autorun.save()
        autorun.ledger(t["id"], "start_card", True, "免打扰时段，开工确认卡片等时段结束后再发")
        return
    nonce = uuid.uuid4().hex[:10]
    sid = "start-" + t["id"]
    ev = lambda op: {"event": {"name": op, "context": {"stid": t["id"], "nonce": nonce, "op": op, "text": {"path": "/form/text"}}}}
    bcomps, specs = button_block([[("s_go", "确认开工", ev("s_go")), ("s_no", "不做", ev("s_no"))]])
    cat = autorun.CATS.get(autorun.cat_of(t), t["source"])
    ctx = re.sub(r"\n{2,}", "\n", t.get("context") or "").strip()
    rc = (t.get("meta") or {}).get("reopen") or {}
    detail = (f'{rc.get("who")} {str(rc.get("at") or "")[5:16]} 打回：' + ((rc.get("comments") or [{}])[-1].get("body") or "（没写意见）")[:150]
              if rc else ctx[:260])
    comps = [{"id": "root", "component": "Column", "children": ["t", "m", "d", "w", "fb", "btns", "status"]},
             _txt("t", f"🤖 想开工：{t['title'][:60]}", 2),
             _txt("m", f"{cat} · {t.get('project') or '未识别项目'} · {t.get('created', '')[5:16]}", 1),
             _txt("d", detail, 6),
             _txt("w", ("确认后：直接在项目主仓库当前分支上开任务分支改，改完在工程里验证、再编译，进入待审再发审批卡片；"
                        "审核期间主仓库停在任务分支，通过后合并回原分支，放弃则切回并删掉分支。"
                        if autorun.use_inplace(t) else "确认后：在独立 worktree 里改，改完先编译，进入待审再发审批卡片；")
                  + "这里只授权开工；做完后合并 / 推送 / Jira 按「任务授权」里的设置执行，回群要你单独确认。", 4 if autorun.use_inplace(t) else 3),
             {"id": "fb", "component": "TextField", "label": "你的意见（选填）：确认时带给 Claude 照做；不做时记为理由", "value": {"path": "/form/text"}},
             *bcomps, _txt("status", {"path": "/ui/status"}, 2)]
    msgs = [{"version": "v1.0", "createSurface": {"surfaceId": sid, "catalogId": CATALOG}},
            {"version": "v1.0", "updateDataModel": {"surfaceId": sid, "path": "/", "value": {"form": {"text": ""}, "ui": {"status": ""}}}},
            {"version": "v1.0", "updateComponents": {"surfaceId": sid, "components": comps}}]
    os.makedirs(CARD_DIR, exist_ok=True)
    path = os.path.join(CARD_DIR, sid + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(msgs, f, ensure_ascii=False)
    ok, js = dws(["aicard", "preview", "--file", path, "--summary", f"确认开工：{t['title'][:36]}"], timeout=90)
    biz = ((js.get("data") or {}).get("bizId")) if ok else None
    with autorun.lock:
        prev = t.get("start_card") or {}
        t["start_card"] = {"nonce": nonce, "biz": biz, "sid": sid, "specs": specs,
                           "error": None if biz else json.dumps(js, ensure_ascii=False)[:300],
                           **({} if biz else _backoff(prev))}      # 没发出去：sync_once 到点重发
        autorun.save()
    autorun.ledger(t["id"], "start_card", bool(biz), "开工确认卡片已发到你的钉钉" if biz else t["start_card"]["error"])


def handle_start(ctx):
    t = autorun.S["tasks"].get(str(ctx.get("stid")))
    if not t:
        return
    c = t.get("start_card") or {}
    fake = {"card": c}
    op = ctx.get("op")
    if ctx.get("nonce") != c.get("nonce") or c.get("used"):
        return
    c["used"] = op
    note = str(ctx.get("text") or "").strip()
    ok, msg = autorun.confirm_start(t["id"], op == "s_go", note, via="card")
    if not ok:
        msg += f"（当前状态：{t['status']}）"
    update(fake, picked(op) + (f"（意见：{note[:80]}）" if note else "") + "\n" + ("✅ " if ok else "⚪ ") + msg, pick=op)


def send_wait_card(it, head, sub, draft):
    """等别人的事：超时提醒卡片，可一键引用原消息催办（发出的话术卡片上写明）"""
    if not autorun.S["settings"].get("card_approve", True):
        return
    nonce = uuid.uuid4().hex[:10]
    sid = "wait-" + it["id"]
    ev = lambda op: {"event": {"name": op, "context": {"pid": it["id"], "nonce": nonce, "op": op}}}
    rows = ([[("w_nudge", "帮我催一下", ev("w_nudge")), ("w_done", "已收到", ev("w_done"))]] if it.get("mid") else
            [[("w_done", "已收到", ev("w_done"))]]) + [[("w_tomorrow", "明天再说", ev("w_tomorrow")), ("w_drop", "不用等了", ev("w_drop"))]]
    bcomps, specs = button_block(rows)
    src = f'{"对方说" if it.get("type") == "their" else "你当时托他"}（{it["when"][5:16]}，{it["chat"]}）：{it["text"][:120]}'
    comps = [{"id": "root", "component": "Column", "children": ["t", "m", "q", "d", "btns", "status"]},
             _txt("t", "⏳ " + head, 2), _txt("m", sub, 2), _txt("q", src, 5),
             _txt("d", f"点「帮我催一下」会引用原消息、@{it['to']} 发出：\n「{draft}」" if it.get("mid") else "手动记的事项，没有原消息可引用", 4),
             *bcomps, _txt("status", {"path": "/ui/status"}, 3)]
    msgs = [{"version": "v1.0", "createSurface": {"surfaceId": sid, "catalogId": CATALOG}},
            {"version": "v1.0", "updateDataModel": {"surfaceId": sid, "path": "/", "value": {"ui": {"status": ""}}}},
            {"version": "v1.0", "updateComponents": {"surfaceId": sid, "components": comps}}]
    os.makedirs(CARD_DIR, exist_ok=True)
    path = os.path.join(CARD_DIR, sid + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(msgs, f, ensure_ascii=False)
    ok, js = dws(["aicard", "preview", "--file", path, "--summary", head[:40]], timeout=90)
    biz = ((js.get("data") or {}).get("bizId")) if ok else None
    with promises.lock:
        it["card"] = {"nonce": nonce, "biz": biz, "sid": sid, "specs": specs, "draft": draft}
        promises.save()


def clicked_biz(ev):
    """回调里带的「被点的那张卡片」的 bizId（没有时返回空串）"""
    body = ((ev.get("payload") or {}).get("body")) or {}
    return str((body.get("bizInfoDTO") or {}).get("bizId") or "")


def handle_promise(ctx, biz=""):
    it = promises.S["items"].get(str(ctx.get("pid")))
    if not it:
        autorun.ledger(str(ctx.get("pid")), "card_click", False, f"忽略：找不到这条承诺（{LABELS.get(ctx.get('op'), ctx.get('op'))}）")
        return
    c = it.get("card") or {}
    fake = {"card": c}
    op = ctx.get("op")
    on_current = (biz == c["biz"]) if biz and c.get("biz") else ctx.get("nonce") == c.get("nonce")
    if not on_current:        # 点的是更早的一张提醒：只在被点的那张上标过期，别动最新那张
        if biz:
            sid = ("wait-" if str(op).startswith("w_") else "promise-") + it["id"]
            update(fake, picked(op) + "\n⚪ 这张提醒已过期，以最新的提醒或电脑面板为准", card={"biz": biz, "sid": sid, "specs": {}})
        return
    if ctx.get("nonce") != c.get("nonce") or c.get("used"):
        if c.get("used"):
            return            # 已处理过：卡片上已经标了选中的按钮，不再改
        update(fake, picked(op) + "\n⚪ 这张提醒已过期，以电脑面板为准", pick=op)
        return
    c["used"] = op
    if op == "w_nudge":
        update(fake, picked(op) + "\n⏳ 正在发送…", finish=False, pick=op)
        ok, msg = promises.nudge(it["id"], c.get("draft"))
    else:
        ok, msg = promises.act(it["id"], {"p_done": "done", "w_done": "done", "p_drop": "drop", "w_drop": "drop"}.get(op, "snooze"),
                               "tomorrow" if op in ("p_tomorrow", "w_tomorrow") else 60)
    with promises.lock:
        promises.save()
    update(fake, picked(op) + "\n" + ("✅ " if ok else "❌ ") + str(msg), pick=op)


def find_ctx(obj):
    """回调 payload 里找我们放进去的 context（有 tid + op）"""
    if isinstance(obj, dict):
        if ("tid" in obj or "pid" in obj or "stid" in obj) and "op" in obj:
            return obj
        for v in obj.values():
            r = find_ctx(v)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_ctx(v)
            if r:
                return r
    elif isinstance(obj, str) and '"tid"' in obj:
        try:
            return find_ctx(json.loads(obj))
        except ValueError:
            return None
    return None


def handle(ev):
    os.makedirs(os.path.dirname(EVENT_LOG), exist_ok=True)
    with open(EVENT_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False)[:20000] + "\n")
    state["last_event"] = autorun.now()
    body = ((ev.get("payload") or {}).get("body")) or {}
    op_dto = body.get("operatorDTO") or {}
    uid, odid = str(op_dto.get("uid") or ""), str(op_dto.get("openDingTalkId") or "")
    ctx = find_ctx(ev)
    if not ctx:
        return
    mine = me()
    is_me = (odid and odid == mine.get("odid")) or (uid and uid == mine.get("uid"))
    if not mine.get("odid") or not is_me:     # 严格校验：认不出操作者、或不是本人，一律不执行
        autorun.ledger(str(ctx.get("tid") or ctx.get("pid") or ctx.get("stid")), "card_click", False, f"忽略：操作者 {odid or uid or '未知'} 不是本人或无法确认")
        return
    if "pid" in ctx:
        state["handled"] += 1
        return handle_promise(ctx, clicked_biz(ev))
    if "stid" in ctx:
        state["handled"] += 1
        return handle_start(ctx)
    t = autorun.S["tasks"].get(str(ctx.get("tid")))
    if not t:
        return
    c = t.get("card") or {}
    op, text = ctx.get("op"), str(ctx.get("text") or "").strip()
    biz = clicked_biz(ev)
    on_current = (biz == c["biz"]) if biz and c.get("biz") else ctx.get("nonce") == c.get("nonce")
    expired = "\n⚪ 这张卡片已过期（任务状态已变化），没有执行；请看最新卡片或电脑面板"
    if not on_current:
        # 点的是之前某一轮的旧卡片：只在被点的那张上标过期。不能更新 t["card"]——那是最新的卡片，会被置灰、结束掉
        if biz:
            old = next((o for o in reversed(t.get("card_old") or []) if o.get("biz") == biz), None)
            update(t, picked(op) + expired, pick=op if old else None,
                   card=old or {"biz": biz, "sid": c.get("sid") or "auto-" + t["id"], "specs": {}})
        else:
            autorun.ledger(t["id"], "card_click", False, f"点的是旧卡片（{LABELS.get(op, op)}），没有执行")
        return
    if t["status"] == "desktop" and ctx.get("nonce") == c.get("nonce") and not c.get("used"):
        update(t, picked(op) + DESKTOP_NOTE, finish=False)      # 卡片没过期：桌面端没产生新内容的话还能接着用
        return
    if ctx.get("nonce") != c.get("nonce") or c.get("round") != round_key(t) or t["status"] != "review":
        if c.get("used"):
            return            # 已处理过：卡片上已经标了选中的按钮
        update(t, picked(op) + expired, pick=op)
        return
    with _lock:
        if c.get("used"):
            return
        c["used"] = True
    state["handled"] += 1
    autorun.ledger(t["id"], "card_click", True, f"{op}：{text[:100]}")
    if op in ("approve", "approve_reply"):
        acts = default_actions(t)
        if op == "approve":          # 「通过」不含回群；回群必须点「通过并回群」单独确认
            acts = [a for a in acts if a != "reply"]
        update(t, picked(op) + "\n⏳ 正在执行：" + ("、".join(autorun.ACTION_NAMES[a] for a in acts) or "结束任务"), finish=False, pick=op)
        ok, msg = autorun.apply(t["id"], {a: True for a in acts}, via="card")
        retry = not ok and t["status"] in ("review", "desktop")
        if retry:
            c["used"] = False         # 执行失败、任务仍待审：恢复按钮，允许在同一张卡片上再点
            msg += "（已执行的步骤不会重复，处理好后可以再点「通过」，或去电脑面板）"
        update(t, picked(op) + "\n" + ("✅ " if ok else "❌ ") + msg, finish=ok, pick=None if retry else op, unlock=retry)
    elif op == "feedback":
        if not text:
            c["used"] = False
            update(t, "✍ 请先在输入框里写打回意见，再点「打回修改」", finish=False)
            return
        ok, msg = autorun.feedback(t["id"], text)
        update(t, picked(op) + f"（意见：{text[:60]}）\n" + ("↩ " if ok else "❌ ") + msg, pick=op)
    elif op == "reject":
        ok, msg = autorun.reject(t["id"], text)
        update(t, picked(op) + (f"（理由：{text[:60]}）" if text else "") + "\n" + ("🗑 " if ok else "❌ ") + msg, pick=op)


def listener():
    backoff = 5
    while True:
        state["listener"] = "连接中"
        try:
            p = subprocess.Popen(platform_compat.dws_cmd(["event", "consume", "user_card_action_triggered", "--flatten", "-f", "ndjson"]),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            threading.Thread(target=_watch_err, args=(p,), daemon=True).start()
            for line in p.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                backoff = 5
                try:
                    handle(ev)
                except Exception as ex:
                    autorun.ledger("-", "card_event", False, repr(ex)[:300])
            p.wait()
            state["listener"] = f"已断开（{p.returncode}），{backoff} 秒后重连"
        except Exception as ex:
            state["listener"] = f"出错：{ex!r}"[:200]
        time.sleep(backoff)
        backoff = min(backoff * 2, 300)


def _watch_err(p):
    for line in p.stderr:
        if "ready" in line:
            state["listener"] = "已就绪"


DESKTOP_NOTE = "\n🖥 桌面端正在续接这个任务，现在不能审批；做完后会重新发审批卡片"


def note_desktop(t):
    """续接开始时在当前卡片上标一句，没产生新内容就结束时再改回可以审批"""
    c = t.get("card") or {}
    if not c.get("biz") or c.get("used"):
        return
    if t["status"] == "desktop" and c.get("desktop_note") != t.get("desktop_ts"):
        c["desktop_note"] = t.get("desktop_ts")
        update(t, DESKTOP_NOTE.strip(), finish=False)
    elif t["status"] == "review" and c.get("desktop_note") and c.get("round") == round_key(t):
        c.pop("desktop_note")
        update(t, "桌面端没有新的改动，可以继续在这张卡片上审批", finish=False)


def sync_once():
    """巡检一遍：跟踪桌面端续接，待审任务没有本轮卡片的补发，开工确认卡片没发出去的重发。
    免打扰时段内两种卡片都不发，时段结束后的下一次巡检自动补上（期间已在面板处理掉的不会再发）。
    每个任务各自兜错，一个出问题不挡住别的。"""
    for t in list(autorun.S["tasks"].values()):
        if t["status"] in ("review", "error", "desktop"):
            try:
                autorun.watch_worktree(t)       # 任务状态靠它推进，关掉钉钉审批卡片时也要跑
            except Exception as ex:
                autorun.ledger(t["id"], "wt_watch", False, repr(ex)[:200])
    approve_on, quiet = autorun.S["settings"].get("card_approve", True), autorun.in_quiet()
    for t in list(autorun.S["tasks"].values()):
        if approve_on:
            try:
                note_desktop(t)         # 只改已经发出的卡片，不产生新消息，免打扰时也照常
            except Exception as ex:
                autorun.ledger(t["id"], "card_note", False, repr(ex)[:200])
        if quiet:
            continue
        c = t.get("card") or {}
        if approve_on and t["status"] == "review" and c.get("round") != round_key(t) and _due(c):
            try:
                send(t)
            except Exception as ex:      # 卡片内容拼不出来（比如 Claude 给的字段类型不对）：退避，别每 15 秒报一次
                with autorun.lock:
                    t["card"] = {**c, **_backoff(c), "error": repr(ex)[:300]}
                autorun.ledger(t["id"], "card_send", False, repr(ex)[:300])
        sc = t.get("start_card") or {}
        if t["status"] == "awaiting" and sc and not sc.get("biz") and not sc.get("used") and _due(sc):
            try:
                send_start_card(t)
            except Exception as ex:
                with autorun.lock:
                    t["start_card"] = {**sc, **_backoff(sc), "error": repr(ex)[:300]}
                autorun.ledger(t["id"], "start_card", False, repr(ex)[:300])


def sync_loop():
    while True:
        try:
            sync_once()
        except Exception as ex:
            autorun.ledger("-", "card_sync", False, repr(ex)[:300])
        time.sleep(15)


def start():
    threading.Thread(target=listener, daemon=True).start()
    threading.Thread(target=sync_loop, daemon=True).start()
