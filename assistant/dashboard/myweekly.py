"""「我的本周周报」：AI 起草 → 本人编辑确认 → 写入「成都三部周报」AI 表格（由 server.py 调用）

素材（只读）：
  - 本周我在各本地仓库的 git 提交（所有分支，去掉 merge）
  - 本周我经手的 Jira（经办 / 报告，本周有更新）
  - 本周我触发的 Jenkins 构建
  - 本周 AI 确认的钉钉需求
  - 我上周的周报（承接上周「下周计划」，并模仿写法）
写入：只有在页面上点「确认写入」才执行；本周表里已有我的周报时更新那条，否则新建一条并关联本周周期。
"""
import json
import os
import subprocess
import threading
from datetime import datetime, timedelta

import re
import agent
import identity
import platform_compat
import weekly

PROFILE_PATH = os.path.join(platform_compat.default_data_dir(), "profile.json")
FIELDS = ("content", "output", "plan", "issues")
FIELD_NAMES = {"content": "工作具体内容", "output": "产出成果", "plan": "下周计划", "issues": "问题&思考"}


def _week(cycle_id):
    with weekly.st_lock:
        return next((w for w in weekly.cache["weeks"] if w["id"] == cycle_id), None)


def _prev_mine(week, me):
    with weekly.st_lock:
        older = [w for w in weekly.cache["weeks"] if w["start"] < week["start"]]
    for w in sorted(older, key=lambda w: w["start"], reverse=True):
        for e in w["entries"]:
            if e["person"] == me:
                return w["label"], e
    return None, None


def _mine(week, me):
    return next((e for e in week["entries"] if e["person"] == me), None)


def _author_names(me=""):
    prof = identity.load_profile(PROFILE_PATH)
    names = identity.my_names(prof)
    if me and me not in names:
        names.insert(0, me)
    for k in ("git_email", "jira_email"):
        em = (prof.get(k) or "").strip()
        if em and em not in names:
            names.append(em)
    return names


def git_commits(repo_paths, since, until, me=""):
    names = _author_names(me)
    if not names:
        return {}
    author_re = "|".join(re.escape(n) for n in names)
    out = {}
    git_bin = platform_compat.find_executable("git")
    if not git_bin:
        return out
    for d in repo_paths:
        try:
            p = platform_compat.run_utf8(
                [git_bin, "log", "--all", "--no-merges", "-i", f"--author={author_re}", "--extended-regexp",
                 f"--since={since} 00:00", f"--until={until} 23:59", "--date=format:%m-%d",
                 "--format=%ad %s"],
                timeout=60, cwd=d, env={"GIT_TERMINAL_PROMPT": "0"},
            )
        except Exception:
            continue
        lines = list(dict.fromkeys(l.strip() for l in (p.stdout or "").splitlines() if l.strip()))
        if lines:
            out[os.path.basename(d)] = lines
    return out


def gather(data, jira_search, week, me, repo_paths=None, projects=None, proj_of=None):
    since, until = week["start"], week["end"]
    repos = [r["path"] for r in data.get("repos", [])] or list(repo_paths or [])
    keep = (lambda name: proj_of(name) in projects) if (projects and proj_of) else (lambda name: True)
    repos = [d for d in repos if keep(os.path.basename(d))]  # 只看顶部项目列表里的项目
    commits = git_commits(repos, since, until, me=me)
    prof = identity.load_profile(PROFILE_PATH)
    jira = []
    try:
        res, _ = jira_search(f'(assignee = currentUser() OR reporter = currentUser()) AND updated >= "{since}" '
                          f'ORDER BY updated DESC', n=60)
        jira = [f'{i["key"]} [{i.get("status")}] {i.get("summary")}' for i in res if keep(i["key"])]
    except Exception as ex:
        jira = [f"（Jira 读取失败：{ex}）"]
    builds = {}
    for g in data.get("build_groups", []):
        if projects and g.get("project") not in projects:
            continue
        for j in g.get("jobs", []):
            for h in [j] + (j.get("history") or []):
                if identity.is_me_author(j.get("by") or "", prof) and since <= (h.get("time") or "")[:10] <= until:
                    builds.setdefault(f'{g.get("project")}/{j.get("job")}', set()).add(h.get("number"))
    builds = {k: len(v) for k, v in builds.items()}
    reqs = [f'{(r.get("when") or "")[5:16]} {r["ai"].get("title")}（{r.get("chat")}）'
            for r in data.get("requirements", [])
            if r.get("ai") and r["ai"].get("is_req") and not r["ai"].get("merge_into")
            and (not projects or r.get("project") in projects)
            and since <= (r.get("when") or "")[:10] <= until]
    return {"commits": commits, "jira": jira, "builds": builds, "reqs": reqs}


def build_prompt(week, me, src, prev_label, prev, projects=None):
    commit_txt = "\n".join(f"## {repo}（{len(ls)} 条）\n" + "\n".join(f"- {l}" for l in ls[:150])
                           for repo, ls in sorted(src["commits"].items(), key=lambda kv: -len(kv[1])))
    prev_txt = ""
    if prev:
        prev_txt = f"""=== 我上一份周报（{prev_label}），用来承接「下周计划」并模仿写法 ===
【工作具体内容】
{prev['content'][:2500]}
【下周计划】
{prev['plan']}
"""
    return f"""你在帮{me}写 {week['label']} 这一周的个人工作周报。
下面是这周真实发生的工作素材。请据此写周报，用中文，只写素材里能找到依据的内容，不编造。

只写这些项目：{"、".join(projects) if projects else "（不限）"}。素材或上周周报里出现的其他项目/工具（如不在列表中的工具仓）一律不写。

写法要求（沿用他以往的风格）：
- 「工作具体内容」：按项目/专题分组，每组一个 `### **N. 项目 · 主题**` 标题，下面用「● 」开头的条目，每条一句话讲清做了什么、为什么，合并同类提交，不要逐条罗列 commit；重要的修复可带 Jira 号。4~7 组为宜。
- 「产出成果」：可交付的结果（发版/出包/提审/上线的版本号、完成的功能、工具），没有就留空字符串。
- 「下周计划」：基于本周未完成的事和上周计划，一行或几条。
- 「问题&思考」：本周遇到的风险、坑、需要协调的事，没有就留空字符串。

只输出一个 JSON 对象，不要其他文字：
{{"content": "...markdown...", "output": "...", "plan": "...", "issues": "..."}}

=== 本周 git 提交（{week['start']} ~ {week['end']}，所有分支） ===
{commit_txt or '（无）'}

=== 本周经手的 Jira ===
{chr(10).join('- ' + j for j in src['jira']) or '（无）'}

=== 本周我触发的构建（任务：次数） ===
{chr(10).join(f'- {k}: {v}' for k, v in src['builds'].items()) or '（无）'}

=== 本周钉钉上确认的需求 ===
{chr(10).join('- ' + r for r in src['reqs']) or '（无）'}

{prev_txt}"""


def draft(st, cycle_id, me, data, jira_search, repo_paths=None, projects=None, proj_of=None):
    week = _week(cycle_id)
    if not week:
        return False, "找不到该周"
    with weekly.st_lock:
        drafts = st.setdefault("my_drafts", {})
        cur = drafts.get(cycle_id) or {}
        if cur.get("status") in ("drafting", "submitting"):
            return False, "正在处理中"
        cur.update(status="drafting", started=datetime.now().strftime("%m-%d %H:%M:%S"), error=None)
        drafts[cycle_id] = cur
        weekly.save_state(st)

    def work():
        src = gather(data, jira_search, week, me, repo_paths, projects, proj_of)
        prev_label, prev = _prev_mine(week, me)
        ok, text, _, cost = agent.call_claude(build_prompt(week, me, src, prev_label, prev, projects), weekly.HERE,
                                              tools=False, timeout=600, purpose="weekly")
        res = None
        if ok:
            try:
                import re
                res = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
            except Exception:
                ok, text = False, "AI 返回的不是 JSON：" + text[:200]
        with weekly.st_lock:
            if ok:
                cur.update({k: (res.get(k) or "").strip() for k in FIELDS})
                cur.update(status="draft", cost=cost, finished=datetime.now().strftime("%m-%d %H:%M:%S"),
                           stats={"commits": sum(len(v) for v in src["commits"].values()),
                                  "repos": len(src["commits"]), "jira": len(src["jira"]),
                                  "builds": sum(src["builds"].values()), "reqs": len(src["reqs"])})
            else:
                cur.update(status="error", error=text)
            weekly.save_state(st)
        if ok:
            agent.notify("Claude - 我的周报草稿好了", week["label"], "请在周报页确认后再写入",
                         "Claude 请确认：本周周报草稿已生成，确认后再写入")
        else:
            agent.notify("Claude - 周报草稿生成失败", week["label"], text, None, "Basso")

    threading.Thread(target=work, daemon=True).start()
    return True, "已开始起草"


def save_edit(st, cycle_id, fields):
    with weekly.st_lock:
        cur = st.setdefault("my_drafts", {}).setdefault(cycle_id, {"status": "draft"})
        for k in FIELDS:
            if k in fields:
                cur[k] = str(fields[k])
        cur["edited_at"] = datetime.now().strftime("%m-%d %H:%M")
        weekly.save_state(st)
    return True


SUBMIT_STEPS = ["检查表格里有没有你本周的记录", "写入「成都三部周报」表格", "核对写入结果"]


def _valid_me(me):
    """取不到本人姓名时 server.me_name() 回落成「我」，这种占位名不能拿去认记录"""
    return bool((me or "").strip()) and me.strip() != "我"


def _record_person(cfg, cells):
    """记录的署名：标题「姓名 * 周期」里的姓名（和周报汇总 weekly.fetch_weeks 同一口径）"""
    v = (cells.get(cfg["fields"]["title"]) or {}).get("value") or [""]
    return str(v[0] or "").split(" * ")[0].strip()


def _record_creator(cfg, cells):
    for k in dict.fromkeys(("ClK5Fkd", cfg.get("creator_field", "ClK5Fkd"))):
        v = cells.get(k)
        if isinstance(v, list) and v and isinstance(v[0], dict) and v[0].get("userId"):
            return str(v[0]["userId"])
    return ""


def _find_live(cfg, cycle_id, me):
    """直接查表（不用缓存），找本周期下我的记录。
    只认「标题署名就是我」的记录；标题还没生成时，认创建人是我的。
    不能用「我的名字出现在记录任意位置」来判断——同事周报里提到我一句，就会改到同事的记录。"""
    if not _valid_me(me):
        return None
    me = me.strip()
    rs = weekly.dws(["aitable", "+record-query", "--base-id", cfg["base_id"], "--table-id", cfg["report_table"], "--all"],
                    timeout=180).get("records") or []
    link = cfg["fields"]["cycle"]
    my_uids = {_record_creator(cfg, r.get("cells") or {}) for r in rs if _record_person(cfg, r.get("cells") or {}) == me}
    my_uids.add(str(identity.load_profile(PROFILE_PATH).get("user_id") or ""))
    my_uids.discard("")
    untitled = None
    for r in rs:
        c = r.get("cells") or {}
        if cycle_id not in ((c.get(link) or {}).get("linkedRecordIds") or []):
            continue
        person = _record_person(cfg, c)
        if person == me:
            return r
        if not person and untitled is None and _record_creator(cfg, c) in my_uids:
            untitled = r
    return untitled


def submit(cfg, st, cycle_id, me, fields):
    """仅在用户点击「确认写入」后调用；立即返回，后台分步执行并记录进度"""
    if not _valid_me(me):
        return False, "还没识别出你的姓名，无法确定周报表里哪条记录是你的：请先在设置里完成钉钉登录 / 身份识别后再写入"
    week = _week(cycle_id)
    if not week:
        return False, "找不到该周"
    save_edit(st, cycle_id, fields)
    with weekly.st_lock:
        cur = st["my_drafts"][cycle_id]
        if cur.get("status") == "submitting":
            return False, "正在写入中"
        if not any((cur.get(k) or "").strip() for k in FIELDS):
            return False, "周报内容是空的"
        cur.update(status="submitting", error=None,
                   progress={"step": 0, "steps": SUBMIT_STEPS, "started": datetime.now().strftime("%H:%M:%S"), "note": ""})
        weekly.save_state(st)
    threading.Thread(target=_submit_run, args=(cfg, st, cycle_id, me, week), daemon=True).start()
    return True, "已开始写入"


def _submit_run(cfg, st, cycle_id, me, week):
    cur = st["my_drafts"][cycle_id]

    def step(n, note=""):
        with weekly.st_lock:
            cur["progress"].update(step=n, note=note)
            weekly.save_state(st)

    f = cfg["fields"]
    cells = {f[k]: {"markdown": (cur.get(k) or "").strip() + "\n"} for k in FIELDS}
    try:
        step(0)
        existing = _find_live(cfg, cycle_id, me)
        action = "更新" if existing else "新建"
        step(1, f"{action}记录")
        write_err = None
        try:
            if existing:
                weekly.dws(["aitable", "+record-update", "--base-id", cfg["base_id"], "--table-id", cfg["report_table"],
                            "--records", json.dumps([{"recordId": existing["recordId"], "cells": cells}], ensure_ascii=False),
                            "--yes"], timeout=180)
            else:
                cells[f["cycle"]] = {"linkedRecordIds": [cycle_id]}
                weekly.dws(["aitable", "+record-batch-create", "--base-id", cfg["base_id"], "--table-id",
                            cfg["report_table"], "--records", json.dumps([{"cells": cells}], ensure_ascii=False), "--yes"],
                           timeout=180)
        except Exception as ex:  # 钉钉偶尔返回「状态未知」但其实已写入，交给下一步核对
            write_err = str(ex)
        step(2, "钉钉没返回结果，正在查表确认" if write_err else "")
        got = _find_live(cfg, cycle_id, me)
        want = (cur.get("content") or "").strip()[:30]
        ok = got and want and want.replace("*", "") in json.dumps(got, ensure_ascii=False).replace("*", "")
        if not ok:
            raise RuntimeError(write_err or "写入后在表格里没找到这份内容")
        with weekly.st_lock:
            cur.update(status="submitted", record_id=got["recordId"], submitted_at=datetime.now().strftime("%m-%d %H:%M"),
                       submit_action=action, error=None)
            cur["progress"].update(step=3, note="")
            weekly.save_state(st)
        threading.Thread(target=weekly.refresh, args=(cfg,), daemon=True).start()
        agent.notify("Claude - 周报已写入", week["label"], f"已{action}「成都三部周报」里你本周的记录",
                     "Claude 任务完成：本周周报已写入周报表")
    except Exception as ex:
        with weekly.st_lock:
            cur.update(status="draft", error=f"写入失败：{str(ex)[:200]}")
            weekly.save_state(st)


def payload(st, me):
    with weekly.st_lock:
        return {"me": me, "drafts": st.get("my_drafts", {})}
