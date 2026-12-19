"""P2 增强模块：效能与成本统计、条件型提醒、晨报/收工日报、听记行动项联动、device-qa 真机冒烟。"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = platform_compat.default_data_dir()
STATE_FILE = os.path.join(DATA_DIR, "extras_state.json")
LEDGER_FILE = os.path.join(DATA_DIR, "autorun_ledger.jsonl")

lock = threading.RLock()
_state = {
    "reminders": [],          # 条件型提醒
    "digest_cfg": {"morning_enabled": False, "morning_time": "10:00", "evening_enabled": False, "evening_time": "19:00"},
    "digest_sent": {},        # "morning:2026-12-19": ts
    "last_digest": {"morning": "", "evening": ""},
    "minutes_items": [],      # 听记行动项
    "minutes_status": {"state": "idle", "msg": "", "at": ""},
    "device_runs": [],        # device-qa 冒烟记录
}


def load():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            js = json.load(f)
        with lock:
            for k in ("reminders", "minutes_items", "device_runs"):
                if isinstance(js.get(k), list):
                    _state[k] = js[k]
            if isinstance(js.get("digest_cfg"), dict):
                _state["digest_cfg"].update(js["digest_cfg"])
            if isinstance(js.get("digest_sent"), dict):
                _state["digest_sent"] = js["digest_sent"]
            if isinstance(js.get("last_digest"), dict):
                _state["last_digest"].update(js["last_digest"])
            if isinstance(js.get("minutes_status"), dict):
                _state["minutes_status"].update(js["minutes_status"])
    except Exception:
        pass


def save():
    tmp = STATE_FILE + ".tmp"
    with lock:
        snap = json.loads(json.dumps(_state))
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


# ---------- 1. 效能与成本看板 ----------

def _empty_tokens():
    return {"input": 0, "output": 0, "cache_create": 0, "cache_read": 0, "total": 0}


def _add_tokens(dst, src):
    if not isinstance(src, dict):
        return dst
    for k in ("input", "output", "cache_create", "cache_read"):
        dst[k] = int(dst.get(k) or 0) + int(src.get(k) or 0)
    dst["total"] = dst["input"] + dst["output"] + dst["cache_create"] + dst["cache_read"]
    return dst


def compute_metrics(autorun_state, ai_verdicts=None, overrides=None, rules_map=None, days=7, allowed_projects=None, req_projects=None):
    allowed = set(allowed_projects) if allowed_projects is not None else None
    now_dt = datetime.now()
    day_keys = [(now_dt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    cost_by_day = {d: 0.0 for d in day_keys}
    tokens_by_day = {d: _empty_tokens() for d in day_keys}
    tokens_by_source = defaultdict(lambda: _empty_tokens())
    tokens_by_project = defaultdict(lambda: _empty_tokens())
    week_tokens = _empty_tokens()
    tok_task_count = 0
    tasks_by_day = {d: 0 for d in day_keys}
    status_counts = Counter()
    source_counts = Counter()
    reject_reasons = Counter()
    first_pass_ok = 0
    reviewed_total = 0

    tasks = (autorun_state or {}).get("tasks") or {}
    allowed_task_ids = set()
    for tid, t in tasks.items():
        if allowed is not None and (t.get("project") or "") not in allowed:
            continue
        allowed_task_ids.add(str(tid))
        st = t.get("status") or "unknown"
        status_counts[st] += 1
        source_counts[t.get("source") or "manual"] += 1
        created = ""
        if t.get("created_ts"):
            try:
                created = datetime.fromtimestamp(float(t["created_ts"])).strftime("%Y-%m-%d")
            except Exception:
                created = ""
        if not created:
            c_raw = str(t.get("created") or "")
            created = c_raw[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", c_raw) else (f"{now_dt.year}-{c_raw[:5]}" if re.match(r"^\d{2}-\d{2}", c_raw) else "")
        if created in tasks_by_day:
            tasks_by_day[created] += 1
        # 累计成本（兼容 autorun.json 的 costs=[[ts, usd], ...] 结构及 cost_usd/rounds）
        task_costs = t.get("costs") or []
        if isinstance(task_costs, list) and task_costs:
            for item in task_costs:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    cd = str(item[0])[:10]
                    val = float(item[1] or 0)
                    if cd in cost_by_day:
                        cost_by_day[cd] += val
                elif isinstance(item, (int, float)) and created in cost_by_day:
                    cost_by_day[created] += float(item)
        else:
            cost = float(t.get("cost_usd") or 0)
            if not cost:
                cost = sum(float(r.get("cost") or 0) for r in (t.get("rounds") or []))
            if created in cost_by_day:
                cost_by_day[created] += cost
        # 累计 Token 消耗（兼容 t.tokens=[[day, {input,output,cache_create,cache_read,total}]] 或 rounds[].tokens）
        t_tok_sum = _empty_tokens()
        task_tokens = t.get("tokens") or []
        if isinstance(task_tokens, list) and task_tokens:
            for item in task_tokens:
                if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[1], dict):
                    td, tv = str(item[0])[:10], item[1]
                    _add_tokens(t_tok_sum, tv)
                    if td in tokens_by_day:
                        _add_tokens(tokens_by_day[td], tv)
                        _add_tokens(week_tokens, tv)
        else:
            for r in (t.get("rounds") or []):
                rt = r.get("tokens")
                if isinstance(rt, dict):
                    _add_tokens(t_tok_sum, rt)
                    if created in tokens_by_day:
                        _add_tokens(tokens_by_day[created], rt)
                        _add_tokens(week_tokens, rt)
        if t_tok_sum["total"] > 0:
            tok_task_count += 1
            _add_tokens(tokens_by_source[t.get("source") or "manual"], t_tok_sum)
            _add_tokens(tokens_by_project[t.get("project") or "未标注"], t_tok_sum)
        # 一次通过率：已合并/已完成且 rounds <= 1
        rounds = t.get("rounds") or []
        if st in ("applied", "done", "rejected"):
            reviewed_total += 1
            if st in ("applied", "done") and len(rounds) <= 1 and not t.get("feedback_count"):
                first_pass_ok += 1
        if t.get("reject_reason"):
            reject_reasons[str(t["reject_reason"])[:28]] += 1

    # 流水统计
    ledger_counts = Counter()
    if os.path.exists(LEDGER_FILE):
        try:
            with open(LEDGER_FILE, encoding="utf-8", errors="ignore") as f:
                for line in f.readlines()[-1500:]:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    d = str(r.get("t") or "")[:10]
                    rtask = str(r.get("task") or "")
                    if allowed is not None and rtask and rtask != "-" and rtask not in allowed_task_ids:
                        continue
                    if d in cost_by_day:
                        ledger_counts[r.get("action") or "other"] += 1
                        if r.get("action") == "reject" and r.get("detail"):
                            reject_reasons[str(r["detail"])[:28]] += 1
        except Exception:
            pass

    # AI 研判准确率（人工纠偏率，按已配置项目过滤）
    verdicts = ai_verdicts or {}
    ovs = overrides or {}
    if allowed is not None and req_projects is not None:
        verdicts = {mid: v for mid, v in verdicts.items() if (req_projects.get(mid) or (v.get("project") if isinstance(v, dict) else "") or "") in allowed}
        ovs = {mid: w for mid, w in ovs.items() if mid in verdicts}
    ai_yes = sum(1 for v in verdicts.values() if isinstance(v, dict) and v.get("is_req"))
    ai_no = sum(1 for v in verdicts.values() if isinstance(v, dict) and not v.get("is_req"))
    fp = fn = 0
    for mid, want in ovs.items():
        v = verdicts.get(mid)
        if isinstance(v, dict):
            if v.get("is_req") and not want:
                fp += 1
            elif (not v.get("is_req")) and want:
                fn += 1

    filtered_rules = {p: txt for p, txt in (rules_map or {}).items() if allowed is None or p in allowed}
    rules_total = sum(len([l for l in (txt or "").splitlines() if l.strip().startswith("-")]) for txt in filtered_rules.values())
    budget = float(((autorun_state or {}).get("settings") or {}).get("daily_budget") or 20.0)
    today_key = day_keys[-1]
    return {
        "days": day_keys,
        "daily_budget": budget,
        "today_cost": round(cost_by_day.get(today_key, 0.0), 3),
        "week_cost": round(sum(cost_by_day.values()), 3),
        "today_tokens": tokens_by_day.get(today_key, _empty_tokens()),
        "week_tokens": week_tokens,
        "avg_tokens_per_task": round(week_tokens["total"] / tok_task_count) if tok_task_count else 0,
        "token_task_count": tok_task_count,
        "tokens_by_source": sorted(
            [{"source": k, **v} for k, v in tokens_by_source.items()],
            key=lambda x: x["total"], reverse=True,
        ),
        "tokens_by_project": sorted(
            [{"project": k, **v} for k, v in tokens_by_project.items()],
            key=lambda x: x["total"], reverse=True,
        ),
        "cost_series": [
            {
                "day": d[5:],
                "full_day": d,
                "cost": round(cost_by_day[d], 3),
                "tasks": tasks_by_day[d],
                "input_tokens": tokens_by_day[d]["input"],
                "output_tokens": tokens_by_day[d]["output"],
                "cache_tokens": tokens_by_day[d]["cache_read"] + tokens_by_day[d]["cache_create"],
                "total_tokens": tokens_by_day[d]["total"],
            }
            for d in day_keys
        ],
        "status_counts": dict(status_counts),
        "source_counts": dict(source_counts),
        "first_pass_rate": round(first_pass_ok * 100.0 / reviewed_total, 1) if reviewed_total else None,
        "reviewed_total": reviewed_total,
        "reject_top": [{"reason": k, "count": v} for k, v in reject_reasons.most_common(5)],
        "ledger_counts": dict(ledger_counts),
        "rules_count": rules_total,
        "ai_refine": {"accepted": ai_yes, "rejected": ai_no, "false_positive": fp, "false_negative": fn,
                      "override_rate": round((fp + fn) * 100.0 / max(1, len(verdicts)), 1) if verdicts else None},
    }


# ---------- 2. 条件型提醒 ----------

def add_reminder(title, kind="time", project="", due_at="", event_type="", match="", hours=0):
    if not title:
        return False, "请填写提醒内容"
    rid = uuid.uuid4().hex[:8]
    if kind == "time":
        if hours and not due_at:
            due_at = (datetime.now() + timedelta(hours=float(hours))).strftime("%Y-%m-%d %H:%M")
        if not due_at:
            return False, "请设置触发时间或延迟小时数"
    elif kind == "event":
        if event_type not in ("upload_success", "upload_failed", "build_success", "build_failed", "export_success"):
            return False, "不支持的事件类型"
    else:
        return False, "未知提醒类型"

    item = {
        "id": rid,
        "title": title.strip()[:120],
        "kind": kind,
        "project": (project or "").strip(),
        "due_at": due_at.strip(),
        "event_type": event_type,
        "match": (match or "").strip(),
        "status": "active",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "triggered_at": "",
        "triggered_detail": "",
    }
    with lock:
        _state["reminders"].insert(0, item)
    save()
    return True, item


def delete_or_done_reminder(rid, op="done"):
    with lock:
        for i, r in enumerate(_state["reminders"]):
            if r["id"] == rid:
                if op == "delete":
                    _state["reminders"].pop(i)
                else:
                    r["status"] = "done"
                save()
                return True, "已更新"
    return False, "找不到这条提醒"


def check_reminders(feeds_data, build_groups, notify_fn=None):
    now_dt = datetime.now()
    fired = []
    with lock:
        for r in _state["reminders"]:
            if r.get("status") != "active":
                continue
            hit, detail = False, ""
            if r["kind"] == "time":
                try:
                    dt = datetime.strptime(r["due_at"][:16], "%Y-%m-%d %H:%M")
                    if now_dt >= dt:
                        hit, detail = True, f"到达预定时间 {r['due_at']}"
                except Exception:
                    continue
            elif r["kind"] == "event":
                et = r.get("event_type") or ""
                proj = (r.get("project") or "").lower()
                pat = (r.get("match") or "").lower()
                created = r.get("created_at") or ""
                if et in ("upload_success", "upload_failed"):
                    want = "uploaded" if et == "upload_success" else "failed"
                    for u in (feeds_data or {}).get("uploads") or []:
                        if u.get("status") != want:
                            continue
                        if created and (u.get("time") or "")[:16] < created:
                            continue
                        if proj and (u.get("project") or "").lower() != proj:
                            continue
                        blob = f"{u.get('artifact','')} {u.get('target','')} {u.get('summary','')} {u.get('version_code','')}".lower()
                        if pat and pat not in blob:
                            continue
                        hit, detail = True, f"{u.get('platform')} {u.get('status')}：{u.get('artifact') or u.get('target')}"
                        break
                elif et in ("build_success", "build_failed"):
                    want = "success" if et == "build_success" else "failure"
                    for g in (build_groups or []):
                        if proj and (g.get("project") or "").lower() != proj:
                            continue
                        for j in g.get("jobs") or []:
                            if j.get("status") != want:
                                continue
                            if created and (j.get("time") or "")[:16] < created:
                                continue
                            if pat and pat not in (j.get("job") or "").lower():
                                continue
                            hit, detail = True, f"{j.get('job')} #{j.get('number')} {want}"
                            break
                        if hit:
                            break
                elif et == "export_success":
                    for ex in (feeds_data or {}).get("exports") or []:
                        if ex.get("status") != "success":
                            continue
                        if created and (ex.get("time") or "")[:16] < created:
                            continue
                        if proj and (ex.get("project") or "").lower() != proj:
                            continue
                        if pat and pat not in f"{ex.get('service','')} {ex.get('kind','')}".lower():
                            continue
                        hit, detail = True, f"{ex.get('service')} {ex.get('kind')} 导出成功"
                        break
            if hit:
                r["status"] = "triggered"
                r["triggered_at"] = now_dt.strftime("%Y-%m-%d %H:%M:%S")
                r["triggered_detail"] = detail
                fired.append(dict(r))
    if fired:
        save()
        if notify_fn:
            for r in fired:
                try:
                    notify_fn("条件提醒触发", r["title"], r["triggered_detail"],
                              f"Antigravity 请确认：提醒已触发，{r['title']}")
                except Exception:
                    pass
    return fired


# ---------- 3. 晨报 & 收工日报 ----------

def build_digest(kind, snap, autorun_payload, promises_out, promises_in, reopens, feeds_data, health_data, allowed_projects=None):
    allowed = set(allowed_projects) if allowed_projects is not None else None
    keep_strict = lambda p: (allowed is None) or ((p or "") in allowed)
    keep_opt = lambda p: (allowed is None) or (not p) or (p in allowed)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    today = datetime.now().strftime("%Y-%m-%d")
    tasks = [t for t in ((autorun_payload or {}).get("tasks") or []) if keep_strict(t.get("project"))]
    reqs = [r for r in ((snap or {}).get("requirements") or []) if r.get("show") and not r.get("handled") and keep_strict(r.get("project"))]
    jira_mine = [j for j in (((snap or {}).get("jira") or {}).get("mine") or []) if keep_strict(j.get("mapped_project"))]
    reopens = [r for r in (reopens or []) if keep_strict(r.get("project"))]
    promises_out = [p for p in (promises_out or []) if keep_opt(p.get("project"))]
    promises_in = [p for p in (promises_in or []) if keep_opt(p.get("project"))]
    cal = (snap or {}).get("calendar") or []
    fsum = (feeds_data or {}).get("summary") or {}

    if kind == "morning":
        review = [t for t in tasks if t.get("status") == "review"]
        awaiting = [t for t in tasks if t.get("status") == "awaiting"]
        overdue_out = [p for p in promises_out if p.get("status") in ("open", "snoozed") and p.get("overdue")]
        overdue_in = [p for p in promises_in if p.get("status") in ("open", "snoozed") and p.get("overdue")]
        build_fails = [g for g in ((snap or {}).get("build_groups") or []) if g.get("has_recent_failure") and keep_strict(g.get("project"))]
        lines = [f"☀️ 晨报 · {now_str}", ""]
        lines.append(f"• 待拍板：开工确认 {len(awaiting)} / 待审核 {len(review)} / QA 打回 {len(reopens or [])}")
        lines.append(f"• 待办盘点：新需求 {len(reqs)} / 我的 Jira {len(jira_mine)}")
        if overdue_out or overdue_in:
            lines.append(f"• 逾期提醒：我答应的事 {len(overdue_out)} 条 / 等别人的事 {len(overdue_in)} 条")
        if build_fails or fsum.get("upload_collisions") or fsum.get("upload_failures") or fsum.get("export_failures"):
            lines.append(f"• 异常信号：失败构建 {len(build_fails)} / 撞号 {fsum.get('upload_collisions',0)} / 上传失败 {fsum.get('upload_failures',0)} / 导表失败 {fsum.get('export_failures',0)}")
        if cal:
            lines.append("")
            lines.append("📅 今日日程：")
            for c in cal[:5]:
                lines.append(f"  - {c.get('start','')[11:16]} {c.get('summary') or c.get('title','')}")
        rel_items = []
        for grp in (snap or {}).get("releases") or []:
            if not keep_strict(grp.get("project")):
                continue
            for it in (grp.get("action_items") or [])[:2]:
                rel_items.append(f"{grp.get('project','')}: {it.get('clean_text','')[:48]}")
        if rel_items:
            lines.append("")
            lines.append("🚀 近期发版待确认：")
            for s in rel_items[:4]:
                lines.append(f"  - {s}")
        bad_h = [c for c in (health_data or {}).get("checks") or [] if c.get("level") in ("error", "warn")]
        if bad_h:
            lines.append("")
            lines.append("🩺 系统提示：" + "；".join(f"{c['name']}({c['detail'][:24]})" for c in bad_h[:3]))
        return "\n".join(lines)

    # evening digest
    done_today = [t for t in tasks if str(t.get("finished") or t.get("created") or "").startswith(today) and t.get("status") in ("applied", "done", "review")]
    handled_reqs = [r for r in ((snap or {}).get("requirements") or []) if r.get("handled") and str(r.get("handled") or "").startswith(today[5:]) and keep_strict(r.get("project"))]
    open_out = [p for p in promises_out if p.get("status") in ("open", "snoozed")]
    open_in = [p for p in promises_in if p.get("status") in ("open", "snoozed")]
    cost = 0.0
    for t in tasks:
        for item in (t.get("costs") or []):
            if isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[0])[:10] == today:
                cost += float(item[1] or 0)
    lines = [f"🌙 收工日报 · {now_str}", ""]
    lines.append(f"• 今日自主任务：{len(done_today)} 项（累计消耗 ${cost:.2f}）")
    if done_today:
        for t in done_today[:5]:
            lines.append(f"  - [{t.get('project','')}] {t.get('title','')[:46]} ({t.get('status')})")
    lines.append(f"• 钉钉需求已处理：{len(handled_reqs)} 条 · 仍待处理：{len(reqs)} 条")
    lines.append(f"• 仍在跟踪：我的承诺 {len(open_out)} 条 / 等别人 {len(open_in)} 条 / 我的 Jira {len(jira_mine)} 条")
    if fsum.get("upload_collisions") or fsum.get("upload_failures"):
        lines.append(f"• 上传提醒：撞号 {fsum.get('upload_collisions',0)} / 失败 {fsum.get('upload_failures',0)}，注意明日发版")
    return "\n".join(lines)


def save_digest_cfg(patch):
    with lock:
        cfg = _state["digest_cfg"]
        for k in ("morning_enabled", "evening_enabled"):
            if k in patch:
                cfg[k] = bool(patch[k])
        for k in ("morning_time", "evening_time"):
            if k in patch and re.match(r"^\d{2}:\d{2}$", str(patch[k])):
                cfg[k] = str(patch[k])
    save()
    return dict(_state["digest_cfg"])


def send_digest_to_self(text, title="工作台摘要"):
    """优先用 dws 给自己发一条 Markdown 卡片/消息；失败则弹桌面通知。"""
    try:
        # 复用 dws aicard preview 或单聊消息
        p = subprocess.run(["dws", "contact", "user", "get-self"], capture_output=True, text=True, timeout=12)
        js = json.loads(p.stdout or "{}")
        m = js["result"][0]["orgEmployeeModel"]
        uid = str(m.get("userId") or "")
        if uid:
            payload = {"title": title, "text": text}
            p2 = subprocess.run(["dws", "chat", "message", "send", "--user-id", uid, "--content", text],
                                capture_output=True, text=True, timeout=20)
            if p2.returncode == 0:
                return True, "已发送到你的钉钉单聊"
    except Exception:
        pass
    return False, "发送钉钉单聊失败（可直接在控制台复制摘要）"


# ---------- 4. dws minutes 听记行动项 ----------

def sync_minutes():
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    try:
        p = subprocess.run(["dws", "minutes", "list", "--limit", "8", "-f", "json"],
                           capture_output=True, text=True, timeout=20)
        if p.returncode != 0:
            msg = (p.stderr or p.stdout or "暂未开启或命令不支持").strip()[:120]
            with lock:
                _state["minutes_status"] = {"state": "unavailable", "msg": msg, "at": now_str}
            save()
            return False, msg
        js = json.loads(p.stdout or "{}")
        rows = js if isinstance(js, list) else (js.get("result") or js.get("items") or js.get("list") or [])
        items = []
        existing = {x["id"]: x for x in _state.get("minutes_items") or []}
        for row in rows[:8]:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("id") or row.get("taskId") or row.get("uuid") or "")
            title = str(row.get("title") or row.get("name") or "未命名听记")[:80]
            todos = row.get("actionItems") or row.get("todos") or []
            if isinstance(todos, list):
                for idx, td in enumerate(todos[:8]):
                    iid = f"{mid}-{idx}"
                    txt = td if isinstance(td, str) else str(td.get("content") or td.get("text") or td.get("title") or "")
                    if not txt.strip():
                        continue
                    prev = existing.get(iid) or {}
                    items.append({
                        "id": iid,
                        "meeting": title,
                        "time": str(row.get("startTime") or row.get("createdAt") or "")[:16],
                        "text": txt.strip()[:200],
                        "status": prev.get("status") or "open",
                    })
        with lock:
            _state["minutes_items"] = items[:40]
            _state["minutes_status"] = {"state": "ok", "msg": f"已读取 {len(rows)} 场听记，{len(items)} 条行动项", "at": now_str}
        save()
        return True, _state["minutes_status"]["msg"]
    except Exception as ex:
        msg = str(ex)[:120]
        with lock:
            _state["minutes_status"] = {"state": "unavailable", "msg": msg, "at": now_str}
        save()
        return False, msg


def act_minute_item(iid, status):
    with lock:
        for it in _state["minutes_items"]:
            if it["id"] == iid:
                it["status"] = status
                save()
                return True, "已更新"
    return False, "找不到该行动项"


# ---------- 5. device-qa 真机冒烟状态 ----------

def probe_devices():
    """只读探测当前连接的 Android / iOS 真机设备与 device-qa 可用性。"""
    android, ios = [], []
    adb = shutil.which("adb")
    if adb:
        try:
            p = subprocess.run([adb, "devices"], capture_output=True, text=True, timeout=6)
            for l in (p.stdout or "").splitlines()[1:]:
                parts = l.strip().split()
                if len(parts) >= 2 and parts[1] == "device":
                    android.append(parts[0])
        except Exception:
            pass
    idevice = shutil.which("idevice_id")
    if idevice:
        try:
            p = subprocess.run([idevice, "-l"], capture_output=True, text=True, timeout=6)
            ios = [l.strip() for l in (p.stdout or "").splitlines() if l.strip()]
        except Exception:
            pass
    dqa_dir = os.environ.get("CSM_DEVICE_QA_DIR") or ""
    return {
        "has_device_qa": os.path.isdir(dqa_dir),
        "android": android,
        "ios": ios,
        "device_count": len(android) + len(ios),
    }


def record_device_run(project, repo_path, note="手动发起冒烟"):
    dev = probe_devices()
    rid = uuid.uuid4().hex[:8]
    entry = {
        "id": rid,
        "project": project,
        "repo": repo_path,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "devices": dev["android"] + dev["ios"],
        "status": "ready" if dev["device_count"] else "no_device",
        "note": (f"已检测到 {dev['device_count']} 台设备，可执行 device-qa 冒烟" if dev["device_count"] else "未检测到在线真机（请连接 USB 后重试）") if note == "手动发起冒烟" else note,
    }
    with lock:
        _state["device_runs"].insert(0, entry)
        _state["device_runs"] = _state["device_runs"][:20]
    save()
    return entry


def payload():
    with lock:
        return {
            "reminders": [dict(r) for r in _state["reminders"]],
            "digest_cfg": dict(_state["digest_cfg"]),
            "last_digest": dict(_state["last_digest"]),
            "minutes_items": [dict(x) for x in _state["minutes_items"]],
            "minutes_status": dict(_state["minutes_status"]),
            "device_runs": [dict(x) for x in _state["device_runs"]],
        }


def loop(get_feeds, get_build_groups, build_digest_fn, notify_fn, interval=30):
    load()
    while True:
        try:
            check_reminders(get_feeds(), get_build_groups(), notify_fn=notify_fn)
            # 定时晨报/收工日报
            now_dt = datetime.now()
            day = now_dt.strftime("%Y-%m-%d")
            hm = now_dt.strftime("%H:%M")
            with lock:
                cfg = dict(_state["digest_cfg"])
                sent = dict(_state["digest_sent"])
            for kind in ("morning", "evening"):
                if not cfg.get(f"{kind}_enabled"):
                    continue
                target = cfg.get(f"{kind}_time") or ("10:00" if kind == "morning" else "19:00")
                sk = f"{kind}:{day}"
                if hm >= target and sk not in sent:
                    txt = build_digest_fn(kind)
                    with lock:
                        _state["digest_sent"][sk] = time.time()
                        _state["last_digest"][kind] = txt
                    save()
                    send_digest_to_self(txt, "晨报" if kind == "morning" else "收工日报")
                    if notify_fn:
                        notify_fn("工作台日报" if kind == "evening" else "工作台晨报", day, txt[:120], None)
        except Exception as ex:
            print(f"[extras] {ex}", flush=True)
        time.sleep(interval)
