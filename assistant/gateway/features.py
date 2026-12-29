"""网关进阶功能（以 Mixin 形式挂到 GatewayService 上，保持 service.py 主流程可读）。

1. 高风险操作钉钉审批（approval.py 的 hook 写请求文件，这里推送 / 接收「允许 / 拒绝」）
2. 重启 / 崩溃后自动续接进行中的任务；`/restart` 一条命令 build + 重启 CSM
3. 需求闭环：带来源消息的需求做完后，自动引用原消息 @ 提需求的人回复
4. 一句话分给多个项目：拆成子任务并行，全部完成后汇总
5. 项目忙时的新需求进队列，做完当前任务自动开始（补充 / 纠正仍实时注入）
6. 分诊统计（/stats）
7. 长回复：钉钉里先发结论，完整内容存成钉钉文档
8. 定时任务（「每天 10 点…」）与每日简报
9. 会话一键在终端里接手（claude --resume）
10. 回传图片 / 文件：回复里的 [发送文件](/绝对路径) 直接发到群
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Callable

from . import approval, compat, decision, restart
from .executor import parse_structured_tail
from .transport import GatewayMessage

# ---------- 文本协议 ----------
APPROVE_RE = re.compile(r"^\s*(?P<all>全部|都)?\s*(?P<word>允许|同意|批准|通过|可以|准了|ok|yes|y)\s*(?P<id>ap-[0-9a-f]{6})?\s*[。.!！]*\s*$", re.I)
DENY_RE = re.compile(r"^\s*(?P<all>全部|都)?\s*(?P<word>拒绝|不行|不允许|不要|驳回|no|n)\s*(?P<id>ap-[0-9a-f]{6})?\s*[。.!！]*\s*$", re.I)
CLOSELOOP_RE = re.compile(r"^\s*发闭环\s*(?P<content>[\s\S]*)$")
JUMP_QUEUE_RE = re.compile(r"^\s*(插队|直接发|别排队|不用排队)\s*$")
SEND_FILE_RE = re.compile(r"\[(?:发送文件|发送图片|附件)\]\((?P<path>/[^)\s]+|[A-Za-z]:[\\/][^)\s]+)\)")
LOCAL_IMG_RE = re.compile(r"!\[[^\]]*\]\((?P<path>/[^)\s]+\.(?:png|jpe?g|gif|webp))\)", re.I)
SOURCE_RE = re.compile(r"\[来源消息\s+(?P<mid>[^\]\s]+)\]")
FANOUT_RE = re.compile(r"(分别|各自|都要|都改|都加|都修|都做|都同步|每个项目|各个项目|这几个项目|几个项目都|同步到)")

_WEEK = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
SCHED_RE = re.compile(
    r"^\s*(?P<when>每天|每日|每个工作日|工作日|每周[一二三四五六日天])\s*(?P<ampm>早上|上午|中午|下午|晚上)?\s*"
    r"(?P<h>\d{1,2})(?:\s*[:：点]\s*(?P<m>\d{1,2}|半)?\s*分?)?\s*[，,]?\s*(?P<text>.+)$"
)

CLOSE_LOOP_HINT = (
    "\n\n[这是来自钉钉群的需求（{src}）。做完后不要自己去群里回复，网关会代你引用原消息 @ 提需求的人。"
    "请在回复末尾附一个 ```json 代码块：{{\"status\": \"done|need_info|cannot\", \"reply\": \"给提需求人的一两句处理结果（改了什么、在哪个分支/提交/包、要对方验证什么）\"}}]"
)
FILE_HINT = "\n\n[需要把截图、安装包或其他文件发给用户时，在回复里单独一行写 `[发送文件](/绝对路径)`，网关会直接发到钉钉群。]"


def next_run_ts(spec: dict[str, Any], now: float | None = None) -> float:
    """spec: {"kind": "daily|workday|weekly", "h", "m", "wd"} → 下一次触发的时间戳。"""
    now_dt = datetime.fromtimestamp(now or time.time())
    h, m = int(spec.get("h") or 0), int(spec.get("m") or 0)
    cand = now_dt.replace(hour=h, minute=m, second=0, microsecond=0)
    for _ in range(9):
        if cand > now_dt:
            kind = spec.get("kind")
            if kind == "daily" or (kind == "workday" and cand.weekday() < 5) or (kind == "weekly" and cand.weekday() == int(spec.get("wd") or 0)):
                return cand.timestamp()
        cand = (cand + timedelta(days=1)).replace(hour=h, minute=m)
    return (now_dt + timedelta(days=1)).timestamp()


def parse_schedule(text: str) -> tuple[dict[str, Any], str] | None:
    m = SCHED_RE.match(text or "")
    if not m:
        return None
    h = int(m.group("h"))
    mm = m.group("m")
    minute = 30 if mm == "半" else int(mm or 0)
    if m.group("ampm") in ("下午", "晚上") and h < 12:
        h += 12
    if h > 23 or minute > 59:
        return None
    w = m.group("when")
    if w in ("每天", "每日"):
        spec = {"kind": "daily", "h": h, "m": minute, "label": f"每天 {h:02d}:{minute:02d}"}
    elif w in ("每个工作日", "工作日"):
        spec = {"kind": "workday", "h": h, "m": minute, "label": f"工作日 {h:02d}:{minute:02d}"}
    else:
        wd = _WEEK[w[-1]]
        spec = {"kind": "weekly", "wd": wd, "h": h, "m": minute, "label": f"每周{w[-1]} {h:02d}:{minute:02d}"}
    body = m.group("text").strip()
    if len(body) < 2:
        return None
    return spec, body


def summarize_for_chat(text: str, limit: int = 600) -> str:
    """长回复的钉钉摘要：优先用结构化 summary，否则取前几段。"""
    tail = parse_structured_tail(text)
    if tail.get("summary"):
        return str(tail["summary"])[:limit]
    out, size = [], 0
    for para in re.split(r"\n\s*\n", (text or "").strip()):
        p = para.strip()
        if not p or p.startswith("```"):
            continue
        out.append(p)
        size += len(p)
        if size >= limit or len(out) >= 4:
            break
    s = "\n\n".join(out)
    return s[:limit] + ("…" if len(s) > limit else "")


def _find_url(obj: Any) -> str:
    if isinstance(obj, dict):
        for k in ("url", "docUrl", "doc_url", "link", "webUrl", "shareUrl"):
            v = obj.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v
        for v in obj.values():
            u = _find_url(v)
            if u:
                return u
    elif isinstance(obj, list):
        for v in obj:
            u = _find_url(v)
            if u:
                return u
    elif isinstance(obj, str):
        m = re.search(r"https?://\S+", obj)
        if m:
            return m.group(0).rstrip('",}')
    return ""


dtmd_button = decision.button


def approval_buttons(rid: str, *, many: bool = False) -> str:
    btns = [dtmd_button("✅ 允许", f"允许 {rid}"), dtmd_button("🚫 拒绝", f"拒绝 {rid}")]
    if many:
        btns.append(dtmd_button("✅ 全部允许", "全部允许"))
    return " ｜ ".join(f"**{b}**" for b in btns)


class FeaturesMixin:
    """依赖宿主提供：store / registry / push / get_config / _slots / _live_lock / _stop_event /
    _enqueue_route / _launch_turn / data_dir / executor。"""

    close_loop_cb: Callable[[str, str], tuple[bool, str, str]] | None = None
    doc_creator: Callable[[str, str], str] | None = None
    file_sender: Callable[[str, str], tuple[bool, str]] | None = None

    def _features_init(self) -> None:
        self._approval_open: dict[str, dict[str, Any]] = {}
        self._feature_thread: threading.Thread | None = None
        self._queues: dict[str, deque] = {}
        self._stopping = False
        self._fanout_lock = threading.Lock()

    # ================= 公共：启动 / 循环 =================
    def _features_start(self) -> None:
        self._stopping = False
        if self._feature_thread is None or not self._feature_thread.is_alive():
            self._feature_thread = threading.Thread(target=self._features_loop, name="gw-features", daemon=True)
            self._feature_thread.start()
        threading.Thread(target=self._after_start, name="gw-resume", daemon=True).start()

    def _after_start(self) -> None:
        time.sleep(3)  # 等首轮轮询把游标初始化好
        try:
            self._watch_restart()
            self._resume_inflight()
        except Exception as ex:
            self.store.append_history("resume_error", error=str(ex)[:200])

    def _features_loop(self) -> None:
        last_sched = last_claim = 0.0
        while not self._stop_event.is_set():
            try:
                self._scan_approvals()
            except Exception as ex:
                self.store.append_history("approval_error", error=str(ex)[:200])
            try:
                self._scan_decisions()
            except Exception as ex:
                self.store.append_history("decision_error", error=str(ex)[:200])
            if time.time() - last_claim >= 5:
                last_claim = time.time()
                try:
                    self._claims_tick()
                except Exception as ex:
                    self.store.append_history("claim_error", error=str(ex)[:200])
            if time.time() - last_sched >= 20:
                last_sched = time.time()
                try:
                    self._run_due_schedules()
                except Exception as ex:
                    self.store.append_history("schedule_error", error=str(ex)[:200])
            self._stop_event.wait(1.0)

    def _group_msg(self, mid: str = "") -> GatewayMessage:
        cfg = self.get_config()
        return GatewayMessage(mid or f"sys-{int(time.time() * 1000)}", cfg.get("group_id") or "", "", "", "", time.time())

    def _reply_to_of(self, msg: GatewayMessage, cfg: dict[str, Any]) -> str:
        return msg.message_id if cfg.get("sender_mode") == "dws_user" else ""

    # ================= 1. 审批 =================
    def approval_dir(self) -> str:
        return os.path.join(self.data_dir, "approval")

    def approval_args(self, cfg: dict[str, Any]) -> list[str]:
        """给 Claude 会话加上审批 hook；关闭时写 disabled 标记让已有会话里的 hook 也放行。"""
        d = self.approval_dir()
        os.makedirs(d, exist_ok=True)
        flag = os.path.join(d, "disabled")
        mode = str(cfg.get("approval_mode") or ("high" if cfg.get("approval_enabled", True) else "off"))
        if mode == "off":
            open(flag, "w").close()
            return []
        if os.path.exists(flag):
            os.remove(flag)
        extra = [str(x) for x in (cfg.get("approval_extra_bash") or []) if str(x).strip()]
        enabled = approval.effective_enabled(mode, cfg.get("approval_rules") or {})
        try:
            compat.atomic_write_json(os.path.join(d, "rules.json"), {"mode": mode, "enabled": enabled, "extra_bash": extra})
        except OSError:
            pass
        path, _d = approval.write_settings(self.data_dir, int(cfg.get("approval_timeout_sec") or 600), cfg.get("approval_python") or "")
        return ["--settings", path]

    def _scan_approvals(self) -> None:
        d = self.approval_dir()
        reqs = {r["id"]: r for r in approval.list_requests(d)}
        cfg = self.get_config()
        timeout = int(cfg.get("approval_timeout_sec") or 600)
        for rid, r in reqs.items():
            if rid in self._approval_open:
                continue
            p = self.registry.find_by_path(str(r.get("cwd") or ""))
            pname = p.name if p else os.path.basename(str(r.get("cwd") or "")) or "通用助手"
            # hook 报的是 Claude 当时 shell 所在目录（可能是项目子目录），归到项目根目录，和项目会话放在一起
            r = {**r, "cwd": p.path if p else str(r.get("cwd") or "")}
            tag = self._new_tag()
            self._approval_open[rid] = {**r, "project": pname, "tag": tag}
            detail = str(r.get("detail") or "").replace("```", "'''")
            head = f"🔐 **需要你批准**【{pname}】：{r.get('reason')}\n\n```\n{detail}\n```\n\n"
            tail = (
                f"点按钮或回复 **允许** / **拒绝**（编号 `{rid}`）。"
                f"{max(1, timeout // 60)} 分钟内不处理会自动拒绝。"
            )
            buttons = approval_buttons(rid, many=len(reqs) > 1)
            self.push(
                "需要审批", head + buttons + "\n\n" + tail, tag=tag,
                ref_info={"kind": "approval", "id": rid, "cwd": str(r.get("cwd") or ""), "project": pname},
                local_text=head + tail,  # 控制台有自己的审批按钮，本地记录里不放钉钉专用链接
            )
            self.store.append_history("approval_ask", id=rid, project=pname, reason=str(r.get("reason"))[:60], detail=detail[:120])
        # 请求文件消失 = 已决定或 hook 超时退出
        for rid in list(self._approval_open):
            if rid not in reqs:
                info = self._approval_open.pop(rid)
                if not info.get("decided") and time.time() - float(info.get("ts") or 0) >= timeout - 2:
                    self.push("审批超时", f"⌛ 【{info.get('project')}】的审批 `{rid}` 超时，已自动拒绝：{info.get('reason')}")

    def approvals_open(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in x.items() if k in ("id", "project", "reason", "detail", "ts", "tag")} for x in self._approval_open.values()]

    def decide_approval(self, rid: str, allow: bool) -> dict[str, Any]:
        info = self._approval_open.get(rid)
        if not info or not approval.decide(self.approval_dir(), rid, allow):
            return {"ok": False, "msg": "这条审批已结束"}
        info["decided"] = True
        self.store.append_history("approval_decide", id=rid, allow=allow, via="console")
        self.push("审批结果", f"{'✅ 已批准' if allow else '🚫 已拒绝'}（控制台）：【{info.get('project')}】{info.get('reason')}")
        return {"ok": True, "msg": "已批准" if allow else "已拒绝"}

    def _handle_approval_reply(self, text: str, ref: dict[str, Any] | None, msg: GatewayMessage, cfg: dict[str, Any]) -> bool:
        if not self._approval_open:
            return False
        ma, md = APPROVE_RE.match(text or ""), DENY_RE.match(text or "")
        m = ma or md
        if not m:
            return False
        allow = bool(ma)
        reply_to = self._reply_to_of(msg, cfg)
        if m.group("all"):
            targets = list(self._approval_open)
        elif m.group("id"):
            targets = [m.group("id").lower()] if m.group("id").lower() in self._approval_open else []
        elif ref and ref.get("kind") == "approval" and ref.get("id") in self._approval_open:
            targets = [str(ref["id"])]
        elif len(self._approval_open) == 1:
            targets = list(self._approval_open)
        else:
            ids = "、".join(f"`{k}`（{v.get('project')}）" for k, v in self._approval_open.items())
            self.push("请指定审批", f"现在有 {len(self._approval_open)} 条待批：{ids}\n\n引用对应那条回复，或发「允许 ap-xxxxxx」；`全部允许` 一次放行。", reply_to=reply_to)
            return True
        if not targets:
            self.push("没找到审批", "这个编号的审批已经结束（可能已超时）。", reply_to=reply_to)
            return True
        done = []
        for rid in targets:
            info = self._approval_open.get(rid) or {}
            if approval.decide(self.approval_dir(), rid, allow):
                info["decided"] = True
                done.append(f"【{info.get('project')}】{info.get('reason')}")
                self.store.append_history("approval_decide", id=rid, allow=allow)
        icon = "✅ 已批准" if allow else "🚫 已拒绝"
        self.push("审批结果", f"{icon}：" + "；".join(done) if done else "审批已结束", reply_to=reply_to)
        return True

    # ================= 1b. 决策推送 =================
    def decision_dir(self) -> str:
        return os.path.join(self.data_dir, "decision")

    def _scan_decisions(self) -> None:
        """把还没发出去的决策发到群里。只试一次，成败都写回文件，由提问的一方决定要不要重来。"""
        d = self.decision_dir()
        for x in decision.rows(d):
            if x.get("sent") or not decision.is_open(x):
                continue
            did = x["id"]
            decision.patch(d, did, sent=time.time())  # 先记再发：中途重启宁可漏发，不重复 @
            body, local = decision.render(x)
            res = self.push("需要你决定", body, local_text=local)
            if not res.ok:
                decision.patch(d, did, send_error=(res.error or "发送失败")[:200])
            self.store.append_history("decision_ask", id=did, project=x.get("project"), title=x["title"][:60], ok=res.ok)

    def _handle_decision_reply(self, text: str, msg: GatewayMessage, cfg: dict[str, Any]) -> bool:
        got = decision.take_reply(self.decision_dir(), text, msg.message_id)
        if got is None:
            return False
        (state, did, x), reply_to = got, self._reply_to_of(msg, cfg)
        if state == "missing":
            self.push("没找到这个决策", f"没有编号 `{did}` 的决策，可能已经清理掉了。", reply_to=reply_to)
        elif state == "closed":
            self.push("已经定过了", f"「{x['title']}」已经在会话里定了：{x['closed']}。这次选择不生效。", reply_to=reply_to)
        elif state == "answered":
            self.push("已经选过了", f"「{x['title']}」已经选了：{x['answer']['option'] or x['answer']['text']}。要改主意，请直接在 Claude 会话里说。", reply_to=reply_to)
        elif state == "empty":
            self.push("还差选项", f"「{x['title']}」选哪个？回复「{did} 序号或意见」：\n\n" + "\n".join(f"{i}. {o}" for i, o in enumerate(x["options"], 1)), reply_to=reply_to)
        elif state == "ok":
            ans = x["answer"]
            self.store.append_history("decision_answer", id=did, option=ans["option"], text=ans["text"][:120])
            self.push("收到你的决定", f"✅ 「{x['title']}」：{ans['option'] or ans['text']}。已转给 Claude 会话。", reply_to=reply_to)
        return True

    # ================= 2. 重启续接 =================
    def _inflight_add(self, cwd: str, project: str, prompt: str, reply_to: str, meta: dict[str, Any] | None = None) -> None:
        def _f(st):
            st = st if isinstance(st, dict) else {}
            e = st.setdefault(cwd, {"project": project, "prompts": [], "reply_to": reply_to, "ts": time.time(), "metas": []})
            e["prompts"] = (e.get("prompts") or [])[-5:] + [prompt[:4000]]
            e["metas"] = (e.get("metas") or [])[-5:] + [meta or {}]
            e["project"] = project or e.get("project") or ""
            e["reply_to"] = reply_to or e.get("reply_to") or ""
            return st

        self.store.update_kv("inflight", _f, {})

    def _inflight_clear(self, cwd: str) -> None:
        if self._stopping:
            return  # 网关正在退出：保留现场，下次启动续接

        def _f(st):
            st = st if isinstance(st, dict) else {}
            st.pop(cwd, None)
            return st

        self.store.update_kv("inflight", _f, {})

    def _inflight_keep(self, cwd: str, keep: int) -> None:
        """只保留最后 keep 条还没做的消息（前面的已随上一个 result 处理完，重启后不能重跑）。"""
        if keep <= 0:
            self._inflight_clear(cwd)
            return

        def _f(st):
            st = st if isinstance(st, dict) else {}
            e = st.get(cwd)
            if e:
                e["prompts"] = (e.get("prompts") or [])[-keep:]
                e["metas"] = (e.get("metas") or [])[-keep:]
            return st

        self.store.update_kv("inflight", _f, {})

    def _resume_inflight(self) -> None:
        cfg = self.get_config()
        if not cfg.get("resume_on_restart", True):
            return
        entries = self.store.get_kv("inflight", {}) or {}
        self.store.set_kv("inflight", {})
        max_age = float(cfg.get("resume_max_age_sec") or 6 * 3600)
        resumed = []
        for cwd, e in entries.items():
            if time.time() - float(e.get("ts") or 0) > max_age or not os.path.isdir(cwd):
                continue
            prompts = [p for p in (e.get("prompts") or []) if p]
            if not prompts:
                continue
            p = self.registry.find_by_path(cwd)
            joined = "\n\n---\n\n".join(prompts)
            text = (
                "[网关重启（或 App 更新）导致上一轮处理被中断。下面是被中断时你正在处理的消息。"
                "请先检查当前进度（git status、已有产物等），再接着完成，不要重复已经做完的步骤]\n\n" + joined
            )
            meta = {}
            for m in e.get("metas") or []:
                if isinstance(m, dict):
                    meta.update({k: v if k != "refs" else [*(meta.get("refs") or []), *v] for k, v in m.items() if v})
            decision = {"cwd": cwd, "project": p, "note": "重启后自动续接", "text": text, "meta": meta}
            if not self._launch_turn(decision, self._group_msg(str(e.get("reply_to") or "")), cfg, text):
                continue
            resumed.append(p.name if p else os.path.basename(cwd))
        if resumed:
            self.push("已续接中断的任务", f"♻️ 重启前有 {len(resumed)} 个任务没做完，已自动续接：{'、'.join(resumed)}")
            self.store.append_history("resume", projects=resumed)

    def _restart_script(self, cfg: dict[str, Any]) -> tuple[str, str]:
        custom = str(cfg.get("restart_script") or "").strip()
        if custom and os.path.isfile(custom):
            return custom, str(cfg.get("restart_repo") or os.path.dirname(os.path.dirname(custom)))
        for p in self.registry.projects():
            s = os.path.join(p.path, "scripts", "rebuild-restart-mac.sh")
            if os.path.isfile(s) and os.path.isfile(os.path.join(p.path, "electron", "assistant-host.js")):
                return s, p.path
        return "", ""

    def _cmd_restart(self, arg: str, msg: GatewayMessage, cfg: dict[str, Any]) -> None:
        reply_to = self._reply_to_of(msg, cfg)
        if sys.platform != "darwin":
            self.push("暂不支持", "`/restart` 目前只支持 macOS 开发机（Windows 请手动重启 CSM）。", reply_to=reply_to)
            return
        script, repo = self._restart_script(cfg)
        if not script:
            self.push("找不到重启脚本", "没找到 CSM 仓库里的 `scripts/rebuild-restart-mac.sh`，可在网关配置 `restart_script` 指定。", reply_to=reply_to)
            return
        build = "nobuild" if arg.strip().lower() in ("nobuild", "no-build", "不编译", "只重启") else "build"
        delay = int(cfg.get("restart_delay_sec") or 20)
        since = time.time()
        self.store.set_kv("restart_pending", {"ts": since, "reply_to": reply_to, "build": build})
        log = os.path.join(self.data_dir, "restart.log")
        try:
            how = restart.launch(["/bin/bash", script, repo, str(delay), build], log, self.data_dir)
            self.store.append_history("restart", build=build, how=how)
        except Exception as ex:
            self.store.set_kv("restart_pending", None)
            self.push("重启失败", f"无法启动重启脚本：{ex}", reply_to=reply_to)
            return
        busy = [s.project or os.path.basename(k) for k, s in self._slots.items() if s.in_flight > 0]
        tail = f"\n\n进行中的任务（{'、'.join(busy)}）重启后会自动续接。" if busy else ""
        what = "build 并重启" if build == "build" else "重启（不重新 build）"
        self.push("即将重启", f"🔄 {delay} 秒后{what} CSM；build 失败不会重启，会发系统通知。日志：`{log}`{tail}", reply_to=reply_to)

        self._watch_restart()

    def _watch_restart(self) -> None:
        """等重启有结论再报。脚本没跑起来或打包失败时由还活着的这个网关报；换包成功后由新网关报。"""
        def _go() -> None:
            while not self._stop_event.is_set() and self._report_restart_done():
                self._stop_event.wait(2)

        if self.store.get_kv("restart_pending"):
            threading.Thread(target=_go, name="gw-restart-report", daemon=True).start()

    def _report_restart_done(self) -> bool:
        """返回 True 表示还没有结论，过会儿再看。"""
        rp = self.store.get_kv("restart_pending")
        if not rp:
            return False
        since = float(rp.get("ts") or 0)
        done, why = restart.check(os.path.join(self.data_dir, "restart.log"), build=rp.get("build") != "nobuild", since=since)
        if done is None:
            return True
        self.store.set_kv("restart_pending", None)
        if time.time() - since > 3600:
            return False
        reply_to = str(rp.get("reply_to") or "")
        if done:
            self.push("重启完成", f"✅ CSM 已重启完成（用时约 {int(time.time() - since)} 秒），{'已换上新版，' if rp.get('build') != 'nobuild' else ''}网关恢复工作。", reply_to=reply_to)
        else:
            self.push("重启没成功", f"❌ CSM 重启没成功：{why}。\n\n日志：`{os.path.join(self.data_dir, 'restart.log')}`", reply_to=reply_to)
        return False

    # ================= 3. 需求闭环 =================
    def dispatch_demand(self, text: str, source_mid: str, *, source_label: str = "") -> dict[str, Any]:
        """控制台「交给智能会话」：带来源消息的需求走智能分诊，做完自动回原群。"""
        if not source_mid:
            return {"ok": False, "msg": "缺少来源消息 ID"}
        body = f"{text.strip()}\n\n[来源消息 {source_mid}]"
        msg = self._group_msg(f"demand-{source_mid}")
        cfg = self.get_config()
        self.store.append_message(role="user", source="console", sender="控制台", text=body, msg_id=msg.message_id)
        self._enqueue_route(("msg", body, msg, cfg, None))
        return {"ok": True, "msg": "已交给智能会话：分到项目后开始处理，做完会自动回复原群"}

    @staticmethod
    def extract_source(text: str) -> str:
        m = SOURCE_RE.search(text or "")
        return m.group("mid") if m else ""

    def _closeloop_after(self, info: dict[str, Any], res: Any, project: str, cwd: str) -> None:
        src = str((info.get("meta") or {}).get("source") or "")
        if not src or not res.ok:
            return
        tail = parse_structured_tail(res.text or "")
        status = str(tail.get("status") or "")
        reply = str(tail.get("reply") or tail.get("summary") or "").strip()
        cfg = self.get_config()
        if status == "done" and reply and cfg.get("closeloop_auto", True) and self.close_loop_cb is not None:
            self._send_closeloop(src, reply, project)
            return
        tag = self._new_tag()
        why = {"need_info": "还需要补充信息", "cannot": "做不了"}.get(status, "完成状态不明确")
        self.store.update_kv("closeloop", lambda st: {**(st or {}), tag: {"source": src, "reply": reply, "project": project, "ts": time.time()}}, {})
        draft = f"\n\n草稿：\n> {reply}" if reply else ""
        self.push(
            "需求闭环待确认",
            f"📮 【{project or '通用'}】这条需求{why}，没有自动回复原群。{draft}\n\n"
            "确认要回：引用本条回「发闭环」（用草稿）或「发闭环 你的回复内容」。",
            tag=tag,
            ref_info={"kind": "closeloop", "id": tag, "cwd": cwd, "project": project},
        )

    def _send_closeloop(self, src: str, reply: str, project: str, reply_to: str = "") -> None:
        if self.close_loop_cb is None:
            self.push("无法闭环", "当前环境没有接入需求回复通道（需要在 CSM 里运行）。", reply_to=reply_to)
            return
        try:
            ok, status, detail = self.close_loop_cb(src, reply)
        except Exception as ex:
            ok, status, detail = False, "failed", str(ex)
        self.store.append_history("closeloop", source=src, ok=ok, status=status, project=project)
        if ok and status == "delivered":
            self.push("已回复原群", f"📮 【{project or '通用'}】已引用原消息回复提需求的人：\n> {reply}", reply_to=reply_to)
        elif ok:
            self.push("闭环回执未知", f"📮 已提交回复，但回执状态未知：请去原群核对，**不要重发**。\n> {reply}", reply_to=reply_to)
        else:
            self.push("闭环失败", f"📮 回复原群失败：{detail[:200]}", reply_to=reply_to)

    def _handle_closeloop_reply(self, text: str, ref: dict[str, Any] | None, msg: GatewayMessage, cfg: dict[str, Any]) -> bool:
        m = CLOSELOOP_RE.match(text or "")
        if not m:
            return False
        pend = self.store.get_kv("closeloop", {}) or {}
        tag = ""
        if ref and ref.get("kind") == "closeloop" and ref.get("id") in pend:
            tag = str(ref["id"])
        elif len(pend) == 1:
            tag = next(iter(pend))
        reply_to = self._reply_to_of(msg, cfg)
        if not tag:
            self.push("请引用", "有多条待确认的闭环，请引用对应那条消息再回「发闭环」。" if pend else "没有待确认的需求闭环。", reply_to=reply_to)
            return True
        item = pend[tag]
        content = (m.group("content") or "").strip() or str(item.get("reply") or "")
        if not content:
            self.push("缺少内容", "没有草稿，请发「发闭环 你的回复内容」。", reply_to=reply_to)
            return True
        self.store.update_kv("closeloop", lambda st: {k: v for k, v in (st or {}).items() if k != tag}, {})
        self._send_closeloop(str(item.get("source")), content, str(item.get("project") or ""), reply_to)
        return True

    # ================= 4. 多项目拆分 =================
    def _fanout_targets(self, text: str, hits: list) -> list:
        projects = []
        for p, _k, _w in hits:
            if all(p.path != q.path for q in projects):
                projects.append(p)
        if len(projects) < 2 or not FANOUT_RE.search(text or ""):
            return []
        m = re.search(r"同步到(?P<rest>.+)$", text or "")
        if m and "分别" not in text and "都" not in text:
            # 「把 A 的改动同步到 B 和 C」：只拆给同步目标
            rest_hits = self.assigner.rule_hits(m.group("rest"))
            targets = [p for p, _k, _w in rest_hits]
            if len(targets) >= 2:
                return targets
            return []
        return projects

    def _launch_fanout(self, projects: list, text: str, msg: GatewayMessage, cfg: dict[str, Any], note: str,
                       parts: dict[str, dict[str, str]] | None = None, leftover: list[str] | None = None) -> None:
        gid = self._new_tag()
        items = {p.path: {"project": p.name, "status": "running", "summary": ""} for p in projects}
        self.store.update_kv("fanout", lambda st: {**{k: v for k, v in (st or {}).items() if time.time() - float(v.get("ts") or 0) < 86400}, gid: {"text": text[:300], "items": items, "ts": time.time()}}, {})
        parts = parts or {}
        mine = {p.path: str((parts.get(p.path) or {}).get("text") or "").strip() for p in projects}
        if len(set(mine.values())) > 1:  # 各项目说的不是同一件事：把怎么拆的列出来，拆错了一眼能看到
            names = "\n" + "\n".join(f"- **{p.name}**：{mine[p.path][:80] or '（见原消息）'}" for p in projects) + "\n\n"
        else:
            names = "、".join(p.name for p in projects) + "。"
        lost = f"\n\n⚠️ 这部分没认出是哪个项目，请单独再说一次：{'；'.join(leftover)[:200]}" if leftover else ""
        self.push("已拆分", f"🔀 这条涉及 {len(projects)} 个项目，已拆成子任务并行：{names}各自做完会分别回复，全部完成后再发汇总。{lost}", reply_to=self._reply_to_of(msg, cfg))
        for i, p in enumerate(projects, 1):
            sub = f"{text}\n\n[多项目任务拆分：这是其中「{p.name}」的部分（{i}/{len(projects)}，其余项目：{'、'.join(q.name for q in projects if q.path != p.path)}）。只处理本项目{f'的部分：「{mine[p.path]}」' if mine[p.path] else ''}。]"
            decision = {"cwd": p.path, "project": p, "note": f"{note or '多项目拆分'}（{i}/{len(projects)}）", "text": sub, "meta": {"fanout": gid}, "kind": (parts.get(p.path) or {}).get("kind") or ""}
            self._launch_turn(decision, msg, cfg, sub)

    def _fanout_done(self, gid: str, cwd: str, ok: bool, text: str) -> None:
        if not gid:
            return
        with self._fanout_lock:
            st = self.store.get_kv("fanout", {}) or {}
            g = st.get(gid)
            if not g or cwd not in g.get("items", {}):
                return
            g["items"][cwd]["status"] = "done" if ok else "error"
            g["items"][cwd]["summary"] = summarize_for_chat(text or "", 120).replace("\n", " ")
            st[gid] = g
            self.store.set_kv("fanout", st)
            if any(v["status"] == "running" for v in g["items"].values()):
                return
        lines = [f"- {'✅' if v['status'] == 'done' else '❌'} **{v['project']}**：{v['summary'] or '（无输出）'}" for v in g["items"].values()]
        self.push("多项目任务汇总", f"🔀 多项目任务全部结束：\n> {g.get('text', '')[:80]}\n\n" + "\n".join(lines))

    # ================= 5. 新需求排队 =================
    def _slot_busy(self, cwd: str) -> bool:
        with self._live_lock:
            s = self._slots.get(cwd)
            return bool(s is not None and s.session is not None and s.in_flight > 0)

    def _maybe_queue(self, decision: dict[str, Any], msg: GatewayMessage, cfg: dict[str, Any], text: str) -> bool:
        if decision.get("kind") != "new" or not cfg.get("queue_new_requests", True):
            return False
        cwd = str(decision.get("cwd") or "")
        if not cwd or not self._slot_busy(cwd):
            return False
        q = self._queues.setdefault(cwd, deque())
        q.append((decision, msg, cfg, text))
        p = decision.get("project")
        pname = p.name if p else os.path.basename(cwd)
        self.push(
            "已排队",
            f"🕒 【{pname}】正在做别的任务，这条是新需求，已排队（第 {len(q)} 个），当前任务做完自动开始。\n\n如果其实是对当前任务的补充，回「插队」立即发给它。",
            reply_to=self._reply_to_of(msg, cfg),
        )
        self.store.append_history("queued", project=pname, preview=text[:60])
        return True

    def _dequeue_next(self, cwd: str) -> None:
        q = self._queues.get(cwd)
        if not q:
            return
        decision, msg, cfg, text = q.popleft()
        decision = {**decision, "kind": "", "note": f"{decision.get('note') or ''}（排队后开始）".strip()}
        self._launch_turn(decision, msg, cfg, text)

    def _handle_jump_queue(self, text: str, msg: GatewayMessage, cfg: dict[str, Any]) -> bool:
        if not JUMP_QUEUE_RE.match(text or ""):
            return False
        for cwd, q in self._queues.items():
            if q:
                decision, m0, c0, t0 = q.pop()
                self._launch_turn({**decision, "kind": "", "note": "插队：并入当前任务"}, m0, c0, t0)
                return True
        return False

    def queue_overview(self) -> dict[str, int]:
        return {k: len(v) for k, v in self._queues.items() if v}

    # ================= 6. 分诊统计 =================
    def route_stats(self, days: int = 7) -> dict[str, Any]:
        st = self.store.get_kv("route_stats", {}) or {}
        keys = sorted(st)[-days:]
        rows = [{"day": k, **st[k]} for k in keys]
        tot = {f: sum(int(r.get(f) or 0) for r in rows) for f in ("total", "auto", "asked", "reassigned", "merged")}
        rate = lambda a, b: round(100.0 * a / b, 1) if b else 0.0  # noqa: E731
        return {
            "days": rows,
            "sum": tot,
            "ask_rate": rate(tot["asked"], tot["total"]),
            "reassign_rate": rate(tot["reassigned"], tot["auto"]),
            "today": st.get(datetime.now().strftime("%Y-%m-%d"), {}),
            "examples": self.store.route_examples()[-5:],
        }

    def _cmd_stats(self, msg: GatewayMessage, cfg: dict[str, Any]) -> None:
        s = self.route_stats()
        lines = ["### 分诊统计（近 7 天）", "", f"- 共 {s['sum']['total']} 条：直接分配 {s['sum']['auto']}、追问 {s['sum']['asked']}（{s['ask_rate']}%）、被改派 {s['sum']['reassigned']}（{s['reassign_rate']}%）、合并 {s['sum']['merged']}"]
        for r in s["days"]:
            src = "，".join(f"{k} {v}" for k, v in sorted((r.get("by_source") or {}).items(), key=lambda kv: -kv[1])[:4])
            lines.append(f"- {r['day'][5:]}：{r.get('total', 0)} 条 · 追问 {r.get('asked', 0)} · 改派 {r.get('reassigned', 0)}" + (f"（{src}）" if src else ""))
        if s["examples"]:
            lines += ["", "**最近的纠正样本**（已用于后续判断）："] + [f"- 「{str(e.get('text'))[:40]}」→ {e.get('project')}" for e in s["examples"]]
        self.push("分诊统计", "\n".join(lines), reply_to=self._reply_to_of(msg, cfg))

    # ================= 7. 长回复 =================
    def _maybe_doc_reply(self, text: str, project: str, title: str) -> tuple[str, str]:
        """返回 (钉钉里显示的正文, 文档链接)。不需要或失败时返回原文和空链接。"""
        cfg = self.get_config()
        limit = int(cfg.get("long_reply_chars") or 2500)
        if not cfg.get("long_reply_doc", True) or len(text or "") <= limit:
            return text, ""
        name = f"{project or 'Claude'} · {title or '回复'} · {datetime.now():%m-%d %H:%M}"[:60]
        try:
            url = (self.doc_creator or self._dws_create_doc)(name, text)
        except Exception as ex:
            self.store.append_history("doc_error", error=str(ex)[:200])
            url = ""
        if not url:
            return text, ""
        short = summarize_for_chat(text, int(cfg.get("long_reply_summary_chars") or 600))
        return f"{short}\n\n📄 **完整内容（{len(text)} 字）**：[{name}]({url})", url

    def _dws_create_doc(self, name: str, content: str) -> str:
        cfg = self.get_config()
        exe = compat.find_executable(cfg.get("dws_bin") or "dws")
        if not exe:
            return ""
        p = subprocess.run(
            compat.wrap_cmd([exe, "doc", "+create", "--name", name, "--content", "-", "-f", "json", "--yes"]),
            input=content,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "dws doc 失败")[-200:])
        try:
            return _find_url(json.loads(p.stdout or "{}"))
        except ValueError:
            return _find_url(p.stdout or "")

    # ================= 8. 定时任务 / 每日简报 =================
    def _add_schedule(self, spec: dict[str, Any], text: str, kind: str = "task") -> dict[str, Any]:
        item = {"id": self._new_tag().replace("gw-", "s-"), "spec": spec, "text": text, "kind": kind,
                "next_ts": next_run_ts(spec), "last_ts": 0, "enabled": True, "created": datetime.now().strftime("%Y-%m-%d %H:%M")}
        self.store.update_kv("schedules", lambda st: [x for x in (st or []) if not (kind == "digest" and x.get("kind") == "digest")] + [item], [])
        return item

    def _handle_schedule_text(self, text: str, msg: GatewayMessage, cfg: dict[str, Any]) -> bool:
        parsed = parse_schedule(text)
        if not parsed:
            return False
        spec, body = parsed
        item = self._add_schedule(spec, body)
        nxt = datetime.fromtimestamp(item["next_ts"]).strftime("%m-%d %H:%M")
        self.push("已创建定时任务", f"⏰ 已创建定时任务 `{item['id']}`：**{spec['label']}** → {body}\n\n下次：{nxt}。到点会像你亲自发消息一样自动分到项目处理。`/schedule` 查看，`/schedule del {item['id']}` 删除。", reply_to=self._reply_to_of(msg, cfg))
        return True

    def _cmd_schedule(self, arg: str, msg: GatewayMessage, cfg: dict[str, Any]) -> None:
        reply_to = self._reply_to_of(msg, cfg)
        a = arg.strip()
        if a.startswith(("del ", "rm ", "删除 ")):
            sid = a.split(None, 1)[1].strip()
            before = self.store.get_kv("schedules", []) or []
            after = [x for x in before if x.get("id") != sid]
            self.store.set_kv("schedules", after)
            self.push("定时任务", f"已删除 `{sid}`" if len(after) < len(before) else f"没有找到 `{sid}`", reply_to=reply_to)
            return
        if a.startswith("add "):
            if not self._handle_schedule_text(a[4:], msg, cfg):
                self.push("格式不对", "例：`/schedule add 每天 10:00 x11 看下昨晚 Jenkins 构建`（支持 每天 / 工作日 / 每周一…）", reply_to=reply_to)
            return
        items = self.store.get_kv("schedules", []) or []
        if not items:
            self.push("定时任务", "还没有定时任务。直接说「每天 10 点 x11 看下昨晚 Jenkins 构建」即可创建；`/digest on 9:30` 开启每日简报。", reply_to=reply_to)
            return
        lines = ["### 定时任务", ""]
        for x in items:
            nxt = datetime.fromtimestamp(float(x.get("next_ts") or 0)).strftime("%m-%d %H:%M")
            what = "每日简报" if x.get("kind") == "digest" else x.get("text")
            lines.append(f"- `{x['id']}` **{x['spec'].get('label')}** → {what}（下次 {nxt}）")
        lines.append("\n`/schedule del <编号>` 删除。")
        self.push("定时任务", "\n".join(lines), reply_to=reply_to)

    def _cmd_digest(self, arg: str, msg: GatewayMessage, cfg: dict[str, Any]) -> None:
        reply_to = self._reply_to_of(msg, cfg)
        a = arg.strip().lower()
        if a in ("off", "关", "关闭"):
            self.store.update_kv("schedules", lambda st: [x for x in (st or []) if x.get("kind") != "digest"], [])
            self.push("每日简报", "已关闭每日简报。", reply_to=reply_to)
            return
        if a.startswith("on"):
            m = re.search(r"(\d{1,2})(?:[:：点](\d{1,2}))?", a)
            h, mi = (int(m.group(1)), int(m.group(2) or 0)) if m else (9, 30)
            item = self._add_schedule({"kind": "workday", "h": h, "m": mi, "label": f"工作日 {h:02d}:{mi:02d}"}, "每日简报", kind="digest")
            self.push("每日简报", f"🗞 已开启：工作日 {h:02d}:{mi:02d} 发送各项目昨天的进展（`{item['id']}`）。`/digest` 立即看一份，`/digest off` 关闭。", reply_to=reply_to)
            return
        self.push("每日简报", self.build_digest(), reply_to=reply_to)

    def build_digest(self, hours: int = 24) -> str:
        since = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        msgs = [m for m in self.store.list_messages(800) if str(m.get("ts") or m.get("time") or "") >= since]
        groups: dict[str, dict[str, Any]] = {}
        for m in msgs:
            key = str(m.get("project") or "") or "通用"
            g = groups.setdefault(key, {"asks": [], "last": ""})
            if m.get("role") == "user":
                g["asks"].append(str(m.get("text") or "").replace("\n", " ")[:50])
            elif m.get("title", "").endswith("Claude 回复") or "回复" in str(m.get("title") or ""):
                g["last"] = summarize_for_chat(str(m.get("text") or ""), 100).replace("\n", " ")
        lines = [f"### 🗞 近 {hours} 小时各项目进展", ""]
        if not groups:
            lines.append("- 没有新的对话。")
        for name, g in sorted(groups.items(), key=lambda kv: -len(kv[1]["asks"])):
            asks = g["asks"]
            lines.append(f"**{name}**（{len(asks)} 条需求）")
            for a in asks[-3:]:
                lines.append(f"- {a}")
            if g["last"]:
                lines.append(f"- 最近结果：{g['last']}")
        busy = [f"{s.project or os.path.basename(k)}（{s.in_flight} 条）" for k, s in self._slots.items() if s.in_flight > 0]
        queued = self.queue_overview()
        extra = []
        if busy:
            extra.append(f"- 进行中：{'、'.join(busy)}")
        if queued:
            extra.append("- 排队中：" + "、".join(f"{os.path.basename(k)} {n} 条" for k, n in queued.items()))
        if self._approval_open:
            extra.append(f"- 待你审批：{len(self._approval_open)} 条")
        pend = self.store.get_kv("closeloop", {}) or {}
        if pend:
            extra.append(f"- 待确认的需求闭环：{len(pend)} 条")
        t = self.route_stats(1)["today"]
        if t:
            extra.append(f"- 今日分诊 {t.get('total', 0)} 条，追问 {t.get('asked', 0)}，改派 {t.get('reassigned', 0)}")
        if extra:
            lines += ["", "**当前状态**"] + extra
        return "\n".join(lines)

    def _run_due_schedules(self) -> None:
        items = self.store.get_kv("schedules", []) or []
        now = time.time()
        due = [x for x in items if x.get("enabled", True) and float(x.get("next_ts") or 0) <= now]
        if not due:
            return
        for x in items:
            if x in due:
                x["last_ts"] = now
                x["next_ts"] = next_run_ts(x["spec"], now + 61)
        self.store.set_kv("schedules", items)
        cfg = self.get_config()
        for x in due:
            if x.get("kind") == "digest":
                self.push("每日简报", self.build_digest())
                continue
            text = f"{x.get('text')}\n\n[定时任务 {x['id']}（{x['spec'].get('label')}）自动触发]"
            msg = self._group_msg(f"sched-{x['id']}-{int(now)}")
            self.store.append_message(role="user", source="schedule", sender="定时任务", text=text, msg_id=msg.message_id)
            self._enqueue_route(("msg", text, msg, cfg, None))
            self.store.append_history("schedule_fire", id=x["id"], preview=str(x.get("text"))[:60])

    # ================= 9. 终端接手 =================
    def resume_command(self, key: str) -> tuple[str, str]:
        cfg = self.get_config()
        cwd = (cfg.get("default_cwd") or os.getcwd()) if key in ("", "__general__") else key
        sess = self.store.get_session(cwd) or {}
        sid = str(sess.get("session_id") or "")
        if not sid:
            return "", cwd
        claude = cfg.get("claude_bin") or "claude"
        if sys.platform.startswith("win"):
            return f'cd /d "{cwd}" && {claude} --resume {sid}', cwd
        return f"cd {shlex.quote(cwd)} && {claude} --resume {sid}", cwd

    def open_in_terminal(self, key: str) -> dict[str, Any]:
        cmd, cwd = self.resume_command(key)
        if not cmd:
            return {"ok": False, "msg": "这个会话还没有可续接的 session（先在钉钉里聊一句）"}
        with self._live_lock:
            busy = bool(self._slots.get(cwd) and self._slots[cwd].in_flight > 0)
        try:
            if sys.platform == "darwin":
                esc = cmd.replace("\\", "\\\\").replace('"', '\\"')
                subprocess.run(["osascript", "-e", f'tell application "Terminal" to do script "{esc}"', "-e", 'tell application "Terminal" to activate'], timeout=10, capture_output=True)
            elif sys.platform.startswith("win"):
                subprocess.Popen(["cmd", "/c", "start", "cmd", "/k", cmd], creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
            else:
                return {"ok": True, "msg": "请在终端执行下面的命令", "command": cmd}
        except Exception as ex:
            return {"ok": False, "msg": f"打开终端失败：{ex}", "command": cmd}
        warn = "（注意：网关这边还在处理中，两边同时写同一会话可能冲突，建议先在网关里 /stop）" if busy else ""
        return {"ok": True, "msg": f"已在终端打开会话{warn}", "command": cmd}

    def _cmd_resume(self, arg: str, msg: GatewayMessage, cfg: dict[str, Any]) -> None:
        reply_to = self._reply_to_of(msg, cfg)
        p = self._resolve_project(arg) if arg.strip() else None
        key = p.path if p else ""
        if arg.strip() and p is None:
            self.push("未找到项目", f"没认出项目：`{arg}`", reply_to=reply_to)
            return
        cmd, _cwd = self.resume_command(key)
        if not cmd:
            self.push("没有会话", "这个项目还没有可续接的会话。", reply_to=reply_to)
            return
        self.push("在电脑上接手", f"在电脑终端执行即可接着同一个会话聊：\n\n```\n{cmd}\n```\n\n也可以在 CSM 控制台的会话卡片上点「终端」。", reply_to=reply_to)

    # ================= 10. 回传图片 / 文件 =================
    def _extract_and_send_files(self, text: str, project: str) -> str:
        paths: list[str] = []
        for rx in (SEND_FILE_RE, LOCAL_IMG_RE):
            for m in rx.finditer(text or ""):
                p = m.group("path")
                if p not in paths and os.path.isfile(p):
                    paths.append(p)
        if not paths:
            return text
        sent, failed = [], []
        for p in paths[:6]:
            try:
                ok, err = (self.file_sender or self._dws_send_file)(p, project)
            except Exception as ex:
                ok, err = False, str(ex)
            (sent if ok else failed).append((p, err))
        out = text
        for p, _e in sent:
            name = os.path.basename(p)
            out = out.replace(f"[发送文件]({p})", f"📎 已发到群：`{name}`").replace(f"[发送图片]({p})", f"📎 已发到群：`{name}`").replace(f"[附件]({p})", f"📎 已发到群：`{name}`")
            out = re.sub(r"!\[[^\]]*\]\(" + re.escape(p) + r"\)", f"🖼 已发到群：`{name}`", out)
        for p, e in failed:
            out += f"\n\n> ⚠️ 文件 `{os.path.basename(p)}` 发送失败：{str(e)[:120]}"
        return out

    def _dws_send_file(self, path: str, project: str) -> tuple[bool, str]:
        """用本人身份通过 dws 发到网关群（webhook 机器人发不了本地图片 / 文件）。"""
        cfg = self.get_config()
        gid = cfg.get("group_id") or ""
        exe = compat.find_executable(cfg.get("dws_bin") or "dws")
        if not gid or not exe:
            return False, "未绑定群或未安装 dws"
        size = os.path.getsize(path)
        if size > int(cfg.get("send_file_max_mb") or 50) * 1024 * 1024:
            return False, f"文件太大（{size // 1024 // 1024} MB）"
        d, name = os.path.split(path)
        is_img = bool(re.search(r"\.(png|jpe?g|gif|webp)$", name, re.I))
        args = [exe, "chat", "+messages-send", "--as", "user", "--group", gid, "-f", "json", "--yes"]
        if is_img:
            args += ["--markdown", f"![{name}](./{name})"]
        else:
            args += ["--file", name]
        p = subprocess.run(compat.wrap_cmd(args), cwd=d, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        if p.returncode != 0:
            return False, (p.stderr or p.stdout or "dws 发送失败").strip()[-200:]
        try:
            js = json.loads(p.stdout or "{}")
            if js.get("error"):
                e = js["error"]
                return False, (e.get("message") if isinstance(e, dict) else str(e))[:200]
        except ValueError:
            pass
        self.store.append_history("send_file", project=project, name=name, size=size)
        return True, ""
