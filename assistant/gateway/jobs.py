"""会话任务的预览与历史：给控制台「智能任务」列表和详情弹窗用。

- job_list()：还没做完的（正在处理 / 等审批 / 等后台任务 / 排队中 / 后台 /task）
- job_history()：最近做完的，存在数据目录的 job_history.json，重启后还在
- job_detail(id)：某一条的原话、过程和结果；同一件事做完前后 id 不变，开着的详情能直接接上结果
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Any

from . import compat
from . import media as gw_media

HISTORY_FILENAME = "job_history.json"
HISTORY_KEEP = 60
_PROMPT_MAX = 4000
_RESULT_MAX = 20000
_TASK_STATUS = {"need_info": "need_info", "cannot": "cannot", "error": "error", "cancelled": "stopped"}


def job_id(cwd: str, started: Any) -> str:
    return "j" + hashlib.sha1(f"{cwd}|{started}".encode("utf-8")).hexdigest()[:12]


def _clean_prompt(text: str) -> str:
    return gw_media.strip_media_hints(gw_media.split_local_images(text)[0]).strip()[:_PROMPT_MAX] or "[图片]"


def add_prompt(prev: str, text: str) -> str:
    """一轮处理里用户说的话：中途追加的接在后面。"""
    cur = _clean_prompt(text)
    return f"{prev}\n\n（追加）{cur}"[:_PROMPT_MAX] if prev else cur


def _ts_str(ts: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts))) if ts else ""
    except (TypeError, ValueError, OSError):
        return ""


class JobsMixin:
    """依赖 GatewayService 的 _slots / _queues / store / registry 等。"""

    def _jobs_init(self) -> None:
        self._job_lock = threading.Lock()
        self._job_path = os.path.join(self.data_dir, HISTORY_FILENAME)
        raw = compat.read_json(self._job_path, [])
        self._job_hist: list[dict[str, Any]] = [x for x in raw if isinstance(x, dict) and x.get("id")] if isinstance(raw, list) else []

    def _job_base(self, cwd: str, project: str = "") -> dict[str, Any]:
        default_cwd = self.get_config().get("default_cwd") or os.getcwd()
        key = self.scope_cwd(cwd) or "__general__"
        p = None if key == "__general__" else self.registry.find_by_path(key)
        return {
            "key": key,                                                             # 控制台会话：打开看哪个会话
            "stop_key": "__general__" if cwd in ("", default_cwd) else cwd,         # 中止时要传的目录
            "project": p.name if p else project,
            "title": "", "stage": "", "note": "", "started_ts": 0, "model": "", "effort": "",
        }

    def _job_from_turn(self, t: dict[str, Any]) -> dict[str, Any]:
        notes = list(t.get("notes") or [])
        last = next((str(n["text"]) for n in reversed(notes) if n.get("text")), "")
        return {
            "id": job_id(str(t.get("cwd") or ""), t.get("started_ts")),
            "title": t.get("title") or "", "stage": t.get("stage") or "", "note": self._preview(last),
            "started_ts": t.get("started_ts") or 0, "model": t.get("model") or "", "effort": t.get("effort") or "",
            "prompt": t.get("prompt") or "", "notes": notes, "result": "\n\n---\n\n".join(t.get("answers") or []),
        }

    def _live_jobs(self) -> list[dict[str, Any]]:
        waiting = {self.scope_cwd(str(x.get("cwd") or "")) or "__general__": x for x in list(self._approval_open.values()) if not x.get("decided")}
        with self._live_lock:
            held = {s.cwd for s in self._slots.values() if s.waiting is not None}
        out: list[dict[str, Any]] = []
        for t in self.active_turns():
            cwd = str(t.get("cwd") or "")
            j = {**self._job_base(cwd, str(t.get("project") or "")), **self._job_from_turn(t), "status": "background" if cwd in held else "running"}
            ap = waiting.get(j["key"])
            if ap:
                j.update(status="approval", note=f"等你审批：{ap.get('reason') or ''}")
            elif cwd in held:
                j["note"] = j["stage"]
            out.append(j)
        for t in self.store.list_tasks(50):
            if t.get("status") == "running":
                out.append(self._job_from_task(t))
        for cwd, q in list(self._queues.items()):
            for _decision, msg, _cfg, text in list(q):
                prompt = _clean_prompt(text)
                out.append({**self._job_base(cwd), "id": job_id(cwd, msg.message_id), "status": "queued", "title": self._preview(prompt),
                            "prompt": prompt, "notes": [], "result": "", "queued_ts": msg.create_ts or 0})
        return out

    def _job_from_task(self, t: dict[str, Any]) -> dict[str, Any]:
        st = str(t.get("status") or "")
        parts = [str(t.get("summary") or "")]
        if t.get("changes"):
            parts.append("### 改动点\n" + "\n".join(f"- {x}" for x in t["changes"]))
        if t.get("questions"):
            parts.append("### 需要你确认\n" + "\n".join(f"- {x}" for x in t["questions"]))
        return {
            **self._job_base(str(t.get("cwd") or "")),
            "id": f"t{t.get('id')}", "task_id": t.get("id") or "", "status": "running" if st == "running" else _TASK_STATUS.get(st, "done"),
            "title": t.get("title") or "", "model": t.get("model") or "", "effort": t.get("effort") or "",
            "prompt": _clean_prompt(str(t.get("prompt") or "")), "notes": [], "result": "\n\n".join(x for x in parts if x),
            "error": t.get("error") or "", "cost_usd": t.get("cost_usd"),
            "started_at": t.get("created_at") or "", "ended_at": "" if st == "running" else (t.get("finished_at") or t.get("updated_at") or ""),
        }

    def _record_job(self, turn: dict[str, Any] | None, cwd: str, project: str, status: str, *, result: str = "", error: str = "",
                    cost_usd: float | None = None, tokens: int = 0) -> None:
        """一轮处理结束：连同过程和结果存进历史。App 退出时不记，重启后会自动续接。"""
        self._claim_result[cwd] = status
        if not turn or self._stopping:
            return
        try:
            j = {**self._job_base(cwd, project), **self._job_from_turn({**turn, "cwd": cwd})}
            answers = [x for x in [*(turn.get("answers") or []), result.strip()] if x]
            now = time.time()
            j.update(status=status, stage="", result="\n\n---\n\n".join(answers)[:_RESULT_MAX], error=(error or "")[:1000], cost_usd=cost_usd, tokens=tokens,
                     started_at=_ts_str(j["started_ts"]), ended_at=_ts_str(now), duration_sec=round(max(0.0, now - float(j["started_ts"] or now)), 1))
            with self._job_lock:
                self._job_hist = [*(x for x in self._job_hist if x.get("id") != j["id"]), j][-HISTORY_KEEP:]
                compat.atomic_write_json(self._job_path, self._job_hist)
        except Exception as ex:  # 历史只是给人看的，写不进去不能影响回复
            self.store.append_history("job_record_error", error=str(ex)[:200])

    def clear_job_history(self) -> None:
        with self._job_lock:
            self._job_hist = []
            compat.atomic_write_json(self._job_path, [])

    @staticmethod
    def _job_brief(j: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in j.items() if k not in ("prompt", "notes", "result")}

    def job_list(self) -> list[dict[str, Any]]:
        return [self._job_brief(j) for j in self._live_jobs()]

    def _ended_jobs(self) -> list[dict[str, Any]]:
        with self._job_lock:
            hist = list(self._job_hist)
        hist += [self._job_from_task(t) for t in self.store.list_tasks(50) if t.get("status") != "running"]
        return sorted(hist, key=lambda j: str(j.get("ended_at") or ""), reverse=True)

    def job_history(self, limit: int = 30) -> list[dict[str, Any]]:
        return [{**self._job_brief(j), "note": (j.get("error") or self._preview(j.get("result") or ""))[:160]} for j in self._ended_jobs()[:limit]]

    def job_detail(self, jid: str) -> dict[str, Any] | None:
        live = next((j for j in self._live_jobs() if j["id"] == jid), None)
        if live:
            return {**live, "live": True}
        done = next((j for j in self._ended_jobs() if j["id"] == jid), None)
        return {**done, "live": False} if done else None
