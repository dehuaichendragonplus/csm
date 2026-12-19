"""统一机器人信号解析：包包上传通知 / 导表结果通知 / 服务器构建&发布通知。

数据源：logs/events.jsonl（复用 monitor_dws.py 的实时订阅，零额外长连接）。
"""
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta

import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = platform_compat.default_data_dir()
EVENTS = os.path.join(DATA_DIR, "logs", "events.jsonl")
STATE_FILE = os.path.join(DATA_DIR, "feeds_state.json")

lock = threading.Lock()
_state = {
    "uploads": [],
    "exports": [],
    "server_builds": [],
    "alerted_ids": [],
    "updated_at": "",
}

# 经本地 ProjectSettings.asset 核实的真实包名 → 项目名映射（绝不做臆测别名）
BUNDLE_ID_TO_PROJECT = {
    "com.metaslots.found": "FindTM2",
    "com.unllg.bubblemerge": "BubbleWord3",
    "com.unllg.foodflow": "FoodFlow1",
    "com.efg.roommatch": "RoomMatch2",
    "com.lkg.icemerge": "MergeX11",
    "com.hlg.mergeck": "MergeCooking3",
    "com.drg.asmrproject": "ProjectASMR2",
    "com.unllg.smashblast": "SmashBlast1",
}

# 经核实的精确服务名 → 项目名映射（与 projects.json 精确匹配并用，不含其他项目如 project_asmr1 / bubble_sort1 / makeover_match / findtm3 / findtm5）
EXACT_SERVICE_TO_PROJECT = {
    "bubbleword3": "BubbleWord3",
    "foodflow1": "FoodFlow1",
    "roommatch2": "RoomMatch2",
    "mergex11": "MergeX11",
    "mergecooking3": "MergeCooking3",
    "mergetm2": "MergeTM2",
    "smashblast1": "SmashBlast1",
    "projectasmr2": "ProjectASMR2",
    "findtm2": "FindTM2",
    "mergex5": "MergeX5",
    "jigsawpuzzle1": "JigsawPuzzle1",
    "arrowpuzzle10": "ArrowPuzzle10",
    "triplematch": "TripleMatch",
    "flowblast3": "FlowBlast3",
}

ENV_SUFFIX_RE = re.compile(r"([_\-](?:dev|development|prod|production|staging|stage|test|qa|debug|release))+$", re.I)

EXPORT_RE = re.compile(r"#?\s*([A-Za-z0-9_.\-]+)\s+([^\s]+导出)\s+(Succeeded|Failed)", re.I)
PR_RE = re.compile(r"https://github\.com/[^\s)\]]+/pull/\d+")
SRV_RE = re.compile(r"#?\s*\[([^\]]+)\]\s*([A-Za-z0-9_.\-]+)\s+构建\s+(Succeeded|Failed)", re.I)
IMG_RE = re.compile(r"\*\*image:\*\*\s*([^\s]+)")
VC_COLLISION_RE = re.compile(r"versionCode\s*撞号|version code\s+(\d+)\s+already used", re.I)
VC_NUM_RE = re.compile(r"\b(?:version\s*code|versionCode|build\s*number|buildNumber|build\s*#)\s*[:=#]?\s*(\d{1,6})\b", re.I)
PKG_RE = re.compile(r"^([a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+)\s+(uploaded|failed)\b", re.I)
ASC_RE = re.compile(r"^([A-Za-z0-9_.\-]+(?:AppStoreConnect|iOS[^\s]*))\s+(uploaded|failed)\b", re.I)
APK_FILE_RE = re.compile(r"/([^/\s]+\.(?:apk|aab|ipa))", re.I)

ALERT_WINDOW_HOURS = 12


def load_state():
    global _state
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
        with lock:
            for k in ("uploads", "exports", "server_builds", "alerted_ids"):
                if isinstance(s.get(k), list):
                    _state[k] = s[k]
            _state["updated_at"] = s.get("updated_at") or ""
    except Exception:
        pass


def save_state():
    tmp = STATE_FILE + ".tmp"
    with lock:
        snap = {
            "alerted_ids": _state["alerted_ids"][-300:],
            "updated_at": _state["updated_at"],
        }
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def _norm_key(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _infer_service_project(service):
    """导表 / 服务器构建的严格精确匹配：剥离环境后缀（如 _dev/_prod）后精确比对，不做模糊子串匹配。"""
    s = (service or "").strip()
    if not s:
        return ""
    stripped = ENV_SUFFIX_RE.sub("", s)
    return EXACT_SERVICE_TO_PROJECT.get(_norm_key(stripped), "")


def _infer_upload_project(target, artifact, content="", project_of=None):
    """包包上传的严格匹配：优先核实过的包名，其次对目标/产物做精确项目名边界匹配。"""
    low_target = (target or "").strip().lower()
    if low_target in BUNDLE_ID_TO_PROJECT:
        return BUNDLE_ID_TO_PROJECT[low_target]
    for bid, proj in BUNDLE_ID_TO_PROJECT.items():
        if bid in (content or "").lower():
            return proj
    # 精确检查 artifact / target 的前缀或独立单词（避免 findtm3 撞到 find、arrow_puzzle1 撞到 arrow）
    blob = f"{target or ''} {artifact or ''}".lower()
    for norm_name, proj in EXACT_SERVICE_TO_PROJECT.items():
        if norm_name in _norm_key(target or "") or norm_name in _norm_key(artifact or ""):
            # 确保没有紧跟不同数字（例如 FindTM2 不匹配 FindTM20，ArrowPuzzle1 不匹配 ArrowPuzzle10）
            pat = re.escape(proj.lower()).replace("_", "[_\\-]?")
            if re.search(rf"(?<![a-z0-9]){pat}(?![a-z0-9])", blob, re.I):
                return proj
            # 兼容下划线写法如 find_tm2 / bubble_word3 / room_match2
            snake = re.sub(r"([a-z])(\d)", r"\1_?\2", re.sub(r"([a-z])([A-Z])", r"\1_?\2", proj)).lower()
            if re.search(rf"(?<![a-z0-9]){snake}(?![a-z0-9])", blob, re.I):
                return proj
    return ""


def _infer_project(text, project_of=None):
    return _infer_service_project(text)


def parse_upload_event(ev, project_of=None):
    content = (ev.get("content") or "").strip()
    if not content:
        return None
    low = content.lower()
    status = "info"
    if "failed" in low or "失败" in content or "撞号" in content or "already used" in low:
        status = "failed"
    elif "uploaded" in low or "上传成功" in content or "已上传" in content:
        status = "uploaded"

    collision = bool(VC_COLLISION_RE.search(content))
    vc_match = VC_COLLISION_RE.search(content)
    vc = vc_match.group(1) if (vc_match and vc_match.group(1)) else ""
    if not vc:
        m2 = VC_NUM_RE.search(content)
        if m2:
            vc = m2.group(1)

    target = ""
    platform = "unknown"
    m_pkg = PKG_RE.search(content)
    m_asc = ASC_RE.search(content)
    if m_asc or "app store connect" in low or "appstoreconnect" in low or "altool" in low or ".ipa" in low:
        platform = "iOS"
        target = m_asc.group(1) if m_asc else (content.splitlines()[0][:60])
    elif m_pkg or ".apk" in low or ".aab" in low or "play console" in low:
        platform = "Android"
        target = m_pkg.group(1) if m_pkg else (content.splitlines()[0][:60])
    else:
        target = content.splitlines()[0][:60]

    file_m = APK_FILE_RE.search(content)
    artifact = file_m.group(1) if file_m else ""
    first_line = content.splitlines()[0].strip()
    detail = " ".join(l.strip() for l in content.splitlines()[1:] if l.strip())[:220]
    if collision:
        suggest = f"建议将 versionCode 递增到 ≥ {int(vc) + 1} 后重新构建" if vc.isdigit() else "请检查商店后台已占用的 versionCode 并递增"
    else:
        suggest = ""

    return {
        "id": ev.get("message_id") or f"up-{ev.get('create_time') or ev.get('t') or ev.get('when','')}-{target}",
        "time": (ev.get("create_time") or ev.get("t") or ev.get("when") or "")[:19],
        "platform": platform,
        "target": target,
        "artifact": artifact,
        "project": _infer_upload_project(target, artifact, content, project_of),
        "status": status,
        "collision": collision,
        "version_code": vc,
        "suggest": suggest,
        "summary": first_line[:120],
        "detail": detail,
        "raw": content[:600],
    }


def parse_export_event(ev, project_of=None):
    content = (ev.get("content") or "").strip()
    if not content:
        return None
    m = EXPORT_RE.search(content)
    if not m:
        return None
    service, kind, res = m.group(1), m.group(2), m.group(3).capitalize()
    pr_m = PR_RE.search(content)
    result_line = ""
    for line in content.splitlines():
        ll = line.strip()
        if "result:" in ll.lower():
            result_line = re.sub(r"\*\*[^*]+\*\*\s*", "", ll).strip()
            break
    if not result_line:
        clean = [l.strip() for l in content.splitlines() if l.strip() and not l.strip().startswith("_") and not l.strip().startswith("#")]
        result_line = clean[-1][:160] if clean else ""
    return {
        "id": ev.get("message_id") or f"ex-{ev.get('create_time') or ev.get('t') or ev.get('when','')}-{service}-{kind}",
        "time": (ev.get("create_time") or ev.get("t") or ev.get("when") or "")[:19],
        "service": service,
        "project": _infer_service_project(service),
        "kind": kind,
        "status": "success" if res == "Succeeded" else "failed",
        "pr_url": pr_m.group(0) if pr_m else "",
        "result": result_line[:200],
    }


def parse_server_build_event(ev, project_of=None):
    content = (ev.get("content") or "").strip()
    if not content:
        return None
    m = SRV_RE.search(content)
    if not m:
        return None
    env, service, res = m.group(1).strip(), m.group(2), m.group(3).capitalize()
    img_m = IMG_RE.search(content)
    image = img_m.group(1) if img_m else ""
    tag = image.rsplit(":", 1)[1][:10] if ":" in image else ""
    is_prod = env.lower() in ("prod", "production")
    return {
        "id": ev.get("message_id") or f"sb-{ev.get('create_time') or ev.get('t') or ev.get('when','')}-{env}-{service}",
        "time": (ev.get("create_time") or ev.get("t") or ev.get("when") or "")[:19],
        "env": "PROD" if is_prod else env,
        "is_prod": is_prod,
        "service": service,
        "project": _infer_service_project(service),
        "status": "success" if res == "Succeeded" else "failed",
        "image_tag": tag,
        "image": image,
    }


def parse_events(events, project_of=None, max_per_kind=60):
    uploads, exports, srv = [], [], []
    seen = set()
    for ev in events:
        mid = ev.get("message_id")
        if mid and mid in seen:
            continue
        if mid:
            seen.add(mid)
        chat = ev.get("chat") or ""
        if "包包上传" in chat or "上传通知" in chat:
            it = parse_upload_event(ev, project_of)
            if it:
                uploads.append(it)
        elif "导表结果" in chat:
            it = parse_export_event(ev, project_of)
            if it:
                exports.append(it)
        elif "服务器构建" in chat or "发布通知" in chat:
            it = parse_server_build_event(ev, project_of)
            if it:
                srv.append(it)
    # 从已识别的上传记录里自动学习包名 → 项目名映射（如 com.bestplaygame.ckfind → FindTM2）
    pkg_proj = {}
    for u in uploads:
        if u["project"] and "." in u["target"] and " " not in u["target"]:
            pkg_proj[u["target"].lower()] = u["project"]
    for u in uploads:
        if not u["project"] and u["target"].lower() in pkg_proj:
            u["project"] = pkg_proj[u["target"].lower()]
    uploads.sort(key=lambda x: x["time"], reverse=True)
    exports.sort(key=lambda x: x["time"], reverse=True)
    srv.sort(key=lambda x: x["time"], reverse=True)
    return uploads[:max_per_kind], exports[:max_per_kind], srv[:max_per_kind]


def read_events(limit=2000):
    if not os.path.exists(EVENTS):
        return []
    out = []
    try:
        with open(EVENTS, encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[-limit:]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    except Exception:
        pass
    return out


def refresh(project_of=None, notify_fn=None, my_projects=None):
    events = read_events(2500)
    uploads, exports, srv = parse_events(events, project_of)
    now_dt = datetime.now()
    cutoff = now_dt - timedelta(hours=ALERT_WINDOW_HOURS)
    my_set = set(my_projects or [])

    new_alerts = []
    with lock:
        _state["uploads"] = uploads
        _state["exports"] = exports
        _state["server_builds"] = srv
        _state["updated_at"] = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        alerted = set(_state["alerted_ids"])
        # 检查近期的撞号/上传失败
        if notify_fn:
            for u in uploads:
                if u["id"] in alerted:
                    continue
                if u["status"] != "failed":
                    continue
                if my_set and (u.get("project") or "") not in my_set:
                    continue
                try:
                    dt = datetime.strptime(u["time"][:19], "%Y-%m-%d %H:%M:%S")
                except Exception:
                    continue
                if dt < cutoff:
                    continue
                alerted.add(u["id"])
                _state["alerted_ids"].append(u["id"])
                label = "versionCode 撞号" if u["collision"] else "商店上传失败"
                new_alerts.append((
                    f"包包上传 - {label}",
                    f"{u['project'] or u['target']}（{u['platform']}）",
                    u["suggest"] or u["summary"],
                    f"Antigravity 请确认：{u['project'] or u['target']} {label}",
                ))
            for ex in exports:
                if ex["id"] in alerted or ex["status"] != "failed":
                    continue
                if my_set and (ex.get("project") or "") not in my_set:
                    continue
                try:
                    dt = datetime.strptime(ex["time"][:19], "%Y-%m-%d %H:%M:%S")
                except Exception:
                    continue
                if dt < cutoff:
                    continue
                # 忽略普通的 "no git diff found" 噪声，只提醒真失败
                if "no git diff" in (ex.get("result") or "").lower():
                    alerted.add(ex["id"])
                    _state["alerted_ids"].append(ex["id"])
                    continue
                alerted.add(ex["id"])
                _state["alerted_ids"].append(ex["id"])
                new_alerts.append((
                    "导表失败",
                    f"{ex['project'] or ex['service']} {ex['kind']}",
                    ex["result"] or "请检查导表日志",
                    None,
                ))
    save_state()
    for title, sub, body, speak in new_alerts[:3]:
        try:
            notify_fn(title, sub, body, speak)
        except Exception:
            pass
    return payload()


def build_pipeline_summary(build_groups, uploads, allowed_projects=None):
    """把构建状态和包包上传状态按项目合并成「构建 → 上传 → 可提审」视图。"""
    allowed = set(allowed_projects) if allowed_projects is not None else None
    by_proj = {}
    for g in (build_groups or []):
        p = g.get("project") or g.get("folder") or ""
        if not p or (allowed is not None and p not in allowed):
            continue
        latest_ok = next((j for j in (g.get("jobs") or []) if j.get("status") == "success"), None)
        latest_fail = next((j for j in (g.get("jobs") or []) if j.get("status") == "failure"), None)
        by_proj[p] = {
            "project": p,
            "build_status": "failure" if g.get("has_recent_failure") else ("running" if g.get("has_active_running") else ("success" if latest_ok else "unknown")),
            "build_time": (latest_fail or latest_ok or {}).get("time", ""),
            "build_num": (latest_fail or latest_ok or {}).get("number", ""),
            "build_job": (latest_fail or latest_ok or {}).get("job", ""),
            "upload_status": "none",
            "upload_time": "",
            "upload_platform": "",
            "upload_collision": False,
            "upload_artifact": "",
            "upload_summary": "",
            "ready_to_submit": False,
        }
    for u in (uploads or []):
        p = u.get("project") or ""
        if not p or (allowed is not None and p not in allowed):
            continue
        row = by_proj.setdefault(p, {
            "project": p, "build_status": "unknown", "build_time": "", "build_num": "", "build_job": "",
            "upload_status": "none", "upload_time": "", "upload_platform": "", "upload_collision": False,
            "upload_artifact": "", "upload_summary": "", "ready_to_submit": False,
        })
        if not row["upload_time"] or u["time"] > row["upload_time"]:
            row["upload_status"] = u["status"]
            row["upload_time"] = u["time"]
            row["upload_platform"] = u["platform"]
            row["upload_collision"] = bool(u["collision"])
            row["upload_artifact"] = u.get("artifact") or u.get("target") or ""
            row["upload_summary"] = u.get("suggest") or u.get("summary") or ""
            row["ready_to_submit"] = (u["status"] == "uploaded" and u["platform"] in ("iOS", "Android"))
    out = list(by_proj.values())
    out.sort(key=lambda r: (
        0 if r["upload_collision"] else (1 if r["upload_status"] == "failed" or r["build_status"] == "failure" else (2 if r["ready_to_submit"] else 3)),
        r["upload_time"] or r["build_time"],
    ), reverse=False)
    return out


def payload(allowed_projects=None):
    with lock:
        uploads = list(_state["uploads"])
        exports = list(_state["exports"])
        srv = list(_state["server_builds"])
        updated_at = _state["updated_at"]
    if allowed_projects is not None:
        allowed = set(allowed_projects)
        uploads = [u for u in uploads if (u.get("project") or "") in allowed]
        exports = [e for e in exports if (e.get("project") or "") in allowed]
        srv = [s for s in srv if (s.get("project") or "") in allowed]
    collisions = sum(1 for u in uploads if u.get("collision"))
    up_fail = sum(1 for u in uploads if u.get("status") == "failed")
    ex_fail = sum(1 for e in exports if e.get("status") == "failed")
    sb_fail = sum(1 for s in srv if s.get("status") == "failed")
    return {
        "uploads": uploads,
        "exports": exports,
        "server_builds": srv,
        "updated_at": updated_at,
        "summary": {
            "upload_collisions": collisions,
            "upload_failures": up_fail,
            "export_failures": ex_fail,
            "server_failures": sb_fail,
            "prod_releases": sum(1 for s in srv if s.get("is_prod") and s.get("status") == "success"),
        },
    }


def loop(project_of, notify_fn, my_projects, interval=25):
    load_state()
    while True:
        try:
            refresh(project_of=project_of, notify_fn=notify_fn, my_projects=my_projects())
        except Exception as ex:
            print(f"[feeds] {ex}", flush=True)
        time.sleep(interval)
