#!/usr/bin/env python3
"""工作台监控后台（本机，http://127.0.0.1:8787）

数据源（全部只读，不新增任何凭证）：
  1. 需求雷达   —— ../logs/events.jsonl（monitor_dws.py 通过 dws 实时订阅写入的钉钉消息）
  2. 构建看板   —— 同上，解析 Jenkins / 包包下载 等机器人发到打包群的构建通知；启动时用 dws 回填最近记录
  3. Jira        —— 环境变量 JIRA_API_TOKEN，没有则读钥匙串（服务 dingding.jira / 账户 JIRA_API_TOKEN），REST 只读查询
  4. 代码仓      —— 本地 git：分支、未提交、未推送、落后
  5. 发版前待办  —— ~/.claude/projects/*/memory 下各项目的发版提醒清单
  6. 钉钉待办 / 今日日程 —— dws todo / dws calendar
只依赖 Python 3 标准库。
"""
import glob
import html as _html
import json
import os
import re
import hmac
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import agent
import handling
import refine
import learning
import weekly
import myweekly
import reply
import autorun
import rules
import cardapprove
import deskwork
import promises
import reopen
import feeds
import buildver
import storever
import media
import releasecheck
import health
import extras
import platform_compat
import identity
import discovery
import repo_policy
import resrelay
import jenkins
import worktime
import favorites
import gm_mcp
import gm_review
import gateway_bridge
import autostart

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA_DIR = platform_compat.default_data_dir()
os.makedirs(DATA_DIR, exist_ok=True)
TEMPLATE_PROJECTS = os.path.join(ROOT, "templates", "projects.default.json")
EVENTS = os.path.join(DATA_DIR, "logs", "events.jsonl")
CONFIG = os.path.join(DATA_DIR, "projects.json")
STATE = os.path.join(DATA_DIR, "state.json")
PROFILE = os.path.join(DATA_DIR, "profile.json")
IGNORED_PATHS = os.path.join(DATA_DIR, "ignored_paths.json")
BUILD_CACHE = os.path.join(DATA_DIR, "builds_backfill.json")
HOME = os.path.expanduser("~")

def _load_template_config():
    try:
        with open(TEMPLATE_PROJECTS, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return {
        "port": 8787,
        "jira_base": "https://jira.dragonplus.vip",
        "repo_roots": [],
        "git_fetch": False,
        "projects": [],
        "repo_ignore": [],
        "build_chat_keywords": ["打包", "构建", "包包"],
    }

DEFAULT_CONFIG = _load_template_config()

def _host_ok(self_handler):
    host = (self_handler.headers.get("Host") or "").strip().lower()
    if not host:
        return True
    try:
        server_port = self_handler.server.server_address[1]
    except Exception:
        server_port = None
    allowed = {"127.0.0.1", "localhost"}
    if server_port:
        allowed.update({f"127.0.0.1:{server_port}", f"localhost:{server_port}"})
    if host not in allowed:
        self_handler.send(403, '{"error":"invalid host"}')
        return False
    return True


def _origin_matches(self_handler):
    if not _host_ok(self_handler):
        return False
    origin = (self_handler.headers.get("Origin") or "").strip()
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlparse(origin)
        server_port = self_handler.server.server_address[1]
    except Exception:
        self_handler.send(403, '{"error":"forbidden"}')
        return False
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost") or parsed.port != server_port:
        self_handler.send(403, '{"error":"forbidden"}')
        return False
    return True


lock = threading.Lock()
MAX_BODY_BYTES = 12 * 1024 * 1024   # 打回时可附截图（已在前端压缩）
cfg_lock = threading.RLock()
data = {"requirements": [], "builds": [], "build_groups": [], "jira": {}, "repos": [], "releases": [],
        "todos": [], "todo_groups": [], "calendar": [], "meta": {}, "errors": {}}


def parse_dt(s):
    if not s:
        return None
    s = str(s).strip().replace("T", " ")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


# ---------- 通用 ----------

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG):
        cfg.update(load_json(CONFIG, {}))
    else:
        save_json(CONFIG, DEFAULT_CONFIG)
    return cfg


CFG = load_config()


def all_projects():
    """识别用的全部项目：我配置的 + 团队模板里的（删掉的「不是我的项目」也要认得出，才能把它的消息正确归属并过滤掉，
    而不是被群名里剩下的某个我的项目「抢走」）"""
    seen, out = set(), []
    for p in list(CFG["projects"]) + list(_load_template_config().get("projects") or []):
        n = (p.get("name") or "").lower()
        if n and n not in seen:
            seen.add(n)
            out.append({"name": p["name"], "jira": p.get("jira") or "", "aliases": p.get("aliases") or []})
    return out


def projects_in(text):
    """文本里出现的所有项目（我的 + 团队模板，按顺序去重）"""
    blob = (text or "").lower()
    out = []
    for p in all_projects():
        if p["name"].lower() in blob or any(a and a.lower() in blob for a in p["aliases"]) \
                or (p.get("jira") and re.search(r"\b" + re.escape(p["jira"].lower()) + r"-\d+", blob)):
            out.append(p["name"])
    return out


def msg_project(chat, content="", mid=None):
    """消息归属项目：先看正文和图片识别结果（玩家反馈卡片标题里的包名等）；都没有时才看群名，
    且群名里只出现一个项目才算（「MX5&mx11&colorbean1玩家反馈群」这种多项目群不能按群名定）"""
    hit = projects_in((content or "") + "\n" + (refine.img_desc.get(mid, "") if mid else ""))
    if hit:
        return hit[0]
    hit = projects_in(chat)
    return hit[0] if len(hit) == 1 else ""


def project_of(*texts):
    blob = " ".join(t for t in texts if t).lower()
    for p in CFG["projects"]:
        if p["name"].lower() in blob or any(a and a.lower() in blob for a in p["aliases"]) \
                or (p.get("jira") and re.search(r"\b" + re.escape(p["jira"].lower()) + r"-\d+", blob)):
            return p["name"]
    return ""


def run(cmd, timeout=120, cwd=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd, env=env)
    return p.returncode, p.stdout, p.stderr


def set_part(key, value, err=None):
    with lock:
        data[key] = value
        data["meta"][key] = datetime.now().strftime("%H:%M:%S")
        if err:
            data["errors"][key] = err
        else:
            data["errors"].pop(key, None)


# ---------- 1+2 钉钉消息：需求与构建 ----------

BUILD_RE = re.compile(r"\[?([\w.\-]+(?:\s*»\s*[\w.\-]+)+)\]?(?:\((https?://[^)]+)\))?")      # 文件夹 »（子文件夹 »）任务
STATUS_RE = re.compile(r"(?:状态[:：]\s*(?:<font[^>]*>)?\s*([A-Za-z]+))|\b(success|succeeded|failure|failed|start|started|aborted|unstable)\b", re.I)
NUM_RE = re.compile(r"#(\d+)")
FIELD_RE = {"duration": re.compile(r"持续时间[:：]\s*(.+)"), "by": re.compile(r"执行人[:：]\s*(.+)"),
            "change": re.compile(r"变更[:：]\s*(.+)")}


def norm_status(s):
    s = (s or "").lower()
    if s.startswith("succ"):
        return "success"
    if s.startswith("fail"):
        return "failure"
    if s.startswith("start"):
        return "running"
    return s or "unknown"


def parse_build(chat, sender, text, when):
    m = BUILD_RE.search(text or "")
    if not m:
        return None
    st = STATUS_RE.search(text)
    status = norm_status((st.group(1) or st.group(2)) if st else "")
    path = re.split(r"\s*»\s*", m.group(1))      # 任务可能在子文件夹里（food_flow1 » ios_check » X），任务名取最后一段
    b = {"folder": path[0], "job": path[-1], "path": "/".join(path), "url": m.group(2) or "", "status": status, "time": when,
         "chat": chat, "sender": sender, "number": ""}
    n = NUM_RE.search(text)
    if n:
        b["number"] = n.group(1)
    for k, r in FIELD_RE.items():
        mm = r.search(text)
        b[k] = mm.group(1).strip() if mm else ""
    b["project"] = project_of(b["folder"], b["job"], chat)
    return b


def is_build_chat(chat):
    return any(k in (chat or "") for k in CFG["build_chat_keywords"])


def backfill_builds():
    """启动时从各打包群拉最近 30 条消息，补齐构建看板（结果缓存 10 分钟）"""
    cache = load_json(BUILD_CACHE, {})
    if cache.get("at") and time.time() - cache["at"] < 600 and all(b.get("path") for b in cache.get("builds", [])):
        return cache.get("builds", [])
    out = platform_compat.run_dws(["chat", "+chat-list", "--types", "group", "--page-all", "--page-size", "100",
                                   "--page-limit", "50", "-f", "json"], timeout=180).stdout
    groups = []
    try:
        groups = [c for c in json.loads(out).get("chats", []) if is_build_chat(c.get("name"))]
    except Exception:
        pass
    builds = []
    for g in groups:
        out = platform_compat.run_dws(["chat", "+chat-messages", "--group", g["openConversationId"], "--limit", "30",
                                       "--no-reactions", "-f", "json"], timeout=60).stdout
        try:
            msgs = json.loads(out).get("messages", [])
        except Exception:
            continue
        for m in msgs:
            b = parse_build(g.get("name"), m.get("sender"), m.get("text"), m.get("createTime"))
            if b:
                builds.append(b)
    save_json(BUILD_CACHE, {"at": time.time(), "builds": builds, "groups": len(groups)})
    return builds




def clean_req_content(text):
    if not text:
        return ""
    cleaned = media.strip_media(text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# 「美术资源到了」也是一种需求：进需求列表，之后和其他需求走同一套确认、派活流程
RES_ACTION = "美术库有新资源：更新主仓库的 Res 指针，并检查程序侧要不要跟着改"
RES_WAVE_HOURS = 2      # 同一个群同一项目在这个时间内的几条消息算同一波资源
RES_HINT = """

这条需求是「美术资源到达」：
- 在 Res 子模块里 fetch，确认对应分支的新提交；把主仓库的 Res 子模块指针更新到它并提交（不需要检出时用 git update-index --cacheinfo 160000,<sha>,Res）；
- 美术库里的内容只读，不要修改、提交或推送美术库；
- 检查主仓库代码 / prefab / 配置是否引用了被删的资源或路径，新增内容在程序侧有没有对应配置；需要改就做最小改动；
- 美术侧问题（缺图、命名不规范、配置没导出等）写进 questions，并在回群话术里点名需要谁处理。"""


def res_requirement(verdict, project):
    """AI 没判过或判成非需求时，资源到达消息仍按需求处理；AI 判成需求的保留它提炼的内容"""
    if verdict and not verdict.get("fallback") and verdict.get("is_req"):
        return verdict
    return {**(verdict or {}), "is_req": True, "merge_into": "", "merged": None, "project": project,
            "title": f"{project} 美术资源到达接力".strip(), "action": RES_ACTION, "summary": RES_ACTION}


FOLD_MIN = 30      # 同一会话里相隔不超过这么久的消息，算同一段讨论


def fold_asks(reqs):
    """同一段讨论只问我一次。AI 拿不准的消息（ask）不再各自成一条待确认：
    - 同一段讨论里已经有确定的需求：并进那条需求，当作它的后续消息；
    - 我已经确认过「不是我的」：后面拿不准的跟着算不是，不再问；
    - 前面也是拿不准的：连成一组，只问一次，我答了之后整组跟着走。
    只动拿不准的消息；AI 有把握的需求不受影响，仍然各自成条。"""
    fmt = "%Y-%m-%d %H:%M:%S"

    def ts(r):
        try:
            return datetime.strptime((r.get("when") or "")[:19], fmt).timestamp()
        except ValueError:
            return None

    def settle(r, state, root):
        if state == "req":
            r.update(req_root=root, show=True, ask=False, folded="req")
        else:
            r.update(show=False, ask=False, folded="no")
        r.pop("ask_follow", None)
        r.pop("ask_more", None)

    by_conv = {}
    for r in sorted(reqs, key=lambda r: r.get("when") or ""):
        # 多项目共用的群（播报群、反馈群）里，不同项目的消息不是同一段讨论，各算各的
        if r.get("conversation_id") and ts(r) is not None:
            by_conv.setdefault((r["conversation_id"], r.get("project") or ""), []).append(r)
    for items in by_conv.values():
        cur = None
        for r in items:
            st = "no" if r.get("override") is False else None if r.get("handled") else \
                "ask" if r.get("ask") else "req" if r.get("show") else None
            if st is None:
                continue
            t = ts(r)
            near = cur is not None and t - cur["last"] <= FOLD_MIN * 60
            if st == "ask" and near and cur["state"] != "ask":
                settle(r, cur["state"], cur["root"])
                cur["last"] = t
                continue
            if st == "ask" and near:
                r.update(req_root=cur["root"], show=cur["show"], ask_follow=cur["head"])
                cur["chain"].append(r)
                cur["chain"][0]["ask_more"] = len(cur["chain"]) - 1
                cur["last"] = t
                continue
            if st == "ask":
                cur = {"state": "ask", "root": r.get("req_root") or r["message_id"], "head": r["message_id"],
                       "show": bool(r.get("show")), "last": t, "chain": [r]}
                continue
            if near and cur["state"] == "ask":          # 先拿不准、后面才有定论：前面那几条跟着定论走
                for a in cur["chain"]:
                    settle(a, st, r.get("req_root") or r["message_id"])
            cur = {"state": st, "root": r.get("req_root") or r["message_id"], "last": t, "chain": []}


def collect_messages():
    state = load_json(STATE, {"handled": {}})
    overrides = state.get("override", {})
    handle_ov = state.get("handle_override") or {}
    verdicts, _ = refine.snapshot()
    known = {p["name"].lower(): p["name"] for p in all_projects()}
    since = (datetime.now() - timedelta(days=refine.LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    reqs, live_builds = [], []
    me, res_waves = me_name(), {}
    if os.path.exists(EVENTS):
        with open(EVENTS, encoding="utf-8") as f:
            lines = f.readlines()[-5000:]
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            when = (e.get("create_time") or e.get("t") or "")[:19]
            b = parse_build(e.get("chat"), e.get("sender"), e.get("content"), when)
            if b and (is_build_chat(e.get("chat")) or "»" in (e.get("content") or "")):
                live_builds.append(b)
            mid = e.get("message_id")
            if refine.is_jira_notification(e) and mid not in overrides:
                continue  # Jira 通知已在「我的 Jira」展示，避免在「钉钉新需求」重复出现
            if refine.is_gateway_bot(e) and not overrides.get(mid):
                continue  # 网关机器人的播报不是需求；以前误判进来的也不再显示
            v = verdicts.get(mid)
            if when[:10] < since and not v:
                continue
            rule_ok, rule_reason, cand = refine.rule_eval(e)
            is_res = resrelay.is_arrival(e, me) and refine.addressed_to_me(e)
            if not (cand or v or mid in overrides or is_res):
                continue
            ai_ok = v is not None and not v.get("fallback")
            if mid in overrides:
                show = bool(overrides[mid])
            elif ai_ok:
                show = bool(v.get("is_req"))
            else:
                show = rule_ok
            conf = (v or {}).get("confidence")
            ask = bool(ai_ok and mid not in overrides and isinstance(conf, (int, float))
                       and learning.ASK_LOW <= conf <= learning.ASK_HIGH and not (v or {}).get("merge_into"))
            if not show and not (ai_ok and rule_ok) and mid not in overrides and not ask and not is_res:
                continue  # 规则和 AI 都不认为是需求的候选不进列表；规则命中但被 AI 否决的进「AI 判定非需求」
            raw_proj = ((v or {}).get("project") or "").strip()
            # AI 给的项目不在名单里也照原样保留（多半是不属于我的项目），不能退回去按群名套到我的项目上
            ai_proj = known.get(raw_proj.lower(), raw_proj)
            e.update(project=ai_proj or msg_project(e.get("chat"), e.get("content"), mid),
                     handled=state["handled"].get(mid), when=when, clean_content=clean_req_content(e.get("content", "")),
                     attachments=media.extract_media(e.get("content", "")),
                     reason=rule_reason, rule_req=rule_ok, ai=v if ai_ok else None, show=show,
                     override=overrides.get(mid), ask=ask,
                     req_root=refine.root_of(mid, verdicts) if ai_ok and v.get("is_req") else mid)
            if is_res and overrides.get(mid) is not False:
                e.update(res=True, show=True, ask=False, ai=res_requirement(v, e["project"]))
                if not (ai_ok and v.get("is_req")):      # AI 已归并过的沿用 AI 的分组
                    key = (e.get("conversation_id"), e["project"])
                    wave = res_waves.get(key)
                    near = wave and when and wave[1] and datetime.strptime(when, "%Y-%m-%d %H:%M:%S") \
                        - datetime.strptime(wave[1], "%Y-%m-%d %H:%M:%S") <= timedelta(hours=RES_WAVE_HOURS)
                    # 已处理的那一波不再并入，否则新消息会跟着被藏起来
                    if near and bool(state["handled"].get(wave[0])) == bool(e["handled"]):
                        e["req_root"] = wave[0]
                    res_waves[key] = (e["req_root"], when)
            reqs.append(e)
    fold_asks(reqs)
    for e in reqs:
        # 处理方式跟着整条需求走：我改过的优先，其次是研判给根消息的
        # 资源到达要更新指针、检查程序侧，固定按开发处理，除非我自己改过
        e.update(handle=handling.effective(e["req_root"], verdicts, handle_ov) if e["req_root"] in handle_ov or not e.get("res")
                 else "dev", handle_set=e["req_root"] in handle_ov)
    reqs.sort(key=lambda r: r["when"], reverse=True)
    reqs.sort(key=lambda r: (1 if r.get("handled") else 0, 0 if r.get("mentioned") else 1))
    set_part("requirements", reqs[:300])
    return live_builds


def merge_builds(backfill, live):
    """按 文件夹/任务 聚合：最新一次状态 + 最近 10 次历史"""
    allb = {}
    for b in backfill + live:
        key = (b["time"], b["path"], b["number"], b["status"])
        allb[key] = b
    by_job = {}
    for b in sorted(allb.values(), key=lambda x: x["time"]):
        by_job.setdefault(b["path"], []).append(b)
    jobs = []
    for name, hist in by_job.items():
        last = hist[-1]
        # 同一编号的 start 之后若已有结果，以结果为准
        jobs.append({**last, "key": name, "history": [{"status": h["status"], "number": h["number"], "time": h["time"]}
                                                     for h in hist[-10:]]})
    jobs.sort(key=lambda j: j["time"], reverse=True)
    return jobs


def short_job_name(job, project="", folder=""):
    name = job or ""
    prefixes = [p for p in (project, folder) if p]
    for p in prefixes:
        stripped = re.sub(r"^" + re.escape(p) + r"[_-]+", "", name, flags=re.I)
        if stripped and stripped != name:
            return stripped
    return name


def group_builds(builds, now_dt=None):
    """按项目聚合构建任务：区分 48h 失败 / 12h 运行中 / 24h 超时卡死 / 7 天静默"""
    now_dt = now_dt or datetime.now()
    by_proj = {}
    for b in builds or []:
        proj = b.get("project") or b.get("folder") or "未归类"
        by_proj.setdefault(proj, []).append(b)

    status_rank = {"failure": 0, "running": 1, "unstable": 2, "aborted": 3, "success": 4}
    groups = []
    for proj, raw_jobs in by_proj.items():
        enriched_jobs = []
        has_recent_failure = False
        has_active_running = False
        has_recent_build = False
        for j in raw_jobs:
            dt = parse_dt(j.get("time"))
            age_h = (now_dt - dt).total_seconds() / 3600.0 if dt else None
            st = j.get("status") or "unknown"
            stale_running = (st == "running") and (age_h is None or age_h > 24)
            recent_failure = (st == "failure") and (age_h is not None and age_h <= 48)
            active_running = (st == "running") and (age_h is not None and age_h <= 12)
            within_7d = (age_h is not None and age_h <= 24 * 7)
            if recent_failure:
                has_recent_failure = True
            if active_running:
                has_active_running = True
            if within_7d:
                has_recent_build = True
            enriched_jobs.append({
                **j,
                "short_name": short_job_name(j.get("job"), proj, j.get("folder")),
                "stale_running": stale_running,
                "recent_failure": recent_failure,
                "active_running": active_running,
                "_dt": dt.timestamp() if dt else 0.0,
                "_rank": 5 if stale_running else status_rank.get(st, 4),
            })

        time_desc = sorted(enriched_jobs, key=lambda x: x["_dt"], reverse=True)
        latest_time = time_desc[0].get("time", "") if time_desc else ""
        latest_change = next((x.get("change", "") for x in time_desc if x.get("change")), "")
        latest_by = next((x.get("by", "") for x in time_desc if x.get("by")), "")
        latest_ts = time_desc[0]["_dt"] if time_desc else 0.0

        enriched_jobs.sort(key=lambda x: (x["_rank"], -x["_dt"]))
        for x in enriched_jobs:
            x.pop("_dt", None)
            x.pop("_rank", None)

        groups.append({
            "project": proj,
            "latest_time": latest_time,
            "latest_change": latest_change,
            "latest_by": latest_by,
            "has_recent_failure": has_recent_failure,
            "has_active_running": has_active_running,
            "is_active": has_recent_failure or has_active_running or has_recent_build,
            "jobs": enriched_jobs,
            "_ts": latest_ts,
        })

    groups.sort(key=lambda g: (-int(g["has_recent_failure"]), -int(g["has_active_running"]),
                               -int(g["is_active"]), -g["_ts"]))
    for g in groups:
        g.pop("_ts", None)
    return groups


# 旧版缓存没有 path（子文件夹里的任务名解析错了），不用，等重新拉
_backfill = {"builds": [b for b in load_json(BUILD_CACHE, {}).get("builds", []) if b.get("path")], "at": 0, "busy": False}


def _refresh_backfill():
    try:
        _backfill["builds"] = backfill_builds()
        _backfill["at"] = time.time()
    finally:
        _backfill["busy"] = False


def messages_loop():
    """需求只读本地事件，秒出；打包群回填要调 dws 拉群列表与消息（可能几十秒），放后台，先用上次缓存"""
    refine.READY.wait(20)
    while True:
        try:
            if time.time() - _backfill["at"] > 600 and not _backfill["busy"]:
                _backfill["busy"] = True
                threading.Thread(target=_refresh_backfill, daemon=True).start()
            backfill = _backfill["builds"]
            live = collect_messages()
            merged = merge_builds(backfill, live)
            set_part("builds", merged)
            with lock:
                data["build_groups"] = group_builds(merged)
        except Exception as ex:
            set_part("builds", data.get("builds", []), f"{ex!r}")
        time.sleep(10)


# ---------- 3 Jira ----------

_jira_token = None


def jira_token():
    """仅从运行时注入的环境变量读取 Jira Token（Electron safeStorage 解密注入，不读钥匙串/不落明文）。"""
    return (os.environ.get("JIRA_API_TOKEN") or "").strip()


def jira_search(jql, fields="summary,status,project,assignee,reporter,priority,updated,created", n=50):
    token = jira_token()
    if not token:
        raise RuntimeError("没有 Jira token：环境变量 JIRA_API_TOKEN 和钥匙串 dingding.jira 都没有")
    q = urllib.parse.urlencode({"jql": jql, "fields": fields, "maxResults": n})
    req = urllib.request.Request(f'{CFG["jira_base"]}/rest/api/2/search?{q}',
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        js = json.load(r)
    out = []
    for i in js.get("issues", []):
        f = i["fields"]
        out.append({"key": i["key"], "summary": f.get("summary"), "status": (f.get("status") or {}).get("name"),
                    "project": (f.get("project") or {}).get("name"),
                    "assignee": (f.get("assignee") or {}).get("displayName") or "未分配",
                    "reporter": (f.get("reporter") or {}).get("displayName") or "",
                    "priority": (f.get("priority") or {}).get("name") or "",
                    "updated": (f.get("updated") or "")[:16].replace("T", " "),
                    "created": (f.get("created") or "")[:16].replace("T", " "),
                    "url": f'{CFG["jira_base"]}/browse/{i["key"]}'})
    return out, js.get("total", len(out))


JIRA_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]*-\d+$")


def jira_issue_detail(key):
    """读取单张 Jira 工单的完整详情（描述、评论、附件、类型、优先级等）。"""
    key = str(key or "").strip().upper()
    if not JIRA_KEY_RE.match(key):
        raise ValueError(f"无效的 Jira 单号：{key}")
    token = jira_token()
    if not token:
        raise RuntimeError("没有 Jira token：环境变量 JIRA_API_TOKEN 和钥匙串 dingding.jira 都没有")
    fields = "summary,description,status,project,assignee,reporter,priority,issuetype,labels,created,updated,comment,attachment"
    q = urllib.parse.urlencode({"fields": fields})
    req = urllib.request.Request(f'{CFG["jira_base"]}/rest/api/2/issue/{key}?{q}',
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        js = json.load(r)
    f = js.get("fields") or {}
    raw_comments = (f.get("comment") or {}).get("comments") or []
    comments = [{
        "author": ((c.get("author") or {}).get("displayName") or ""),
        "created": (c.get("created") or "")[:16].replace("T", " "),
        "body": c.get("body") or "",
    } for c in raw_comments[-20:]]
    attachments = [{
        "name": a.get("filename") or "",
        "size": int(a.get("size") or 0),
        "mime": a.get("mimeType") or "",
        "url": a.get("content") or "",
        "is_image": str(a.get("mimeType") or "").startswith("image/"),
    } for a in (f.get("attachment") or [])]
    pkey = key.split("-")[0]
    jira_map = {p["jira"].upper(): p["name"] for p in CFG["projects"] if p.get("jira")}
    mapped = jira_map.get(pkey.upper()) or project_of(pkey, (f.get("project") or {}).get("name")) or ((f.get("project") or {}).get("name") or "")
    return {
        "key": js.get("key") or key,
        "summary": f.get("summary") or "",
        "description": f.get("description") or "",
        "status": (f.get("status") or {}).get("name") or "",
        "issuetype": (f.get("issuetype") or {}).get("name") or "",
        "priority": (f.get("priority") or {}).get("name") or "",
        "project": (f.get("project") or {}).get("name") or "",
        "mapped_project": mapped,
        "assignee": (f.get("assignee") or {}).get("displayName") or "未分配",
        "reporter": (f.get("reporter") or {}).get("displayName") or "",
        "labels": f.get("labels") or [],
        "created": (f.get("created") or "")[:16].replace("T", " "),
        "updated": (f.get("updated") or "")[:16].replace("T", " "),
        "url": f'{CFG["jira_base"]}/browse/{js.get("key") or key}',
        "comments": comments,
        "attachments": attachments,
    }


def jira_valid_keys():
    """只保留 Jira 上真实存在的项目 key（不存在的 key 会让整条 JQL 报错）"""
    token = jira_token()
    ok = []
    for k in [p["jira"] for p in CFG["projects"] if p.get("jira")]:
        req = urllib.request.Request(f'{CFG["jira_base"]}/rest/api/2/project/{k}',
                                     headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=15):
                ok.append(k)
        except Exception:
            pass
    return ok


_jira_keys = {"of": None, "ok": []}


def jira_keys():
    """校验过的 Jira 项目 key。配置的 key 变了（改 Key、增删项目）或上次一个都没验出来，就重新校验；
    否则沿用上次结果，免得每轮都去逐个探测"""
    want = sorted({p["jira"] for p in CFG["projects"] if p.get("jira")})
    if want != _jira_keys["of"] or not _jira_keys["ok"]:
        _jira_keys["ok"] = jira_valid_keys()
        _jira_keys["of"] = want
    return _jira_keys["ok"]


JIRA_CLOSED_STATUSES = {"已关闭", "closed", "done", "完成"}


def enrich_jira_items(items):
    jira_map = {p["jira"].upper(): p["name"] for p in CFG["projects"] if p.get("jira")}
    out = []
    for item in items or []:
        key = item.get("key") or ""
        pkey = key.split("-")[0] if "-" in key else ""
        mapped = jira_map.get(pkey.upper()) or project_of(pkey, item.get("project")) or (item.get("project") or "")
        out.append({**item, "project_key": pkey, "mapped_project": mapped})
    return out


def filter_active_fresh_jira(items):
    return [i for i in (items or []) if (i.get("status") or "").strip().lower() not in JIRA_CLOSED_STATUSES]


def drop_done_mine(items, total):
    """「我的 Jira」只留还要我做的：已解决 / QA Review（审查中）但没填解决结果的单，仍会被「未解决」查出来，这里去掉"""
    left = [i for i in items if (i.get("status") or "").strip().lower() not in autorun.JIRA_DONE_STATUSES]
    return left, total - (len(items) - len(left))


_resolved_here = {}         # 在面板上点「已解决」的工单 -> 流转完成的时间
RESOLVED_INDEX_LAG = 15     # Jira 搜索索引的延迟（秒）


def drop_resolved_here(items, total, since):
    """去掉刚在面板上点了「已解决」的单：since 是这次查询的发起时间，在它之后（或索引还没更新时）解决的，查回来的仍是旧状态"""
    left = [i for i in items if _resolved_here.get(i.get("key"), 0) + RESOLVED_INDEX_LAG < since]
    return left, total - (len(items) - len(left))


def resolve_jira(key):
    """「我的 Jira」上点「已解决」：直接流转工单并从列表去掉；只动指派给我的单，不发评论、不改其他字段"""
    if not jira_assigned(key):
        return False, f"{key} 不在「我的 Jira」里，没有改动"
    who = autorun.jira_reassigned_to(key)       # 列表最多滞后 5 分钟，动手前再直接查一次经办人
    if who:
        return False, f"{key} 已改派给 {who}，没有改动"
    try:
        res = autorun.jira_resolve_issue(key)
    except Exception as ex:
        autorun.ledger("-", "jira", False, f"{key} 手动流转已解决失败：{ex}")
        return False, f"{key} 流转失败：{ex}"
    autorun.ledger("-", "jira", True, f"{key} 手动流转已解决：{res['detail']}")
    with lock:
        _resolved_here[key] = time.time()
        J = data.get("jira") or {}
        left = [i for i in J.get("mine") or [] if i.get("key") != key]
        gone = len(J.get("mine") or []) - len(left)
        data["jira"] = {**J, "mine": left, "mine_total": max(0, (J.get("mine_total") or 0) - gone)}
    autorun.recheck_jira_tasks(key)
    return True, f"{key} 当前已是「{res['to_status']}」" if res.get("already") else f"{key} 已流转为「{res['to_status']}」"


JIRA_IN_TEXT_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]*-\d+(?!\d)")


def jira_done_at(key):
    """工单现在是完成状态时，返回最近一次流转到完成状态的本地时间，否则空串。
    不看 resolutiondate：我们的工作流流转「已解决」后它是空的。"""
    issue = autorun.jira_call("GET", f"/rest/api/2/issue/{key}?fields=status&expand=changelog")
    if autorun._jira_status_name(issue).strip().lower() not in autorun.JIRA_DONE_STATUSES:
        return ""
    return max((reopen.jtime(h["created"]) for h in (issue.get("changelog") or {}).get("histories") or []
                for it in h.get("items") or []
                if it.get("field") == "status" and (it.get("toString") or "").strip().lower() in autorun.JIRA_DONE_STATUSES),
               default="")


def settle_jira_reqs():
    """钉钉里「去做某张 Jira 单」的需求，单子解决后跟着收进「已处理」。只收有把握的：
    标题只指向一张单、处理方式是要开发、解决之后没人再说话、没有进行中的自主任务。"""
    with lock:
        rows = [r for r in data.get("requirements") or [] if r.get("show") and not r.get("handled")]
    groups = {}
    for r in rows:
        groups.setdefault(r.get("req_root") or r["message_id"], []).append(r)
    busy = {t.get("ref") for t in list(autorun.S["tasks"].values()) if t.get("status") in autorun.ACTIVE}
    for root, items in groups.items():
        ids = [r["message_id"] for r in items]
        ai = next((r for r in items if r["message_id"] == root), items[0]).get("ai") or {}
        titles = f'{ai.get("title") or ""} {(ai.get("merged") or {}).get("title") or ""}'
        keys = set(JIRA_IN_TEXT_RE.findall(titles))
        if len(keys) != 1 or items[0].get("handle") != "dev" or busy & {root, *ids}:
            continue
        key = keys.pop()
        try:
            done_at = jira_done_at(key)
        except Exception:
            continue          # 单子不存在或 Jira 一时不通：留着，下一轮再看
        if done_at and done_at > max(r.get("when") or "" for r in items):
            mark_req_handled(ids)
            autorun.ledger("-", "req_jira_done", True, f"{key} 已解决，对应的钉钉需求收进「已处理」")


JIRA_NOTICE_TICK = 10
_jira_notice = {"offset": None}
_jira_wake = threading.Event()   # 项目的 Jira Key / 别名改了：马上重新查询并归属，不等 5 分钟轮询


def jira_loop():
    _jira_notice["offset"] = refine.scan_new_jira_notices(EVENTS, None)[1]
    while True:
        _jira_wake.clear()
        try:
            keys = jira_keys()
        except Exception:
            keys = []
        try:
            asked = time.time()
            mine, mine_total = jira_search("assignee = currentUser() AND resolution = Unresolved ORDER BY priority DESC, updated DESC")
            qa, qa_total = jira_search('assignee was currentUser() AND assignee != currentUser() AND status in ("QA Review", "已解决") '
                                       "AND updated >= -30d ORDER BY updated DESC")
            fresh, fresh_total = jira_search(f'project in ({",".join(keys)}) AND created >= -3d ORDER BY created DESC', n=40) \
                if keys else ([], 0)
            mine, mine_total = drop_resolved_here(*drop_done_mine(mine, mine_total), asked)
            mine_e = enrich_jira_items(mine)
            qa_e = enrich_jira_items(qa)
            fresh_e = enrich_jira_items(fresh)
            fresh_active = filter_active_fresh_jira(fresh_e)
            set_part("jira", {"mine": mine_e, "mine_total": mine_total, "qa": qa_e, "qa_total": qa_total,
                              "fresh": fresh_e, "fresh_total": fresh_total,
                              "fresh_active": fresh_active, "fresh_active_total": len(fresh_active)})
        except Exception as ex:
            set_part("jira", data.get("jira", {}), f"{ex}")
        try:
            settle_jira_reqs()
        except Exception as ex:
            autorun.ledger("-", "req_jira_done", False, f"按 Jira 状态收需求失败：{ex!r}")
        # 常规 5 分钟轮询；期间钉钉收到 Jira 工作通知（新建/流转/指派）就提前刷新，
        # 否则这类通知已被「钉钉新需求」过滤，面板会空窗最多 5 分钟
        deadline = time.time() + 300
        while time.time() < deadline:
            if _jira_wake.wait(JIRA_NOTICE_TICK):
                break
            try:
                hit, _jira_notice["offset"] = refine.scan_new_jira_notices(EVENTS, _jira_notice["offset"])
            except Exception:
                hit = False
            if hit:
                time.sleep(3)  # 给 Jira 搜索索引一点时间
                break


# ---------- 4 代码仓 ----------

def discover_repos():
    out = []
    seen = set()
    for p in CFG.get("projects") or []:
        for raw_r in p.get("repos") or []:
            nr = repo_policy.normalize_repo(raw_r)
            if nr["path"] and os.path.isdir(nr["path"]) and os.path.exists(os.path.join(nr["path"], ".git")):
                norm = platform_compat.normalize_path(nr["path"])
                if norm not in seen:
                    seen.add(norm)
                    out.append(nr["path"])
    for root in CFG.get("repo_roots") or []:
        for d in sorted(glob.glob(os.path.join(root, "*"))):
            name = os.path.basename(d)
            if not (os.path.isdir(d) and os.path.exists(os.path.join(d, ".git"))) or name in CFG.get("repo_ignore", []):
                continue
            norm = platform_compat.normalize_path(d)
            if norm not in seen and project_of(name):
                seen.add(norm)
                out.append(d)
    return out


def repo_status(d):
    r = {"name": os.path.basename(d), "path": d}
    _, br, _ = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], 20, d)
    r["branch"] = br.strip()
    _, st, _ = run(["git", "status", "--porcelain", "--untracked-files=no"], 60, d)
    r["dirty"] = len([l for l in st.splitlines() if l.strip()])
    code, ab, _ = run(["git", "rev-list", "--left-right", "--count", "@{u}...HEAD"], 20, d)
    if code == 0 and ab.split():
        r["behind"], r["ahead"] = (int(x) for x in ab.split()[:2])
        r["upstream"] = True
    else:
        r["behind"] = r["ahead"] = 0
        r["upstream"] = False
    _, lg, _ = run(["git", "log", "-1", "--format=%ct%x1f%an%x1f%s"], 20, d)
    parts = lg.strip().split("\x1f")
    if len(parts) == 3:
        r["last_ts"] = int(parts[0])
        r["last_time"] = datetime.fromtimestamp(int(parts[0])).strftime("%m-%d %H:%M")
        r["last_author"], r["last_msg"] = parts[1], parts[2]
    # 子模块指针是否与工作区不一致（+ 号开头）
    _, sm, _ = run(["git", "submodule", "status"], 30, d)
    r["submodule_drift"] = len([l for l in sm.splitlines() if l.startswith("+")])
    r["project"] = project_of(r["name"])
    return r


def classify_repo_tier(repo):
    if repo.get("ahead", 0) > 0 or repo.get("behind", 0) > 0 or repo.get("submodule_drift", 0) > 0:
        return "p0"
    if repo.get("dirty", 0) > 0 or not repo.get("upstream", False):
        return "p1"
    return "clean"


def repos_loop():
    last_fetch = 0
    tier_rank = {"p0": 0, "p1": 1, "clean": 2}
    while True:
        try:
            repos = discover_repos()
            if CFG.get("git_fetch") and time.time() - last_fetch > 1800:
                for d in repos:
                    run(["git", "fetch", "--quiet", "--no-tags"], 120, d)
                last_fetch = time.time()
            rs = [repo_status(d) for d in repos]
            for r in rs:
                r["tier"] = classify_repo_tier(r)
            rs.sort(key=lambda r: (tier_rank[r["tier"]], -r["ahead"], -r["dirty"], -r.get("last_ts", 0)))
            set_part("repos", rs)
        except Exception as ex:
            set_part("repos", data.get("repos", []), f"{ex!r}")
        time.sleep(120)


# ---------- 5 发版前待办（Claude 记忆） ----------

RELEASE_GLOBS = ["release-reminders.md", "release-todo.md", "*release*pending*.md", "release_pending_reminders.md"]
DATE_RE = re.compile(r"(20\d\d)-(\d\d)-(\d\d)|(?<!\d)(\d{1,2})-(\d{1,2})(?!\d)")


def mem_project(path):
    d = os.path.basename(os.path.dirname(os.path.dirname(path)))
    name = d.split("-")[-1] or d
    p = project_of(name, d) or name
    base = os.path.basename(path)
    if "csm" in base.lower():
        p = "SyncManager"
    return p


ACTION_KW_RE = re.compile(r"(待|需|未|确认|目检|验证|核对|阻塞|必须|尚未|todo|pending)", re.I)
SECTION_DATE_RE = re.compile(r"(20\d\d)-(\d\d)-(\d\d)")


def parse_release_markdown(body, default_year=None):
    """解析发版记忆 Markdown，支持段落级日期继承（如 ## 2026-10-22 / **2026-10-12**）"""
    default_year = default_year or datetime.now().year
    cleaned_body = re.sub(r"^---.*?---", "", body or "", count=1, flags=re.S)
    items = []
    section_date = ""
    for line in cleaned_body.splitlines():
        if re.match(r"^\s{0,1}[-*] ", line) and len(line.strip()) > 4:
            txt = re.sub(r"^\s*[-*]\s+", "", line).strip()
            if txt.startswith("**Why") or txt.startswith("**How"):
                continue
            dm = DATE_RE.search(txt[:40])
            if dm:
                date = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}" if dm.group(1) else \
                    f"{default_year}-{int(dm.group(4)):02d}-{int(dm.group(5)):02d}"
            else:
                date = section_date
            items.append({"text": txt, "date": date})
        else:
            sm = SECTION_DATE_RE.search(line)
            if sm:
                section_date = f"{sm.group(1)}-{sm.group(2)}-{sm.group(3)}"
    return items


def classify_release_items(items, now_dt=None):
    """拆分发版提醒为近期待确认项（action_items）与历史/背景归档（archive_items）"""
    now_dt = now_dt or datetime.now()
    action_items, archive_items = [], []
    for item in items or []:
        raw_text = item.get("text") or ""
        clean_text = re.sub(r"\*\*", "", raw_text).strip()
        date_str = (item.get("date") or "").strip()
        dt = parse_dt(date_str)
        days_ago = (now_dt.date() - dt.date()).days if dt else None
        is_recent = (not date_str) or (days_ago is not None and days_ago <= 14)
        needs_action = bool(ACTION_KW_RE.search(clean_text))
        enriched = {**item, "clean_text": clean_text, "days_ago": days_ago, "needs_action": needs_action}
        if needs_action and is_recent:
            action_items.append(enriched)
        else:
            archive_items.append(enriched)
    return action_items, archive_items


def releases_loop():
    while True:
        try:
            files = set()
            for g in RELEASE_GLOBS:
                files.update(glob.glob(os.path.join(HOME, ".claude/projects/*/memory", g)))
            groups = {}
            for fp in sorted(files):
                with open(fp, encoding="utf-8") as f:
                    body = f.read()
                items = parse_release_markdown(body)
                proj = mem_project(fp)
                if items and proj in {p["name"] for p in CFG["projects"]}:
                    g = groups.setdefault(proj, {"project": proj, "files": [], "items": []})
                    g["files"].append(fp.replace(HOME, "~"))
                    g["items"].extend(items)
                    g["mtime"] = max(g.get("mtime", 0), os.path.getmtime(fp))
            out = sorted(groups.values(), key=lambda g: -g["mtime"])
            for g in out:
                g["updated"] = datetime.fromtimestamp(g["mtime"]).strftime("%m-%d %H:%M")
                g["items"].sort(key=lambda i: i["date"], reverse=True)
                action_items, archive_items = classify_release_items(g["items"])
                g["action_items"] = action_items
                g["archive_items"] = archive_items
            set_part("releases", out)
        except Exception as ex:
            set_part("releases", data.get("releases", []), f"{ex!r}")
        time.sleep(300)


# ---------- 6 钉钉待办 / 日程 ----------

TODO_MONTH_RE = re.compile(r"\d+\s*月")


def group_todos(todos):
    """按语义模板合并重复待办（如 X月考勤异常待处理）"""
    grouped = {}
    for t in todos or []:
        subj = (t.get("subject") or "").strip()
        key = TODO_MONTH_RE.sub("{M}", subj)
        title = re.sub(r"\{M\}\s*", "", key).strip() or subj
        g = grouped.setdefault(key, {"title": title, "items": [], "overdue": False})
        g["items"].append(t)
        if t.get("overdue"):
            g["overdue"] = True
    out = []
    for g in grouped.values():
        dates = sorted(i["due"][:5] for i in g["items"] if i.get("due"))
        if len(dates) > 1 and dates[0] != dates[-1]:
            date_range = f"{dates[0]} ~ {dates[-1]}"
        elif dates:
            date_range = dates[0]
        else:
            date_range = ""
        out.append({
            "title": g["title"],
            "count": len(g["items"]),
            "overdue": g["overdue"],
            "date_range": date_range,
            "items": g["items"],
            "worktime": list(dict.fromkeys(i["worktime"] for i in g["items"] if i.get("worktime"))),
        })
    out.sort(key=lambda x: (-int(x["overdue"]), -x["count"], x["title"]))
    return out


def dws_json(args, timeout=60):
    js = json.loads(platform_compat.run_dws(args + ["-f", "json"], timeout=timeout).stdout)
    return js.get("data", js)


def dws_loop():
    while True:
        try:
            d = dws_json(["todo", "+get-my-tasks"])
            todos = []
            for t in d.get("todos", []):
                if t.get("finalStatusStage") == 2:  # 2 = 已完成
                    continue
                due = t.get("dueTime")
                todos.append({"subject": t.get("subject"), "taskId": t.get("taskId"), "priority": t.get("priority"),
                              "due": datetime.fromtimestamp(due / 1000).strftime("%m-%d %H:%M") if due else "",
                              "overdue": bool(due and due / 1000 < time.time())})
            worktime.attach(todos)
            set_part("todos", todos)
            with lock:
                data["todo_groups"] = group_todos(todos)
        except Exception as ex:
            set_part("todos", data.get("todos", []), f"{ex!r}")
        try:
            d = dws_json(["calendar", "+today"])
            evs = []
            for e in d.get("events", []):
                st = e.get("start") or {}
                en = e.get("end") or {}
                evs.append({"summary": e.get("summary") or e.get("title") or "日程",
                            "start": (st.get("dateTime") if isinstance(st, dict) else st) or "",
                            "end": (en.get("dateTime") if isinstance(en, dict) else en) or "",
                            "location": (e.get("location") or {}).get("displayName", "") if isinstance(e.get("location"), dict) else (e.get("location") or "")})
            set_part("calendar", evs)
        except Exception as ex:
            set_part("calendar", data.get("calendar", []), f"{ex!r}")
        time.sleep(600)


def apply_handled_state(st, ids, done, ts=None):
    ts = ts or datetime.now().strftime("%m-%d %H:%M")
    handled = st.setdefault("handled", {})
    for mid in ids or []:
        if not mid:
            continue
        if done:
            handled[mid] = ts
        else:
            handled.pop(mid, None)
    return st


def mark_req_handled(ids):
    """自主任务结束后把对应需求标记为已处理；已标记过的保留原时间"""
    st = load_json(STATE, {"handled": {}})
    todo = [i for i in ids if i and i not in (st.get("handled") or {})]
    if todo:
        save_json(STATE, apply_handled_state(st, todo, True))
        collect_messages()


# ---------- HTTP ----------


WIDGET_DEFAULTS = {"opacity": 90, "hover_opaque": True, "pinned": True, "visible": True, "auto_collapse": 20,
                   "scale": 100, "width": 320, "list_height": 420, "all_spaces": True, "reset_pos": 0}
WIDGET_RANGES = {"opacity": (20, 100), "auto_collapse": (0, 3600), "scale": (70, 160), "width": (240, 560),
                 "list_height": (160, 900), "reset_pos": (0, 1 << 40)}
WIDGET_PLIST = os.path.expanduser("~/Library/LaunchAgents/local.dingding.widget.plist")
WIDGET_APP = os.path.join(os.path.dirname(HERE), "widget", "DingWidget.app")


def widget_settings():
    w = dict(WIDGET_DEFAULTS)
    w.update(load_json(STATE, {}).get("widget") or {})
    w["autostart"] = os.path.exists(WIDGET_PLIST)
    return w


def _listen_port() -> int:
    try:
        return int(os.environ.get("CSM_ASSISTANT_PORT") or CFG.get("port") or 8787)
    except (TypeError, ValueError):
        return 8787


def set_widget_autostart(on):
    """桌面悬浮窗已由 Electron 宿主统一替代，这里仅保留空实现以兼容旧配置请求。"""
    return None


_READY = threading.Event()      # main() 初始化期间清掉：页面和静态文件照常响应（让别的进程认出这里已有后台），接口等初始化完
_READY.set()


class BackendServer(ThreadingHTTPServer):
    # Windows 的 SO_REUSEADDR 允许两个进程同时绑同一个端口，必须关掉才能保证只有一个后台
    allow_reuse_address = os.name != "nt"


def bind_backend(port):
    """占住端口；已被占用（多半是另一个后台先起来了）返回 None。"""
    try:
        return BackendServer(("127.0.0.1", port), Handler)
    except OSError:
        return None


class Handler(BaseHTTPRequestHandler):
    def parse_request(self):
        if not super().parse_request():
            return False
        # attach 是 App 补交凭证，只写环境变量，越早越好
        if not _READY.is_set() and self.path.startswith("/api/") and not self.path.startswith("/api/host/attach") and not _READY.wait(60):
            self.send_error(503)
            return False
        return True

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        b = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _origin_ok(self):
        return _origin_matches(self)

    def _read_json_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if n <= 0 or n > MAX_BODY_BYTES:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def _projects_payload(self):
        with cfg_lock:
            return {
                "ok": True,
                "jira_base": CFG.get("jira_base") or "",
                "projects": list(CFG.get("projects") or []),
                "ignored_paths": load_ignored_paths(),
            }

    def _gm_redirect_uri(self):
        try:
            port = self.server.server_address[1]
        except Exception:
            port = int(os.environ.get("CSM_ASSISTANT_PORT") or CFG.get("port") or 8787)
        return f"http://127.0.0.1:{port}/api/gm/oauth/callback"

    def _gm_error(self, ex):
        if isinstance(ex, gm_mcp.GmAuthError):
            return self.send(401, json.dumps({"ok": False, "code": "auth_required", "msg": str(ex), "error": str(ex)}, ensure_ascii=False))
        if isinstance(ex, ValueError):
            return self.send(400, json.dumps({"ok": False, "code": "invalid_param", "msg": str(ex), "error": str(ex)}, ensure_ascii=False))
        return self.send(502, json.dumps({"ok": False, "code": getattr(ex, "code", "gm_error"), "msg": str(ex), "error": str(ex)}, ensure_ascii=False))

    def _gm_callback_html(self, ok, message):
        color = "#10b981" if ok else "#f87171"
        title = "GM 正式服授权成功" if ok else "GM 正式服授权失败"
        body_msg = _html.escape(str(message or ""))
        auto_close = "<script>setTimeout(()=>window.close(),1800)</script>" if ok else ""
        return (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            f"<title>{title}</title>"
            "<style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#0b1017;color:#e5e7eb;"
            "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:20px;}"
            ".card{background:#121a24;border:1px solid rgba(255,255,255,.12);border-radius:12px;padding:24px 28px;max-width:460px;}"
            f"h1{{margin:0 0 10px;font-size:18px;color:{color};}}p{{margin:0;color:#cbd5e1;font-size:13px;line-height:1.6;}}</style>"
            f"</head><body><div class='card'><h1>{title}</h1><p>{body_msg}</p>"
            f"<p style='margin-top:12px;color:#94a3b8'>可以关闭此页面，返回 CSM「资源审核」。</p></div>{auto_close}</body></html>"
        )

    def do_GET(self):
        parsed_req = urllib.parse.urlparse(self.path)
        path_only = parsed_req.path
        if path_only == "/api/gm/oauth/callback":
            if not _host_ok(self):
                return
            qs = urllib.parse.parse_qs(parsed_req.query)
            err = (qs.get("error_description") or qs.get("error") or [""])[0].strip()
            if err:
                return self.send(400, self._gm_callback_html(False, f"SSO 返回错误：{err}"), "text/html; charset=utf-8")
            code = (qs.get("code") or [""])[0].strip()
            state = (qs.get("state") or [""])[0].strip()
            try:
                gm_mcp.finish_oauth(code, state)
                gm_review.trigger_refresh(force_apps=True)
                return self.send(200, self._gm_callback_html(True, "已完成 GM 正式服（gm-prod）授权，正在同步你的项目和待审核资源。"), "text/html; charset=utf-8")
            except Exception as ex:
                return self.send(400, self._gm_callback_html(False, str(ex)), "text/html; charset=utf-8")
        if not self._origin_ok():
            return
        if path_only == "/api/env/status":
            prof = identity.load_profile(PROFILE)
            return self.send(200, json.dumps({
                "ok": True,
                "cli": platform_compat.detect_cli_status(),
                "dws_auth": {
                    "authenticated": bool(prof.get("dws_authenticated")),
                    "user_name": prof.get("user_name") or "",
                    "refresh_expires_at": prof.get("dws_refresh_expires_at") or "",
                },
                "jira_configured": bool(jira_token()),
                "jira_base": CFG.get("jira_base") or "",
                "jenkins": jenkins.probe_permissions(),
                "gm_prod": gm_mcp.auth_status(),
                "data_dir": DATA_DIR,
            }, ensure_ascii=False))
        if path_only == "/api/promise/detail":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            ok, res = promise_detail((qs.get("id") or [""])[0])
            return self.send(200 if ok else 404, json.dumps(res, ensure_ascii=False))
        if path_only == "/api/req/detail":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            ok, res = req_detail((qs.get("id") or [""])[0])
            return self.send(200 if ok else 404, json.dumps(res, ensure_ascii=False))
        if path_only == "/api/auto/detail":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            ok, res = task_detail((qs.get("id") or [""])[0])
            return self.send(200 if ok else 404, json.dumps(res, ensure_ascii=False))
        if path_only == "/api/workprofile":
            return self.send(200, json.dumps(workprofile_payload(), ensure_ascii=False))
        if path_only == "/api/worktime":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            res = worktime.detail((qs.get("id") or [""])[0])
            return self.send(200 if res else 404, json.dumps(res or {"msg": "找不到这张表单"}, ensure_ascii=False))
        if path_only == "/gm-review.js":
            with open(os.path.join(HERE, "gm-review.js"), "rb") as f:
                return self.send(200, f.read(), "application/javascript; charset=utf-8")
        if path_only == "/gateway.js":
            with open(os.path.join(HERE, "gateway.js"), "rb") as f:
                return self.send(200, f.read(), "application/javascript; charset=utf-8")
        if path_only == "/api/autostart":
            return self.send(200, json.dumps(autostart.status(DATA_DIR, _listen_port()), ensure_ascii=False))
        if path_only == "/api/gateway/status":
            return self.send(200, json.dumps(gateway_bridge.status(), ensure_ascii=False))
        if path_only == "/api/gateway/groups":
            return self.send(200, json.dumps(gateway_bridge.groups(), ensure_ascii=False))
        if path_only == "/api/gateway/stats":
            return self.send(200, json.dumps(gateway_bridge.stats(), ensure_ascii=False))
        if path_only == "/api/gateway/job":
            jid = (urllib.parse.parse_qs(parsed_req.query).get("id") or [""])[0].strip()
            return self.send(200, json.dumps(gateway_bridge.job_detail(jid), ensure_ascii=False))
        if path_only == "/api/gateway/messages":
            qs = urllib.parse.parse_qs(parsed_req.query)
            try:
                lim = max(1, min(300, int((qs.get("limit") or ["120"])[0])))
            except ValueError:
                lim = 120
            scope = (qs.get("cwd") or [""])[0].strip()
            return self.send(200, json.dumps(gateway_bridge.messages(lim, cwd=scope or None), ensure_ascii=False))
        if path_only == "/api/gateway/media":
            qs = urllib.parse.parse_qs(parsed_req.query)
            fp, ctype, err = gateway_bridge.get_media_file(
                filename=(qs.get("file") or [""])[0],
                media_id=(qs.get("media_id") or [""])[0],
                message_id=(qs.get("message_id") or [""])[0],
                conversation_id=(qs.get("conversation_id") or [""])[0],
            )
            if not fp:
                return self.send(404, json.dumps({"ok": False, "msg": err or "not found"}, ensure_ascii=False))
            with open(fp, "rb") as f:
                blob = f.read()  # 不能叫 data：会把 do_GET 里的全局 data 变成局部变量，/api/data 直接报 UnboundLocalError
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            self.wfile.write(blob)
            return
        if path_only == "/api/gm/status":
            return self.send(200, json.dumps(gm_review.summary(), ensure_ascii=False))
        if path_only == "/api/gm/apps":
            qs = urllib.parse.parse_qs(parsed_req.query)
            force = qs.get("refresh") == ["1"]
            inc_hidden = qs.get("include_hidden") == ["1"]
            try:
                apps = gm_review.list_apps(force_refresh=force, include_hidden=inc_hidden)
                sm = gm_review.summary()
                return self.send(200, json.dumps({
                    "ok": True,
                    "env": "prod",
                    "apps": apps,
                    "hidden_apps_count": sm.get("hidden_apps_count", 0),
                    "user_hidden_count": sm.get("user_hidden_count", 0),
                }, ensure_ascii=False))
            except Exception as ex:
                return self._gm_error(ex)
        if path_only == "/api/gm/publishes":
            qs = urllib.parse.parse_qs(parsed_req.query)
            try:
                res = gm_review.query_publishes(
                    app=(qs.get("app") or [""])[0],
                    project=(qs.get("project") or [""])[0],
                    platform=(qs.get("platform") or [""])[0],
                    status=(qs.get("status") or [None])[0],
                    code_num=(qs.get("code_num") or [None])[0],
                    applicant=(qs.get("applicant") or [""])[0],
                    approver=(qs.get("approver") or [""])[0],
                    page=(qs.get("page") or [1])[0],
                    limit=(qs.get("limit") or [20])[0],
                    live=qs.get("live") == ["1"],
                )
                return self.send(200, json.dumps(res, ensure_ascii=False))
            except Exception as ex:
                return self._gm_error(ex)
        if path_only == "/api/gm/publish":
            qs = urllib.parse.parse_qs(parsed_req.query)
            app_slug = (qs.get("app") or [""])[0].strip()
            pub_id = (qs.get("id") or [""])[0].strip()
            force = qs.get("refresh") == ["1"]
            try:
                res = gm_review.get_publish_detail(app_slug, pub_id, force=force)
                return self.send(200, json.dumps(res, ensure_ascii=False))
            except Exception as ex:
                return self._gm_error(ex)
        if path_only == "/api/gm/publish/progress":
            qs = urllib.parse.parse_qs(parsed_req.query)
            app_slug = (qs.get("app") or [""])[0].strip()
            pub_id = (qs.get("id") or [""])[0].strip()
            try:
                prog = gm_review.check_progress(app_slug, pub_id)
                return self.send(200, json.dumps({"ok": True, "env": "prod", "app": app_slug, "id": pub_id, "progress": prog}, ensure_ascii=False))
            except Exception as ex:
                return self._gm_error(ex)
        if path_only == "/api/gm/audit":
            qs = urllib.parse.parse_qs(parsed_req.query)
            lim = (qs.get("limit") or [50])[0]
            try:
                lim_i = int(lim)
            except ValueError:
                lim_i = 50
            return self.send(200, json.dumps({"ok": True, "env": "prod", "items": gm_review.list_audit(lim_i)}, ensure_ascii=False))
        if path_only == "/favorites.js":
            with open(os.path.join(HERE, "favorites.js"), "rb") as f:
                return self.send(200, f.read(), "application/javascript; charset=utf-8")
        if path_only == "/api/favorites":
            return self.send(200, json.dumps(favorites.payload(), ensure_ascii=False))
        if path_only == "/api/favorites/detail":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            ok, res = favorite_detail((qs.get("id") or [""])[0])
            return self.send(200 if ok else 404, json.dumps(res, ensure_ascii=False))
        if path_only == "/api/learning":
            return self.send(200, json.dumps(learning.payload(), ensure_ascii=False))
        if path_only == "/api/identity":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if qs.get("refresh") == ["1"]:
                repo_dirs = [r["path"] for p in (CFG.get("projects") or []) for r in (p.get("repos") or []) if isinstance(r, dict) and r.get("path")]
                prof = identity.refresh_profile(PROFILE, CFG.get("jira_base") or "", jira_token(), repo_dirs)
            else:
                prof = identity.load_profile(PROFILE)
            return self.send(200, json.dumps({"ok": True, "profile": prof}, ensure_ascii=False))
        if path_only == "/api/projects":
            return self.send(200, json.dumps(self._projects_payload(), ensure_ascii=False))
        if path_only == "/api/jira/issue":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            key = (qs.get("key") or [""])[0].strip()
            try:
                detail = jira_issue_detail(key)
                return self.send(200, json.dumps({"ok": True, "issue": detail}, ensure_ascii=False))
            except ValueError as ex:
                return self.send(400, json.dumps({"ok": False, "error": str(ex)}, ensure_ascii=False))
            except urllib.error.HTTPError as ex:
                return self.send(ex.code, json.dumps({"ok": False, "error": f"Jira 返回 {ex.code}"}, ensure_ascii=False))
            except Exception as ex:
                return self.send(500, json.dumps({"ok": False, "error": str(ex)}, ensure_ascii=False))
        if self.path.startswith("/api/widget_settings"):
            return self.send(200, json.dumps(widget_settings(), ensure_ascii=False))
        if self.path.split("?")[0] in ("/widget", "/widget.html"):
            return self.send(404, '{"error":"desktop widget retired"}')
        if self.path.split("?")[0] in ("/weekly", "/weekly.html"):
            with open(os.path.join(HERE, "weekly.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        icons = {"/icon.svg": "image/svg+xml", "/favicon.png": "image/png", "/favicon.ico": "image/png",
                 "/apple-touch-icon.png": "image/png", "/apple-touch-icon-precomposed.png": "image/png"}
        if self.path in icons:
            fn = {"/favicon.ico": "favicon.png", "/apple-touch-icon-precomposed.png": "apple-touch-icon.png"}.get(self.path, self.path[1:])
            with open(os.path.join(HERE, fn), "rb") as f:
                return self.send(200, f.read(), icons[self.path])
        if self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if path_only == "/csm-shell.js":
            with open(os.path.join(HERE, "csm-shell.js"), "rb") as f:
                return self.send(200, f.read(), "application/javascript; charset=utf-8")
        if self.path.startswith("/api/weekly"):
            pl = weekly.payload(WEEKLY_ST, my_projects())
            pl["mine"] = myweekly.payload(WEEKLY_ST, me_name())
            pl["mine"]["assistant_review"] = (learning.payload().get("review") or {}).get("text") or ""
            pl["readonly_shared"] = True
            return self.send(200, json.dumps(pl, ensure_ascii=False))
        if self.path.startswith("/api/auto/diff"):
            tid = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("id", [""])[0]
            return self.send(200, autorun.diff_text(tid) or "（没有改动）", "text/plain; charset=utf-8")
        if self.path.startswith("/api/auto/excerpt"):
            tid = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("id", [""])[0]
            t = autorun.S["tasks"].get(tid) or {}
            try:
                txt = open(t["meta"]["excerpt_path"], encoding="utf-8").read()
            except Exception:
                txt = "（没有日志摘录）"
            return self.send(200, txt, "text/plain; charset=utf-8")
        if self.path.startswith("/api/auto/rules"):
            projs = sorted(set(my_projects()) | set(rules.all_projects()))
            return self.send(200, json.dumps({p: rules.read(p) for p in projs}, ensure_ascii=False))
        if self.path.startswith("/api/feeds"):
            mp = my_projects()
            pl = feeds.payload(allowed_projects=mp)
            pl["pipeline"] = feeds.build_pipeline_summary(data.get("build_groups") or [], pl["uploads"], allowed_projects=mp, versions=buildver, stores=storever)
            return self.send(200, json.dumps(pl, ensure_ascii=False))
        if self.path.startswith("/api/media"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            mid = qs.get("id", [""])[0]
            src = qs.get("source", ["mediaId"])[0]
            label = qs.get("label", ["附件"])[0]
            if not mid:
                return self.send(400, '{"ok":false,"msg":"missing id"}')
            # 新版 dws 下载聊天图片需要消息 ID，没带时只能退回旧命令
            ok, res = media.download_item({"id": mid, "source": src, "label": label,
                                           "message_id": qs.get("message_id", [""])[0],
                                           "conversation_id": qs.get("conversation_id", [""])[0]})
            if not ok:
                return self.send(404, json.dumps({"ok": False, "msg": res}, ensure_ascii=False))
            with open(res, "rb") as f:
                return self.send(200, f.read(), media.guess_mime(res))
        if self.path.startswith("/api/release/check"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            proj = qs.get("project", [""])[0] or (my_projects()[0] if my_projects() else "")
            res = releasecheck.run_preflight(proj, repo_path_of(proj), feeds.payload(), data.get("build_groups") or [])
            return self.send(200, json.dumps(res, ensure_ascii=False))
        if self.path.startswith("/api/release/reports"):
            return self.send(200, json.dumps({"reports": releasecheck.list_reports()}, ensure_ascii=False))
        if self.path.startswith("/api/health"):
            return self.send(200, json.dumps(health.payload(), ensure_ascii=False))
        if self.path.startswith("/api/metrics"):
            st = load_json(STATE, {})
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            only_proj = qs.get("project", [""])[0].strip()
            mp = my_projects()
            allowed = [only_proj] if (only_proj and only_proj in mp) else mp
            rmap = {p: rules.read(p) for p in allowed}
            with lock:
                req_projs = {r.get("message_id"): (r.get("project") or "") for r in (data.get("requirements") or []) if r.get("message_id")}
            res = extras.compute_metrics(autorun.S, refine.verdicts, st.get("override") or {}, rmap,
                                         allowed_projects=allowed, req_projects=req_projs)
            return self.send(200, json.dumps(res, ensure_ascii=False))
        if self.path.startswith("/api/extras"):
            pl = extras.payload()
            pl["devices"] = extras.probe_devices()
            return self.send(200, json.dumps(pl, ensure_ascii=False))
        if self.path.startswith("/api/digest/preview"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            kind = qs.get("kind", ["morning"])[0]
            txt = build_digest_text(kind)
            return self.send(200, json.dumps({"kind": kind, "text": txt}, ensure_ascii=False))
        if self.path.startswith("/api/auto"):
            return self.send(200, json.dumps({**autorun.payload(), "card": cardapprove.state}, ensure_ascii=False))
        if self.path.startswith("/api/data"):
            jk_perm = jenkins.probe_permissions()
            prof_snap = identity.load_profile(PROFILE)
            with lock:
                mp = my_projects()
                mp_set = set(mp)
                keep_strict = lambda p: (p or "") in mp_set
                keep_opt = lambda p: (not p) or (p in mp_set)
                payload = dict(data)
                payload["requirements"] = [r for r in (data.get("requirements") or []) if keep_strict(r.get("project"))]
                j_raw = data.get("jira") or {}
                payload["jira"] = {
                    k: ([i for i in v if keep_strict(i.get("mapped_project"))] if isinstance(v, list) else v)
                    for k, v in j_raw.items()
                }
                payload["build_groups"] = [g for g in (data.get("build_groups") or []) if keep_strict(g.get("project"))]
                payload["repos"] = [r for r in (data.get("repos") or []) if keep_strict(r.get("project"))]
                payload["releases"] = [r for r in (data.get("releases") or []) if keep_strict(r.get("project"))]
                payload["worktime"] = worktime.payload()
                payload["favorites"] = favorites.brief()
                payload["now"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                payload["monitor_alive"] = monitor_alive()
                payload["agent_runs"] = agent.snapshot_runs()
                payload["verify_runs"] = handling.snapshot()
                apl = autorun.payload()
                today_s = datetime.now().strftime("%Y-%m-%d")
                f_tasks = [t for t in (apl.get("tasks") or []) if keep_strict(t.get("project"))]
                f_cost = 0.0
                for t in f_tasks:
                    for item in (t.get("costs") or []):
                        if isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[0])[:10] == today_s:
                            f_cost += float(item[1] or 0)
                apl["tasks"] = f_tasks
                apl["waiting"] = [w for w in (apl.get("waiting") or []) if keep_strict(w.get("project"))]
                apl["today_cost"] = round(f_cost, 3)
                f_tok = autorun.empty_tokens()
                for t in f_tasks:
                    for item in (t.get("tokens") or []):
                        if isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[0])[:10] == today_s:
                            autorun.add_tokens(f_tok, item[1])
                apl["today_tokens"] = f_tok
                task_ids = {str(t.get("id")) for t in f_tasks}
                apl["ledger_today"] = [x for x in (apl.get("ledger_today") or []) if not x.get("task") or x.get("task") == "-" or str(x.get("task")) in task_ids]
                payload["auto"] = {**apl, "card": cardapprove.state}
                p_out = promises.payload()
                p_in = promises.payload("in")
                p_out["open"] = [x for x in (p_out.get("open") or []) if keep_opt(x.get("project"))]
                p_out["closed"] = [x for x in (p_out.get("closed") or []) if keep_opt(x.get("project"))]
                p_out["overdue"] = sum(1 for x in p_out["open"] if promises.minutes_to(x["due"]) < 0)
                p_in["open"] = [x for x in (p_in.get("open") or []) if keep_opt(x.get("project"))]
                p_in["closed"] = [x for x in (p_in.get("closed") or []) if keep_opt(x.get("project"))]
                p_in["overdue"] = sum(1 for x in p_in["open"] if promises.minutes_to(x["due"]) < 0)
                payload["promises"] = p_out
                payload["desk"] = {"items": [x for x in deskwork.payload()["items"] if keep_opt(x.get("project"))]}
                payload["waits"] = p_in
                rp = reopen.payload()
                rp["items"] = [x for x in (rp.get("items") or []) if keep_strict(x.get("project"))]
                payload["reopens"] = rp
                payload["mine"] = ownership(data)
                payload["ai_status"] = refine.snapshot()[1]
                payload["hidden_projects"] = load_json(STATE, {}).get("hidden_projects", [])
                payload["my_projects"] = mp
                payload["replies"] = load_json(STATE, {}).get("replies", {})
                fpl = feeds.payload(allowed_projects=mp)
                fpl["pipeline"] = feeds.build_pipeline_summary(payload["build_groups"], fpl["uploads"], allowed_projects=mp, versions=buildver, stores=storever)
                payload["feeds"] = fpl
                payload["health"] = health.payload()
                epl = extras.payload()
                epl["reminders"] = [x for x in (epl.get("reminders") or []) if keep_opt(x.get("project"))]
                epl["device_runs"] = [x for x in (epl.get("device_runs") or []) if keep_strict(x.get("project"))]
                epl["devices"] = extras.probe_devices()
                payload["extras"] = epl
                payload["media_cache"] = media.cache_stats()
                payload["jenkins"] = jk_perm
                payload["identity"] = prof_snap
                payload["gm_review"] = gm_review.summary()
                payload["gateway"] = gateway_bridge.summary()
                return self.send(200, json.dumps(payload, ensure_ascii=False))
        self.send(404, '{"error":"not found"}')

    def do_PUT(self):
        if not self._origin_ok():
            return
        body = self._read_json_body()
        path_only = urllib.parse.urlparse(self.path).path
        if path_only.startswith("/api/projects/"):
            target_name = urllib.parse.unquote(path_only[len("/api/projects/"):]).strip()
            with cfg_lock:
                projs = CFG.setdefault("projects", [])
                idx = next((i for i, p in enumerate(projs) if p.get("name") == target_name), -1)
                if idx < 0:
                    return self.send(404, json.dumps({"ok": False, "msg": "项目不存在"}, ensure_ascii=False))
                cur = dict(projs[idx])
                if body.get("name") and str(body["name"]).strip():
                    new_name = str(body["name"]).strip()
                    if new_name != target_name and any(p.get("name", "").lower() == new_name.lower() for i2, p in enumerate(projs) if i2 != idx):
                        return self.send(409, json.dumps({"ok": False, "msg": "目标项目名称已存在"}, ensure_ascii=False))
                    cur["name"] = new_name
                if "jira" in body:
                    cur["jira"] = str(body.get("jira") or "").strip()
                if "gm_app" in body:
                    cur["gm_app"] = str(body.get("gm_app") or "").strip()
                if "aliases" in body and isinstance(body.get("aliases"), list):
                    cur["aliases"] = [str(a).strip() for a in body["aliases"] if str(a).strip()]
                if "enabled" in body:
                    cur["enabled"] = bool(body.get("enabled"))
                if "repos" in body and isinstance(body.get("repos"), list):
                    cur["repos"] = [repo_policy.normalize_repo(r) for r in body["repos"] if r]
                projs[idx] = cur
                save_projects_cfg()
            return self.send(200, json.dumps(self._projects_payload(), ensure_ascii=False))
        self.send(404, '{"error":"not found"}')

    def do_DELETE(self):
        if not self._origin_ok():
            return
        path_only = urllib.parse.urlparse(self.path).path
        if path_only.startswith("/api/projects/"):
            target_name = urllib.parse.unquote(path_only[len("/api/projects/"):]).strip()
            projs = CFG.get("projects") or []
            next_projs = [p for p in projs if p.get("name") != target_name]
            if len(next_projs) == len(projs):
                return self.send(404, json.dumps({"ok": False, "msg": "项目不存在"}, ensure_ascii=False))
            CFG["projects"] = next_projs
            save_projects_cfg()
            return self.send(200, json.dumps(self._projects_payload(), ensure_ascii=False))
        self.send(404, '{"error":"not found"}')

    def do_POST(self):
        # 只接受本机页面的请求
        if not self._origin_ok():
            return
        body = self._read_json_body()
        path_only = urllib.parse.urlparse(self.path).path
        if path_only == "/api/learning":
            act = body.get("action")
            if act in ("disable_rule", "enable_rule"):
                ok = learning.set_rule(str(body.get("sig") or ""), act == "disable_rule")
                return self.send(200 if ok else 400, json.dumps({"ok": ok, **learning.payload()}, ensure_ascii=False))
            if act == "refresh":
                refine.learn(force=True)
                return self.send(200, json.dumps({"ok": True, **learning.payload()}, ensure_ascii=False))
            return self.send(400, '{"ok":false,"msg":"未知操作"}')
        if path_only == "/api/autostart":
            want = bool((body or {}).get("enabled"))
            res = autostart.enable(DATA_DIR, _listen_port()) if want else autostart.disable(DATA_DIR, _listen_port())
            return self.send(200, json.dumps(res, ensure_ascii=False))
        if path_only == "/api/host/attach":
            # CSM App 复用开机自启拉起的后台时，补交 safeStorage 解密后的凭证 / 通知地址（白名单、只写不读、需本机密钥）
            key = autostart.read_host_key(DATA_DIR)
            got = (self.headers.get("X-CSM-Host-Key") or "").strip()
            if not key or not got or not hmac.compare_digest(key, got):
                return self.send(403, '{"ok":false,"msg":"forbidden"}')
            changed = autostart.apply_attach((body or {}).get("env") or {})
            return self.send(200, json.dumps({"ok": True, "changed": changed}, ensure_ascii=False))
        if path_only == "/api/gateway/config":
            return self.send(200, json.dumps(gateway_bridge.save_config(body or {}), ensure_ascii=False))
        if path_only == "/api/gateway/toggle":
            return self.send(200, json.dumps(gateway_bridge.toggle(bool((body or {}).get("enabled"))), ensure_ascii=False))
        if path_only == "/api/gateway/test-webhook":
            return self.send(200, json.dumps(gateway_bridge.test_webhook(), ensure_ascii=False))
        if path_only == "/api/gateway/send":
            b = body or {}
            return self.send(200, json.dumps(gateway_bridge.send_message(str(b.get("title") or ""), str(b.get("markdown") or "")), ensure_ascii=False))
        if path_only == "/api/gateway/reset-session":
            return self.send(200, json.dumps(gateway_bridge.reset_session(), ensure_ascii=False))
        if path_only == "/api/gateway/stop-task":
            return self.send(200, json.dumps(gateway_bridge.stop_task(str((body or {}).get("task_id") or "")), ensure_ascii=False))
        if path_only == "/api/gateway/chat":
            b = body or {}
            return self.send(200, json.dumps(gateway_bridge.chat(
                str(b.get("text") or ""),
                sync_to_group=bool(b.get("sync_to_group", True)),
                quoted_tag=str(b.get("quoted_tag") or ""),
                image_files=list(b.get("image_files") or []),
                target_cwd=str(b.get("target_cwd") or ""),
            ), ensure_ascii=False))
        if path_only == "/api/gateway/session-action":
            b = body or {}
            return self.send(200, json.dumps(gateway_bridge.session_action(str(b.get("action") or ""), str(b.get("key") or "")), ensure_ascii=False))
        if path_only == "/api/gateway/upload-image":
            b = body or {}
            return self.send(200, json.dumps(gateway_bridge.upload_image(
                str(b.get("data_base64") or ""),
                filename=str(b.get("filename") or ""),
            ), ensure_ascii=False))
        if path_only == "/api/gateway/demand":
            return self.send(200, json.dumps(gateway_demand((body or {}).get("ids") or []), ensure_ascii=False))
        if path_only == "/api/gateway/approval":
            b = body or {}
            return self.send(200, json.dumps(gateway_bridge.decide_approval(str(b.get("id") or ""), bool(b.get("allow"))), ensure_ascii=False))
        if path_only == "/api/gateway/clear-messages":
            return self.send(200, json.dumps(gateway_bridge.clear_messages(), ensure_ascii=False))
        if path_only == "/api/gm/oauth/start":
            try:
                res = gm_mcp.start_oauth(self._gm_redirect_uri())
                return self.send(200, json.dumps(res, ensure_ascii=False))
            except Exception as ex:
                return self._gm_error(ex)
        if path_only == "/api/gm/oauth/logout":
            gm_mcp.clear_auth()
            gm_review.clear_cache()
            return self.send(200, json.dumps({"ok": True, **gm_review.summary()}, ensure_ascii=False))
        if path_only == "/api/gm/apps/map":
            project_name = str(body.get("project") or "").strip()
            gm_app = str(body.get("gm_app") or "").strip()
            if not project_name:
                return self.send(400, json.dumps({"ok": False, "msg": "project 不能为空"}, ensure_ascii=False))
            with cfg_lock:
                projs = CFG.setdefault("projects", [])
                target = next((p for p in projs if p.get("name") == project_name), None)
                if not target:
                    return self.send(404, json.dumps({"ok": False, "msg": "项目不存在"}, ensure_ascii=False))
                if gm_app:
                    for p in projs:
                        if p is not target and str(p.get("gm_app") or "").strip().lower() == gm_app.lower():
                            p["gm_app"] = ""
                target["gm_app"] = gm_app
                save_projects_cfg()
            return self.send(200, json.dumps({"ok": True, "apps": gm_review.list_apps(force_refresh=False)}, ensure_ascii=False))
        if path_only == "/api/gm/apps/hide":
            try:
                res = gm_review.set_app_hidden(body.get("app") or "", bool(body.get("hidden", True)))
                return self.send(200, json.dumps({**res, "apps": gm_review.list_apps(force_refresh=False, include_hidden=True)}, ensure_ascii=False))
            except Exception as ex:
                return self._gm_error(ex)
        if path_only == "/api/gm/apps/label":
            try:
                res = gm_review.set_app_label(body.get("app") or "", body.get("label") or "")
                return self.send(200, json.dumps({**res, "apps": gm_review.list_apps(force_refresh=False, include_hidden=True)}, ensure_ascii=False))
            except Exception as ex:
                return self._gm_error(ex)
        if path_only == "/api/gm/refresh":
            return self.send(200, json.dumps(gm_review.trigger_refresh(force_apps=bool(body.get("force_apps"))), ensure_ascii=False))
        if path_only == "/api/gm/publish/preview":
            try:
                res = gm_review.preview_action(
                    body.get("app") or "",
                    body.get("id") or "",
                    body.get("action") or "",
                    remark=body.get("remark") or "",
                )
                return self.send(200, json.dumps(res, ensure_ascii=False))
            except Exception as ex:
                return self._gm_error(ex)
        if path_only == "/api/gm/publish/apply":
            try:
                res = gm_review.apply_plan(body.get("plan_id") or "", confirm=bool(body.get("confirm") is True))
                return self.send(200 if res.get("ok") else 400, json.dumps(res, ensure_ascii=False))
            except Exception as ex:
                return self._gm_error(ex)
        if path_only == "/api/favorites":
            ok, msg = favorites.act(body)
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if path_only == "/api/worktime":
            ok, msg = worktime.api(body)
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if path_only == "/api/workprofile":
            ok, msg = workprofile_action(body)
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg, **workprofile_payload()},
                                                            ensure_ascii=False))
        if path_only == "/api/identity":
            prof = identity.load_profile(PROFILE)
            if body.get("clear") == "dws":
                for k in ("user_name", "user_id", "corp_id", "corp_name", "title", "dept_name", "dws_refresh_expires_at"):
                    prof[k] = ""
                prof["dws_authenticated"] = False
            elif body.get("clear") == "jira":
                for k in ("jira_username", "jira_display_name", "jira_email"):
                    prof[k] = ""
                global _me_jira
                _me_jira = {"names": set(), "at": 0}
            if "aliases" in body and isinstance(body["aliases"], list):
                prof["aliases"] = [str(a).strip() for a in body["aliases"] if str(a).strip()]
            if body.get("refresh"):
                repo_dirs = [r["path"] for p in (CFG.get("projects") or []) for r in (p.get("repos") or []) if isinstance(r, dict) and r.get("path")]
                identity.save_profile(PROFILE, prof)
                prof = identity.refresh_profile(PROFILE, CFG.get("jira_base") or "", jira_token(), repo_dirs)
            else:
                prof = identity.save_profile(PROFILE, prof)
            global ME_NAME
            ME_NAME = ""
            return self.send(200, json.dumps({"ok": True, "profile": prof}, ensure_ascii=False))
        if path_only == "/api/jira/verify":
            configured_base = str(CFG.get("jira_base") or "").strip()
            base = str(body.get("jira_base") or configured_base).strip()
            parsed_base = urllib.parse.urlparse(base)
            if parsed_base.scheme not in ("http", "https") or not parsed_base.netloc:
                return self.send(400, json.dumps({"ok": False, "error": "Jira 地址必须以 http:// 或 https:// 开头"}, ensure_ascii=False))
            tok = str(body.get("token") or "").strip()
            if not tok:
                cfg_parsed = urllib.parse.urlparse(configured_base)
                if parsed_base.scheme == cfg_parsed.scheme and parsed_base.netloc == cfg_parsed.netloc:
                    tok = jira_token()
                else:
                    return self.send(400, json.dumps({"ok": False, "error": "更换 Jira 地址时必须显式提供 Token"}, ensure_ascii=False))
            res = identity.detect_jira_identity(base, tok)
            if res.get("ok"):
                prof = identity.load_profile(PROFILE)
                prof["jira_username"] = res["name"]
                prof["jira_display_name"] = res["display_name"]
                prof["jira_email"] = res["email"]
                identity.save_profile(PROFILE, prof)
            return self.send(200 if res.get("ok") else 400, json.dumps(res, ensure_ascii=False))
        if path_only == "/api/projects":
            name = str(body.get("name") or "").strip()
            if not name:
                return self.send(400, json.dumps({"ok": False, "msg": "项目名称不能为空"}, ensure_ascii=False))
            projs = CFG.setdefault("projects", [])
            if any(p.get("name", "").lower() == name.lower() for p in projs):
                return self.send(409, json.dumps({"ok": False, "msg": "项目名称已存在"}, ensure_ascii=False))
            repos = [repo_policy.normalize_repo(r) for r in (body.get("repos") or []) if r]
            aliases = [str(a).strip() for a in (body.get("aliases") or [name.lower()]) if str(a).strip()]
            projs.append({
                "name": name,
                "jira": str(body.get("jira") or "").strip(),
                "aliases": aliases,
                "enabled": True,
                "repos": repos,
            })
            save_projects_cfg()
            return self.send(200, json.dumps(self._projects_payload(), ensure_ascii=False))
        if path_only == "/api/projects/discover/roots":
            csm_dirs = body.get("csm_project_dirs") or []
            return self.send(200, json.dumps({
                "ok": True,
                "roots": discovery.candidate_roots(csm_dirs),
            }, ensure_ascii=False))
        if path_only == "/api/projects/discover/scan":
            roots = body.get("roots") or [r["path"] for r in discovery.candidate_roots(body.get("csm_project_dirs") or [])]
            existing_paths = [
                r["path"]
                for p in (CFG.get("projects") or [])
                for r in (p.get("repos") or [])
                if isinstance(r, dict) and r.get("path")
            ]
            groups = discovery.scan_projects(
                roots,
                template_projects=DEFAULT_CONFIG.get("projects") or [],
                ignored_paths=load_ignored_paths(),
                existing_paths=existing_paths,
            )
            if body.get("use_ai", True):
                ai_res = discovery.classify_with_ai(groups, DEFAULT_CONFIG.get("projects") or [])
            else:
                ai_res = {"groups": groups, "inferred_profile": discovery._infer_work_profile(groups), "used_ai": False}
            return self.send(200, json.dumps({
                "ok": True,
                "groups": ai_res["groups"],
                "inferred_profile": ai_res["inferred_profile"],
                "used_ai": ai_res["used_ai"],
                "jenkins": jenkins.probe_permissions(),
            }, ensure_ascii=False))
        if path_only == "/api/projects/autolink":
            roots = body.get("roots") or [r["path"] for r in discovery.candidate_roots(body.get("csm_project_dirs") or [])]
            roots = list(dict.fromkeys(list(roots) + [r for r in (CFG.get("repo_roots") or []) if r]))
            with cfg_lock:
                res = discovery.autolink_projects(
                    CFG.get("projects") or [],
                    roots,
                    template_projects=DEFAULT_CONFIG.get("projects") or [],
                    ignored_paths=load_ignored_paths(),
                    use_ai=bool(body.get("use_ai", True)),
                )
                if res["linked"]:
                    CFG["projects"] = res["projects"]
                    save_projects_cfg()
            out = self._projects_payload()
            out["linked"] = res["linked"]
            out["unmatched"] = res["unmatched"]
            out["used_ai"] = res["used_ai"]
            return self.send(200, json.dumps(out, ensure_ascii=False))
        if path_only == "/api/projects/discover/apply":
            ignored = load_ignored_paths()
            if isinstance(body.get("ignored_paths"), list):
                ignored = save_ignored_paths(ignored + body["ignored_paths"])
            selected = body.get("selected") or []
            if selected:
                CFG["projects"] = discovery.merge_discovered_projects(CFG.get("projects") or [], selected, ignored)
                save_projects_cfg()
            if body.get("inferred_profile"):
                prof = identity.load_profile(PROFILE)
                prof["inferred_profile"] = str(body["inferred_profile"])
                identity.save_profile(PROFILE, prof)
            return self.send(200, json.dumps(self._projects_payload(), ensure_ascii=False))
        if self.path == "/api/handled":
            st = load_json(STATE, {"handled": {}})
            ids = body.get("ids") or ([body.get("id")] if body.get("id") else [])
            apply_handled_state(st, ids, bool(body.get("done")))
            save_json(STATE, st)
            collect_messages()
            return self.send(200, '{"ok":true}')
        if self.path == "/api/agent":
            ok, msg = start_agent(body.get("ids") or [])
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/extra_projects":
            st = load_json(STATE, {"handled": {}})
            name = str(body.get("name") or "").strip()
            if name:
                extra = st.setdefault("extra_projects", [])
                if name not in extra and name not in [p["name"] for p in CFG["projects"]]:
                    extra.append(name)
                if name in st.get("hidden_projects", []):
                    st["hidden_projects"].remove(name)
                save_json(STATE, st)
            return self.send(200, '{"ok":true}')
        if self.path == "/api/weekly/summarize":
            ok, msg = weekly.summarize(WEEKLY_CFG, WEEKLY_ST, body.get("id"), my_projects(), bool(body.get("publish")))
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/my_weekly/draft":
            ok, msg = myweekly.draft(WEEKLY_ST, body.get("id"), me_name(), snapshot(), jira_search,
                                     discover_repos() if not data.get("repos") else None, my_projects(), project_of)
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/my_weekly/save":
            myweekly.save_edit(WEEKLY_ST, body.get("id"), body.get("fields") or {})
            return self.send(200, '{"ok":true}')
        if self.path == "/api/my_weekly/submit":
            ok, msg = myweekly.submit(WEEKLY_CFG, WEEKLY_ST, body.get("id"), me_name(), body.get("fields") or {})
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/weekly/publish":
            threading.Thread(target=weekly.do_publish, args=(WEEKLY_CFG, WEEKLY_ST, body.get("id")), daemon=True).start()
            return self.send(200, '{"ok":true}')
        if self.path == "/api/weekly/refresh":
            weekly.refresh(WEEKLY_CFG)
            return self.send(200, '{"ok":true}')
        if self.path == "/api/widget_settings":
            st = load_json(STATE, {"handled": {}})
            w = dict(WIDGET_DEFAULTS)
            w.update(st.get("widget") or {})
            for k, v in body.items():
                if k in WIDGET_RANGES:
                    lo, hi = WIDGET_RANGES[k]
                    w[k] = max(lo, min(hi, int(v)))
                elif k in ("hover_opaque", "pinned", "visible", "all_spaces"):
                    w[k] = bool(v)
                elif k == "autostart":
                    set_widget_autostart(bool(v))
            w.pop("autostart", None)
            st["widget"] = w
            save_json(STATE, st)
            return self.send(200, json.dumps(widget_settings(), ensure_ascii=False))
        if self.path == "/api/hidden_projects":
            st = load_json(STATE, {"handled": {}})
            st["hidden_projects"] = sorted({str(x) for x in body.get("projects") or [] if str(x).strip()})
            save_json(STATE, st)
            return self.send(200, '{"ok":true}')
        if self.path == "/api/req_override":
            st = load_json(STATE, {"handled": {}})
            ov = st.setdefault("override", {})
            if body.get("value") is None:
                ov.pop(body.get("id"), None)
            else:
                ov[body.get("id")] = bool(body.get("value"))
            save_json(STATE, st)
            refine.workprofile.invalidate()
            threading.Thread(target=refine.learn, args=(True,), daemon=True).start()  # 纠正立即进先例库与规则
            collect_messages()
            return self.send(200, '{"ok":true}')
        if self.path == "/api/req_handle":
            ok, msg = set_req_handle(str(body.get("id") or ""), body.get("value"))
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/msg/open":
            ok, msg = open_message(str(body.get("id") or ""))
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/req_verify":
            ok, msg = start_verify(body.get("ids") or [])
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path in ("/api/reply/prepare", "/api/reply/draft", "/api/reply/send"):
            ok, res = reply_api(self.path.rsplit("/", 1)[1], body)
            return self.send(200 if ok else 400, json.dumps(res, ensure_ascii=False))
        if self.path == "/api/agent/open":
            ok = agent.open_in_terminal(body.get("id"))
            return self.send(200 if ok else 400, json.dumps({"ok": ok}))
        if self.path == "/api/agent/jira":
            ok, msg = handle_jira(body.get("key") or "")
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path.startswith("/api/auto/"):
            try:
                ok, res = auto_api(self.path.rsplit("/", 1)[1], body)
            except Exception as ex:      # 别让异常把连接直接断掉：前端会毫无反应
                autorun.ledger("-", "auto_api_error", False, f"{self.path}：{ex!r}"[:300])
                ok, res = False, {"ok": False, "msg": f"后台出错：{ex}"}
            return self.send(200 if ok else 400, json.dumps(res, ensure_ascii=False))
        if self.path.startswith("/api/promise/"):
            ok, res = promise_api(self.path.rsplit("/", 1)[1], body)
            return self.send(200 if ok else 400, json.dumps(res, ensure_ascii=False))
        if self.path == "/api/agent/desk_finish":
            ok, msg = deskwork.finish(body.get("id") or "", bool(body.get("done")))
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/agent/handle":
            ok, msg = handle_agent(body.get("ids") or [])
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/release/doc":
            proj = body.get("project") or (my_projects()[0] if my_projects() else "")
            pf = releasecheck.run_preflight(proj, repo_path_of(proj), feeds.payload(), data.get("build_groups") or [])
            todos = []
            for grp in (data.get("releases") or []):
                if grp.get("project") == proj:
                    todos = [it.get("clean_text") or it.get("text") or "" for it in (grp.get("action_items") or [])]
            doc = releasecheck.generate_release_doc(pf, todos)
            return self.send(200, json.dumps({"ok": True, "preflight": pf, **doc}, ensure_ascii=False))
        if self.path == "/api/release/notes_check":
            res = releasecheck.check_review_notes(body.get("text") or "", body.get("project") or "", CFG.get("projects") or [])
            return self.send(200, json.dumps({"ok": True, **res}, ensure_ascii=False))
        if self.path == "/api/health/check":
            res = health.run_checks(monitor_alive, cardapprove.state, CFG["jira_base"], jira_token, CFG.get("repo_roots") or [], None)
            return self.send(200, json.dumps({"ok": True, **res}, ensure_ascii=False))
        if self.path == "/api/health/cleanup":
            res = health.cleanup_caches(dry_run=bool(body.get("dry_run")))
            return self.send(200, json.dumps({"ok": True, **res}, ensure_ascii=False))
        if self.path == "/api/reminders/add":
            ok, res = extras.add_reminder(
                body.get("title") or "", body.get("kind") or "time", body.get("project") or "",
                body.get("due_at") or "", body.get("event_type") or "", body.get("match") or "", body.get("hours") or 0)
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "item" if ok else "msg": res}, ensure_ascii=False))
        if self.path in ("/api/reminders/done", "/api/reminders/delete"):
            ok, msg = extras.delete_or_done_reminder(body.get("id") or "", self.path.rsplit("/", 1)[1])
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/digest/config":
            cfg = extras.save_digest_cfg(body)
            return self.send(200, json.dumps({"ok": True, "digest_cfg": cfg}, ensure_ascii=False))
        if self.path == "/api/digest/send":
            kind = body.get("kind") or "morning"
            txt = build_digest_text(kind)
            ok, msg = extras.send_digest_to_self(txt, "晨报" if kind == "morning" else "收工日报")
            return self.send(200, json.dumps({"ok": ok, "msg": msg, "text": txt}, ensure_ascii=False))
        if self.path == "/api/minutes/sync":
            ok, msg = extras.sync_minutes()
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg, **extras.payload()}, ensure_ascii=False))
        if self.path == "/api/minutes/act":
            ok, msg = extras.act_minute_item(body.get("id") or "", body.get("status") or "done")
            return self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if self.path == "/api/device_qa/run":
            proj = body.get("project") or (my_projects()[0] if my_projects() else "")
            entry = extras.record_device_run(proj, repo_path_of(proj), body.get("note") or "手动发起冒烟")
            return self.send(200, json.dumps({"ok": True, "entry": entry}, ensure_ascii=False))
        self.send(404, '{"error":"not found"}')


def _save_feedback_images(tid, images):
    """打回时附带的截图（dataURL）存进 media_cache（自主任务已授权读取该目录），返回路径列表"""
    import base64
    d = os.path.join(autorun.DATA_DIR, "media_cache")
    os.makedirs(d, exist_ok=True)
    out = []
    for i, u in enumerate(images[:6]):
        m = re.match(r"data:image/(png|jpe?g|gif|webp);base64,(.+)", str(u), re.S)
        if not m:
            continue
        p = os.path.join(d, f"feedback-{re.sub(r'[^A-Za-z0-9_-]', '', str(tid))}-{int(time.time())}-{i}.{m.group(1).replace('jpeg', 'jpg')}")
        try:
            with open(p, "wb") as fh:
                fh.write(base64.b64decode(m.group(2)))
            out.append(p)
        except Exception:
            pass
    return out


def send_nudge(it, text, key):
    """引用原消息催办；群里 @ 对方。返回 (ok, 回执状态, 详情)。回执 unknown 不重发"""
    args = ["chat", "+messages-reply", "--message-id", it["mid"], "--content", text, "--wait-delivery",
            "--idempotency-key", key, "-f", "json"]
    odid = it.get("who_odid") or promises.odid_of(it["to"], it.get("conv"))
    if it.get("kind") != "all-direct" and odid:
        args += ["--at-open-dingtalk-ids", odid]      # dws 自动补齐 @ 占位符
    try:
        p = platform_compat.run_dws(args, timeout=90)
    except subprocess.TimeoutExpired:
        return False, "unknown", "超时"
    out = (p.stdout or "") + (p.stderr or "")
    try:
        js = json.loads(p.stdout or "{}")
    except ValueError:
        js = {}
    def find(o):
        if isinstance(o, dict):
            if "deliveryStatus" in o:
                return str(o["deliveryStatus"])
            return next((r for r in map(find, o.values()) if r), "")
        if isinstance(o, list):
            return next((r for r in map(find, o) if r), "")
        return ""
    ds = find(js).lower()
    if p.returncode != 0 or js.get("error"):
        state = "unknown" if "unknown" in ds else "failed"
    else:
        state = "unknown" if (not ds or "unknown" in ds) else ("failed" if "fail" in ds else "sent")
    return state == "sent", state, out[-400:]


_me_jira = {}


def me_jira():
    """我在 Jira 上的显示名（判断哪些评论是我写的）"""
    if not _me_jira:
        try:
            js = autorun.jira_call("GET", "/rest/api/2/myself")
            _me_jira["names"] = {js.get("displayName") or "", me_name()}
        except Exception:
            return {me_name()}
    return _me_jira["names"]


def message_context(conv, mid, when, sender, text, quoted=""):
    """某条消息所在会话的对话（往前 24 小时到现在，按时间排好），返回 (消息列表, 这条消息的下标)"""
    when = when[:19]
    since = (datetime.strptime(when, "%Y-%m-%d %H:%M:%S") - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    msgs, seen = [], set()
    for m in chat_transcript(conv, since, 10 ** 6)[0] if conv else []:
        if m["message_id"] not in seen:
            seen.add(m["message_id"])
            msgs.append(m)
    msgs.sort(key=lambda m: m["when"])
    idx = next((n for n, m in enumerate(msgs) if m["message_id"] == mid), None)
    if idx is None:          # 原消息已被日志轮换掉：用当时存下的正文补上
        idx = sum(1 for m in msgs if m["when"] < when)
        msgs.insert(idx, {"when": when, "sender": sender, "message_id": mid,
                          "content": clean_req_content(text) + (f"\n[引用] {quoted}" if quoted else ""),
                          "attachments": media.extract_media(text)})
    return msgs, idx


def talk_rows(msgs, cur):
    """对话整理成前端展示用：正文和引用拆开，标出当前这条"""
    out = []
    for m in msgs:
        main, _, q = m["content"].partition("[引用]")
        out.append({**m, "content": main.strip(), "quoted": q.strip(), "current": m is cur})
    return out


def promise_detail(pid, before=8, after=30):
    """承诺 / 等待事项的详情：原消息、同会话前后的对话、附件、催办记录"""
    with promises.lock:
        src = promises.S["items"].get(pid)
        if not src:
            return False, {"ok": False, "msg": "找不到这条事项，可能已被清理"}
        # 只挑展示要用的字段：card 里有审批卡片的 nonce，不能带出去
        it = {k: src.get(k) for k in ("id", "dir", "type", "mid", "conv", "chat", "kind", "to", "what", "when", "due", "status",
                                      "evidence", "created", "closed", "closed_by", "project", "task", "reminds", "last_remind")}
        it["nudges"] = [dict(n) for n in src.get("nudges") or []]
        text, quoted = src.get("text") or "", src.get("quoted") or ""
    if not it["conv"]:       # 手动记的，没有对应的钉钉消息
        return True, {"ok": True, "item": it, "messages": [], "omitted": 0, "source_text": text if text != it["what"] else ""}

    msgs, idx = message_context(it["conv"], it["mid"], it["when"], it["to"] if it["type"] == "their" else me_name(), text, quoted)
    pre, cur, post = msgs[max(0, idx - before):idx], msgs[idx], msgs[idx + 1:]
    omitted = max(0, len(post) - after)      # 等得越久越关心最近说了什么，所以略去的是中间靠前的
    return True, {"ok": True, "item": it, "messages": talk_rows(pre + [cur] + post[omitted:], cur), "omitted": omitted}


def favorite_detail(fid, before=8, after=12):
    """收藏的详情：来源消息和当时的前后对话。消息日志已清理的，用收藏时存下的正文补上"""
    it = favorites.get(fid)
    if not it:
        return False, {"ok": False, "msg": "找不到这条收藏"}
    src = it["source"]
    if not src.get("conversation_id"):
        return True, {"ok": True, "item": it, "messages": [], "omitted": 0, "later": 0}
    msgs, idx = message_context(src["conversation_id"], src["message_ids"][0], src["when"], src["sender"], it["snapshot"])
    post = msgs[idx + 1:]
    rows = talk_rows(msgs[max(0, idx - before):idx + 1] + post[:after], msgs[idx])
    for m in rows:           # 文档卡片的正文是一长串带参数的链接，整理成能读的
        m["content"] = re.sub(r"\[图片\]\s*", "", favorites.plain(m["content"], 5000)).strip()
    return True, {"ok": True, "item": it, "messages": rows, "omitted": 0, "later": max(0, len(post) - after)}


def open_message(mid):
    """在钉钉里定位到一条消息：前端只给消息 id，会话由后端从需求或消息记录里查，不接受外部传入的地址"""
    with lock:
        r = next((x for x in data.get("requirements") or [] if x.get("message_id") == mid), None) if mid else None
        conv = (r or {}).get("conversation_id")
    conv = conv or ((favorites.find_event(mid) or {}).get("conversation_id") if mid else None)
    if not conv:
        return False, "找不到这条消息，可能已超出保留时间"
    return favorites.open_message(conv, mid)


def req_detail(mid, before=12, after=20):
    """钉钉消息的详情：完整原文、同会话紧挨着的前后对话、附件、AI 的判断。用来看懂一句没头没尾的话到底在说什么"""
    with lock:
        r = next((x for x in data.get("requirements") or [] if x.get("message_id") == mid), None)
        if not r:
            return False, {"ok": False, "msg": "找不到这条消息，可能已超出保留时间"}
        it = {k: r.get(k) for k in ("message_id", "conversation_id", "kind", "chat", "sender", "when", "project", "reason",
                                    "handled", "show", "ask", "override", "ai")}
        text, quoted = r.get("content") or "", r.get("quoted") or r.get("quoted_content") or ""
    msgs, idx = message_context(it["conversation_id"], mid, it["when"], it["sender"], text, quoted)
    cur, post = msgs[idx], msgs[idx + 1:]
    return True, {"ok": True, "item": it, "messages": talk_rows(msgs[max(0, idx - before):idx + 1] + post[:after], cur),
                  "omitted": 0, "later": max(0, len(post) - after)}


def task_detail(tid, before=12, after=20):
    """待确认开工的任务详情：钉钉需求给出全部原消息、前后对话和 AI 的归纳；各来源都带上会交给 Claude 的完整说明"""
    with autorun.lock:
        t = autorun.S["tasks"].get(tid)
        if not t:
            return False, {"ok": False, "msg": "找不到这个任务，可能已被清理"}
        # 只挑展示要用的字段：start_card 里有审批卡片的 nonce，不能带出去
        it = {k: t.get(k) for k in ("id", "source", "ref", "title", "project", "repo", "status", "created", "context")}
        mids = [t["ref"]] + list((t.get("meta") or {}).get("ids") or []) if t["source"] == "req" else []
    res = {"ok": True, "item": it, "messages": [], "omitted": 0, "later": 0}
    with lock:
        rs = sorted((dict(r) for r in data.get("requirements") or [] if r.get("message_id") in mids), key=lambda r: r.get("when") or "")
    if not rs:           # 不是钉钉需求，或原消息已超出保留时间
        return True, res
    first = rs[0]
    lead = next((r for r in rs if r["message_id"] == it["ref"]), rs[-1])
    a = lead.get("ai") or {}
    a = {**a, **(a.get("merged") or {})}
    it.update({k: first.get(k) for k in ("chat", "kind", "sender", "when", "conversation_id")},
              ai={k: a.get(k) for k in ("summary", "todo", "priority", "due")})
    msgs, idx = message_context(first.get("conversation_id"), first["message_id"], first.get("when") or "", first.get("sender"),
                                first.get("content") or "", first.get("quoted") or first.get("quoted_content") or "")
    end = max(n for n, m in enumerate(msgs) if m["message_id"] in mids)
    rows = talk_rows(msgs[max(0, idx - before):end + 1 + after], None)
    for m in rows:
        m["current"] = m["message_id"] in mids      # 同一需求常由好几条消息组成，都标出来
    res.update(messages=rows, later=max(0, len(msgs) - end - 1 - after))
    return True, res


def promise_api(op, body):
    pid = body.get("id") or ""
    if op == "compose":  # 一段描述 → AI 拆成事项，只返回给前端核对，不入库
        ok, res = promises.compose(str(body.get("text") or ""), "in" if body.get("dir") == "in" else "out", my_projects())
        return ok, {"ok": ok, "items": res} if ok else {"ok": ok, "msg": res}
    if op == "add":
        rows = body.get("items")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            return False, {"ok": False, "msg": "没有要添加的事项"}
        known = my_projects()
        ok, msg = promises.add_many([{**r, "project": r.get("project") if r.get("project") in known else None} for r in rows],
                                    str(body.get("text") or ""))
        return ok, {"ok": ok, "msg": msg}
    if op == "nudge":
        ok, msg = promises.nudge(pid, str(body.get("text") or "").strip() or None)
        return ok, {"ok": ok, "msg": msg}
    if op == "ai":       # 交给 AI 自主执行：带上当时的对话
        it = promises.S["items"].get(pid)
        if not it or not it.get("project"):
            return False, {"ok": False, "msg": "这条承诺识别不出项目，请用「手动派活」"}
        pre, post = promises.context_of({"when": it["when"], "conversation_id": it["conv"]}) if it.get("conv") else ([], [])
        prompt = (f"我在钉钉「{it['chat']}」答应了 {it['to']}：{it['what']}。\n我当时说：{it['text']}\n"
                  + (f"对方的原话：{it['quoted']}\n" if it.get("quoted") else "")
                  + "前后的对话：\n" + promises.fmt_msgs(pre + post) + "\n\n请在项目里完成这件事；做不了或信息不够就在 questions 里说明。")
        ok, res = auto_api("start_manual", {"project": it["project"], "title": f"兑现承诺：{it['what']}（{it['to']}）", "prompt": prompt})
        if ok:
            with promises.lock:
                it["task"] = res.get("id")
                promises.save()
        return ok, res
    ok, msg = promises.act(pid, op, body.get("minutes"))
    return ok, {"ok": ok, "msg": msg}


def repos_of(project):
    for p in CFG.get("projects") or []:
        if project and p.get("name") == project:
            return [repo_policy.normalize_repo(r) for r in (p.get("repos") or []) if r]
    return []


def auth_repos():
    """所有项目关联的仓库（任务授权页要列出哪些仓库限制了自动合并）"""
    return [{**r, "project": p.get("name") or ""} for p in CFG.get("projects") or [] for r in repos_of(p.get("name"))]


def repo_path_of(project):
    proj_repos = repos_of(project)
    if proj_repos and proj_repos[0].get("path") and os.path.isdir(proj_repos[0]["path"]):
        return proj_repos[0]["path"]
    for r in data.get("repos", []):
        if project and r.get("project") == project:
            return r["path"]
    if project:
        for root in (CFG.get("repo_roots") or []):
            cand = os.path.join(root, project)
            if os.path.isdir(cand):
                return cand
        # 项目没手动配仓库时，用工作画像扫到的本机仓库（同名优先），免得「自主」直接报找不到代码仓
        try:
            cands = refine.repos_by_project().get(project) or []
        except Exception:
            cands = []
        cands.sort(key=lambda d: (os.path.basename(d).lower() != project.lower(), len(d)))
        if cands:
            return cands[0]
    return ""


def jira_mapping_sig():
    """项目与 Jira 工单的对应关系（名称、Jira Key、别名）；它变了，已拉到的工单要重新归属"""
    return sorted((str(p.get("name") or ""), str(p.get("jira") or "").upper(), sorted(p.get("aliases") or []))
                  for p in CFG.get("projects") or [])


_jira_sig = {"v": jira_mapping_sig()}


def save_projects_cfg():
    save_json(CONFIG, CFG)
    sig = jira_mapping_sig()
    if sig != _jira_sig["v"]:
        _jira_sig["v"] = sig
        _jira_wake.set()


def load_ignored_paths():
    raw = load_json(IGNORED_PATHS, [])
    return raw if isinstance(raw, list) else []


def save_ignored_paths(paths):
    seen = set()
    clean = []
    for p in paths or []:
        s = str(p or "").strip()
        norm = platform_compat.normalize_path(s)
        if s and norm not in seen:
            seen.add(norm)
            clean.append(s)
    save_json(IGNORED_PATHS, clean)
    return clean


ME_NAME = ""


def me_name():
    global ME_NAME
    if not ME_NAME:
        prof = identity.load_profile(PROFILE)
        ME_NAME = prof.get("user_name") or (refine._me[0] if refine._me else "") or prof.get("git_name") or ""
    return ME_NAME or "我"


def my_projects():
    """唯一的项目列表：projects.json 里的项目 + 手动添加的 − 删除的（顶部标签和周报共用）"""
    st = load_json(STATE, {})
    hidden = set(st.get("hidden_projects", []))
    names = [p["name"] for p in CFG["projects"]] + st.get("extra_projects", [])
    return [n for n in dict.fromkeys(names) if n not in hidden]

WEEKLY_CFG = {**weekly.DEFAULT_CFG, **CFG.get("weekly", {})}
WEEKLY_ST = weekly.load_state([])


_wp_job = {"building": False, "error": "", "started_at": ""}


def workprofile_payload():
    u = refine.workprofile.load_user()
    snap = refine.workprofile.snapshot()
    mc = refine.workprofile.load_memory_cache()
    return {"claude": agent.claude_status(), "confirmed_at": u.get("confirmed_at") or "",
            "notes": u.get("notes") or "", "text": snap.get("text") or "",
            "generated_at": datetime.fromtimestamp(snap["at"]).strftime("%Y-%m-%d %H:%M") if snap.get("at") else "",
            "building": _wp_job["building"], "error": _wp_job["error"], "ai_status": refine.snapshot()[1],
            "distilled_at": datetime.fromtimestamp(mc["at"]).strftime("%Y-%m-%d %H:%M") if mc.get("at") else "",
            "distill_reason": mc.get("reason") or "", "persona": refine.workprofile.persona.payload()}


def _build_workprofile(deep=True):
    try:
        if deep:
            refine.profile_text(force=True)  # 重新读记忆并让 AI 提炼
        else:
            refine.workprofile.invalidate()
            refine.profile_text()  # 只重算仓库统计、补充说明等，沿用已提炼的记忆
        _wp_job["error"] = ""
    except Exception as ex:
        _wp_job["error"] = str(ex)[:300]
    finally:
        _wp_job["building"] = False


def _kick_refresh():
    """本地重算画像（仓库统计、补充说明、纠正记录），沿用已提炼的记忆，不调用 AI"""
    if not _wp_job["building"]:
        _wp_job.update(building=True, error="")
        threading.Thread(target=_build_workprofile, args=(False,), daemon=True).start()


def workprofile_action(body):
    act = body.get("action")
    wp = refine.workprofile
    if act == "refresh":
        _kick_refresh()
        return True, "正在刷新画像"
    if act == "generate":
        st = agent.claude_status()
        if not st.get("loggedIn"):
            return False, "请先安装并登录 Claude（claude CLI），画像需要 AI 读取本机记忆与仓库后提炼"
        if not _wp_job["building"]:
            _wp_job.update(building=True, error="", started_at=datetime.now().strftime("%H:%M:%S"))
            threading.Thread(target=_build_workprofile, daemon=True).start()
        return True, "正在生成工作画像（读取本机 Claude 记忆与仓库提交，约 1 分钟）"
    if act == "save":
        wp.save_user(notes=str(body.get("notes") or "")[:4000])
        _kick_refresh()
        return True, "已保存补充说明"
    if act == "confirm":
        if not wp.snapshot().get("text"):
            return False, "请先生成工作画像"
        wp.save_user(notes=str(body.get("notes", wp.load_user().get("notes") or ""))[:4000],
                     confirmed_at=datetime.now().strftime("%Y-%m-%d %H:%M"))
        _kick_refresh()
        return True, "已确认工作画像，AI 研判已开启"
    if act == "reset":
        wp.save_user(confirmed_at="")
        return True, "已重置，将重新走首次引导"
    return False, "未知操作"


def start_agent(ids):
    """ids：同一会话的待处理消息 id，第一个是主消息"""
    global ME_NAME
    with lock:
        reqs = {r["message_id"]: r for r in data.get("requirements", [])}
    items = [reqs[i] for i in ids if i in reqs]
    if not items:
        return False, "找不到这条需求"
    lead = items[0]
    if not ME_NAME:
        try:
            out = dws_json(["auth", "status"]) or {}
            ME_NAME = out.get("user_name", "") if isinstance(out, dict) else ""
        except Exception:
            pass
    project = lead.get("project") or ""
    ok = agent.run_agent(lead["message_id"], lead, items[1:20], project, repo_path_of(project), ME_NAME)
    return ok, "已开始分析" if ok else "正在分析中"


def set_req_handle(root, value):
    """我在面板上改一条需求的处理方式；value 为空表示改回研判给的。改动立即进先例。"""
    if not root:
        return False, "缺少需求 id"
    mode = handling.normalize(value)
    if value not in (None, "") and not mode:
        return False, "不认识的处理方式"
    st = load_json(STATE, {"handled": {}})
    ov = st.setdefault("handle_override", {})
    if mode:
        ov[root] = mode
    else:
        ov.pop(root, None)
    save_json(STATE, st)
    refine.workprofile.invalidate()
    threading.Thread(target=refine.learn, args=(True,), daemon=True).start()
    collect_messages()
    return True, f"已改为「{handling.MODES[mode]}」" if mode else "已改回 AI 的判断"


def start_verify(ids):
    """查证后回复：在项目里只读查清对方问的事，产出结论、依据和回复草稿。ids 是同一条需求的消息 id"""
    with lock:
        reqs = {r["message_id"]: r for r in data.get("requirements", [])}
    items = [reqs[i] for i in ids if i in reqs]
    if not items:
        return False, "找不到这条需求"
    root = items[0].get("req_root") or items[0]["message_id"]
    items = sorted(items, key=lambda r: r.get("when") or "")
    lead = next((r for r in items if r["message_id"] == root), items[-1])
    project = lead.get("project") or ""
    msgs, _ = req_discussion(items)
    return handling.start(root, lead, [i for i in items if i is not lead][:20], project, repo_path_of(project), me_name(),
                          transcript_text(msgs) if msgs else "")


def desk_takeover(source, ref):
    """点「桌面处理」时这条已有自主任务：待审 / 出错的直接续接原会话，正在跑的不另开一个和它抢。
    返回 None 表示照常新开会话"""
    ts = [t for t in autorun.S["tasks"].values() if t["source"] == source and t["ref"] == ref]
    t = max(ts, key=lambda x: x.get("created_ts") or 0, default=None)
    if not t:
        return None
    if t["status"] in ("running", "applying", "diagnosing"):
        return False, f"自主任务{autorun.STATUS_CN[t['status']]}，两边同时改会冲突；等它做完或先在「智能任务」里停止，再桌面处理"
    if t["status"] in ("review", "error", "desktop") and t.get("session_id") and autorun.wt_alive(t):
        return autorun.takeover(t["id"])
    return None


def desk_still_open(i):
    """桌面处理的这条还要不要我处理；数据还没拉到时返回 None"""
    with lock:
        if i["source"] == "jira":
            J = data.get("jira") or {}
            if "mine" not in J or (data.get("errors") or {}).get("jira"):
                return None
            return any(x.get("key") == i["ref"] for x in J["mine"])
        ids = set(i.get("ids") or [i["ref"]])
        rs = [r for r in data.get("requirements") or [] if r.get("message_id") in ids]
    return not all(r.get("handled") for r in rs) if rs else None


def handle_agent(ids):
    """在桌面版 Claude 新建会话草稿处理需求（预填上下文，用户点发送后开始）"""
    with lock:
        reqs = {r["message_id"]: r for r in data.get("requirements", [])}
    items = [reqs[i] for i in ids if i in reqs]
    if not items:
        return False, "找不到这条需求"
    lead = items[0]
    project = lead.get("project") or ""
    root = lead.get("req_root") or lead["message_id"]
    res = desk_takeover("req", root)
    if res:
        return res
    did, repo = deskwork.new_id(), repo_path_of(project)
    ok = agent.handle_in_terminal(lead, items[1:20], project, repo, me_name(), tag=deskwork.tag_line(did))
    if ok:
        a = lead.get("ai") or {}
        title = (a.get("merged") or {}).get("title") or a.get("title") or (lead.get("clean_content") or "")[:60]
        deskwork.begin(did, "req", root, title, project, repo, [r["message_id"] for r in items])
    return ok, "已在桌面版 Claude 打开草稿，点发送后这里会转为「桌面处理中」" if ok else "打开桌面版 Claude 失败"


def handle_jira(key):
    """Jira 工单一键交给桌面版 Claude 处理（新建草稿，用户点发送）"""
    with lock:
        J = data.get("jira") or {}
        pool = [i for k in ("mine", "fresh_active", "qa") for i in (J.get(k) or [])]
    issue = next((i for i in pool if i.get("key") == key), None)
    if not issue:
        return False, "找不到这个工单"
    project = issue.get("mapped_project") or ""
    res = desk_takeover("jira", key)
    if res:
        return res
    did, repo = deskwork.new_id(), repo_path_of(project)
    ok = agent.handle_jira(issue, project, repo, me_name(), tag=deskwork.tag_line(did))
    if ok:
        deskwork.begin(did, "jira", key, f"{key} {issue.get('summary') or ''}".strip(), project, repo)
    return ok, "已在桌面版 Claude 打开草稿，点发送后这里会转为「桌面处理中」" if ok else "打开桌面版 Claude 失败"


def reply_items(ids):
    with lock:
        reqs = {r["message_id"]: r for r in data.get("requirements", [])}
    items = [reqs[i] for i in ids if i in reqs]
    missing = [i for i in ids if i not in reqs]
    if missing:       # 不在需求列表里的消息（如资源到达）从原始消息里找
        found = {e["message_id"]: e for e in recent_messages(60 * 24 * 3) if e["message_id"] in missing}
        items += [found[i] for i in missing if i in found]
    order = {m: n for n, m in enumerate(ids)}
    return sorted(items, key=lambda r: order.get(r["message_id"], 99))


def recent_messages(minutes):
    """最近 minutes 分钟的原始消息（全部会话），带项目归属"""
    since = (datetime.now() - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    out = []
    if not os.path.exists(EVENTS):
        return out
    with open(EVENTS, encoding="utf-8") as f:
        lines = f.readlines()[-6000:]
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        when = (e.get("create_time") or e.get("t") or "")[:19]
        if when < since:
            continue
        e.update(when=when, clean_content=clean_req_content(e.get("content") or ""),
                 project=msg_project(e.get("chat"), e.get("content")))
        out.append(e)
    return out


def build_folder(project):
    with lock:
        return next((b.get("folder") for b in data.get("builds", []) if b.get("project") == project and b.get("folder")), "")


def chat_text(e):
    """消息所在会话前 3 小时的讨论原文（找分支名用）"""
    since = (datetime.strptime(e["when"][:19], "%Y-%m-%d %H:%M:%S") - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    msgs, _ = chat_transcript(e.get("conversation_id"), since, 200, e["when"][:19])
    return transcript_text(msgs)


def gateway_close_loop(mid, content):
    """网关需求闭环：引用原消息 @ 提需求的人（复用 reply_api 的去重、回执与「已处理」标记）"""
    items = reply_items([mid])
    if not items:
        return False, "failed", "找不到这条需求的原消息"
    me = [n for n in (refine._me or [me_name()]) if n]
    info = reply.prepare(items, me)
    ok, res = reply_api("send", {"ids": [mid], "content": content, "at": info.get("at") or [],
                                 "target": info.get("target") or mid, "direct": bool(info.get("direct"))})
    status = res.get("status") or ("delivered" if ok else "failed")
    if res.get("dup"):
        return False, "failed", res.get("msg") or "已经回复过"
    return ok, status, res.get("detail") or res.get("msg") or ""


def gateway_demand(ids):
    """控制台「交给智能会话」：把需求原文（含来源群、提出人）交给网关智能分诊处理，做完自动闭环"""
    items = reply_items(ids or [])
    if not items:
        return {"ok": False, "msg": "找不到这条需求"}
    lead = items[0]
    lines = []
    for it in items:
        lines.append(f"[{(it.get('when') or '')[5:16]}] {it.get('sender') or ''}：{(it.get('clean_content') or it.get('content') or '').strip()[:1500]}")
    ai = lead.get("ai") or {}
    a = {**ai, **(ai.get("merged") or {})}
    head = f"钉钉群「{lead.get('chat') or lead.get('conversation_title') or ''}」的需求" + (f"（项目：{lead.get('project')}）" if lead.get("project") else "")
    summary = f"\nAI 研判：{a.get('title')}" if a.get("title") else ""
    text = f"{head}{summary}\n\n" + "\n".join(lines)
    return gateway_bridge.demand(text, lead["message_id"])


def reply_api(action, body):
    """需求闭环：处理完后回原群引用原消息 @ 提需求的人"""
    items = reply_items(body.get("ids") or [])
    if not items:
        return False, {"ok": False, "msg": "找不到这条需求"}
    lead = items[0]
    me = [n for n in (refine._me or [me_name()]) if n]
    if action == "prepare":
        try:
            info = reply.prepare(items, me)
        except Exception as ex:
            return False, {"ok": False, "msg": f"查询发送人失败：{ex!r}"}
        ai = lead.get("ai") or {}
        a = {**ai, **(ai.get("merged") or {})}
        info["template"] = f"已处理：{a.get('title') or '（简述改动）'}。" + "（分支/提交/包：待补充）请拉最新验证一下。"
        info["prev"] = load_json(STATE, {}).get("replies", {}).get(lead["message_id"])
        info.update(ok=True)
        return True, info
    if action == "draft":
        project = lead.get("project") or ""
        run_res = (agent.snapshot_runs().get(lead["message_id"]) or {}).get("result") or ""
        ai = lead.get("ai") or {}
        ok, text, note = reply.draft(items, {**ai, **(ai.get("merged") or {})}, run_res, project, repo_path_of(project), me[0])
        return ok, {"ok": ok, "text": text if ok else "", "note": note, "msg": "" if ok else text}
    # send
    content = str(body.get("content") or "").strip()
    if not content:
        return False, {"ok": False, "msg": "回复内容为空"}
    st = load_json(STATE, {"handled": {}})
    prev = st.get("replies", {}).get(lead["message_id"])
    if prev and prev.get("status") in ("delivered", "unknown") and not body.get("force") and not body.get("dry_run"):
        return False, {"ok": False, "dup": True, "prev": prev,
                       "msg": "这条需求已经回复过" + ("（回执未知，请先去群里核对是否已送达）" if prev.get("status") == "unknown" else "")}
    at = [a for a in (body.get("at") or []) if a.get("id")]
    target = body.get("target") or lead["message_id"]
    ok, status, detail = reply.send(target, content, at, bool(body.get("direct")), bool(body.get("dry_run")))
    if status == "dry_run":
        return True, {"ok": True, "status": status, "detail": detail}
    if ok:
        st = load_json(STATE, {"handled": {}})
        st.setdefault("replies", {})[lead["message_id"]] = {
            "at": datetime.now().strftime("%m-%d %H:%M"), "content": content, "status": status,
            "to": [a.get("name") for a in at], "chat": lead.get("chat"), "detail": detail[:300]}
        if body.get("mark_done", True):
            apply_handled_state(st, [i["message_id"] for i in items], True)
        save_json(STATE, st)
        collect_messages()
    msg = {"delivered": "已发送", "unknown": "已提交，但回执状态未知：请去群里核对，不要重发"}.get(status, detail)
    return ok, {"ok": ok, "status": status, "msg": msg}


# ---------- 自主执行引擎 ----------

# 归属校验：自主执行只处理明确指派给我的事（手动点按钮也一样），别人的需求一律不碰
def req_assigned(items):
    """钉钉需求：AI 按工作画像判定执行人是我，或我手动认领过（不再要求消息必须 @我）。"""
    return any((i.get("ai") or {}).get("is_req") or i.get("override") is True for i in items)


def jira_assigned(key):
    with lock:
        return any(i.get("key") == key for i in (data.get("jira") or {}).get("mine") or [])


def build_assigned(b):
    prof = identity.load_profile(PROFILE)
    return identity.is_me_author(b.get("by") or "", prof)


def msg_assigned(e):
    return refine.addressed_to_me(e)


def ownership(data_snapshot):
    """给前端：哪些需求组 / Jira / 构建是指派给我的"""
    groups = {}
    for r in data_snapshot.get("requirements", []):
        groups.setdefault(r.get("req_root") or r["message_id"], []).append(r)
    return {"req": [k for k, v in groups.items() if req_assigned(v)],
            "jira": [i["key"] for i in (data_snapshot.get("jira") or {}).get("mine") or []],
            "build": sorted({b["key"] for b in data_snapshot.get("builds", []) if build_assigned(b)})}

def chat_transcript(conversation_id, since=None, n=60, until=None):
    """某个会话的全部消息（不只是命中需求的），用于判断讨论是否结束、给 Claude 看完整讨论。
    返回 (消息列表, 最后活跃时间)；since 为 'YYYY-mm-dd HH:MM:SS'"""
    out, last = [], ""
    if not conversation_id or not os.path.exists(EVENTS):
        return out, last
    with open(EVENTS, encoding="utf-8") as f:
        lines = f.readlines()[-8000:]
    for line in lines:
        if conversation_id not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("conversation_id") != conversation_id:
            continue
        when = (e.get("create_time") or e.get("t") or "")[:19]
        last = max(last, when)
        if (since and when < since) or (until and when > until):
            continue
        out.append({"when": when, "sender": e.get("sender") or "", "message_id": e.get("message_id"),
                    "content": clean_req_content(e.get("content") or "")[:800],
                    "attachments": media.extract_media(e.get("content") or "")})
    if len(out) > n:      # 太长时保留开头（需求怎么提出的）和结尾（最新结论），砍中间
        head = n // 3
        out = out[:head] + [{"when": out[head]["when"], "sender": "", "message_id": None,
                             "content": f"……（中间省略 {len(out) - n} 条）……"}] + out[-(n - head):]
    return out, last


def transcript_text(msgs):
    return "\n".join(f'[{m["when"][5:16]}] {m["sender"]}：{m["content"]}' for m in msgs)


def req_discussion(items):
    """需求所在会话从第一条需求消息前 2 小时到现在的讨论原文"""
    whens = [r.get("when") or "" for r in items if r.get("when")]
    if not whens:
        return chat_transcript(items[0].get("conversation_id"), None, 100)
    fmt = "%Y-%m-%d %H:%M:%S"
    since = (datetime.strptime(min(whens), fmt) - timedelta(hours=2)).strftime(fmt)
    until = (datetime.strptime(max(whens), fmt) + timedelta(hours=3)).strftime(fmt)
    msgs, _ = chat_transcript(items[0].get("conversation_id"), since, 100, until)
    _, last = chat_transcript(items[0].get("conversation_id"), max(whens), 1)   # 会话最后活跃时间（判断讨论是否还在继续）
    return msgs, last


def req_ctx(root, items):
    """把一组需求消息（同一需求）组装成自主执行上下文"""
    items = sorted(items, key=lambda r: r.get("when") or "")
    lead = next((r for r in items if r["message_id"] == root), items[-1])
    project = lead.get("project") or ""
    cwd = repo_path_of(project)
    prompt = agent.build_handle_prompt(lead, [i for i in items if i is not lead][:20], project, cwd, me_name())
    prompt = prompt.replace("先简要说明你的理解和计划，涉及删除资源、推送、出包、发消息等不可逆操作前先问我。",
                            "这是后台无人值守执行，没有人会回答你的提问，按下方硬性规则处理。")
    msgs, _ = req_discussion(items)
    if msgs:
        prompt += ("\n\n群里围绕这个需求的完整讨论（按时间顺序，含没被判成需求的消息；以最后的结论为准，"
                   "前面被否定的方案不要做）：\n" + transcript_text(msgs))
    if any(i.get("res") for i in items):
        prompt += RES_HINT
    prompt += handling.context_block(handling.get(root))
    a = lead.get("ai") or {}
    a = {**a, **(a.get("merged") or {})}
    ids = [lead["message_id"]] + [i["message_id"] for i in items if i is not lead]
    return {"title": a.get("title") or (lead.get("clean_content") or lead.get("content") or "")[:60],
            "project": project, "repo": cwd, "context": prompt, "meta": {"ids": ids, "chat": lead.get("chat"), "conversation_id": lead.get("conversation_id")}}


def jira_ctx(key, items):
    i = items[0]
    project = i.get("mapped_project") or ""
    cwd = repo_path_of(project)
    prompt = f"""请处理这个 Jira 工单：{i.get('url')}

我是{me_name()}。请先拉取工单详情和附图，
判断信息是否充分；充分就在当前代码目录里定位并修复，不充分就在 questions 里列出需要提单人补充的信息。

工单：{i.get('key')}  {i.get('summary') or ''}
状态 / 优先级：{i.get('status') or ''} / {i.get('priority') or ''}
提单人：{i.get('reporter') or ''}    更新：{i.get('updated') or ''}
项目：{project or '未识别'}
"""
    return {"title": f"{key} {i.get('summary') or ''}", "project": project, "repo": cwd, "context": prompt,
            "meta": {"url": i.get("url"), "reporter": i.get("reporter")}}


def auto_reply_send(ids, text):
    """引擎回群：查发送人 → 引用原消息 @ 提需求的人"""
    ok, info = reply_api("prepare", {"ids": ids})
    if not ok:
        return False, info.get("msg") or "查询失败"
    # 返工后再次执行会清空 applied，回群要再发一轮：上次已送达且内容不同 → 作为更新照发；
    # 内容完全相同 → 视为已发过；上次回执 unknown → 不得重发，先去群里核对
    prev = info.get("prev") or {}
    force = False
    if prev:
        if prev.get("status") == "unknown":
            return False, "上次回复回执状态未知，请先去群里核对是否已送达，不要重发"
        if (prev.get("content") or "").strip() == text.strip():
            return True, "同样内容已回复过，不重复发送"
        force = True
    ok, res = reply_api("send", {"ids": ids, "content": text, "at": info.get("at") or [], "target": info.get("target"),
                                 "direct": info.get("direct"), "mark_done": True, "force": force})
    return ok, res.get("msg") or res.get("status") or ""


def auto_api(action, body):
    tid = body.get("id") or ""
    if action == "selftest_start":    # 联调：在临时仓库建一条「自动派的活」，走开工确认流程
        repo = body.get("repo") or ""
        ok, msg, ntid = autorun.create_task("manual", "selftest-" + str(int(time.time())), "【测试】开工确认联调：README 加一行", "autotest",
                                            repo, "在 README.md 末尾加一行「开工确认联调」，提交即可。", {}, auto=True)
        return ok, {"ok": ok, "msg": msg, "id": ntid}
    if action in ("start_go", "start_no", "start_done"):
        note = str(body.get("text") or "").strip() if action != "start_done" else ""
        ok, msg = autorun.start_handled(tid) if action == "start_done" else autorun.confirm_start(tid, action == "start_go", note)
        if ok:
            t = autorun.S["tasks"].get(tid) or {}
            c = t.get("start_card") or {}
            if c.get("biz") and not c.get("used"):
                c["used"] = action.replace("start_", "s_")
                threading.Thread(target=cardapprove.update, args=({"card": c}, cardapprove.picked(c["used"]) + "（在电脑上点的）" + (f"（意见：{note[:80]}）" if note else "") + "\n" + ("✅ " if action == "start_go" else "⚪ ") + msg),
                                 kwargs={"pick": c["used"]}, daemon=True).start()
        return ok, {"ok": ok, "msg": msg}
    if action == "start_reopen":
        ok, msg, ntid = reopen.start_any(body.get("eid") or "")
        return ok, {"ok": ok, "msg": msg, "id": ntid}
    if action == "dismiss_reopen":
        ok, msg = reopen.dismiss(body.get("eid") or "")
        return ok, {"ok": ok, "msg": msg}
    if action == "start_req":
        ids = body.get("ids") or []
        with lock:
            reqs = {r["message_id"]: r for r in data.get("requirements", [])}
        items = [reqs[i] for i in ids if i in reqs]
        if not items:
            return False, {"ok": False, "msg": "找不到这条需求"}
        root = items[0].get("req_root") or items[0]["message_id"]
        with lock:
            group = [r for r in data.get("requirements", []) if (r.get("req_root") or r["message_id"]) == root] or items
        if not req_assigned(group):
            autorun.ledger("-", "not_mine", True, f"拒绝：需求不是指派给我的（{items[0].get('chat')}）")
            return False, {"ok": False, "msg": "这条需求不是明确指派给你的（没有 @你 / 点名 / 引用你，或 AI 判定执行人不是你），自主执行不处理别人的需求"}
        if not body.get("force"):
            _, last = req_discussion(items)
            mins = autorun.minutes_since(last)
            if mins is not None and mins < autorun.S["settings"]["settle_min"]:
                return False, {"ok": False, "warn": True,
                               "msg": f"「{items[0].get('chat')}」{mins:.0f} 分钟前还有新消息，讨论可能还没结束。确定现在就派活？"}
        spec = req_ctx(root, items)
        proj_repos = repos_of(spec["project"])
        chosen_repo = next((r for r in proj_repos if r.get("id") == body.get("repo_id")), None) or repo_policy.route_repo_for_request(proj_repos, spec["title"] + " " + (spec["context"] or "")[:500])
        target_path = (chosen_repo or {}).get("path") or spec["repo"]
        ok, msg, tid = autorun.create_task("req", root, spec["title"], spec["project"], target_path, spec["context"], spec["meta"], repo_meta=chosen_repo)
        return ok, {"ok": ok, "msg": msg, "id": tid}
    if action == "start_jira":
        key = body.get("key") or ""
        with lock:
            J = data.get("jira") or {}
            pool = [i for k in ("mine", "fresh_active", "qa") for i in (J.get(k) or [])]
        issue = next((i for i in pool if i.get("key") == key), None)
        if not issue:
            return False, {"ok": False, "msg": "找不到这个工单"}
        if not jira_assigned(key):
            autorun.ledger("-", "not_mine", True, f"拒绝：{key} 经办人不是我（{issue.get('assignee')}）")
            return False, {"ok": False, "msg": f"{key} 当前经办人是 {issue.get('assignee') or '别人'}，不是你，自主执行不处理"}
        spec = jira_ctx(key, [issue])
        proj_repos = repos_of(spec["project"])
        chosen_repo = next((r for r in proj_repos if r.get("id") == body.get("repo_id")), None) or repo_policy.route_repo_for_request(proj_repos, spec["title"] + " " + (spec["context"] or "")[:500])
        target_path = (chosen_repo or {}).get("path") or spec["repo"]
        ok, msg, tid = autorun.create_task("jira", key, spec["title"], spec["project"], target_path, spec["context"], spec["meta"], repo_meta=chosen_repo)
        return ok, {"ok": ok, "msg": msg, "id": tid}
    if action == "resolve_jira":
        ok, msg = resolve_jira(str(body.get("key") or ""))
        return ok, {"ok": ok, "msg": msg}
    if action == "start_build":
        key, num = body.get("key") or "", str(body.get("number") or "")
        with lock:
            b = next((x for x in data.get("builds", []) if x.get("key") == key), None)
        if not b:
            return False, {"ok": False, "msg": "找不到这个构建任务"}
        b = {**b, "number": num or b.get("number")}
        if not build_assigned(b):
            autorun.ledger("-", "not_mine", True, f"拒绝：{key} 是 {b.get('by')} 触发的")
            return False, {"ok": False, "msg": f"这次构建是 {b.get('by') or '别人'} 触发的，不是你，自主执行不处理"}
        project = b.get("project") or ""
        ok, msg, tid = autorun.create_build_task(b, project, repo_path_of(project))
        return ok, {"ok": ok, "msg": msg, "id": tid}
    if action == "rules_save":
        rules.save(body.get("project") or "", body.get("text") or "")
        autorun.ledger("-", "rule_edit", True, f"{body.get('project')}：手动编辑规则")
        return True, {"ok": True, "msg": "规则已保存，下次派活生效"}
    if action == "start_res":
        project = body.get("project") or ""
        ok, msg, tid = autorun.create_res_task(project, repo_path_of(project), None, body.get("branch") or "")
        return ok, {"ok": ok, "msg": msg, "id": tid}
    if action == "start_manual":
        proj_name = body.get("project") or ""
        proj_repos = repos_of(proj_name)
        chosen_repo = next((r for r in proj_repos if r.get("id") == body.get("repo_id") or r.get("path") == body.get("repo")), None) or repo_policy.route_repo_for_request(proj_repos, (body.get("title") or "") + " " + (body.get("prompt") or "")[:500])
        repo = body.get("repo") or (chosen_repo or {}).get("path") or repo_path_of(proj_name)
        ok, msg, tid = autorun.create_task("manual", f"manual-{time.time():.0f}", body.get("title") or "手动任务",
                                           proj_name or os.path.basename(repo), repo, body.get("prompt") or "", repo_meta=chosen_repo)
        return ok, {"ok": ok, "msg": msg, "id": tid}
    if action == "settings":
        return True, {"ok": True, "settings": autorun.update_settings(body.get("patch") or {})}
    if action == "authz_preview":      # 设置页改了还没保存：只算实际效果，不写入
        return True, {"ok": True, "authz": autorun.preview_authz(body.get("patch") or {})}
    if action == "wait_go":
        ok, msg = autorun.waiting_go(body.get("root") or "")
        return ok, {"ok": ok, "msg": msg}
    if action == "wait_drop":
        ok, msg = autorun.waiting_drop(body.get("root") or "")
        return ok, {"ok": ok, "msg": msg}
    if action in ("feedback", "redo"):
        text = str(body.get("text") or "").strip() or "请再检查一遍"
        paths = _save_feedback_images(tid, body.get("images") or [])
        if paths:
            text += "\n\n补充截图（用 Read 工具查看）：\n" + "\n".join(f"- {p}" for p in paths)
        ok, msg = autorun.feedback(tid, text) if action == "feedback" else autorun.redo(tid, text)
    elif action == "apply":
        ok, msg = autorun.apply(tid, body.get("actions") or {}, body.get("reply_text"), body.get("jira_text"), via="panel")
    elif action == "reject":
        ok, msg = autorun.reject(tid, str(body.get("reason") or ""))
    elif action == "cancel":
        ok, msg = autorun.cancel(tid)
    elif action == "stop_all":
        ok, msg = autorun.stop_all()
    elif action == "takeover":
        ok, msg = autorun.takeover(tid)
    elif action == "takeover_done":
        ok, msg = autorun.takeover_done(tid)
    elif action == "refresh":
        ok, msg = autorun.refresh_changes(tid)
    elif action == "resummarize":
        ok, msg = autorun.resummarize(tid)
    else:
        return False, {"ok": False, "msg": "未知操作"}
    return ok, {"ok": ok, "msg": msg}


def snapshot():
    with lock:
        return dict(data)


def data_ready():
    m = data.get("meta", {})
    keys = ["requirements", "builds", "repos"] + (["jira"] if jira_token() else [])
    return all(m.get(k) or data.get("errors", {}).get(k) for k in keys)


def monitor_alive():
    pidf = os.path.join(DATA_DIR, "logs", "monitor.pid")
    try:
        with open(pidf, encoding="utf-8") as f:
            pid = int(f.read().strip())
        return platform_compat.is_process_alive(pid)
    except Exception:
        return False


def build_digest_text(kind):
    p_out = promises.payload("out")
    p_in = promises.payload("in")
    out_items = [{**i, "overdue": promises.minutes_to(i["due"]) < 0} for i in (p_out.get("open") or [])]
    in_items = [{**i, "overdue": promises.minutes_to(i["due"]) < 0} for i in (p_in.get("open") or [])]
    return extras.build_digest(
        kind, snapshot(), autorun.payload(),
        out_items, in_items,
        reopen.payload().get("items") or [],
        feeds.payload(allowed_projects=my_projects()), health.payload(),
        allowed_projects=my_projects(),
    )


def prepare_task_media(t):
    ids = (t.get("meta") or {}).get("ids") or []
    if not ids:
        return []
    with lock:
        reqs = [r for r in (data.get("requirements") or []) if r.get("message_id") in ids]
    return media.download_for_messages(reqs, max_items=4)


def main():
    # 先占端口再干活：CSM App 和开机自启服务可能同时各拉起一个后台，没占到的必须立刻退出，
    # 否则两边会同时收群消息、跑任务，直到其中一个最后绑端口失败才退出
    port = int(os.environ.get("CSM_ASSISTANT_PORT") or CFG.get("port") or 8787)
    srv = bind_backend(port)
    if srv is None:
        print(f"端口 {port} 已被占用（可能已有后台在运行），本实例退出", flush=True)
        return
    _READY.clear()
    try:
        os.makedirs(os.path.join(DATA_DIR, "logs"), exist_ok=True)
        with open(os.path.join(DATA_DIR, "logs", "server.pid"), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    serving = threading.Thread(target=srv.serve_forever, name="http", daemon=True)
    serving.start()
    start_services()
    _READY.set()
    print(f"监控后台已启动：http://127.0.0.1:{port}", flush=True)
    serving.join()


def start_services():
    agent.load_runs()
    worktime.init(me_name=me_name, snapshot=snapshot, jira_search=jira_search, project_of=project_of,
                  my_projects=my_projects, repos=discover_repos, dws_json=dws_json)
    for fn in (messages_loop, jira_loop, repos_loop, releases_loop, dws_loop):
        threading.Thread(target=fn, daemon=True).start()
    refine.PROJECTS = my_projects
    refine.PROJECT_OF = msg_project
    refine.ALIASES = lambda: [(p["name"], p.get("aliases") or []) for p in all_projects()]
    refine.OVERRIDES = lambda: load_json(STATE, {}).get("override") or {}
    refine.HANDLE_OVERRIDES = lambda: load_json(STATE, {}).get("handle_override") or {}
    handling.load()
    refine.GATEWAY_BOT = gateway_bridge.bot_identity
    refine.ACK = gateway_bridge.ack_message
    refine.CONTEXT = lambda: {"state": load_json(STATE, {}), "tasks": list((autorun.S.get("tasks") or {}).values())}
    threading.Thread(target=refine.loop, daemon=True).start()
    threading.Thread(target=weekly.sync_loop, args=(WEEKLY_CFG,), daemon=True).start()
    threading.Thread(target=agent.notify_loop, args=(snapshot, monitor_alive, data_ready), daemon=True).start()
    threading.Thread(target=feeds.loop, args=(project_of, agent.notify, my_projects), daemon=True).start()
    threading.Thread(target=health.loop, args=(monitor_alive, cardapprove.state, CFG["jira_base"], jira_token, CFG.get("repo_roots") or [], agent.notify), daemon=True).start()
    threading.Thread(target=extras.loop, args=(feeds.payload, lambda: data.get("build_groups") or [], build_digest_text, agent.notify), daemon=True).start()
    buildver.init(repo_path_of)
    autorun.init(snapshot=snapshot, auth_repos=auth_repos, repo_path_of=repo_path_of, me_name=me_name, jira_token=jira_token,
                 jira_base=CFG["jira_base"], reply_send=auto_reply_send, root=ROOT,
                 build_req_ctx=req_ctx, build_jira_ctx=jira_ctx, req_discussion=req_discussion,
                 transcript_text=transcript_text, recent_messages=recent_messages, build_folder=build_folder,
                 chat_text=chat_text, req_assigned=req_assigned, jira_assigned=jira_assigned,
                 build_assigned=build_assigned, msg_assigned=msg_assigned)
    autorun.HOOKS["prepare_media"] = prepare_task_media
    autorun.HOOKS["mark_handled"] = mark_req_handled
    deskwork.init(still_open=desk_still_open, mark_handled=mark_req_handled)
    cardapprove.start()
    reopen.init(me_name=me_name, me_jira=me_jira, recent_messages=recent_messages, snapshot=lambda: data,
                jira_assigned=jira_assigned, build_jira_ctx=jira_ctx)
    autorun.HOOKS["judge_rework"] = reopen.judge_req
    autorun.HOOKS["send_start_card"] = cardapprove.send_start_card
    promises.init(me_name=me_name, recent_messages=recent_messages, chat_transcript=chat_transcript,
                  ledger=autorun.ledger, send_card=cardapprove.send_promise,
                  send_wait_card=cardapprove.send_wait_card, send_nudge=send_nudge)
    favorites.init(me_name=lambda: "" if me_name() == "我" else me_name(), profile=refine.profile_text, confirmed=refine.workprofile.confirmed,
                   my_projects=my_projects, projects_in=projects_in, aliases=refine.ALIASES, config=lambda: refine._cfg,
                   ledger=autorun.ledger, add_reminder=extras.add_reminder)
    gm_review.init(projects_fn=lambda: list(CFG.get("projects") or []), notify_fn=agent.notify)
    threading.Thread(target=gm_review.loop, daemon=True).start()
    gateway_bridge.set_close_loop(gateway_close_loop)
    gateway_bridge.start_if_enabled()
    try:
        autostart.ensure_host_key(DATA_DIR)
        autostart.refresh_if_stale(DATA_DIR, _listen_port())
    except Exception:
        pass


if __name__ == "__main__":
    main()
