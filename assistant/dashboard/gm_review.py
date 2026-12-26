"""GM 正式服资源审核业务层：项目映射、后台轮询、提醒去重、两步审批闸门与本地审计日志。

安全铁律：
  - 所有写操作（approve / reject / rollback / delete）必须经过 preview_action → 用户确认 → apply_plan(confirm=True)。
  - apply_plan 消费一次性本地 plan 记录（10 分钟过期），防双击并发，失败绝不自动重试。
  - 项目映射仅支持显式 gm_app 或规范化精确匹配，绝不做模糊子串猜测。
"""
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime

import gm_mcp
import platform_compat

DATA_DIR = platform_compat.default_data_dir()
STATE_FILE = os.path.join(DATA_DIR, "gm_review_state.json")
AUDIT_FILE = os.path.join(DATA_DIR, "gm_review_audit.jsonl")
DETAIL_CACHE_FILE = os.path.join(DATA_DIR, "gm_review_details.json")
EVENTS_FILE = os.path.join(DATA_DIR, "logs", "events.jsonl")

CDN_NOTIF_RE = re.compile(r"动态资源发布结果通知[：:]\s*(回滚成功[，,]\s*)?([^/\s]+)/([^/\s]+)/([^/\s]+)/(.+)")
CDN_MATCH_WINDOW_SEC = 6 * 3600

TERMINAL_STATUSES = (3, 9, 11, 15, 17)
DETAIL_LIVE_TTL_SEC = 20
MAX_DETAIL_CACHE = 300

POLL_INTERVAL_SEC = 300
APPS_TTL_SEC = 1800
MIN_REFRESH_GAP_SEC = 15
PLAN_TTL_SEC = 600
MAX_ALERTED_IDS = 500

STATUS_META = {
    0: ("待审核", "pending"),
    3: ("审批失败", "failed"),
    7: ("上传中", "in_progress"),
    9: ("上传成功", "done"),
    11: ("上传失败", "failed"),
    13: ("回退中", "in_progress"),
    15: ("回退成功", "done"),
    17: ("回退失败", "failed"),
}
PENDING_STATUSES = (0,)
FAILED_STATUSES = (3, 11, 17)
IN_PROGRESS_STATUSES = (7, 13)

INACCESSIBLE_RETRY_SEC = 86400   # 不可访问项目 24 小时后再自动探测一次；手动强制刷新也会重探
INACCESSIBLE_PATTERNS = (
    "当前无法访问",
    "http 503",
    "http 403",
    "http 404",
    "invalid admin info",
    "拒绝了身份",
    "已被关闭",
    "没有权限",
    "无权限",
)

_lock = threading.RLock()
_hooks = {
    "projects": lambda: [],
    "notify": lambda title, subtitle, body, spoken=None: None,
}
_state = {
    "apps": [],
    "apps_fetched_at": 0.0,
    "items_by_app": {},   # app -> [normalized publish dict]
    "inaccessible_apps": {},  # app -> {reason, at, short}
    "user_hidden_apps": [],   # 用户手动从资源审核移除/隐藏的 GM app slug
    "app_labels": {},         # app -> 自定义显示名称（仅影响资源审核，不改动 CSM projects.json）
    "upload_timings": {},     # "app:id" -> {approved_at, finished_at, upload_duration_sec}
    "alerted_ids": [],
    "last_sync": "",
    "last_sync_ts": 0.0,
    "last_error": "",
    "syncing": False,
    "rev": "",
}
_plans = {}   # plan_id -> {plan_id, app, id, action, remark, created_at, expires_at, status, preview}
_detail_cache = {}   # "app:id" -> {fetched_at, status, detail}
_progress_cache = {} # "app:id" -> {checked_at, data}
_detail_loaded = False
_cdn_cache = {"sig": None, "items": []}
_loaded = False
_wake = threading.Event()


def init(*, projects_fn=None, notify_fn=None):
    if projects_fn is not None:
        _hooks["projects"] = projects_fn
    if notify_fn is not None:
        _hooks["notify"] = notify_fn
    load_state()


def _now():
    return time.time()


def _iso_now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _norm_key(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _extract_list(raw, keys=("apps", "items", "list", "data", "records", "results")):
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for k in keys:
            v = raw.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                for nk in keys:
                    if isinstance(v.get(nk), list):
                        return v[nk]
    return []


def _pick(d, *keys, default=""):
    if not isinstance(d, dict):
        return default
    for k in keys:
        if k in d and d[k] is not None and d[k] != "":
            return d[k]
    return default


def _status_int(val):
    try:
        return int(val)
    except (TypeError, ValueError):
        return -1


def normalize_app(raw_item):
    if isinstance(raw_item, str):
        return {"app": raw_item.strip(), "name": raw_item.strip(), "raw": {"app": raw_item.strip()}}
    if not isinstance(raw_item, dict):
        return {"app": "", "name": "", "raw": raw_item}
    slug = str(_pick(raw_item, "app", "app_id", "code", "id", default="")).strip()
    name = str(_pick(raw_item, "name", "display_name", "title", "app_name", default=slug)).strip()
    return {"app": slug, "name": name or slug, "raw": raw_item}


def _classify_app_error(err_msg):
    """判定某个 app 的错误是否属于「项目已关闭 / 无权限 / 不可访问」。返回简短原因，空串表示临时/未知错误。"""
    s = str(err_msg or "")
    low = s.lower()
    if not any(p in low for p in INACCESSIBLE_PATTERNS):
        return ""
    if "503" in low or "已被关闭" in s or "当前无法访问" in s:
        return "GM 服务已关闭或不可访问 (503)"
    if "invalid admin info" in low or "拒绝了身份" in s:
        return "无 GM 身份权限"
    if "403" in low or "无权限" in s or "没有权限" in s:
        return "无访问权限 (403)"
    if "404" in low:
        return "项目不存在 (404)"
    return "不可访问"


def _fmt_local_time(raw):
    s = str(raw or "").strip()
    if not s:
        return ""
    if re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", s):
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is not None:
                dt = dt.astimezone()
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return s
    return s


def normalize_publish(raw_item, app="", project=""):
    if not isinstance(raw_item, dict):
        return {
            "id": "", "app": app, "project": project, "platform": "", "code_num": "",
            "scene": "", "scene_text": "", "status": -1, "status_label": "未知", "status_group": "other",
            "applicant": "", "applicant_email": "", "approver": "", "remark": "", "approve_remark": "",
            "diff_url": "", "created_at": "", "updated_at": "", "raw": raw_item,
        }
    st = _status_int(_pick(raw_item, "status", "state", default=-1))
    meta_label, group = STATUS_META.get(st, (f"状态 {st}" if st >= 0 else "未知", "other"))
    status_label = str(_pick(raw_item, "status_text", "status_label", default=meta_label)).strip() or meta_label
    pid = str(_pick(raw_item, "id", "_id", "publish_id", default="")).strip()
    resolved_app = str(_pick(raw_item, "app", default=app)).strip()
    created_raw = _pick(raw_item, "created_at", "create_time", "createdAt", "submit_time", default="")
    updated_raw = _pick(raw_item, "updated_at", "update_time", "updatedAt", "audit_time", default="")
    return {
        "id": pid,
        "app": resolved_app,
        "project": project,
        "platform": str(_pick(raw_item, "platform", default="")).strip(),
        "code_num": _pick(raw_item, "code_num", "codeNum", "code", default=""),
        "scene": str(_pick(raw_item, "scene", "type", default="")).strip(),
        "scene_text": str(_pick(raw_item, "scene_text", default="")).strip(),
        "status": st,
        "status_label": status_label,
        "status_group": group,
        "applicant": str(_pick(raw_item, "applicant", "creator", "submitter", "create_user", default="")).strip(),
        "applicant_email": str(_pick(raw_item, "applicant_email", default="")).strip(),
        "approver": str(_pick(raw_item, "approver", "reviewer", "audit_user", default="")).strip(),
        "remark": str(_pick(raw_item, "apply_remark", "remark", "note", "comment", "reason", default="")).strip(),
        "approve_remark": str(_pick(raw_item, "approve_remark", default="")).strip(),
        "fail_reason": str(_pick(raw_item, "fail_reason", "error", "err_msg", default="")).strip(),
        "diff_url": str(_pick(raw_item, "diff_url", default="")).strip(),
        "created_at": _fmt_local_time(created_raw),
        "updated_at": _fmt_local_time(updated_raw),
        "raw": raw_item,
    }


def match_project(app_item, csm_projects):
    """严格映射 GM app 到 CSM 项目：显式 gm_app > 规范化精确匹配 > 未绑定。"""
    slug = (app_item.get("app") or "").strip()
    name = (app_item.get("name") or "").strip()
    slug_low = slug.lower()
    gm_keys = {k for k in (_norm_key(slug), _norm_key(name)) if k}

    # 1. 显式 gm_app 字段（优先级最高）
    for p in csm_projects or []:
        if not isinstance(p, dict):
            continue
        gm_app = str(p.get("gm_app") or "").strip()
        if gm_app and gm_app.lower() == slug_low:
            return {"project": p.get("name") or "", "mapped_by": "gm_app", "unmapped": False}

    # 2. 规范化名称/别名精确匹配（不做模糊子串猜测）
    for p in csm_projects or []:
        if not isinstance(p, dict):
            continue
        pname = str(p.get("name") or "").strip()
        cands = [pname] + [str(a).strip() for a in (p.get("aliases") or []) if str(a).strip()]
        cand_keys = {_norm_key(c) for c in cands if _norm_key(c)}
        if gm_keys and (gm_keys & cand_keys):
            return {"project": pname, "mapped_by": "exact", "unmapped": False}

    return {"project": "", "mapped_by": "", "unmapped": True}


def load_state():
    global _loaded
    with _lock:
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                if isinstance(saved.get("apps"), list):
                    _state["apps"] = saved["apps"]
                if isinstance(saved.get("items_by_app"), dict):
                    _state["items_by_app"] = saved["items_by_app"]
                if isinstance(saved.get("inaccessible_apps"), dict):
                    _state["inaccessible_apps"] = saved["inaccessible_apps"]
                if isinstance(saved.get("user_hidden_apps"), list):
                    _state["user_hidden_apps"] = [str(x).strip() for x in saved["user_hidden_apps"] if str(x).strip()]
                if isinstance(saved.get("app_labels"), dict):
                    _state["app_labels"] = {str(k).strip(): str(v).strip() for k, v in saved["app_labels"].items() if str(k).strip() and str(v).strip()}
                if isinstance(saved.get("upload_timings"), dict):
                    _state["upload_timings"] = saved["upload_timings"]
                if isinstance(saved.get("alerted_ids"), list):
                    _state["alerted_ids"] = saved["alerted_ids"][-MAX_ALERTED_IDS:]
                _state["last_sync"] = str(saved.get("last_sync") or "")
                _state["apps_fetched_at"] = float(saved.get("apps_fetched_at") or 0)
                _state["rev"] = str(saved.get("rev") or "")
        except (OSError, ValueError):
            pass
        _loaded = True


def _save_state():
    parent = os.path.dirname(STATE_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _lock:
        snap = {
            "apps": _state["apps"],
            "apps_fetched_at": _state["apps_fetched_at"],
            "items_by_app": _state["items_by_app"],
            "inaccessible_apps": _state["inaccessible_apps"],
            "user_hidden_apps": _state["user_hidden_apps"],
            "app_labels": _state["app_labels"],
            "upload_timings": _state["upload_timings"],
            "alerted_ids": _state["alerted_ids"][-MAX_ALERTED_IDS:],
            "last_sync": _state["last_sync"],
            "rev": _state["rev"],
        }
    tmp = f"{STATE_FILE}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def reset_runtime_cache():
    """仅测试用。"""
    global _loaded, _detail_loaded
    with _lock:
        _state.update({
            "apps": [],
            "apps_fetched_at": 0.0,
            "items_by_app": {},
            "inaccessible_apps": {},
            "user_hidden_apps": [],
            "app_labels": {},
            "upload_timings": {},
            "alerted_ids": [],
            "last_sync": "",
            "last_sync_ts": 0.0,
            "last_error": "",
            "syncing": False,
            "rev": "",
        })
        _plans.clear()
        _detail_cache.clear()
        _progress_cache.clear()
        _cdn_cache["sig"] = None
        _cdn_cache["items"] = []
        _detail_loaded = False
        _loaded = False


def _load_detail_cache():
    global _detail_loaded
    with _lock:
        if _detail_loaded:
            return
        try:
            with open(DETAIL_CACHE_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                _detail_cache.update(raw)
        except (OSError, ValueError):
            pass
        _detail_loaded = True


def _save_detail_cache():
    parent = os.path.dirname(DETAIL_CACHE_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _lock:
        if len(_detail_cache) > MAX_DETAIL_CACHE:
            ordered = sorted(_detail_cache.items(), key=lambda kv: float((kv[1] or {}).get("fetched_at") or 0))
            for k, _ in ordered[:-MAX_DETAIL_CACHE]:
                _detail_cache.pop(k, None)
        snap = dict(_detail_cache)
    tmp = f"{DETAIL_CACHE_FILE}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, DETAIL_CACHE_FILE)
    except OSError:
        pass


def _parse_local_dt(raw):
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if "T" in s:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _norm_plat(p):
    low = str(p or "").strip().lower()
    return "iphone" if low == "ios" else low


def _load_cdn_notifications():
    """从 logs/events.jsonl 增量缓存「动态资源发布结果通知」上传成功事件（按 mtime+size 缓存）。"""
    try:
        st = os.stat(EVENTS_FILE)
    except OSError:
        return []
    sig = (st.st_mtime_ns, st.st_size)
    with _lock:
        if _cdn_cache["sig"] == sig:
            return list(_cdn_cache["items"])
    items = []
    try:
        with open(EVENTS_FILE, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "动态资源发布结果通知" not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                txt = str(e.get("content") or "")
                m = CDN_NOTIF_RE.search(txt)
                if not m or m.group(1):
                    # 忽略「回滚成功」通知
                    continue
                tail = m.group(5) or ""
                if "上传成功" not in tail:
                    continue
                t_raw = e.get("time") or e.get("timestamp") or e.get("when") or e.get("create_time") or ""
                dt = _parse_local_dt(t_raw)
                if not dt:
                    continue
                items.append({
                    "key": _norm_key(m.group(2)),
                    "plat": _norm_plat(m.group(3)),
                    "ver": m.group(4).strip(),
                    "time": dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "dt": dt,
                    "chat": str(e.get("chat") or e.get("conversation_title") or "").strip(),
                    "msg": tail.strip(),
                })
    except OSError:
        return []
    with _lock:
        _cdn_cache["sig"] = sig
        _cdn_cache["items"] = items
    return list(items)


def _match_cdn_notification(slug, pub_obj, notifs=None):
    """按项目名 + 平台 + 时间窗口（updated_at 后 6 小时内）匹配钉钉 CDN 清缓存完成通知。"""
    if not isinstance(pub_obj, dict):
        return None
    if _status_int(pub_obj.get("status", -1)) != 9:
        return None
    ut = _parse_local_dt(pub_obj.get("updated_at") or pub_obj.get("update_time"))
    if not ut:
        return None
    app_key = _norm_key(slug)
    plat = _norm_plat(pub_obj.get("platform"))
    if not app_key or not plat:
        return None
    remark_norm = _norm_key(pub_obj.get("apply_remark") or pub_obj.get("remark") or "")
    pool = _load_cdn_notifications() if notifs is None else notifs
    best = None
    for n in pool:
        if n["key"] != app_key or n["plat"] != plat:
            continue
        diff = (n["dt"] - ut).total_seconds()
        if diff < 0 or diff > CDN_MATCH_WINDOW_SEC:
            continue
        # 若备注里包含版本号则优先匹配，其次取时间最接近的
        ver_norm = _norm_key(n["ver"])
        ver_match = 1 if (ver_norm and ver_norm in remark_norm) else 0
        score = (-ver_match, diff)
        if best is None or score < best[0]:
            best = (score, int(round(diff)), n)
    if not best:
        return None
    _, dur_sec, n = best
    return {
        "upload_duration_sec": dur_sec,
        "cdn_done_at": n["time"],
        "cdn_version": n["ver"],
        "cdn_chat": n["chat"],
        "source": "dingtalk_cdn",
    }


def check_progress(app, pub_id):
    """查询上传中申请的进度并缓存最新快照（供列表与详情共用）。"""
    app = str(app or "").strip()
    pub_id = str(pub_id or "").strip()
    if not app or not pub_id:
        raise ValueError("app 和 id 不能为空")
    data = gm_mcp.check_resource_publish_progress(app, pub_id)
    with _lock:
        _progress_cache[f"{app}:{pub_id}"] = {"checked_at": _iso_now(), "checked_ts": _now(), "data": data}
    return data


def _attach_timing(it, slug, pub_id):
    with _lock:
        prog = dict(_progress_cache.get(f"{slug}:{pub_id}") or {})
        tm = dict((_state.get("upload_timings") or {}).get(f"{slug}:{pub_id}") or {})
    if prog and _status_int(it.get("status", -1)) == 7:
        it["progress"] = prog
    if tm.get("upload_duration_sec") is not None:
        tm["source"] = "csm"
        it["upload_timing"] = tm
        it["upload_duration_sec"] = tm["upload_duration_sec"]
        return it
    cdn = _match_cdn_notification(slug, it)
    if cdn:
        it["upload_timing"] = cdn
        it["upload_duration_sec"] = cdn["upload_duration_sec"]
        it["cdn_done_at"] = cdn["cdn_done_at"]
    return it


def _track_timing_transition(slug, pub_id, new_status):
    key = f"{slug}:{pub_id}"
    with _lock:
        tm = _state["upload_timings"].get(key)
        if not tm or not tm.get("approved_at") or tm.get("finished_at"):
            return False
        if int(new_status) in (9, 11, 3):
            fin = _now()
            tm["finished_at"] = fin
            tm["upload_duration_sec"] = max(0, int(round(fin - float(tm["approved_at"]))))
            return True
    return False


def _resolve_timing_for_detail(app, pub_id, detail):
    key = f"{app}:{pub_id}"
    with _lock:
        tm = dict((_state.get("upload_timings") or {}).get(key) or {})
    if tm.get("upload_duration_sec") is not None:
        tm["source"] = "csm"
        return tm
    pub_obj = detail.get("publish") if isinstance(detail, dict) and isinstance(detail.get("publish"), dict) else (detail if isinstance(detail, dict) else {})
    cdn = _match_cdn_notification(app, pub_obj)
    return cdn or tm


def get_publish_detail(app, pub_id, force=False):
    """带持久化缓存的详情读取：终态申请（上传成功/失败/回退成功/失败/审批失败）缓存后秒开。"""
    app = str(app or "").strip()
    pub_id = str(pub_id or "").strip()
    if not app or not pub_id:
        raise ValueError("app 和 id 不能为空")
    _load_detail_cache()
    key = f"{app}:{pub_id}"
    now = _now()
    if not force:
        with _lock:
            hit = _detail_cache.get(key)
        if hit and isinstance(hit.get("detail"), dict):
            st = int(hit.get("status", -1))
            age = now - float(hit.get("fetched_at") or 0)
            if st in TERMINAL_STATUSES or age < DETAIL_LIVE_TTL_SEC:
                tm = _resolve_timing_for_detail(app, pub_id, hit["detail"])
                return {"ok": True, "env": "prod", "app": app, "id": pub_id, "detail": hit["detail"], "upload_timing": tm, "cached": True}

    detail = gm_mcp.get_resource_publish(app, pub_id)
    pub_obj = detail.get("publish") if isinstance(detail, dict) and isinstance(detail.get("publish"), dict) else (detail if isinstance(detail, dict) else {})
    st = _status_int(pub_obj.get("status", -1))
    if _track_timing_transition(app, pub_id, st):
        _save_state()
    with _lock:
        _detail_cache[key] = {"fetched_at": now, "status": st, "detail": detail}
    _save_detail_cache()
    tm = _resolve_timing_for_detail(app, pub_id, detail)
    return {"ok": True, "env": "prod", "app": app, "id": pub_id, "detail": detail, "upload_timing": tm, "cached": False}


def clear_cache():
    with _lock:
        _state["apps"] = []
        _state["apps_fetched_at"] = 0.0
        _state["items_by_app"] = {}
        _state["inaccessible_apps"] = {}
        _state["last_sync"] = ""
        _state["last_sync_ts"] = 0.0
        _state["last_error"] = ""
        _state["rev"] = ""
        _plans.clear()
    _save_state()


def _counts_for_items(items):
    pending = sum(1 for x in items if x.get("status") in PENDING_STATUSES)
    failed = sum(1 for x in items if x.get("status") in FAILED_STATUSES)
    in_prog = sum(1 for x in items if x.get("status") in IN_PROGRESS_STATUSES)
    return pending, failed, in_prog


def _compute_rev(items_by_app, last_error=""):
    parts = []
    for app in sorted(items_by_app.keys()):
        for it in items_by_app[app]:
            parts.append(f"{app}:{it.get('id')}:{it.get('status')}:{it.get('updated_at')}")
    raw = "|".join(parts) + "#" + str(last_error or "")
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def set_app_label(app, label=""):
    """设置 GM 项目在「资源审核」里的自定义显示名（不修改 CSM 项目配置）。"""
    slug = str(app or "").strip()
    if not slug:
        raise ValueError("app 不能为空")
    lbl = str(label or "").strip()
    with _lock:
        if lbl:
            _state["app_labels"][slug] = lbl
        else:
            _state["app_labels"].pop(slug, None)
        _state["rev"] = _compute_rev(_state["items_by_app"], _state["last_error"] + ":" + json.dumps(_state["app_labels"], sort_keys=True, ensure_ascii=False))
    _save_state()
    return {"ok": True, "app": slug, "label": lbl}


def set_app_hidden(app, hidden=True):
    slug = str(app or "").strip()
    if not slug:
        raise ValueError("app 不能为空")
    with _lock:
        cur = [x for x in _state["user_hidden_apps"] if x != slug]
        if hidden:
            cur.append(slug)
        _state["user_hidden_apps"] = cur
        _state["rev"] = _compute_rev(_state["items_by_app"], _state["last_error"] + ":" + ",".join(sorted(cur)))
    _save_state()
    return {"ok": True, "app": slug, "hidden": bool(hidden)}


def list_apps(force_refresh=False, include_inaccessible=False, include_hidden=False):
    if not _loaded:
        load_state()
    csm_projects = _hooks["projects"]() or []
    need_fetch = force_refresh or not _state["apps"] or (_now() - _state["apps_fetched_at"] > APPS_TTL_SEC)
    if need_fetch and gm_mcp.auth_status().get("auth_ok"):
        raw = gm_mcp.list_my_apps()
        parsed = [normalize_app(x) for x in _extract_list(raw)]
        parsed = [x for x in parsed if x.get("app")]
        with _lock:
            _state["apps"] = parsed
            _state["apps_fetched_at"] = _now()
        _save_state()

    with _lock:
        raw_apps = list(_state["apps"])
        items_by_app = dict(_state["items_by_app"])
        inacc = dict(_state["inaccessible_apps"])
        user_hidden = set(_state["user_hidden_apps"])
        labels = dict(_state["app_labels"])

    out = []
    for item in raw_apps:
        slug = item["app"]
        if not include_inaccessible and slug in inacc:
            continue
        if not include_hidden and slug in user_hidden:
            continue
        m = match_project(item, csm_projects)
        its = items_by_app.get(slug) or []
        p_cnt, f_cnt, ip_cnt = _counts_for_items(its)
        latest_ts = max(
            (_fmt_local_time(x.get("updated_at") or x.get("created_at") or "") for x in its),
            default="",
        )
        custom_label = labels.get(slug) or ""
        entry = {
            "app": slug,
            "name": item["name"],
            "label": custom_label,
            "display_name": custom_label or m["project"] or item["name"] or slug,
            "project": m["project"],
            "mapped_by": m["mapped_by"],
            "unmapped": m["unmapped"],
            "pending": p_cnt,
            "failed": f_cnt,
            "in_progress": ip_cnt,
            "total": len(its),
            "latest_updated_at": latest_ts,
            "accessible": slug not in inacc,
            "user_hidden": slug in user_hidden,
        }
        if slug in inacc:
            entry["inaccessible_reason"] = inacc[slug].get("short") or "不可访问"
        out.append(entry)
    # 严格按最近更新时间降序排列（无记录的放最后，按名称兜底）
    with_ts = sorted([x for x in out if x["latest_updated_at"]], key=lambda x: x["latest_updated_at"], reverse=True)
    no_ts = sorted([x for x in out if not x["latest_updated_at"]], key=lambda x: (x["project"] or x["app"]).lower())
    return with_ts + no_ts


def _project_for_app(app_slug):
    csm_projects = _hooks["projects"]() or []
    with _lock:
        app_item = next((a for a in _state["apps"] if a.get("app") == app_slug), {"app": app_slug, "name": app_slug})
    return match_project(app_item, csm_projects)["project"]


def _apps_for_project(project_name):
    apps = list_apps(force_refresh=False)
    want = str(project_name or "").strip().lower()
    return [a["app"] for a in apps if (a.get("project") or "").lower() == want]


def _matches_filters(it, *, platform="", status=None, code_num=None, applicant="", approver=""):
    if platform and str(it.get("platform") or "").lower() != str(platform).strip().lower():
        return False
    if status is not None and str(status) != "":
        try:
            if int(it.get("status", -1)) != int(status):
                return False
        except (TypeError, ValueError):
            pass
    if code_num is not None and str(code_num) != "":
        try:
            if int(it.get("code_num", -1)) != int(code_num):
                return False
        except (TypeError, ValueError):
            return False
    if applicant and not str(it.get("applicant") or "").lower().startswith(str(applicant).strip().lower()):
        return False
    if approver and not str(it.get("approver") or "").lower().startswith(str(approver).strip().lower()):
        return False
    return True


def query_publishes(*, app="", project="", platform="", status=None, code_num=None,
                    applicant="", approver="", page=1, limit=20, live=False):
    """查询发布申请。优先走本地缓存并统一附加 CDN 上传耗时/进度，确保全部与单项目视图字段一致且秒开。"""
    app = str(app or "").strip()
    with _lock:
        cache_snapshot = {k: list(v) for k, v in _state["items_by_app"].items()}
        has_cache = bool(_state["last_sync"])

    if app:
        if has_cache and not live and app in cache_snapshot and int(page or 1) == 1:
            proj = _project_for_app(app)
            items = []
            for raw_it in cache_snapshot.get(app) or []:
                it = normalize_publish(raw_it.get("raw") or raw_it, app=app, project=proj)
                _attach_timing(it, app, it["id"])
                if _matches_filters(it, platform=platform, status=status, code_num=code_num, applicant=applicant, approver=approver):
                    items.append(it)
            items.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
            return {"ok": True, "env": "prod", "app": app, "items": items, "total": len(items), "page": 1, "limit": int(limit or 20), "source": "cache"}
        raw = gm_mcp.list_resource_publishes(
            app,
            platform=platform or None,
            status=status,
            code_num=code_num,
            applicant=applicant or None,
            approver=approver or None,
            page=page,
            limit=limit,
        )
        proj = _project_for_app(app)
        items = []
        for x in _extract_list(raw):
            it = normalize_publish(x, app=app, project=proj)
            _attach_timing(it, app, it["id"])
            items.append(it)
        total = raw.get("total") if isinstance(raw, dict) and isinstance(raw.get("total"), int) else len(items)
        return {"ok": True, "env": "prod", "app": app, "items": items, "total": total, "page": int(page or 1), "limit": int(limit or 20), "source": "live"}

    apps = list_apps(force_refresh=False, include_inaccessible=False)
    if project and project != "ALL":
        want = str(project).strip().lower()
        target_apps = [a["app"] for a in apps if (a.get("project") or "").lower() == want]
    else:
        target_apps = [a["app"] for a in apps]

    if has_cache and not live:
        merged = []
        for slug in target_apps:
            proj = _project_for_app(slug)
            for raw_it in cache_snapshot.get(slug) or []:
                # 旧缓存补齐最新规范化字段
                it = normalize_publish(raw_it.get("raw") or raw_it, app=slug, project=proj)
                _attach_timing(it, slug, it["id"])
                if _matches_filters(it, platform=platform, status=status, code_num=code_num, applicant=applicant, approver=approver):
                    merged.append(it)
        merged.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
        return {"ok": True, "env": "prod", "items": merged, "total": len(merged), "errors": [], "source": "cache"}

    merged = []
    errors = []
    per_app_limit = max(1, min(50, int(limit or 20)))
    for slug in target_apps:
        try:
            raw = gm_mcp.list_resource_publishes(
                slug,
                platform=platform or None,
                status=status,
                code_num=code_num,
                applicant=applicant or None,
                approver=approver or None,
                page=1,
                limit=per_app_limit,
            )
            proj = _project_for_app(slug)
            merged.extend(normalize_publish(x, app=slug, project=proj) for x in _extract_list(raw))
        except Exception as ex:
            if not _classify_app_error(ex):
                errors.append({"app": slug, "error": str(ex)})

    merged.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
    return {
        "ok": True,
        "env": "prod",
        "items": merged,
        "total": len(merged),
        "errors": errors,
        "source": "live",
    }


def _emit_alerts(new_alerts):
    if not new_alerts:
        return
    notify = _hooks["notify"]
    if len(new_alerts) > 3:
        pending_n = sum(1 for x in new_alerts if x.get("status") in PENDING_STATUSES)
        failed_n = sum(1 for x in new_alerts if x.get("status") in FAILED_STATUSES)
        parts = []
        if pending_n:
            parts.append(f"{pending_n} 条待审核")
        if failed_n:
            parts.append(f"{failed_n} 条异常失败")
        summary = "，".join(parts)
        notify(
            "Antigravity - GM 正式服资源审核",
            f"新增 {len(new_alerts)} 条动态资源记录",
            f"共 {summary}，请打开「资源审核」查看。",
            f"Antigravity 请确认：GM 正式服新增 {summary}，请及时审核。",
        )
        return
    for it in new_alerts:
        proj = it.get("project") or it.get("app")
        plat = it.get("platform") or ""
        code = it.get("code_num") or ""
        st_label = it.get("status_label") or ""
        sub = f"{proj} · {plat} · code {code}".strip(" ·")
        if it.get("status") in PENDING_STATUSES:
            notify(
                "Antigravity - GM 正式服待审核",
                sub,
                f"申请人：{it.get('applicant') or '未知'}；状态：{st_label}",
                f"Antigravity 请确认：GM 正式服 {proj} 有新的 {plat} 资源待审核。",
            )
        else:
            notify(
                "Antigravity - GM 正式服资源异常",
                sub,
                f"状态：{st_label}，请及时检查。",
                f"Antigravity 请确认：GM 正式服 {proj} 资源发布出现{st_label}。",
            )


def sync_once(force=False, force_apps=False):
    """执行一次后台轮询，返回 summary()。"""
    if not _loaded:
        load_state()
    if not gm_mcp.auth_status().get("auth_ok"):
        return summary()
    with _lock:
        if _state["syncing"]:
            return summary()
        if not force and _state["last_sync_ts"] and (_now() - _state["last_sync_ts"] < MIN_REFRESH_GAP_SEC):
            return summary()
        _state["syncing"] = True

    try:
        apps = list_apps(force_refresh=force_apps, include_inaccessible=True)
        new_items_by_app = {}
        new_alerts = []
        errors = []
        now_ts = _now()
        with _lock:
            alerted = list(_state["alerted_ids"])
            alerted_set = set(alerted)
            inacc = dict(_state["inaccessible_apps"])

        for a in apps:
            slug = a["app"]
            proj = a.get("project") or ""
            prev_inacc = inacc.get(slug)
            if prev_inacc and not force_apps and (now_ts - float(prev_inacc.get("at") or 0) < INACCESSIBLE_RETRY_SEC):
                # 已知不可访问的项目跳过轮询，避免每次拖慢与刷报错
                continue
            dedup = {}
            try:
                # 先抓所有待审核（确保不因数量多掉出首页）
                raw_pending = gm_mcp.list_resource_publishes(slug, status=0, page=1, limit=50)
                for x in _extract_list(raw_pending):
                    it = normalize_publish(x, app=slug, project=proj)
                    if it["id"]:
                        dedup[it["id"]] = it
                # 再抓最近 20 条记录（覆盖上传中 / 失败 / 成功）
                raw_recent = gm_mcp.list_resource_publishes(slug, page=1, limit=20)
                for x in _extract_list(raw_recent):
                    it = normalize_publish(x, app=slug, project=proj)
                    if it["id"]:
                        dedup[it["id"]] = it
                # 能正常拉取：若曾标记不可访问则自动恢复
                inacc.pop(slug, None)
            except gm_mcp.GmAuthError as ex:
                errors.append(str(ex))
                break
            except Exception as ex:
                short_reason = _classify_app_error(ex)
                if short_reason:
                    inacc[slug] = {"short": short_reason, "reason": str(ex)[:300], "at": now_ts}
                    continue
                errors.append(f"{slug}: {ex}")
                # 临时错误：保留该 app 上次缓存
                with _lock:
                    prev = _state["items_by_app"].get(slug) or []
                new_items_by_app[slug] = prev
                continue

            its = sorted(
                dedup.values(),
                key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""),
                reverse=True,
            )
            new_items_by_app[slug] = its
            for it in its:
                if it["status"] == 7:
                    try:
                        check_progress(slug, it["id"])
                    except Exception:
                        pass
                else:
                    with _lock:
                        _progress_cache.pop(f"{slug}:{it['id']}", None)
                _track_timing_transition(slug, it["id"], it["status"])
                _attach_timing(it, slug, it["id"])
                if it["status"] in PENDING_STATUSES or it["status"] in FAILED_STATUSES:
                    key = f"{slug}:{it['id']}:{it['status']}"
                    if key not in alerted_set:
                        alerted_set.add(key)
                        alerted.append(key)
                        new_alerts.append(it)

        last_err = "；".join(errors[:3]) if errors else ""
        with _lock:
            _state["items_by_app"] = new_items_by_app
            _state["inaccessible_apps"] = inacc
            _state["alerted_ids"] = alerted[-MAX_ALERTED_IDS:]
            _state["last_sync"] = _iso_now()
            _state["last_sync_ts"] = _now()
            _state["last_error"] = last_err
            _state["rev"] = _compute_rev(new_items_by_app, last_err + ":" + ",".join(sorted(inacc.keys())))
        _save_state()
        if new_alerts:
            try:
                _emit_alerts(new_alerts)
            except Exception:
                pass
    except Exception as ex:
        with _lock:
            _state["last_error"] = str(ex)
    finally:
        with _lock:
            _state["syncing"] = False
    return summary()


def trigger_refresh(force_apps=False):
    threading.Thread(target=sync_once, kwargs={"force": True, "force_apps": force_apps}, daemon=True).start()
    return summary()


def loop():
    load_state()
    while True:
        try:
            if gm_mcp.auth_status().get("auth_ok"):
                sync_once(force=False)
        except Exception as ex:
            with _lock:
                _state["last_error"] = str(ex)
        _wake.wait(POLL_INTERVAL_SEC)
        _wake.clear()


def summary():
    if not _loaded:
        load_state()
    ast = gm_mcp.auth_status()
    with _lock:
        inacc = set(_state["inaccessible_apps"].keys())
        uhid = set(_state["user_hidden_apps"])
        excluded = inacc | uhid
        accessible_apps = [a for a in _state["apps"] if a.get("app") not in excluded]
        all_items = [it for app, its in _state["items_by_app"].items() if app not in excluded for it in its]
        pending, failed, in_prog = _counts_for_items(all_items)
        # 兼容旧状态文件里残留的「不可访问项目」文案，不在顶部误报系统故障
        raw_err = _state["last_error"] or ast.get("last_error") or ""
        if raw_err and any(p in raw_err.lower() for p in INACCESSIBLE_PATTERNS) and "401" not in raw_err:
            raw_err = ""
        return {
            "ok": True,
            "env": "prod",
            "env_label": "GM 正式服",
            "auth_ok": ast["auth_ok"],
            "needs_reauth": ast["needs_reauth"],
            "apps_count": len(accessible_apps),
            "hidden_apps_count": len(inacc),
            "user_hidden_count": len(uhid),
            "last_sync": _state["last_sync"],
            "last_error": raw_err,
            "syncing": _state["syncing"],
            "pending": pending,
            "failed": failed,
            "in_progress": in_prog,
            "rev": _state["rev"],
        }


# ---------- 强制两步审批闸门与审计日志 ----------

def _prune_plans():
    now = _now()
    stale = [pid for pid, p in _plans.items() if p.get("expires_at", 0) <= now or p.get("status") == "done"]
    for pid in stale:
        _plans.pop(pid, None)


def _append_audit(entry):
    parent = os.path.dirname(AUDIT_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False)
    try:
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def list_audit(limit=50):
    lim = max(1, min(200, int(limit or 50)))
    try:
        with open(AUDIT_FILE, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return []
    out = []
    for ln in reversed(lines[-lim:]):
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


def preview_action(app, pub_id, action, remark=""):
    app = str(app or "").strip()
    pub_id = str(pub_id or "").strip()
    action = str(action or "").strip().lower()
    remark = str(remark or "").strip()
    if action in ("approve", "reject") and len(remark) > 200:
        raise ValueError("审批备注不能超过 200 字")
    preview = gm_mcp.preview_resource_publish_action(app, pub_id, action, remark=remark)
    if not isinstance(preview, dict):
        raise gm_mcp.GmMcpError("预览返回格式异常，缺少 plan_id", code="bad_preview", raw=preview)
    plan_id = str(preview.get("plan_id") or "").strip()
    if not plan_id:
        raise gm_mcp.GmMcpError("预览结果未包含 plan_id，无法进入确认执行步骤", code="missing_plan_id", raw=preview)
    now = _now()
    rec = {
        "plan_id": plan_id,
        "app": app,
        "id": pub_id,
        "action": action,
        "remark": remark if action in ("approve", "reject") else "",
        "created_at": _iso_now(),
        "expires_at": int(now + PLAN_TTL_SEC),
        "status": "ready",
        "preview": preview,
    }
    with _lock:
        _prune_plans()
        _plans[plan_id] = rec
    return {
        "ok": True,
        "env": "prod",
        "plan_id": plan_id,
        "app": app,
        "id": pub_id,
        "action": action,
        "remark": rec["remark"],
        "expires_at": rec["expires_at"],
        "changes": preview.get("changes"),
        "impact": preview.get("impact"),
        "warnings": preview.get("warnings"),
        "preview": preview,
    }


def apply_plan(plan_id, confirm=False):
    if confirm is not True:
        raise ValueError("请先勾选并明确确认执行操作后再提交")
    plan_id = str(plan_id or "").strip()
    if not plan_id:
        raise ValueError("plan_id 不能为空")

    with _lock:
        rec = _plans.get(plan_id)
        if not rec:
            raise ValueError("未找到对应的预览计划，或已过期/已执行，请重新预览")
        if rec.get("expires_at", 0) <= _now():
            _plans.pop(plan_id, None)
            raise ValueError("预览计划已超过 10 分钟有效期，请重新预览")
        if rec.get("status") != "ready":
            raise ValueError("该预览计划正在执行或已使用，不能重复执行")
        rec["status"] = "executing"
        meta = dict(rec)

    ok = False
    result = None
    err_msg = ""
    try:
        result = gm_mcp.apply_resource_publish_change(plan_id)
        ok = True
    except Exception as ex:
        err_msg = str(ex)
    finally:
        with _lock:
            _plans.pop(plan_id, None)
        _append_audit({
            "time": _iso_now(),
            "env": "prod",
            "app": meta["app"],
            "id": meta["id"],
            "action": meta["action"],
            "remark": meta["remark"],
            "plan_id": plan_id,
            "ok": ok,
            "result": result if ok else None,
            "error": err_msg,
        })

    if ok:
        with _lock:
            _detail_cache.pop(f"{meta['app']}:{meta['id']}", None)
            if meta["action"] == "approve":
                _state["upload_timings"][f"{meta['app']}:{meta['id']}"] = {"approved_at": _now(), "finished_at": None, "upload_duration_sec": None}
        _save_state()
        _save_detail_cache()
        trigger_refresh(force_apps=False)
        return {
            "ok": True,
            "env": "prod",
            "plan_id": plan_id,
            "app": meta["app"],
            "id": meta["id"],
            "action": meta["action"],
            "result": result,
        }
    return {
        "ok": False,
        "env": "prod",
        "plan_id": plan_id,
        "app": meta["app"],
        "id": meta["id"],
        "action": meta["action"],
        "error": err_msg,
        "msg": err_msg,
    }
