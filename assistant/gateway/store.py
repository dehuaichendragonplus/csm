"""持久化状态与审计日志（state.json + history.jsonl）。"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime
from typing import Any

from . import compat


STATE_FILENAME = "state.json"
HISTORY_FILENAME = "history.jsonl"
MESSAGES_FILENAME = "messages.jsonl"

_MAX_SEEN_IDS = 2000
_MAX_SENT_IDS = 1000
_MAX_FINGERPRINTS = 500
_FINGERPRINT_TTL_SEC = 600
_MAX_MSG_MAP = 1000
_MAX_TASKS = 100


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _norm_fp_text(text: str) -> str:
    # 剥离 Markdown 标记与空白差异，提升自发消息指纹命中率
    s = re.sub(r"\s+", " ", (text or "").strip())
    return s[:400]


def text_fingerprint(text: str) -> str:
    norm = _norm_fp_text(text)
    if not norm:
        return ""
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:20]


def _empty_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "cost_usd": 0.0,
        "input": 0,
        "output": 0,
        "cache_create": 0,
        "cache_read": 0,
        "total": 0,
    }


def _add_bucket(dst: dict[str, Any], tokens: dict[str, Any] | None, cost_usd: float | None) -> None:
    dst["calls"] = int(dst.get("calls") or 0) + 1
    if cost_usd:
        dst["cost_usd"] = round(float(dst.get("cost_usd") or 0.0) + float(cost_usd), 6)
    t = tokens or {}
    for k in ("input", "output", "cache_create", "cache_read"):
        dst[k] = int(dst.get(k) or 0) + int(t.get(k) or 0)
    dst["total"] = dst["input"] + dst["output"] + dst["cache_create"] + dst["cache_read"]


def _default_state() -> dict[str, Any]:
    return {
        "initialized": False,
        "group_id": "",
        "cursor_ts": 0.0,
        "cursor_time": "",
        "seen_ids": [],
        "sent_ids": [],
        "sent_fingerprints": [],  # [[fp, ts], ...]
        "active_session": None,   # {"session_id", "cwd", "model", "updated_at", "turns"}（最近一次使用的会话，兼容旧 UI）
        "sessions": {},           # cwd -> {"session_id", "cwd", "model", "turns", "project", "updated_at"}（多项目并行）
        "route_recent": [],       # [{"ts", "project", "cwd", "text"}] 最近路由记录（供承接上下文 / AI 判定）
        "route_examples": [],     # [{"text", "project"}] 用户改派纠正样本
        "msg_scope": {},          # message_id -> {"cwd", "project"}（用户消息分配到的项目，供控制台按会话筛选）
        "msg_scope_order": [],
        "route_pinned": "",       # /project 固定的项目目录
        "route_pending": None,    # 待用户确认的分配 {"tag", "text", "options": [cwd], "names": [..], "ts", "msg"}
        "tasks": {},              # task_id -> task dict
        "task_order": [],         # [task_id, ...] newest last
        "msg_map": {},            # short_tag or message_id -> {"kind", "id", "session_id", "cwd"}
        "msg_map_order": [],
        "owner": {},              # {"user_id", "user_name", "open_dingtalk_id", "corp_id"}
        "usage_total": _empty_bucket(),
        "usage_session": _empty_bucket(),
        "usage_daily": {},        # YYYY-MM-DD -> bucket
        "usage_by_model": {},     # model -> bucket
        "inflight": {},           # cwd -> {"project", "prompts": [..], "reply_to", "ts"}（重启后自动续接）
        "route_stats": {},        # YYYY-MM-DD -> {"total", "auto", "asked", "reassigned", "merged", "by_source": {..}}
        "schedules": [],          # [{"id", "spec", "text", "project", "next_ts", "last_ts", "enabled"}]
        "restart_pending": None,  # {"ts", "reply_to"} /restart 发起后，重启完成时回报
        "closeloop": {},          # tag -> {"source", "reply", "project", "ts"} 待确认的需求闭环回复
        "fanout": {},             # gid -> {"text", "items": {cwd: {"project", "status", "summary"}}, "ts"}
    }


class GatewayStore:
    def __init__(self, data_dir: str):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.state_path = os.path.join(self.data_dir, STATE_FILENAME)
        self.history_path = os.path.join(self.data_dir, HISTORY_FILENAME)
        self.messages_path = os.path.join(self.data_dir, MESSAGES_FILENAME)
        self._lock = threading.RLock()
        self._state = self._load()

    def _load(self) -> dict[str, Any]:
        raw = compat.read_json(self.state_path, {})
        st = _default_state()
        if isinstance(raw, dict):
            for k in st:
                if k in raw:
                    st[k] = raw[k]
        # 服务重启时把遗留 running 任务标记为 interrupted
        for t in (st.get("tasks") or {}).values():
            if isinstance(t, dict) and t.get("status") == "running":
                t["status"] = "error"
                t["error"] = "网关重启，任务被中断"
                t["finished_at"] = _now_str()
        return st

    def _save_unlocked(self) -> None:
        compat.atomic_write_json(self.state_path, self._state)

    def save(self) -> None:
        with self._lock:
            self._save_unlocked()

    def reset_for_group(self, group_id: str) -> None:
        """切换目标群时重置游标与已见 ID（保留任务历史以免误丢审计）。"""
        with self._lock:
            if self._state.get("group_id") != group_id:
                self._state["group_id"] = group_id
                self._state["initialized"] = False
                self._state["cursor_ts"] = 0.0
                self._state["cursor_time"] = ""
                self._state["seen_ids"] = []
                self._state["active_session"] = None
                self._save_unlocked()

    @property
    def initialized(self) -> bool:
        with self._lock:
            return bool(self._state.get("initialized"))

    def mark_initialized(self, cursor_ts: float = 0.0, cursor_time: str = "", seed_ids: list[str] | None = None) -> None:
        with self._lock:
            self._state["initialized"] = True
            if cursor_ts > float(self._state.get("cursor_ts") or 0):
                self._state["cursor_ts"] = float(cursor_ts)
            if cursor_time:
                self._state["cursor_time"] = cursor_time
            if seed_ids:
                seen = list(self._state.get("seen_ids") or [])
                seen_set = set(seen)
                for mid in seed_ids:
                    if mid and mid not in seen_set:
                        seen.append(mid)
                        seen_set.add(mid)
                self._state["seen_ids"] = seen[-_MAX_SEEN_IDS:]
            self._save_unlocked()

    def cursor_ts(self) -> float:
        with self._lock:
            return float(self._state.get("cursor_ts") or 0)

    def advance_cursor(self, ts: float, time_str: str = "") -> None:
        with self._lock:
            if ts > float(self._state.get("cursor_ts") or 0):
                self._state["cursor_ts"] = float(ts)
                if time_str:
                    self._state["cursor_time"] = time_str
                self._save_unlocked()

    def is_seen(self, message_id: str) -> bool:
        if not message_id:
            return False
        with self._lock:
            return message_id in (self._state.get("seen_ids") or [])

    def mark_seen(self, message_id: str) -> None:
        if not message_id:
            return
        with self._lock:
            seen = list(self._state.get("seen_ids") or [])
            if message_id not in seen:
                seen.append(message_id)
                self._state["seen_ids"] = seen[-_MAX_SEEN_IDS:]
                self._save_unlocked()

    def record_sent(self, message_id: str = "", text: str = "", now_ts: float | None = None) -> None:
        ts = time.time() if now_ts is None else now_ts
        with self._lock:
            if message_id:
                sids = list(self._state.get("sent_ids") or [])
                if message_id not in sids:
                    sids.append(message_id)
                    self._state["sent_ids"] = sids[-_MAX_SENT_IDS:]
            fp = text_fingerprint(text)
            if fp:
                fps = [
                    item
                    for item in (self._state.get("sent_fingerprints") or [])
                    if isinstance(item, list) and len(item) == 2 and ts - float(item[1]) <= _FINGERPRINT_TTL_SEC
                ]
                fps.append([fp, ts])
                self._state["sent_fingerprints"] = fps[-_MAX_FINGERPRINTS:]
            self._save_unlocked()

    def is_own_sent(self, message_id: str = "", text: str = "", now_ts: float | None = None) -> bool:
        ts = time.time() if now_ts is None else now_ts
        with self._lock:
            if message_id and message_id in (self._state.get("sent_ids") or []):
                return True
            fp = text_fingerprint(text)
            if not fp:
                return False
            for item in self._state.get("sent_fingerprints") or []:
                if isinstance(item, list) and len(item) == 2 and item[0] == fp and ts - float(item[1]) <= _FINGERPRINT_TTL_SEC:
                    return True
            return False

    def get_owner(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state.get("owner") or {})

    def set_owner(self, owner: dict[str, Any]) -> None:
        with self._lock:
            self._state["owner"] = dict(owner or {})
            self._save_unlocked()

    def get_active_session(self) -> dict[str, Any] | None:
        with self._lock:
            sess = self._state.get("active_session")
            return dict(sess) if isinstance(sess, dict) else None

    def set_active_session(self, session_id: str, cwd: str, model: str, turns: int = 1) -> None:
        with self._lock:
            self._state["active_session"] = {
                "session_id": session_id,
                "cwd": cwd,
                "model": model,
                "turns": turns,
                "updated_at": _now_str(),
            }
            self._save_unlocked()

    def clear_active_session(self) -> None:
        with self._lock:
            self._state["active_session"] = None
            self._state["sessions"] = {}
            self._state["usage_session"] = _empty_bucket()
            self._save_unlocked()

    # ---------- 多项目会话 ----------
    def get_session(self, cwd: str) -> dict[str, Any] | None:
        with self._lock:
            sess = (self._state.get("sessions") or {}).get(cwd)
            if isinstance(sess, dict):
                return dict(sess)
            act = self._state.get("active_session")
            # 兼容升级前只记录单会话的数据
            if isinstance(act, dict) and act.get("cwd") == cwd:
                return dict(act)
            return None

    def set_session(self, session_id: str, cwd: str, model: str, turns: int = 1, project: str = "") -> None:
        with self._lock:
            rec = {
                "session_id": session_id,
                "cwd": cwd,
                "model": model,
                "turns": turns,
                "project": project,
                "updated_at": _now_str(),
                "updated_ts": time.time(),
            }
            self._state.setdefault("sessions", {})[cwd] = rec
            self._state["active_session"] = dict(rec)
            self._save_unlocked()

    def clear_session(self, cwd: str) -> None:
        with self._lock:
            (self._state.get("sessions") or {}).pop(cwd, None)
            act = self._state.get("active_session")
            if isinstance(act, dict) and act.get("cwd") == cwd:
                self._state["active_session"] = None
            self._save_unlocked()

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in (self._state.get("sessions") or {}).values() if isinstance(v, dict)]

    # ---------- 路由记忆 ----------
    def add_route_recent(self, project: str, cwd: str, text: str) -> None:
        with self._lock:
            lst = list(self._state.get("route_recent") or [])
            lst.append({"ts": time.time(), "project": project, "cwd": cwd, "text": (text or "")[:6000]})  # 改派时要拿它当原消息重发，截短会丢图片路径
            self._state["route_recent"] = lst[-30:]
            self._save_unlocked()

    def route_recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(x) for x in (self._state.get("route_recent") or [])]

    def add_route_example(self, text: str, project: str) -> None:
        with self._lock:
            lst = [x for x in (self._state.get("route_examples") or []) if x.get("text") != (text or "")[:200]]
            lst.append({"text": (text or "")[:200], "project": project, "at": _now_str()})
            self._state["route_examples"] = lst[-60:]
            self._save_unlocked()

    def route_examples(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(x) for x in (self._state.get("route_examples") or [])]

    # ---------- 通用键值（新功能的持久化状态） ----------
    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            v = self._state.get(key, default)
            return copy.deepcopy(v)

    def set_kv(self, key: str, value: Any) -> None:
        with self._lock:
            self._state[key] = copy.deepcopy(value)
            self._save_unlocked()

    def update_kv(self, key: str, fn, default: Any = None) -> Any:
        """原子读改写：fn(旧值副本) -> 新值。"""
        with self._lock:
            cur = copy.deepcopy(self._state.get(key, default))
            new = fn(cur)
            self._state[key] = new
            self._save_unlocked()
            return copy.deepcopy(new)

    def bump_route_stat(self, field: str, source: str = "") -> None:
        day = datetime.now().strftime("%Y-%m-%d")

        def _f(st):
            st = st if isinstance(st, dict) else {}
            d = st.setdefault(day, {"total": 0, "auto": 0, "asked": 0, "reassigned": 0, "merged": 0, "by_source": {}})
            d[field] = int(d.get(field) or 0) + 1
            if source:
                d["by_source"][source] = int(d["by_source"].get(source) or 0) + 1
            for k in sorted(st)[:-30]:  # 只留 30 天
                st.pop(k, None)
            return st

        self.update_kv("route_stats", _f, {})

    def get_pinned(self) -> str:
        with self._lock:
            return str(self._state.get("route_pinned") or "")

    def set_pinned(self, cwd: str) -> None:
        with self._lock:
            self._state["route_pinned"] = cwd or ""
            self._save_unlocked()

    def set_route_pending(self, pending: dict[str, Any] | None) -> None:
        with self._lock:
            self._state["route_pending"] = dict(pending) if pending else None
            self._save_unlocked()

    def get_route_pending(self) -> dict[str, Any] | None:
        with self._lock:
            p = self._state.get("route_pending")
            return dict(p) if isinstance(p, dict) else None

    def record_usage(
        self,
        tokens: dict[str, Any] | None,
        *,
        cost_usd: float | None = 0.0,
        model: str = "",
        date_str: str = "",
    ) -> None:
        day = date_str or datetime.now().strftime("%Y-%m-%d")
        mdl = (model or "default").strip() or "default"
        with self._lock:
            tot = self._state.setdefault("usage_total", _empty_bucket())
            sess = self._state.setdefault("usage_session", _empty_bucket())
            daily = self._state.setdefault("usage_daily", {})
            by_mdl = self._state.setdefault("usage_by_model", {})
            _add_bucket(tot, tokens, cost_usd)
            _add_bucket(sess, tokens, cost_usd)
            _add_bucket(daily.setdefault(day, _empty_bucket()), tokens, cost_usd)
            _add_bucket(by_mdl.setdefault(mdl, _empty_bucket()), tokens, cost_usd)
            # 只保留最近 30 天日统计
            if len(daily) > 30:
                for k in sorted(daily.keys())[:-30]:
                    daily.pop(k, None)
            self._save_unlocked()

    def usage_summary(self, date_str: str = "") -> dict[str, Any]:
        today = date_str or datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            tot = dict(self._state.get("usage_total") or _empty_bucket())
            sess = dict(self._state.get("usage_session") or _empty_bucket())
            daily = self._state.get("usage_daily") or {}
            today_b = dict(daily.get(today) or _empty_bucket())
            by_mdl = {k: dict(v) for k, v in (self._state.get("usage_by_model") or {}).items()}
            recent_days = [
                {"date": d, **dict(daily[d])}
                for d in sorted(daily.keys())[-7:]
            ]
        return {
            "today": today_b,
            "session": sess,
            "total": tot,
            "by_model": by_mdl,
            "recent_days": recent_days,
        }

    def upsert_task(self, task: dict[str, Any]) -> None:
        tid = str(task.get("id") or "")
        if not tid:
            return
        with self._lock:
            tasks = self._state.setdefault("tasks", {})
            order = list(self._state.get("task_order") or [])
            tasks[tid] = dict(task)
            if tid not in order:
                order.append(tid)
            while len(order) > _MAX_TASKS:
                old = order.pop(0)
                tasks.pop(old, None)
            self._state["task_order"] = order
            self._save_unlocked()

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            t = (self._state.get("tasks") or {}).get(task_id)
            return dict(t) if isinstance(t, dict) else None

    def list_tasks(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            order = list(self._state.get("task_order") or [])
            tasks = self._state.get("tasks") or {}
            out = [dict(tasks[tid]) for tid in reversed(order) if tid in tasks]
            return out[: max(1, limit)]

    def bind_ref(self, key: str, info: dict[str, Any]) -> None:
        k = (key or "").strip()
        if not k:
            return
        with self._lock:
            mp = self._state.setdefault("msg_map", {})
            order = list(self._state.get("msg_map_order") or [])
            mp[k] = dict(info)
            if k in order:
                order.remove(k)
            order.append(k)
            while len(order) > _MAX_MSG_MAP:
                old = order.pop(0)
                mp.pop(old, None)
            self._state["msg_map_order"] = order
            self._save_unlocked()

    def lookup_ref(self, key: str) -> dict[str, Any] | None:
        k = (key or "").strip()
        if not k:
            return None
        with self._lock:
            info = (self._state.get("msg_map") or {}).get(k)
            return dict(info) if isinstance(info, dict) else None

    def append_history(self, event: str, **fields: Any) -> None:
        rec = {"ts": _now_str(), "event": event, **fields}
        with self._lock:
            try:
                with open(self.history_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def recent_history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if not os.path.isfile(self.history_path):
                return []
            try:
                with open(self.history_path, encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()
            except OSError:
                return []
        out = []
        for line in reversed(lines[-max(1, limit) :]):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def append_message(
        self,
        *,
        role: str,
        text: str,
        source: str = "gateway",
        sender: str = "",
        title: str = "",
        tag: str = "",
        msg_id: str = "",
        attachments: list[dict[str, Any]] | None = None,
        synced: bool | None = None,
        sync_error: str = "",
        ts: str = "",
        cwd: str = "",
        project: str = "",
    ) -> dict[str, Any]:
        rec = {
            "id": msg_id or f"m_{int(time.time() * 1000)}_{os.getpid()}",
            "ts": ts or _now_str(),
            "role": role,
            "source": source,
            "sender": sender,
            "title": title,
            "text": text,
            "tag": tag,
            "attachments": list(attachments or []),
            "synced": synced,
            "sync_error": sync_error,
        }
        if cwd and project:
            rec["cwd"] = cwd
            rec["project"] = project
        with self._lock:
            try:
                with open(self.messages_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return rec

    def tag_message(self, message_id: str, cwd: str, project: str) -> None:
        """事后给一条已写入的消息标注所属项目（用户消息在路由判定后才知道归属）。"""
        if not message_id or not cwd or not project:
            return
        with self._lock:
            mp = self._state.setdefault("msg_scope", {})
            order = list(self._state.get("msg_scope_order") or [])
            mp[message_id] = {"cwd": cwd, "project": project}
            if message_id in order:
                order.remove(message_id)
            order.append(message_id)
            while len(order) > 2000:
                mp.pop(order.pop(0), None)
            self._state["msg_scope_order"] = order
            self._save_unlocked()

    def list_messages(self, limit: int = 120, cwd: str | None = None, norm: Any = None) -> list[dict[str, Any]]:
        """按时间升序返回最近的聊天消息；cwd=None 全部，"__general__" 仅通用会话，其余按项目目录筛选。

        norm：把消息里记录的目录归一到会话目录（项目子目录 → 项目根目录，非项目 → ""），由网关传入。"""
        with self._lock:
            if not os.path.isfile(self.messages_path):
                return []
            try:
                with open(self.messages_path, encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()
            except OSError:
                return []
            scope = dict(self._state.get("msg_scope") or {})
        window = lines[-max(1, limit) :] if cwd is None else lines[-5000:]
        out = []
        for line in window:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not rec.get("cwd"):
                sc = scope.get(str(rec.get("id") or ""))
                if sc:
                    rec["cwd"] = sc.get("cwd", "")
                    rec["project"] = sc.get("project", "")
            if cwd is not None:
                rc = rec.get("cwd") or ""
                if norm is not None and rc:
                    try:
                        rc = norm(rc) or ""
                    except Exception:
                        pass
                if (cwd == "__general__" and rc) or (cwd != "__general__" and rc != cwd):
                    continue
            out.append(rec)
        return out[-max(1, limit) :]

    def clear_messages(self) -> None:
        with self._lock:
            try:
                if os.path.isfile(self.messages_path):
                    os.remove(self.messages_path)
            except OSError:
                pass
