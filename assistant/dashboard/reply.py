"""需求闭环：需求处理完后，回到原群引用原消息，@ 提需求的人回复处理结果。

- prepare(items)：用 `dws chat +messages-mget`（只读）拿每条来源消息的 senderId（即 openDingTalkId），
  排除自己，得到要 @ 的人。
- draft(...)：调用本机 `claude -p`（不给工具）根据需求、AI 研判和仓库近期提交起草一段回复。
- send(...)：`dws chat +messages-reply` 引用主消息发送，群聊带 --at-open-dingtalk-ids，单聊靠原消息定位会话；
  带 --wait-delivery 和幂等键。回执状态不明时不重发，需要人工去群里核对。
发送记录存在 state.json 的 replies 字段：{主消息 id: {at, content, status, to, msg_id}}。
"""
import hashlib
import json
import subprocess

import agent
import platform_compat

_sender_cache = {}  # message_id -> (senderId, sender)


def _dws(args, timeout=60):
    p = platform_compat.run_dws(args + ["-f", "json"], timeout=timeout)
    try:
        js = json.loads(p.stdout or "{}")
    except ValueError:
        js = {"error": {"message": (p.stderr or p.stdout or "dws 无输出").strip()[-500:]}}
    if p.returncode and not js:  # 只在 stderr 里说了原因；丢掉的话失败只剩一个 {}，没法判断该不该重发
        js = {"error": {"message": (p.stderr or "").strip()[-500:] or f"dws 退出码 {p.returncode}，没有输出"}}
    return p.returncode, js


def senders_of(ids):
    """返回 {message_id: (senderId, sender)}，带缓存"""
    need = [i for i in ids if i and i not in _sender_cache]
    if need:
        code, js = _dws(["chat", "+messages-mget", "--msg-ids", ",".join(need[:50]), "--no-reactions", "--no-threads"])
        for m in (js.get("data", js) or {}).get("messages", []) or []:
            _sender_cache[m.get("messageId")] = (m.get("senderId") or "", m.get("sender") or "")
    return {i: _sender_cache[i] for i in ids if i in _sender_cache}


def prepare(items, me_names):
    """items：同一需求的来源消息（第一个是主消息）。返回要 @ 的人和回复目标"""
    lead = items[0]
    found = senders_of([i["message_id"] for i in items])
    at, seen = [], set()
    for it in items:
        sid, name = found.get(it["message_id"], ("", it.get("sender") or ""))
        name = name or it.get("sender") or ""
        if not sid or sid in seen or name in me_names:
            continue
        seen.add(sid)
        at.append({"id": sid, "name": name})
    # 主消息要是自己发的，就引用最后一条别人的消息
    target = lead
    lead_sid, lead_name = found.get(lead["message_id"], ("", lead.get("sender") or ""))
    if (lead_name or lead.get("sender")) in me_names:
        others = [it for it in items if (found.get(it["message_id"], ("", it.get("sender")))[1] or it.get("sender")) not in me_names]
        if others:
            target = others[-1]
    return {"direct": lead.get("kind") == "all-direct", "chat": lead.get("chat") or "", "target": target["message_id"],
            "at": at, "resolved": bool(found)}


def git_context(cwd, since):
    if not cwd:
        return ""
    try:
        p = subprocess.run(["git", "log", "--all", f"--since={since}", "--no-merges", "-n", "15",
                            "--format=%h %ad %s [%D]", "--date=format:%m-%d %H:%M"],
                           capture_output=True, text=True, timeout=20, cwd=cwd)
        return p.stdout.strip()
    except Exception:
        return ""


def draft(items, ai, run_result, project, cwd, me):
    since = (items[0].get("when") or "")[:16] or "3 days ago"
    msgs = "\n".join(f'- [{i.get("when", "")[5:16]}] {i.get("sender") or ""}：{(i.get("clean_content") or i.get("content") or "")[:400]}'
                     for i in items)
    prompt = f"""你是程序 {me}，下面这个钉钉群需求已经处理完，要在群里引用原消息回复提需求的人。
请写一段简短的中文回复正文（2~4 句，口语、专业，不要客套话、不要 markdown 标题、不要加 @ 和人名，系统会自动 @）：
说清做了什么、在哪个分支/提交或包里、对方需要验证或注意什么。不确定的信息不要编，用「（待补充）」占位。
如果从材料看这条需求其实还没做完、或不是派给你的，回复里不要说「已处理」，如实说明并在 note 里提醒。
只输出一个 JSON 对象，不要任何其他文字：{{"reply": "回复正文", "note": "给发送者本人的提醒（可为空字符串）"}}

项目：{project or "未知"}
原始消息：
{msgs}

AI 研判的需求：{json.dumps(ai or {}, ensure_ascii=False)[:1500]}

之前的 AI 深度分析（可能为空）：
{(run_result or "")[:2500]}

仓库 {cwd or "（未定位）"} 自需求提出以来的提交：
{git_context(cwd, since) or "（无）"}
"""
    ok, text, _sid, _cost = agent.call_claude(prompt, cwd or agent.HERE, tools=False, timeout=180, purpose="reply")
    if not ok:
        return False, text, ""
    t = (text or "").strip()
    a, b = t.find("{"), t.rfind("}")
    try:
        js = json.loads(t[a:b + 1])
        return True, str(js.get("reply") or "").strip(), str(js.get("note") or "").strip()
    except Exception:
        return True, t, "AI 没按格式输出，请检查正文里有没有多余说明"


def idem_key(mid, content):
    return "dd-reply-" + hashlib.sha1((mid + "\n" + content).encode("utf-8")).hexdigest()[:24]


def send(target_mid, content, at, direct, dry_run=False):
    """返回 (ok, status, detail)。status：delivered / sent / unknown / failed / dry_run"""
    body = content.strip()
    args = ["chat", "+messages-reply", "--message-id", target_mid, "--wait-delivery",
            "--idempotency-key", idem_key(target_mid, body), "--yes"]
    # 单聊不带 --open-dingtalk-id:它不能和 --wait-delivery 一起用，会被参数校验拒掉;原消息已经能定位到会话
    if at and not direct:
        prefix = " ".join(f"<@{a['id']}>" for a in at if f"<@{a['id']}>" not in body)
        body = (prefix + " " + body).strip() if prefix else body
        args += ["--at-open-dingtalk-ids", ",".join(a["id"] for a in at)]
    args += ["--content", body]
    if dry_run:
        args.append("--dry-run")
    code, js = _dws(args, timeout=90)
    if js.get("error"):
        err = js["error"]
        return False, "failed", (err.get("message") or json.dumps(err, ensure_ascii=False))[:500]
    d = js.get("data", js)
    if dry_run:
        return True, "dry_run", json.dumps(d, ensure_ascii=False)[:1500]
    st = str(d.get("deliveryStatus") or d.get("status") or "").lower()
    if code != 0:
        return False, "failed", json.dumps(d, ensure_ascii=False)[:500]
    if st in ("delivered", "success", "sent", "read", "ok"):
        return True, "delivered", d.get("messageId") or ""
    # 回执不明：不得重发，交给人去群里核对
    return True, "unknown", json.dumps(d, ensure_ascii=False)[:500]
