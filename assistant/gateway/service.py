"""GatewayService：独立可运行的钉钉 ↔ Claude Agent 双向网关核心服务。"""
from __future__ import annotations

import dataclasses
import os
import re
import secrets
import queue
import threading
import time
from datetime import datetime
from typing import Any, Callable

from collections import deque

from . import config as cfg_mod
from . import media as gw_media
from . import router
from .assign import Assignment, ProjectAssigner, is_followup, make_cli_ai_call
from .executor import MISROUTE_HINT, ClaudeExecutor, ExecutionResult, build_agent_prompt, build_task_prompt
from .features import CLOSE_LOOP_HINT, FILE_HINT, FeaturesMixin
from .claims import ClaimsMixin
from .jobs import JobsMixin, add_prompt
from .projects import Project, ProjectRegistry, _path_key, _norm_path
from .store import GatewayStore
from .transport import (
    DwsGroupPollInbound,
    DwsUserOutbound,
    GatewayMessage,
    InboundTransport,
    OutboundResult,
    OutboundTransport,
    WebhookOutbound,
    fetch_dws_owner,
)


_NOISE_RE = re.compile(r"^\[(动画表情|表情|语音|图片|视频|红包|撤回|系统消息)\]$")
_BACKOFF_STEPS = (4, 10, 30, 60)
_LISTEN_ERROR_AFTER = 3  # 连续几次拉取群消息失败后才在界面提示


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_tag() -> str:
    return "gw-" + secrets.token_hex(2)


_SOURCE_LABELS = {
    "jira": "Jira 单号",
    "path": "路径",
    "alias": "点名",
    "ai": "AI 判断",
    "image": "看截图",
    "sticky": "承接上文",
    "active": "补充进行中的任务",
    "keyword": "关键词",
    "general": "通用",
}


_MEDIA_HINT_RE = re.compile(r"\n*\[已(?:下载|上传)(?:图片|群文件)到本地[^\]]*\][\s\S]*$")
_MEDIA_TOKEN_RE = re.compile(r"\[(?:图片|图片消息|文件|视频|表情|动画表情|富文本)[^\]]*\](?:\([^)]*\))?")


def _is_media_only(text: str) -> bool:
    """消息只有图片 / 文件占位和本地路径提示，没有用户自己的文字。"""
    s = _MEDIA_HINT_RE.sub("", str(text or ""))
    if s == str(text or "") and not _MEDIA_TOKEN_RE.search(s):
        return False  # 没有任何媒体标记：是普通文字（或空）消息
    s = _MEDIA_TOKEN_RE.sub("", s)
    return not re.sub(r"[\s>\-:：]+", "", s)


# 会话退回「MISROUTE: 项目名」时，只有网关自己猜的分配才自动转走；用户点名 / 引用 / 改派的以用户为准
_REPLY_DECOR_RE = re.compile(r"^\s*\*\*【[^】]*】\*\*|\n-{3,}\n[^\n]*#gw-[\s\S]*$")  # 回复开头的项目标签、末尾的用量脚注
_GUESSED_NOTES = ("AI 判断", "看截图", "承接上文", "跟随上一条", "补充正在进行", "补充进行中", "关键词")
_MISROUTE_LINE_RE = re.compile(r"^[ \t>*`]*MISROUTE[*`]*[ \t]*[:：][ \t*`]*(.*)$", re.I | re.M)


def _source_label(src: str) -> str:
    return _SOURCE_LABELS.get(src, src or "")


class _LiveSlot:
    """一个项目目录对应的长驻 Claude 会话槽位（多项目并行的基本单元）。"""

    def __init__(self, cwd: str, project: str = ""):
        self.cwd = cwd
        self.project = project
        self.session: Any = None
        self.in_flight = 0
        self.hb_stop: threading.Event | None = None
        self.cfg: dict[str, Any] = {}
        self.last_used = time.time()
        self.turn: dict[str, Any] | None = None
        # 每条在途消息的回执信息（按发送顺序；一个 result 可能一次消费多条，见 ExecutionResult.consumed）
        self.pending: deque[dict[str, Any]] = deque()
        # 后台任务：Claude 停下来等结果时消息仍算在途，进度窗显示「后台等待中」
        self.background: list[str] = []
        self.background_ts = 0.0
        self.waiting: ExecutionResult | None = None  # 正在等后台任务时，最近一次中间汇报
        self.wait_noticed = False
        self.held_cost = 0.0  # 等待期间各轮已花的费用 / 用时，并进最终回复
        self.held_sec = 0.0
        self.last_info: dict[str, Any] = {}
        self.last_turn: dict[str, Any] = {}
        self.cost_seen: float | None = None  # CLI 报的是累计费用，记住上次的值才能算差额

    def reset_run(self) -> None:
        """会话进程换了或关了：清掉只属于旧进程的状态。"""
        self.background, self.waiting, self.wait_noticed = [], None, False
        self.held_cost = self.held_sec = 0.0
        self.cost_seen = None

    def wait_stage(self) -> str:
        if not self.background:
            return "后台任务已结束，等待继续…"
        more = f" 等 {len(self.background)} 项" if len(self.background) > 1 else ""
        return f"后台等待中：{self.background[0]}{more}"

    def alive(self) -> bool:
        try:
            return self.session is not None and bool(self.session.is_alive())
        except Exception:
            return self.session is not None


_ROUTE_PENDING_TTL = 900.0
_BACKGROUND_IDLE_SEC = 6 * 3600  # 还有后台任务在跑的空闲会话，至少留这么久再回收
_WAKE_GRACE_SEC = 120  # 后台任务都结束后，超过这么久还没自动继续就直接收尾
_PROGRESS_KEEP = 20  # 进度窗每个项目最多保留多少条节点说明


def _act_kind(step: str) -> str:
    tool = step.split(" ", 1)[0]
    if tool == "Bash":
        return "cmd"
    if tool in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        return "edit"
    if tool in ("Read", "Grep", "Glob"):
        return "read"
    return "other"


def _msg_ts(m: dict[str, Any]) -> float:
    try:
        return time.mktime(time.strptime(str(m.get("ts") or ""), "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return 0.0


class GatewayService(FeaturesMixin, JobsMixin, ClaimsMixin):
    """编排轮询、过滤、路由、Claude 执行与回发。

    支持注入 inbound / outbound / executor / task_hook 以便单元测试或宿主扩展。
    """

    def __init__(
        self,
        data_dir: str,
        *,
        inbound: InboundTransport | None = None,
        outbound: OutboundTransport | None = None,
        executor: ClaudeExecutor | None = None,
        task_hook: Callable[[str, dict[str, Any]], tuple[bool, str, str] | None] | None = None,
        owner_loader: Callable[[str], dict[str, Any]] | None = None,
        route_ai_call: Callable[[str], str] | None = None,
    ):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.store = GatewayStore(self.data_dir)
        self._cfg_lock = threading.RLock()
        self._cfg = cfg_mod.load_config(self.data_dir)
        self._injected_inbound = inbound
        self._injected_outbound = outbound
        self.executor = executor or ClaudeExecutor(self._cfg.get("claude_bin", ""))
        self.task_hook = task_hook
        self._owner_loader = owner_loader or fetch_dws_owner

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._chat_lock = threading.Lock()
        self._task_sem = threading.Semaphore(max(1, int(self._cfg.get("max_concurrent_tasks") or 1)))
        self._state_lock = threading.Lock()
        self._last_poll_at = ""
        self._last_error = ""     # 最近一次发送失败（下次发送成功时清除）；对应的消息上也会标「同步钉钉失败」
        self._poll_error = ""     # 监听群消息的失败原因（监听恢复就清除）
        self._fail_count = 0
        self._running = False
        self._handled_count = 0
        self._sent_count = 0
        self._active_turn: dict[str, Any] | None = None
        self._live_lock = threading.RLock()
        self._slots: dict[str, _LiveSlot] = {}
        self._reaper: threading.Thread | None = None
        self._reaper_stop = threading.Event()
        self._reaper_interval = 30.0
        # 智能项目分配
        self._route_lock = threading.Lock()
        # 路由队列：单线程按到达顺序逐条判定，避免并发线程抢锁导致消息乱序
        self._route_q: queue.Queue = queue.Queue()
        self._route_worker: threading.Thread | None = None
        # 单独发来、暂时没有归属的图片 / 文件：等几秒后面的文字说明再一起分配
        self._held_media: dict[str, Any] | None = None
        self.registry = ProjectRegistry(
            self._cfg.get("project_sources"),
            self._cfg.get("projects_extra"),
            scan_siblings=bool(self._cfg.get("scan_sibling_repos", True)),
        )
        self._injected_route_ai = route_ai_call
        self.assigner = ProjectAssigner(self.registry, ai_call=self._make_route_ai_call(self._cfg))
        self._features_init()
        self._jobs_init()
        self._claims_init()

    @staticmethod
    def _new_tag() -> str:
        return _new_tag()

    # ---------- 智能分配：AI 判定通道 ----------
    def _make_route_ai_call(self, cfg: dict[str, Any]) -> Callable[[str], str] | None:
        if not cfg.get("route_ai", True):
            return None
        if self._injected_route_ai is not None:
            return self._injected_route_ai
        # 只对真实 CLI 执行器启用（单测的 FakeExecutor 不应被路由判定消耗结果）
        if not isinstance(self.executor, ClaudeExecutor):
            return None
        return make_cli_ai_call(
            self.executor,
            model=cfg.get("route_model") or "haiku",
            cwd=self.data_dir,
            on_usage=lambda res: self.store.record_usage(res.tokens, cost_usd=res.cost_usd, model=cfg.get("route_model") or "haiku"),
            on_error=lambda err, final: self.store.append_history("route_ai_error", error=err[:200], final=final),
        )

    def get_config(self) -> dict[str, Any]:
        with self._cfg_lock:
            return dict(self._cfg)

    def public_config(self) -> dict[str, Any]:
        with self._cfg_lock:
            return cfg_mod.public_config(self._cfg)

    def update_config(self, patch: dict[str, Any], *, preserve_secrets: bool = True) -> dict[str, Any]:
        norm_patch = dict(patch or {})
        if "default_model" in norm_patch and "task_model" not in norm_patch:
            norm_patch["task_model"] = norm_patch["default_model"]
        if "default_effort" in norm_patch and "task_effort" not in norm_patch:
            norm_patch["task_effort"] = norm_patch["default_effort"]
        if "chat_tools" in norm_patch and "task_tools" not in norm_patch and norm_patch["chat_tools"] in ("edit", "readonly"):
            norm_patch["task_tools"] = norm_patch["chat_tools"]
        with self._cfg_lock:
            old_gid = self._cfg.get("group_id", "")
            self._cfg = cfg_mod.merge_config_patch(self._cfg, norm_patch, preserve_secrets=preserve_secrets)
            cfg_mod.save_config(self.data_dir, self._cfg)
            self.executor.claude_bin = self._cfg.get("claude_bin", "")
            new_gid = self._cfg.get("group_id", "")
            pub = cfg_mod.public_config(self._cfg)
            self.registry.configure(
                self._cfg.get("project_sources"),
                self._cfg.get("projects_extra"),
                scan_siblings=bool(self._cfg.get("scan_sibling_repos", True)),
            )
            self.assigner.ai_call = self._make_route_ai_call(self._cfg)
        if new_gid != old_gid:
            self.store.reset_for_group(new_gid)
        try:
            self.approval_args(self.get_config())  # 刷新审查规则文件：运行中的会话下一次调用工具就按新规则走
        except Exception:
            pass
        return pub

    def _build_inbound(self) -> InboundTransport:
        if self._injected_inbound is not None:
            return self._injected_inbound
        cfg = self.get_config()
        return DwsGroupPollInbound(cfg["group_id"], limit=30, dws_bin=cfg.get("dws_bin", ""))

    def _build_outbound(self) -> OutboundTransport:
        if self._injected_outbound is not None:
            return self._injected_outbound
        cfg = self.get_config()
        if cfg["sender_mode"] == "webhook" and cfg.get("webhook_url"):
            at_ids: list[str] = []
            if cfg.get("notify_at_me", True):
                owner = self.store.get_owner()
                if owner.get("user_id"):
                    at_ids.append(str(owner["user_id"]))
            return WebhookOutbound(
                cfg["webhook_url"],
                secret=cfg.get("webhook_secret", ""),
                keyword=cfg.get("webhook_keyword", ""),
                at_user_ids=at_ids,
                max_bytes=int(cfg.get("max_msg_bytes") or 18000),
                rate_limit_per_min=int(cfg.get("rate_limit_per_min") or 18),
            )
        return DwsUserOutbound(
            cfg["group_id"],
            dws_bin=cfg.get("dws_bin", ""),
            max_bytes=int(cfg.get("max_msg_bytes") or 18000),
            rate_limit_per_min=int(cfg.get("rate_limit_per_min") or 18),
        )

    def ensure_owner(self, force: bool = False) -> dict[str, Any]:
        owner = self.store.get_owner()
        if owner.get("user_id") and owner.get("open_dingtalk_id") and not force:
            return owner
        fetched = self._owner_loader(self.get_config().get("dws_bin", ""))
        if fetched:
            merged = dict(owner)
            merged.update({k: v for k, v in fetched.items() if v})
            self.store.set_owner(merged)
            return merged
        return owner

    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def start(self) -> tuple[bool, str]:
        cfg = self.get_config()
        if not cfg.get("group_id") and self._injected_inbound is None:
            return False, "请先绑定一个钉钉专用群"
        if cfg["sender_mode"] == "webhook" and not cfg.get("webhook_url") and self._injected_outbound is None:
            return False, "当前为 webhook 模式，请先填写群自定义机器人 Webhook URL/Token（或切换为 dws_user）"
        if self.is_running():
            return True, "网关已在运行中"
        self.store.reset_for_group(cfg.get("group_id", ""))
        self.ensure_owner(force=False)
        self._stop_event.clear()
        self._claims_join()
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="dingtalk-claude-gateway", daemon=True)
        self._thread.start()
        self.store.append_history("start", group_id=cfg.get("group_id", ""), sender_mode=cfg["sender_mode"])
        self._features_start()
        return True, "网关已启动"

    def stop(self) -> tuple[bool, str]:
        self._stopping = True  # 退出时保留进行中任务的现场，下次启动自动续接
        self._stop_event.set()
        self._running = False
        self._reaper_stop.set()
        self._close_live_session()
        self._claims_shutdown()
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=5.0)
        self.store.append_history("stop")
        return True, "网关已停止"

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = self.get_config()
            ok, err = self.poll_once()
            if ok:
                self._fail_count = 0
                with self._state_lock:
                    self._poll_error = ""  # 监听恢复就清掉，别等到下次发消息
                wait = max(2, int(cfg.get("poll_interval_sec") or 4))
            else:
                self._fail_count += 1
                idx = min(self._fail_count - 1, len(_BACKOFF_STEPS) - 1)
                wait = _BACKOFF_STEPS[idx]
                with self._state_lock:
                    self._poll_error = err
            self._stop_event.wait(wait)
        self._running = False
        with self._state_lock:
            self._poll_error = ""

    def _outbound_configured(self, cfg: dict[str, Any] | None = None) -> bool:
        if self._injected_outbound is not None:
            return True
        c = self.get_config() if cfg is None else cfg
        if c.get("sender_mode") == "webhook":
            return bool(c.get("webhook_url"))
        return bool(c.get("group_id"))

    def push(
        self,
        title: str,
        markdown: str,
        *,
        tag: str = "",
        ref_info: dict[str, Any] | None = None,
        reply_to: str = "",
        scope: dict[str, Any] | None = None,
        local_text: str = "",
    ) -> OutboundResult:
        """主动推送消息到网关群，并始终写入本地聊天记录（即使未绑定钉钉群也能在聊天窗口正常对话）。

        local_text：本地聊天记录里保存的完整正文（长回复在钉钉里只发摘要 + 文档链接时使用）。"""
        cfg = self.get_config()
        sc = scope or (ref_info if (ref_info and ref_info.get("project")) else None) or {}
        sc_kw = {"cwd": str(sc.get("cwd") or ""), "project": str(sc.get("project") or "")}
        body = (markdown or "").strip()
        if tag and f"#{tag}" not in body:
            body = f"**[#{tag}]** {body}"
        if tag and ref_info:
            self.store.bind_ref(tag.lower(), ref_info)
        local_body = body
        if local_text:
            local_body = local_text.strip()
            if tag and f"#{tag}" not in local_body:
                local_body = f"**[#{tag}]** {local_body}"

        if not self._outbound_configured(cfg):
            self.store.append_message(
                role="assistant",
                source="claude",
                sender=cfg.get("bot_name") or "Claude",
                title=title,
                text=local_body,
                tag=tag,
                synced=False,
                sync_error="",
                **sc_kw,
            )
            with self._state_lock:
                self._sent_count += 1
            return OutboundResult(ok=True, sent_count=0)

        outbound = self._build_outbound()
        self.store.record_sent(text=body)
        want_mention = bool(cfg.get("notify_at_me", True))
        try:
            res = outbound.send(title, body, reply_to=reply_to, mention=want_mention)
        except TypeError:
            # 兼容不接收 mention 参数的自定义/测试 OutboundTransport
            res = outbound.send(title, body, reply_to=reply_to)
        if res.ok:
            for mid in res.message_ids:
                self.store.record_sent(message_id=mid, text=body)
                if ref_info:
                    self.store.bind_ref(mid, ref_info)
            with self._state_lock:
                self._sent_count += max(1, res.sent_count)
                self._last_error = ""
            self.store.append_history("send", title=title[:60], tag=tag, ok=True, preview=body[:120])
            self.store.append_message(
                role="assistant",
                source="claude",
                sender=cfg.get("bot_name") or "Claude",
                title=title,
                text=local_body,
                tag=tag,
                msg_id=res.message_ids[0] if res.message_ids else "",
                synced=True,
                **sc_kw,
            )
        else:
            with self._state_lock:
                self._last_error = res.error
            self.store.append_history("send", title=title[:60], tag=tag, ok=False, error=res.error[:200])
            self.store.append_message(
                role="assistant",
                source="claude",
                sender=cfg.get("bot_name") or "Claude",
                title=title,
                text=local_body,
                tag=tag,
                synced=False,
                sync_error=res.error[:200],
                **sc_kw,
            )
        return res

    def send_from_ui(
        self,
        text: str,
        *,
        sync_to_group: bool = True,
        quoted_tag: str = "",
        image_files: list[str] | None = None,
        target_cwd: str = "",
    ) -> dict[str, Any]:
        """从控制台聊天窗口直接发消息（支持粘贴/拖拽截图）给 Claude，并可选同步到已绑定的钉钉群。

        target_cwd：控制台侧边栏选中的会话（项目目录或 "__general__"），指定后跳过智能分配直接发给该会话。"""
        body = (text or "").strip()
        attachments: list[dict[str, Any]] = []
        local_paths: list[str] = []
        for fname in (image_files or [])[:4]:
            fp, _ctype = gw_media.resolve_cached_file(self.data_dir, fname)
            if fp:
                bn = os.path.basename(fp)
                attachments.append({
                    "kind": "image",
                    "label": bn,
                    "file": bn,
                    "url": f"/api/gateway/media?file={bn}",
                })
                local_paths.append(fp)
        if not body and not attachments:
            return {"ok": False, "msg": "消息内容不能为空"}
        display_body = body or "[图片]"
        cfg = self.get_config()
        owner = self.ensure_owner(force=False)
        sender_name = owner.get("user_name") or "我"
        sender_id = owner.get("user_id") or "ui_owner"
        mid = f"ui_{secrets.token_hex(6)}"
        q_text = f"#{quoted_tag.lstrip('#')}" if quoted_tag else ""

        synced = False
        sync_error = ""
        if sync_to_group and body and self._outbound_configured(cfg):
            out_body = f"**[{sender_name}]** {body}"
            self.store.record_sent(text=out_body)
            self.store.record_sent(text=body)
            res = self._build_outbound().send(f"{sender_name} 的消息", out_body)
            if res.ok:
                synced = True
                for omid in res.message_ids:
                    self.store.record_sent(message_id=omid, text=out_body)
            else:
                sync_error = res.error[:200]

        rec = self.store.append_message(
            role="user",
            source="ui",
            sender=sender_name,
            text=display_body,
            tag=quoted_tag.lstrip("#").lower() if quoted_tag else "",
            msg_id=mid,
            attachments=attachments,
            synced=synced if (sync_to_group and body and self._outbound_configured(cfg)) else False,
            sync_error=sync_error,
        )
        with self._state_lock:
            self._handled_count += 1
        self.store.append_history("ui_inbound", message_id=mid, sender=sender_name, preview=display_body[:120], synced=synced)
        prompt_text = body or "请查看我发送的图片并反馈。"
        if local_paths:
            hint = "\n".join(f"- {p}" for p in local_paths)
            prompt_text = f"{prompt_text}\n\n[已上传图片到本地，可用 Read 工具直接查看]\n{hint}"
        msg = GatewayMessage(
            message_id=mid,
            conversation_id=cfg.get("group_id") or "local_ui",
            sender_id=sender_id,
            sender_name=sender_name,
            text=prompt_text,
            create_ts=time.time(),
            create_time=_now_str(),
            quoted_text=q_text,
        )
        tgt = (target_cwd or "").strip()
        if tgt and not local_paths and self._reassign_from_scope(body, tgt, msg, cfg):
            return {"ok": True, "message": rec, "synced": synced, "sync_error": sync_error}
        if tgt and not router.parse_command(prompt_text):
            if tgt == "__general__":
                self.store.add_route_recent("", "", prompt_text)
                threading.Thread(
                    target=self._run_chat_turn, args=(prompt_text, msg, cfg, "", ""), daemon=True
                ).start()
            else:
                proj = self.registry.find_by_path(tgt)
                if proj is not None:
                    self.store.tag_message(mid, proj.path, proj.name)
                    rec["cwd"], rec["project"] = proj.path, proj.name
                    self.store.add_route_recent(proj.name, proj.path, prompt_text)
                threading.Thread(
                    target=self._run_chat_turn,
                    args=(prompt_text, msg, cfg, "", proj.path if proj else tgt),
                    kwargs={"project": proj, "route_note": "控制台指定会话"},
                    daemon=True,
                ).start()
            return {"ok": True, "message": rec, "synced": synced, "sync_error": sync_error}
        self.handle_message(msg, prompt_text)
        return {"ok": True, "message": rec, "synced": synced, "sync_error": sync_error}

    def send_test(self) -> OutboundResult:
        cfg = self.get_config()
        text = (
            "### 钉钉 Claude 网关测试消息\n\n"
            f"- 绑定群：`{cfg.get('group_name') or cfg.get('group_id') or '未绑定'}`\n"
            f"- 发送方式：`{cfg.get('sender_mode')}`\n"
            f"- 默认模型：`{cfg.get('default_model')}` / 任务模型：`{cfg.get('task_model')}`\n\n"
            "看到这条消息说明出站通道已连通。"
        )
        return self.push("Claude 网关测试", text)

    def reset_session(self) -> None:
        self._close_live_session()
        self.store.clear_active_session()
        self.store.append_history("reset_session")

    def _close_slot(self, key: str) -> bool:
        """关闭某个项目的长驻会话进程（保留 store 里的 session_id，下次可续接）。"""
        self._inflight_clear(key)
        self._queues.pop(key, None)
        with self._live_lock:
            slot = self._slots.pop(key, None)
            if slot is None:
                return False
            sess = slot.session
            was_busy = slot.in_flight > 0 or sess is not None
            ended = slot.turn if slot.in_flight > 0 else None
            slot.session = None
            slot.in_flight = 0
            slot.pending.clear()
            slot.turn = None
            hb = slot.hb_stop
            slot.hb_stop = None
        self._record_job(ended, key, slot.project, "stopped")
        if hb is not None:
            hb.set()
        if sess is not None:
            try:
                sess.stop()
            except Exception:
                pass
        self._claim_settle(key)
        return was_busy

    def _close_live_session(self) -> bool:
        with self._live_lock:
            keys = list(self._slots)
        was_busy = False
        for k in keys:
            was_busy = self._close_slot(k) or was_busy
        with self._state_lock:
            self._active_turn = None
        return was_busy

    def _ensure_reaper(self) -> None:
        """独立的空闲回收线程：不依赖钉钉群轮询，纯控制台本地对话时也会按时回收空闲进程。"""
        with self._live_lock:
            if self._reaper is not None and self._reaper.is_alive():
                return
            self._reaper_stop.clear()
            self._reaper = threading.Thread(target=self._reaper_loop, name="gw-slot-reaper", daemon=True)
            self._reaper.start()

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(self._reaper_interval):
            try:
                self._reap_idle_slots(self.get_config())
                self._check_waiting(self.get_config())
            except Exception:
                pass
            with self._live_lock:
                if not self._slots:
                    self._reaper = None
                    return  # 没有会话进程了就退出，下次开会话时再拉起

    def _maybe_fresh_session(self, key: str, cfg: dict[str, Any]) -> str:
        """会话太久没对话时，丢弃旧 session_id，让下一条消息开新会话。返回给用户看的说明（无则空）。"""
        limit = int(cfg.get("session_fresh_idle_sec") or 0)
        if limit <= 0:
            return ""
        sess = self.store.get_session(key)
        if not sess or not sess.get("session_id"):
            return ""
        ts = float(sess.get("updated_ts") or 0)
        if not ts and sess.get("updated_at"):
            try:
                ts = datetime.strptime(str(sess["updated_at"]), "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                ts = 0.0
        if not ts:
            return ""
        idle = time.time() - ts
        with self._live_lock:
            slot = self._slots.get(key)
            busy = slot is not None and slot.in_flight > 0
        if idle < limit or busy:
            return ""
        self._close_slot(key)
        self.store.clear_session(key)
        hours = idle / 3600
        gap = f"{hours:.1f} 小时" if hours < 48 else f"{hours / 24:.0f} 天"
        self.store.append_history("session_fresh", cwd=key, idle_sec=int(idle))
        return f"距上次对话 {gap}，已自动开启新会话"

    def _reap_idle_slots(self, cfg: dict[str, Any]) -> None:
        idle_sec = int(cfg.get("live_idle_sec") or 1800)
        now = time.time()
        with self._live_lock:
            stale = [
                k
                for k, s in self._slots.items()
                if s.in_flight == 0 and now - s.last_used > (max(idle_sec, _BACKGROUND_IDLE_SEC) if s.background else idle_sec)
            ]
        for k in stale:
            self._close_slot(k)
            self.store.append_history("slot_reaped", cwd=k)

    def _check_waiting(self, cfg: dict[str, Any]) -> None:
        """等后台任务的兜底：任务没了却没自动继续 → 用最后一次汇报收尾；等太久 → 提醒一次。"""
        now = time.time()
        idle_sec = int(cfg.get("live_idle_sec") or 1800)
        finish: list[tuple[str, ExecutionResult]] = []
        notice: list[tuple[str, str, str, str]] = []
        with self._live_lock:
            for k, s in self._slots.items():
                if s.waiting is None:
                    continue
                quiet = now - max(s.last_used, s.background_ts)
                if not s.background and quiet > _WAKE_GRACE_SEC:
                    finish.append((k, dataclasses.replace(s.waiting, waiting=False, cost_usd=None, tokens={}, duration_sec=0.0)))
                    s.waiting = None
                    release = getattr(s.session, "release_held", None)
                    if release:
                        release()
                elif s.background and not s.wait_noticed and now - s.last_used > idle_sec:
                    s.wait_noticed = True
                    mins = int((now - s.last_used) / 60)
                    notice.append((k, s.project, f"⏳ {s.wait_stage()}，已等 {mins} 分钟还没结果。\n\n{s.waiting.text}", str(s.last_info.get("reply_to") or "")))
        for k, res in finish:
            self._handle_live_result(k, res)
        for k, project, body, reply_to in notice:
            label = f"【{project}】" if project else ""
            self.push(f"{label}后台任务等待较久", f"{label}{body}", reply_to=reply_to, scope={"cwd": k, "project": project})

    def live_slots(self) -> list[dict[str, Any]]:
        with self._live_lock:
            return [
                {
                    "cwd": s.cwd,
                    "project": s.project,
                    "alive": s.alive(),
                    "in_flight": s.in_flight,
                    "stage": (s.turn or {}).get("stage", ""),
                    "last_used": s.last_used,
                    "background": list(s.background),
                }
                for s in self._slots.values()
            ]

    def cancel_active(self, task_id: str) -> bool:
        tid = (task_id or "").lstrip("#").lower()
        if tid in ("", "chat"):
            closed = self._close_live_session()
            cancelled = self.executor.cancel("chat")
            return closed or cancelled
        return self.executor.cancel(tid)

    def _is_authorized(self, msg: GatewayMessage, cfg: dict[str, Any]) -> bool:
        allowed_ids = set(cfg.get("allowed_sender_ids") or [])
        allowed_names = set(cfg.get("allowed_sender_names") or [])
        if cfg.get("allow_self", True):
            owner = self.ensure_owner(force=False)
            if owner.get("user_id"):
                allowed_ids.add(str(owner["user_id"]))
            if owner.get("open_dingtalk_id"):
                allowed_ids.add(str(owner["open_dingtalk_id"]))
            if owner.get("user_name"):
                allowed_names.add(str(owner["user_name"]))
        if not allowed_ids and not allowed_names:
            # 未识别出本人且未配置白名单时，默认拒绝，避免裸奔
            return False
        if msg.sender_id and msg.sender_id in allowed_ids:
            return True
        if msg.sender_name and msg.sender_name in allowed_names:
            return True
        return False

    def _should_ignore(self, msg: GatewayMessage, cfg: dict[str, Any]) -> str | None:
        if self.store.is_seen(msg.message_id):
            return "seen"
        if self.store.is_own_sent(message_id=msg.message_id, text=msg.text):
            return "own_sent"
        bot_name = (cfg.get("bot_name") or "").strip()
        if cfg.get("sender_mode") == "webhook" and bot_name and msg.sender_name == bot_name:
            return "bot_sender"
        text = (msg.text or "").strip()
        if not text or _NOISE_RE.match(text):
            return "empty_or_noise"
        if not self._is_authorized(msg, cfg):
            return "unauthorized"
        return None

    def poll_once(self) -> tuple[bool, str]:
        """执行一次增量拉取与分派（同步拉取，耗时 AI 调用放后台线程）。"""
        cfg = self.get_config()
        if not cfg.get("group_id") and self._injected_inbound is None:
            return False, "未绑定目标群 ID"
        inbound = self._build_inbound()
        ok, msgs, err = inbound.fetch()
        with self._state_lock:
            self._last_poll_at = _now_str()
        if not ok:
            return False, err

        # 首次启动只建立游标与 seen_ids，绝不重放历史消息
        if not self.store.initialized:
            max_ts = max((m.create_ts for m in msgs), default=time.time())
            max_tstr = max((m.create_time for m in msgs if m.create_time), default=_now_str())
            self.store.mark_initialized(max_ts, max_tstr, [m.message_id for m in msgs])
            self.store.append_history("cursor_init", seed_count=len(msgs), cursor_time=max_tstr)
            return True, ""

        cursor_ts = self.store.cursor_ts()
        for msg in msgs:
            if msg.create_ts and cursor_ts and msg.create_ts < cursor_ts - 1.0:
                if self.store.is_seen(msg.message_id):
                    continue
            reason = self._should_ignore(msg, cfg)
            self.store.mark_seen(msg.message_id)
            if msg.create_ts:
                self.store.advance_cursor(msg.create_ts, msg.create_time)
            if reason:
                if reason == "unauthorized":
                    self.store.append_history(
                        "ignored_unauthorized",
                        sender=msg.sender_name,
                        sender_id=msg.sender_id,
                        preview=(msg.text or "")[:80],
                    )
                continue

            matched, cleaned = router.strip_prefix(router.strip_bot_mention(msg.text, cfg.get("bot_name") or "Claude"), cfg.get("require_prefix", ""))
            if not matched or not cleaned:
                continue
            with self._state_lock:
                self._handled_count += 1
            self._ack_received(inbound, msg, cfg)
            img_refs = gw_media.extract_images(cleaned, msg.raw)
            file_refs = gw_media.extract_files(cleaned, msg.raw)
            voice_info = gw_media.extract_voice(cleaned, msg.raw)
            attachments: list[dict[str, Any]] = []
            local_img_paths: list[str] = []
            local_file_paths: list[tuple[str, str]] = []
            for ref in img_refs[:4]:
                att: dict[str, Any] = {
                    "kind": "image",
                    "label": ref.get("label") or "图片",
                    "media_id": ref["media_id"],
                    "message_id": msg.message_id,
                    "conversation_id": msg.conversation_id,
                }
                if self._injected_inbound is None:
                    dl_ok, dl_res = gw_media.download_image(
                        self.data_dir,
                        media_id=ref["media_id"],
                        message_id=msg.message_id,
                        conversation_id=msg.conversation_id,
                        dws_bin=cfg.get("dws_bin", ""),
                    )
                    if dl_ok:
                        att["file"] = os.path.basename(dl_res)
                        att["url"] = f"/api/gateway/media?file={att['file']}"
                        local_img_paths.append(dl_res)
                attachments.append(att)

            for fref in file_refs[:3]:
                fatt: dict[str, Any] = {
                    "kind": "file",
                    "label": fref.get("label") or "文件",
                    "file_id": fref["id"],
                    "message_id": msg.message_id,
                }
                if self._injected_inbound is None:
                    dl_ok, dl_res = gw_media.download_file(
                        self.data_dir,
                        item_id=fref["id"],
                        source=fref.get("source") or "fileId",
                        label=fref.get("label") or "file.bin",
                        message_id=msg.message_id,
                        conversation_id=msg.conversation_id,
                        dws_bin=cfg.get("dws_bin", ""),
                    )
                    if dl_ok:
                        fatt["path"] = dl_res
                        local_file_paths.append((fref.get("label") or os.path.basename(dl_res), dl_res))
                attachments.append(fatt)

            display_text = gw_media.strip_media_hints(cleaned) if attachments else cleaned
            prompt_for_claude = cleaned

            # 语音消息：优先使用钉钉自带转写，否则尝试本地 ASR / Whisper
            if voice_info is not None:
                transcript = voice_info.get("transcript") or ""
                if not transcript and voice_info.get("media_id") and self._injected_inbound is None:
                    t_ok, t_res = gw_media.transcribe_voice(
                        self.data_dir,
                        media_id=voice_info["media_id"],
                        message_id=msg.message_id,
                        conversation_id=msg.conversation_id,
                        asr_cmd=cfg.get("asr_cmd", ""),
                        dws_bin=cfg.get("dws_bin", ""),
                    )
                    if t_ok:
                        transcript = t_res
                    else:
                        self.store.append_message(
                            role="user",
                            source="dingtalk",
                            sender=msg.sender_name or "成员",
                            text="🎤 [语音消息]",
                            msg_id=msg.message_id,
                            synced=True,
                            ts=msg.create_time or "",
                        )
                        self.push("语音暂未转写", t_res)
                        continue
                if transcript:
                    display_text = f"🎤 {transcript}"
                    prompt_for_claude = transcript

            self.store.append_history(
                "inbound",
                message_id=msg.message_id,
                sender=msg.sender_name,
                preview=display_text[:120],
            )
            self.store.append_message(
                role="user",
                source="dingtalk",
                sender=msg.sender_name or "成员",
                text=display_text,
                tag=router.extract_ref_tag(cleaned) or router.extract_ref_tag(msg.quoted_text),
                msg_id=msg.message_id,
                attachments=attachments,
                synced=True,
                ts=msg.create_time or "",
            )
            hints: list[str] = []
            if local_img_paths:
                hints.append("[已下载图片到本地，可用 Read 工具直接查看]\n" + "\n".join(f"- {p}" for p in local_img_paths))
            if local_file_paths:
                hints.append("[已下载群文件到本地，可用 Read 工具查看分析]\n" + "\n".join(f"- {lbl}: {p}" for lbl, p in local_file_paths))
            if hints:
                prompt_for_claude = f"{prompt_for_claude}\n\n" + "\n\n".join(hints)
            self.handle_message(msg, prompt_for_claude)
        return True, ""

    def _ack_received(self, inbound: InboundTransport, msg: GatewayMessage, cfg: dict[str, Any]) -> None:
        """在用户的消息上贴「OK」表示已收到。"""
        react = getattr(inbound, "add_reaction", None)
        if react is not None:
            self._react_async(react, msg.message_id, cfg.get("ack_emoji") or "")

    def ack_other_group(self, conversation_id: str, message_id: str) -> None:
        """其他群里派给我的需求：贴同样的表情。网关自己的群在收到时已经贴过。"""
        cfg = self.get_config()
        if not cfg.get("ack_other_groups") or not conversation_id or not message_id or conversation_id == cfg.get("group_id"):
            return
        self._react_async(DwsGroupPollInbound(conversation_id, dws_bin=cfg.get("dws_bin", "")).add_reaction, message_id, cfg.get("ack_emoji") or "")

    def _react_async(self, react: Callable[[str, str], tuple[bool, str]], message_id: str, emoji: str) -> None:
        """放后台做，失败只记历史，不影响任务处理。"""
        if not emoji:
            return

        def _go() -> None:
            err = self.tasks.ack(message_id, lambda: react(message_id, emoji))
            if err:
                self.store.append_history("ack_error", message_id=message_id, error=err[:200])

        threading.Thread(target=_go, name="gw-ack", daemon=True).start()

    def handle_message(self, msg: GatewayMessage, text: str) -> None:
        cfg = self.get_config()
        if self.tasks.taken_over(msg.message_id):  # 网关关着的时候发的，监控会话已经接走
            self.store.append_history("claim_yield", to="monitor", preview=text[:60])
            return
        cmd = router.parse_command(text)
        if cmd is not None:
            self._handle_command(cmd, msg, cfg)
            return

        # 决策答复带着自己的编号，最先认，绝不能漏进分诊当成新任务
        if self._handle_decision_reply(text, msg, cfg):
            return

        # 引用监控会话推的进度来回复：归监控会话，也不能被「可以」这类审批口令截走
        if not router.is_claude_slash_command(text) and self._handle_progress_quote(text, msg, cfg):
            return

        # 优先检查引用消息或显式 #gw-xxxx 标签
        ref_key = router.extract_ref_tag(text) or router.extract_ref_tag(msg.quoted_text)
        ref = self.store.lookup_ref(ref_key) if ref_key else None
        if ref is None and msg.quoted_message_id:
            ref = self.store.lookup_ref(msg.quoted_message_id)

        if ref and ref.get("kind") == "task" and ref.get("id"):
            self._continue_task(str(ref["id"]), text, msg, cfg)
            return

        # 审批 / 需求闭环确认 / 插队 / 定时任务：就地处理，不进分诊
        if self._handle_approval_reply(text, ref, msg, cfg):
            return
        if self._handle_closeloop_reply(text, ref, msg, cfg):
            return
        if self._handle_jump_queue(text, msg, cfg):
            return
        if self._handle_schedule_text(text, msg, cfg):
            return

        if cfg.get("smart_routing", True) and self.registry.projects():
            self._enqueue_route(("msg", text, msg, cfg, ref))
            return

        # 未开启智能分配：沿用单目录多轮对话
        session_id = str(ref.get("session_id") or "") if ref else ""
        cwd = str(ref.get("cwd") or "") if ref else ""
        real = self._turn_cwd(cwd, cfg)
        if not self._claim_begin(self.registry.find_by_path(real), real, msg, text, cfg=cfg):
            return
        threading.Thread(
            target=self._run_chat_turn,
            args=(text, msg, cfg, session_id, cwd),
            kwargs={"claimed": True},
            daemon=True,
        ).start()

    # ================= 智能项目分配 =================
    def _resolve_project(self, name: str) -> Project | None:
        """把用户口头说的项目名（x11 / merge x11 / mx11 / 路径）解析成项目。"""
        s = (name or "").strip()
        if not s:
            return None
        p = self.registry.find_by_name(s) or self.registry.find_by_path(os.path.expanduser(s))
        if p:
            return p
        hits = self.assigner.rule_hits(s)
        return hits[0][0] if len(hits) == 1 else None

    def _sticky(self, cfg: dict[str, Any]) -> tuple[Project | None, float | None]:
        pinned = self.store.get_pinned()
        if pinned:
            p = self.registry.find_by_path(pinned)
            if p:
                return p, 0.0
        recent = self.store.route_recent()
        if recent:
            last = recent[-1]
            p = self.registry.find_by_path(str(last.get("cwd") or "")) if last.get("cwd") else None
            if p:
                return p, time.time() - float(last.get("ts") or 0)
        return None, None

    def _active_for_ai(self) -> list[dict[str, Any]]:
        """正在处理中的项目会话及其当前任务（给路由判断「纠正 / 补充」该进哪个会话）。"""
        out: list[dict[str, Any]] = []
        now = time.time()
        with self._live_lock:
            for cwd, slot in self._slots.items():
                if slot.in_flight <= 0:
                    continue
                p = self.registry.find_by_path(cwd)
                if p is None:
                    continue
                tasks = [str(x.get("prompt") or "") for x in list(slot.pending)]
                started = float((slot.turn or {}).get("started_ts") or slot.last_used or now)
                out.append({"project": p, "tasks": tasks[-3:], "age_sec": max(0, now - started)})
        return out

    def _timeline_for_ai(self, skip: set[str] | None = None) -> list[dict[str, Any]]:
        """最近一小时群里的对话（用户消息 + 各会话回复，按时间排），给 AI 认「这条在接哪一条」。"""
        now = time.time()
        out = []
        for m in self.store.list_messages(60):
            age = now - _msg_ts(m)
            if age > 3600 or str(m.get("id") or "") in (skip or set()):
                continue
            text = _REPLY_DECOR_RE.sub("", gw_media.split_local_images(str(m.get("text") or ""))[0])
            text = " ".join(text.split())
            if text:
                user = m.get("role") == "user"
                out.append({
                    "role": "user" if user else "assistant",
                    "project": m.get("project") or "",
                    "text": text[:120] if user or len(text) <= 260 else f"{text[:160]} … {text[-90:]}",  # 回复末尾常是在问用户的话
                    "ago": f"{int(age // 60)}分钟" if age >= 60 else f"{max(0, int(age))}秒",
                })
        # 一个会话连着汇报时只留最后两条，免得把别的线挤出去
        kept: list[dict[str, Any]] = []
        for x in reversed(out):
            if x["role"] == "assistant" and sum(1 for k in kept if k["role"] == "assistant" and k["project"] == x["project"]) >= 2:
                continue
            kept.append(x)
        return kept[:12][::-1]

    def _upcoming_msgs(self) -> list[tuple]:
        """分诊队列里排在后面、还没轮到的消息（连着发的几条常互相解释）。"""
        with self._route_q.mutex:
            return [x for x in list(self._route_q.queue) if x[0] == "msg"][:3]

    def _enqueue_route(self, item: tuple) -> None:
        with self._live_lock:
            if self._route_worker is None or not self._route_worker.is_alive():
                self._route_worker = threading.Thread(target=self._route_loop, name="gw-route", daemon=True)
                self._route_worker.start()
        self._route_q.put(item)

    def _route_loop(self) -> None:
        while True:
            item = self._route_q.get()
            try:
                if item[0] == "msg":
                    _k, text, msg, cfg, ref = item
                    self._route_and_dispatch(text, msg, cfg, ref)
                elif item[0] == "flush_media":
                    self._flush_held_media(item[1])
            except Exception as ex:
                self.store.append_history("route_error", error=str(ex)[:200])

    def _route_and_dispatch(self, text: str, msg: GatewayMessage, cfg: dict[str, Any], ref: dict[str, Any] | None) -> None:
        try:
            with self._route_lock:
                decision = self._decide_route(text, msg, cfg, ref)
                if decision and not decision.get("fanout"):
                    self._absorb_pending(decision)
        except Exception as ex:  # 路由异常不能吞掉用户消息：退回默认目录处理
            self.store.append_history("route_error", error=str(ex)[:200])
            decision = {"cwd": "", "project": None, "note": "", "text": text}
        if not decision:
            return
        note = str(decision.get("note") or "")
        if not decision.get("no_stat"):
            self.store.bump_route_stat("auto", source=(note.split("：")[0].split("（")[0][:12] or "通用"))
        if decision.get("fanout"):
            self._launch_fanout(decision["fanout"], decision.get("text") or text, msg, cfg, note, decision.get("parts"), decision.get("leftover"))
            return
        src = self.extract_source(decision.get("text") or text)
        if src:
            decision["meta"] = {**(decision.get("meta") or {}), "source": src}
        self._launch_turn(decision, msg, cfg, text)

    def _launch_turn(self, decision: dict[str, Any], msg: GatewayMessage, cfg: dict[str, Any], text: str) -> bool:
        """返回 False 表示让给别人做了。"""
        p = decision.get("project")
        if p is not None:  # 排队的也先标上归属：后面的消息要靠它认对话脉络
            self.store.tag_message(msg.message_id, p.path, p.name)
            for mid in [decision.get("orig_msg_id")] + list(decision.get("extra_msg_ids") or []):
                if mid:
                    self.store.tag_message(str(mid), p.path, p.name)
        meta = dict(decision.get("meta") or {})
        refs = self._claim_refs(msg, *(meta.get("refs") or []), decision.get("orig_msg_id"), *(decision.get("extra_msg_ids") or []))
        meta["refs"] = refs  # 重启续接时靠它认回是哪几条消息
        decision = {**decision, "meta": meta}
        cwd, body = self._turn_cwd(decision.get("cwd") or "", cfg), decision.get("text") or text
        if not self._claim_begin(p, cwd, msg, body, refs=refs, meta=meta, cfg=cfg):
            self._fanout_done(str(meta.get("fanout") or ""), cwd, True, "已转给正在做的会话")
            return False
        if self._maybe_queue(decision, msg, cfg, text):
            self._claim_end(cwd)
            return True
        # 执行放到独立线程：路由队列只负责按顺序判定，不被某个项目的长任务卡住
        threading.Thread(
            target=self._run_chat_turn,
            args=(decision.get("text") or text, msg, cfg, "", decision.get("cwd") or ""),
            kwargs={"project": p, "route_note": decision.get("note") or "", "meta": meta, "claimed": True},
            name="gw-turn",
            daemon=True,
        ).start()
        return True

    def _live_pending(self) -> dict[str, Any] | None:
        pending = self.store.get_route_pending()
        if pending and time.time() - float(pending.get("ts") or 0) > _ROUTE_PENDING_TTL:
            self.store.set_route_pending(None)
            return None
        return pending

    def _absorb_pending(self, decision: dict[str, Any]) -> None:
        """还有消息在等「交给哪个项目」的回答，而后面这条已明确派到其中某个候选项目：把等待中的消息一起带过去。"""
        p = decision.get("project")
        pending = self._live_pending()
        if p is None or not pending or p.path not in (pending.get("options") or []):
            return
        self.store.set_route_pending(None)
        decision["text"] = f"{pending.get('text') or ''}\n\n{decision.get('text') or ''}".strip()
        decision["extra_msg_ids"] = list(decision.get("extra_msg_ids") or []) + list(pending.get("msg_ids") or [pending.get("msg_id")])
        n = len(pending.get("msg_ids") or [1])
        decision["note"] = f"{decision.get('note') or ''}（连同之前待确认的 {n} 条消息）"

    def _take_held_media(self, text: str, decision_ids: list[str]) -> str:
        """把暂存的图片 / 文件拼到这条文字前面（截图 + 语音说明是一件事）。"""
        held = self._held_media
        if not held:
            return text
        self._held_media = None
        decision_ids.extend(held["msg_ids"])
        return f"{held['text']}\n\n{text}".strip()

    def _flush_held_media(self, hid: str) -> None:
        """暂存的图片等不到文字说明：跟随最近聊的项目，没有就按通用问题处理，绝不丢弃。"""
        with self._route_lock:
            held = self._held_media
            if not held or held["id"] != hid:
                return
            self._held_media = None
            decision = self._route_media_only(held["text"], held["msg"], held["cfg"], held["hold"], held["msg_ids"])
            if decision is None:
                return
            decision["extra_msg_ids"] = held["msg_ids"][:-1]
            self._absorb_pending(decision)
        self._launch_turn(decision, held["msg"], held["cfg"], held["text"])

    def _assign(self, text: str, cfg: dict[str, Any], msg_ids: list[str] | None = None, *, retry: bool = True) -> Assignment:
        sticky, sticky_age = self._sticky(cfg)
        queued = self._upcoming_msgs()
        a: Assignment = self.assigner.assign(
            text,
            timeline=self._timeline_for_ai({*(msg_ids or []), *(str(x[2].message_id) for x in queued)}),
            upcoming=[str(x[1]) for x in queued],
            examples=self.store.route_examples(),
            active=self._active_for_ai(),
            sticky=sticky,
            sticky_age_sec=sticky_age,
            sticky_window_sec=float(cfg.get("route_sticky_sec") or 600),
        )
        self.store.append_history(
            "route",
            project=a.label,
            confidence=round(a.confidence, 2),
            source=a.source,
            basis=a.basis,
            reason=a.reason[:80],
            preview=gw_media.split_local_images(text)[0][:60],
            images=len(gw_media.split_local_images(text)[1]),
        )
        if retry and not queued and (a.basis == "context" or a.confidence < 0.5) and self._upcoming_msgs():
            # 光凭这条看不准，而判断期间用户又接着发了：带上后面的再判一次
            return self._assign(text, cfg, msg_ids, retry=False)
        return a

    def _route_media_only(
        self, text: str, msg: GatewayMessage, cfg: dict[str, Any], hold: float, msg_ids: list[str] | None = None
    ) -> dict[str, Any] | None:
        """只有图片、没等到文字：先看图里是哪个项目，看不出来再跟随最近聊的项目，都没有就问，绝不丢弃。返回 None 表示已发问。"""
        a: Assignment | None = None
        if gw_media.split_local_images(text)[1] and not self.store.get_pinned():
            a = self._assign(text, cfg, msg_ids)
            if a.project is not None and a.confidence >= 0.7:
                return self._dispatch_decision(a.project, text, f"{_source_label(a.source)}：{a.reason}" if a.reason else _source_label(a.source))
        p, age = self._sticky(cfg)
        if age is None or age > hold + float(cfg.get("route_sticky_sec") or 600):
            p = None
        if p is None and a is not None and not a.general:
            # AI 没认出来（或当时不可用）：塞给通用助手等于瞎派，列出最近聊过的项目来问
            options: list[Project] = []
            recent = [self.registry.find_by_path(str(r["cwd"])) for r in reversed(self.store.route_recent()) if r.get("cwd")]
            for c in [a.project, *a.candidates, *recent]:
                if c is not None and all(c.path != o.path for o in options):
                    options.append(c)
            reply_to = msg.message_id if cfg.get("sender_mode") == "dws_user" else ""
            pending = self._live_pending()
            if pending:
                self._merge_into_pending(pending, text, msg, options[:4], reply_to)
                return None
            if options:
                self._ask_route(text, options[:4], a, msg, reply_to, msg_ids)
                return None
        return self._dispatch_decision(p, text, "跟随上一条消息（仅图片/文件）" if p else "")

    def _dispatch_decision(self, project: Project | None, text: str, note: str) -> dict[str, Any]:
        cwd = project.path if project else ""
        self.store.add_route_recent(project.name if project else "", cwd, text)
        return {"cwd": cwd, "project": project, "note": note, "text": text}

    def _decide_route(
        self, text: str, msg: GatewayMessage, cfg: dict[str, Any], ref: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """返回 {cwd, project, note, text} 表示派发；返回 None 表示已就地处理（提问 / 切换 / 改派回执）。"""
        reply_to = msg.message_id if cfg.get("sender_mode") == "dws_user" else ""
        pending = self._live_pending()

        # 1) 回答「交给哪个项目？」的提问
        if ref and ref.get("kind") == "route_ask" and pending and pending.get("tag") == ref.get("id"):
            return self._answer_route_ask(text, pending, cfg, reply_to, strict=False)
        if pending and (router.match_choice(text) is not None):
            return self._answer_route_ask(text, pending, cfg, reply_to, strict=True)

        # 2) 改派：「改派 cooking3」「这个是 x11 的」
        re_name = router.match_reassign(text)
        if re_name:
            target = self._resolve_project(re_name)
            if target is not None:
                return self._reassign(target, ref, cfg, reply_to)

        # 3) 切换（固定）项目：「切换到 x11」
        sw_name = router.match_switch(text)
        if sw_name:
            target = self._resolve_project(sw_name)
            if target is not None:
                self.store.set_pinned(target.path)
                self.push("已切换项目", f"📌 已固定到 **{target.name}**（`{target.path}`）\n\n后续没点名项目的消息都交给它；点名别的项目仍会自动分过去。`/project off` 取消固定。", reply_to=reply_to)
                return None

        self.store.bump_route_stat("total")  # 只统计真正需要分诊的消息（不含回答追问 / 改派 / 切换）
        media_only = _is_media_only(text)
        extra_ids: list[str] = []
        if media_only and self._held_media is not None:
            # 连发多张图：继续攒着，等文字说明
            self._held_media["text"] += f"\n\n{text}"
            self._held_media["msg_ids"].append(msg.message_id)
            self._held_media["msg"] = msg
            return None
        if not media_only:
            text = self._take_held_media(text, extra_ids)
        decision = self._decide_route_core(text, msg, cfg, ref, pending, reply_to, media_only, extra_ids)
        if decision is not None and extra_ids:
            decision["extra_msg_ids"] = list(decision.get("extra_msg_ids") or []) + extra_ids
        return decision

    def _decide_route_core(
        self,
        text: str,
        msg: GatewayMessage,
        cfg: dict[str, Any],
        ref: dict[str, Any] | None,
        pending: dict[str, Any] | None,
        reply_to: str,
        media_only: bool,
        extra_ids: list[str] | None = None,
    ) -> dict[str, Any] | None:
        # 4) 引用了某条回复：回到那条回复所在的项目
        if ref and ref.get("cwd"):
            p = self.registry.find_by_path(str(ref["cwd"]))
            if p is not None:
                return self._dispatch_decision(p, text, "引用续聊")
            return {"cwd": str(ref["cwd"]), "project": None, "note": "引用续聊", "text": text}

        # 5) 固定了项目（/project 或「切换到 x」）：只有点名别的项目才分走，其余一律交给固定项目（不调 AI）
        pinned = self.store.get_pinned()
        pinned_p = self.registry.find_by_path(pinned) if pinned else None
        if pinned_p is not None:
            hits = self.assigner.rule_hits(text)
            if len(hits) == 1 and hits[0][0].path != pinned_p.path:
                p, kind, why = hits[0]
                return self._dispatch_decision(p, text, f"{_source_label(kind)}：{why}")
            return self._dispatch_decision(pinned_p, text, "固定项目")

        # 5.5) 只有图片 / 文件、没有文字（常见：先发截图再发语音说明）：先等说明，合起来按内容分配
        if media_only:
            if pending:
                # 有消息在等选项目：图片并进去，选完一起处理
                self._merge_into_pending(pending, text, msg, [], reply_to)
                return None
            # 刚聊过某个项目也不直接塞过去：截图很可能属于接下来要说的另一件事
            hold = float(cfg.get("route_media_hold_sec") or 0)
            if hold <= 0:
                return self._route_media_only(text, msg, cfg, 0.0, [msg.message_id])
            hid = _new_tag()
            self._held_media = {"id": hid, "hold": hold, "text": text, "msg_ids": [msg.message_id], "msg": msg, "cfg": cfg}
            t = threading.Timer(hold, lambda: self._enqueue_route(("flush_media", hid)))
            t.daemon = True
            t.start()
            return None

        # 6) 智能判定（规则初筛 → AI 终审）
        sticky, sticky_age = self._sticky(cfg)
        a = self._assign(text, cfg, [msg.message_id, *(extra_ids or [])])
        if len(a.projects) >= 2:  # 涉及多个项目：拆成子任务并行
            return {"fanout": a.projects, "parts": a.parts, "leftover": a.leftover, "text": text,
                    "note": f"AI 判断：{a.reason}" if a.reason else "多项目拆分", "project": None, "cwd": ""}
        if a.project is None and not (a.general and a.source == "general"):
            fan = self._fanout_targets(text, self.assigner.rule_hits(text))  # AI 不可用 / 没说准时按字面拆
            if fan:
                return {"fanout": fan, "text": text, "note": "多项目拆分", "project": None, "cwd": ""}
        d = self._route_from_assignment(a, text, msg, cfg, pending, reply_to, sticky, sticky_age)
        if d is not None and a.kind:
            d["kind"] = a.kind
        return d

    def _route_from_assignment(self, a, text, msg, cfg, pending, reply_to, sticky, sticky_age) -> dict[str, Any] | None:
        auto_th = float(cfg.get("route_auto_threshold") or 0.85)
        ask_th = float(cfg.get("route_ask_threshold") or 0.5)
        if a.general:
            if a.confidence >= ask_th or a.source in ("none",):
                return self._dispatch_decision(None, text, "")
        if a.project is not None and a.confidence >= auto_th:
            return self._dispatch_decision(a.project, text, f"{_source_label(a.source)}：{a.reason}" if a.reason else _source_label(a.source))
        # 把握一般：直接派发，不打断用户；回复里附上判定依据，分错了回「改派 项目名」即可
        fix_hint = "分错了回「改派 项目名」"
        if a.project is not None and a.confidence >= ask_th:
            why = f"{_source_label(a.source)}：{a.reason}" if a.reason else _source_label(a.source)
            return self._dispatch_decision(a.project, text, f"{why}（{fix_hint}）")
        # 新需求却认不出项目（或 AI 暂时不可用）：不能因为「刚聊过 / 正在忙」就塞过去，直接问
        unknown_new = a.project is None and (a.source == "ai_failed" or a.kind == "new")
        # AI 拿不准，但只有一个项目正在干活、且 AI 没指向别的项目：多半是在补充 / 纠正它的当前任务
        active = [x["project"] for x in self._active_for_ai()]
        if (not unknown_new or is_followup(text)) and len(active) == 1 and (a.project is None or a.project.path == active[0].path):
            return self._dispatch_decision(active[0], text, f"补充正在进行的任务（{fix_hint}）")
        # AI 拿不准，但几分钟内刚在某个项目里聊过、且 AI 没有指向别的项目：承接上文
        sticky_live = sticky is not None and sticky_age is not None and sticky_age <= float(cfg.get("route_sticky_sec") or 600)
        if not unknown_new and sticky_live and (a.project is None or a.project.path == sticky.path):
            return self._dispatch_decision(sticky, text, f"承接上文（{fix_hint}）")
        # 置信度不足：问一句
        options: list[Project] = []
        if a.project is not None:
            options.append(a.project)
        for c in a.candidates:
            if all(c.path != o.path for o in options):
                options.append(c)
        extra = [sticky] if sticky is not None else []
        if unknown_new:  # 线索少：把正在忙的、最近聊过的项目也列出来供选择
            extra += active + [
                p for r in reversed(self.store.route_recent()) if r.get("cwd") and (p := self.registry.find_by_path(str(r["cwd"])))
            ]
        for c in extra:
            if all(c.path != o.path for o in options):
                options.append(c)
        options = options[:4]
        if pending:
            # 上一条还在等你选项目：这条并进去，绝不覆盖（否则前面的消息会丢）
            self._merge_into_pending(pending, text, msg, options, reply_to)
            return None
        if not options:
            # 毫无线索：走通用助手（默认目录）
            return self._dispatch_decision(None, text, "")
        self._ask_route(text, options, a, msg, reply_to)
        return None

    def _merge_into_pending(
        self, pending: dict[str, Any], text: str, msg: GatewayMessage, options: list[Project], reply_to: str
    ) -> None:
        self.store.bump_route_stat("merged")
        pending = dict(pending)
        pending["text"] = f"{pending.get('text') or ''}\n\n{text}".strip()
        pending["msg_ids"] = list(pending.get("msg_ids") or [pending.get("msg_id")]) + [msg.message_id]
        paths, names = list(pending.get("options") or []), list(pending.get("names") or [])
        added = []
        for p in options:
            if p.path not in paths and len(paths) < 4:
                paths.append(p.path)
                names.append(p.name)
                added.append(p.name)
        pending["options"], pending["names"] = paths, names
        pending["ts"] = time.time()
        self.store.set_route_pending(pending)
        extra = "；新增选项：" + "、".join(f"{len(paths) - len(added) + i + 1}️⃣ **{n}**" for i, n in enumerate(added)) if added else ""
        self.push(
            "已合并",
            f"📎 这条也并入上面待确认的问题（共 {len(pending['msg_ids'])} 条）{extra}，选完项目后一起处理。",
            tag=pending.get("tag") or "",
            ref_info={"kind": "route_ask", "id": pending.get("tag") or ""},
            reply_to=reply_to,
        )

    def _ask_route(self, text: str, options: list[Project], a: Assignment, msg: GatewayMessage, reply_to: str, msg_ids: list[str] | None = None) -> None:
        self.store.bump_route_stat("asked")
        tag = _new_tag()
        nums = ["1️⃣", "2️⃣", "3️⃣", "4️⃣"]
        lines = ["这条要交给哪个项目处理？", "", f"> {gw_media.strip_media_hints(text).replace(chr(10), ' ')[:120]}", ""]
        for i, p in enumerate(options):
            why = f"（{a.reason}）" if (i == 0 and a.project is not None and a.reason) else ""
            lines.append(f"{nums[i]} **{p.name}**{why}")
        lines.append("0️⃣ 都不是，按通用问题处理")
        lines.append("")
        lines.append("回复数字即可；也可以直接回项目名。")
        self.store.set_route_pending(
            {
                "tag": tag,
                "text": text,
                "options": [p.path for p in options],
                "names": [p.name for p in options],
                "ts": time.time(),
                "msg_id": msg.message_id,
                "msg_ids": list(msg_ids or [msg.message_id]),
                "ai_guess": a.label,
            }
        )
        self.push("选择项目", "\n".join(lines), tag=tag, ref_info={"kind": "route_ask", "id": tag}, reply_to=reply_to)

    def _answer_route_ask(
        self, text: str, pending: dict[str, Any], cfg: dict[str, Any], reply_to: str, strict: bool
    ) -> dict[str, Any] | None:
        options = list(pending.get("options") or [])
        n = router.match_choice(text)
        chosen: Project | None = None
        general = False
        if n is not None:
            if n == 0:
                general = True
            elif 1 <= n <= len(options):
                chosen = self.registry.find_by_path(options[n - 1])
        elif not strict:
            chosen = self._resolve_project(text)
        if chosen is None and not general:
            self.push("没认出项目", "没认出你选的项目，回复选项数字，或发 `/projects` 查看可选项目。", reply_to=reply_to)
            return None
        self.store.set_route_pending(None)
        original = str(pending.get("text") or "")
        if general:
            return self._dispatch_decision(None, original, "")
        assert chosen is not None
        # AI 没猜中或拿不准时，用户的选择就是最好的纠错样本
        if pending.get("ai_guess") != chosen.name:
            self._learn_route(original, chosen.name)
        d = self._dispatch_decision(chosen, original, "你选择的项目")
        d["orig_msg_id"] = pending.get("msg_id") or ""
        d["extra_msg_ids"] = list(pending.get("msg_ids") or [])
        d["no_stat"] = True
        return d

    def _learn_route(self, text: str, project: str) -> None:
        """记住用户的纠正。带截图的不记：线索在图里，光剩一句「看下这个」会教坏后面的判断。"""
        if gw_media.split_local_images(text)[1] or len(gw_media.strip_media_hints(text).replace("[图片]", "").strip()) < 6:
            return
        self.store.add_route_example(text, project)

    def _reassign_from_scope(self, text: str, scope: str, msg: GatewayMessage, cfg: dict[str, Any]) -> bool:
        """在控制台某个会话窗口里说「上面的截图是 X 的任务」：把这个窗口最近一条消息改派给 X，而不是继续在错的会话里做。"""
        name = router.match_reassign(text)
        target = self._resolve_project(name) if name else None
        scope_cwd = "" if scope == "__general__" else scope
        if target is None or target.path == scope_cwd:
            return False
        last = next((r for r in reversed(self.store.route_recent()) if str(r.get("cwd") or "") == scope_cwd), None)
        if not last or not last.get("text") or time.time() - float(last.get("ts") or 0) >= 1800:
            return False

        def _go() -> None:
            with self._route_lock:
                d = self._reassign(target, {"prompt": last["text"], "cwd": scope_cwd}, cfg, "")
            if d:
                self._launch_turn(d, msg, cfg, text)

        threading.Thread(target=_go, name="gw-reassign", daemon=True).start()
        return True

    def _reassign(self, target: Project, ref: dict[str, Any] | None, cfg: dict[str, Any], reply_to: str) -> dict[str, Any] | None:
        """把派错的消息改派到 target：优先取被引用回复对应的原始消息，其次取最近一次路由的消息。"""
        original = ""
        wrong_cwd = ""
        general_cwd = str(cfg.get("default_cwd") or os.getcwd())  # 派给通用助手的消息记的是空目录，实际跑在默认目录
        if ref and ref.get("prompt"):
            original = str(ref.get("prompt") or "")
            wrong_cwd = str(ref.get("cwd") or "") or general_cwd
        else:
            pending = self.store.get_route_pending()
            if pending:
                original = str(pending.get("text") or "")
                self.store.set_route_pending(None)
            else:
                recent = self.store.route_recent()
                if recent and time.time() - float(recent[-1].get("ts") or 0) < 1800:
                    original = str(recent[-1].get("text") or "")
                    wrong_cwd = str(recent[-1].get("cwd") or "") or general_cwd
        if not original:
            self.push("无法改派", "没找到要改派的消息：请**引用**那条回复再说「改派 项目名」。", reply_to=reply_to)
            return None
        stopped = ""
        if wrong_cwd and wrong_cwd != target.path:
            with self._live_lock:
                slot = self._slots.get(wrong_cwd)
                busy = slot is not None and slot.in_flight > 0
            if busy:
                self._close_slot(wrong_cwd)
                wp = self.registry.find_by_path(wrong_cwd)
                stopped = f"（已停止 **{wp.name if wp else ('通用助手' if wrong_cwd == general_cwd else wrong_cwd)}** 上正在进行的处理）"
        self._learn_route(original, target.name)
        self.store.bump_route_stat("reassigned")
        self.push("已改派", f"↪️ 已改派到 **{target.name}**{stopped}，并记住了这次纠正。", reply_to=reply_to)
        return {**self._dispatch_decision(target, original, "你改派的项目"), "no_stat": True}

    def _quick_route(self, text: str, cfg: dict[str, Any]) -> Project | None:
        """给 /task 用：只在高置信度时返回项目，否则用默认目录。"""
        if not cfg.get("smart_routing", True) or not self.registry.projects():
            return None
        sticky, age = self._sticky(cfg)
        a = self.assigner.assign(
            text,
            timeline=self._timeline_for_ai(),
            examples=self.store.route_examples(),
            active=self._active_for_ai(),
            sticky=sticky,
            sticky_age_sec=age,
            sticky_window_sec=float(cfg.get("route_sticky_sec") or 600),
        )
        if a.project is not None and a.confidence >= float(cfg.get("route_auto_threshold") or 0.85):
            return a.project
        return None

    def _handle_command(self, cmd: router.ParsedCommand, msg: GatewayMessage, cfg: dict[str, Any]) -> None:
        reply_to = msg.message_id if cfg.get("sender_mode") == "dws_user" else ""
        if cmd.name in ("approve", "deny"):
            word = "允许" if cmd.name == "approve" else "拒绝"
            ref_key = router.extract_ref_tag(msg.quoted_text)
            ref = self.store.lookup_ref(ref_key) if ref_key else (self.store.lookup_ref(msg.quoted_message_id) if msg.quoted_message_id else None)
            arg = cmd.arg.strip()
            txt = f"全部{word}" if arg in ("all", "全部") else f"{word} {arg}".strip()
            if not self._handle_approval_reply(txt, ref, msg, cfg):
                self.push("没有待审批", "当前没有待你审批的操作。", reply_to=reply_to)
            return
        if cmd.name == "restart":
            self._cmd_restart(cmd.arg, msg, cfg)
            return
        if cmd.name == "stats":
            self._cmd_stats(msg, cfg)
            return
        if cmd.name == "schedule":
            self._cmd_schedule(cmd.arg, msg, cfg)
            return
        if cmd.name == "digest":
            self._cmd_digest(cmd.arg, msg, cfg)
            return
        if cmd.name == "resume":
            self._cmd_resume(cmd.arg, msg, cfg)
            return
        if cmd.name == "queue":
            q = self.queue_overview()
            if not q:
                self.push("排队情况", "没有排队中的需求。", reply_to=reply_to)
            else:
                lines = []
                for k, n in q.items():
                    p = self.registry.find_by_path(k)
                    items = [str(x[3]).replace("\n", " ")[:40] for x in self._queues.get(k, [])]
                    lines.append(f"**{p.name if p else os.path.basename(k)}**（{n} 条）\n" + "\n".join(f"- {t}" for t in items))
                self.push("排队情况", "\n\n".join(lines) + "\n\n回「插队」把最后一条立即发给正在做的会话。", reply_to=reply_to)
            return
        if cmd.name == "help":
            self.push("网关帮助", router.format_help(cfg), reply_to=reply_to)
            return
        if cmd.name == "status":
            st_md = router.format_status(
                running=self.is_running(),
                cfg=cfg,
                active_session=self.store.get_active_session(),
                tasks=self.store.list_tasks(20),
                last_error=self._poll_error or self._last_error,
                usage=self.store.usage_summary(),
            )
            self.push("网关状态", st_md, reply_to=reply_to)
            return
        if cmd.name == "new":
            if cmd.arg and cmd.arg.strip().lower() not in ("all", "全部"):
                p = self._resolve_project(cmd.arg)
                if p is None:
                    self.push("未找到项目", f"没认出项目：`{cmd.arg}`，发 `/projects` 查看可选项目。", reply_to=reply_to)
                    return
                self._close_slot(p.path)
                self.store.clear_session(p.path)
                self.push("已开启新会话", f"**{p.name}** 的会话上下文已清空，其他项目不受影响。", reply_to=reply_to)
                return
            self.reset_session()
            self.push("已开启新会话", "所有项目的会话上下文已清空，下条消息将开启全新的 Claude 会话。", reply_to=reply_to)
            return
        if cmd.name == "projects":
            pinned = self.store.get_pinned()
            pp = self.registry.find_by_path(pinned) if pinned else None
            self.push(
                "项目看板",
                router.format_projects(self.registry.projects(), self.store.list_sessions(), self.live_slots(), pinned=pp.name if pp else ""),
                reply_to=reply_to,
            )
            return
        if cmd.name == "project":
            arg = cmd.arg.strip()
            if not arg:
                pinned = self.store.get_pinned()
                pp = self.registry.find_by_path(pinned) if pinned else None
                cur = f"📌 当前固定：**{pp.name}**" if pp else "当前未固定项目（按消息内容自动分配）"
                self.push("当前项目", f"{cur}\n\n用法：`/project x11` 固定；`/project off` 取消；`/projects` 查看全部。", reply_to=reply_to)
                return
            if arg.lower() in ("off", "none", "auto", "取消", "自动"):
                self.store.set_pinned("")
                self.push("已取消固定", "已恢复按消息内容自动分配项目。", reply_to=reply_to)
                return
            p = self._resolve_project(arg)
            if p is None:
                self.push("未找到项目", f"没认出项目：`{arg}`，发 `/projects` 查看可选项目。", reply_to=reply_to)
                return
            self.store.set_pinned(p.path)
            self.push("已切换项目", f"📌 已固定到 **{p.name}**（`{p.path}`）\n\n后续没点名项目的消息都交给它；`/project off` 取消固定。", reply_to=reply_to)
            return
        if cmd.name == "to":
            p = self._resolve_project(cmd.arg)
            if p is None:
                self.push("未找到项目", f"没认出项目：`{cmd.arg or '（空）'}`，用法：引用回复后发 `/to 项目名`。", reply_to=reply_to)
                return
            ref_key = router.extract_ref_tag(msg.quoted_text)
            ref = self.store.lookup_ref(ref_key) if ref_key else None
            if ref is None and msg.quoted_message_id:
                ref = self.store.lookup_ref(msg.quoted_message_id)

            def _go() -> None:
                with self._route_lock:
                    d = self._reassign(p, ref, cfg, reply_to)
                if d:
                    self.store.tag_message(msg.message_id, p.path, p.name)
                    self._launch_turn(d, msg, cfg, d["text"])

            threading.Thread(target=_go, name="gw-reassign", daemon=True).start()
            return
        if cmd.name == "clear":
            self.reset_session()
            self.store.clear_messages()
            self.push("已清空会话", "已清空 Claude 上下文与本地聊天记录，下条消息将开启全新会话。", reply_to=reply_to)
            return
        if cmd.name == "cwd":
            if not cmd.arg:
                self.push("当前工作目录", f"当前默认目录：`{cfg.get('default_cwd') or os.getcwd()}`", reply_to=reply_to)
                return
            target = os.path.abspath(os.path.expanduser(cmd.arg))
            if not os.path.isdir(target):
                self.push("切换目录失败", f"目录不存在：`{target}`", reply_to=reply_to)
                return
            self.update_config({"default_cwd": target})
            self.push("已切换目录", f"默认工作目录已更新为：`{target}`", reply_to=reply_to)
            return
        if cmd.name == "model":
            if not cmd.arg:
                self.push(
                    "当前模型",
                    f"- 模型：`{cfg.get('default_model')}` · 思考深度：`{cfg.get('default_effort') or '默认'}`",
                    reply_to=reply_to,
                )
                return
            self.update_config({"default_model": cmd.arg.strip(), "task_model": cmd.arg.strip()})
            self.push("已切换模型", f"模型已更新为：`{cmd.arg.strip()}`", reply_to=reply_to)
            return
        if cmd.name == "effort":
            valid = ("low", "medium", "high", "xhigh", "max")
            if not cmd.arg:
                self.push(
                    "当前思考深度",
                    f"当前思考深度：`{cfg.get('default_effort') or '默认'}`（可选：`{' / '.join(valid)}`）",
                    reply_to=reply_to,
                )
                return
            lv = cmd.arg.strip().lower()
            if lv not in valid:
                self.push("参数无效", f"不支持的思考深度：`{lv}`。可选：`{' / '.join(valid)}`", reply_to=reply_to)
                return
            self.update_config({"default_effort": lv, "task_effort": lv})
            self.push("已切换思考深度", f"思考深度已更新为：`{lv}`", reply_to=reply_to)
            return
        if cmd.name == "tasks":
            self.push("任务列表", router.format_tasks(self.store.list_tasks(10)), reply_to=reply_to)
            return
        if cmd.name == "stop":
            target_id = cmd.arg.lstrip("#").lower()
            # /stop <项目>：只停这个项目的会话
            if target_id and not target_id.startswith("gw-") and self.store.get_task(target_id) is None:
                p = self._resolve_project(cmd.arg)
                if p is not None:
                    if self._close_slot(p.path):
                        self.push("已发送中止信号", f"正在停止 **{p.name}** 的处理，其他项目不受影响。", reply_to=reply_to)
                    else:
                        self.push("无运行中处理", f"**{p.name}** 当前没有在处理的消息。", reply_to=reply_to)
                    return
            if not target_id:
                with self._live_lock:
                    busy = [s for s in self._slots.values() if s.in_flight > 0]
                if len(busy) > 1:
                    names = "、".join(f"`{s.project or os.path.basename(s.cwd)}`" for s in busy)
                    self.push("请指定项目", f"有 {len(busy)} 个项目正在处理：{names}\n\n发 `/stop 项目名` 停止指定项目，或 `/stop all` 全部停止。", reply_to=reply_to)
                    return
            if target_id in ("all", "全部"):
                self._close_live_session()
                self.executor.cancel("chat")
                self.push("已发送中止信号", "正在停止所有项目的处理…", reply_to=reply_to)
                return
            if not target_id:
                running = [t for t in self.store.list_tasks(20) if t.get("status") == "running"]
                if not running:
                    if self.cancel_active("chat"):
                        self.push("已发送中止信号", "正在停止当前处理…", reply_to=reply_to)
                        return
                    self.push("无运行中任务", "当前没有正在执行的处理。", reply_to=reply_to)
                    return
                target_id = running[0]["id"]
            cancelled = self.cancel_active(target_id)
            if cancelled:
                self.push("已发送中止信号", f"正在停止任务 `#{target_id}`。", tag=target_id, reply_to=reply_to)
            else:
                self.push("未找到运行中任务", f"任务 `#{target_id}` 当前不在运行中。", reply_to=reply_to)
            return
        if cmd.name == "task":
            if not cmd.arg:
                self.push("参数缺失", "用法：`/task <任务内容>`", reply_to=reply_to)
                return
            if cfg.get("smart_routing", True) and self.registry.projects():
                def _go_task() -> None:
                    with self._route_lock:
                        p = self._quick_route(cmd.arg, cfg)
                    self._start_task(cmd.arg, msg, cfg, cwd_override=p.path if p else "", project=p.name if p else "")

                threading.Thread(target=_go_task, name="gw-task-route", daemon=True).start()
                return
            self._start_task(cmd.arg, msg, cfg)

    def _send_progress_notice(self, title: str, markdown: str, cfg: dict[str, Any], reply_to: str = "") -> None:
        """仅向钉钉群发送静默进度提示（不 @本人、不刷屏本地聊天框）。"""
        if not cfg.get("notify_progress", False) or not self._outbound_configured(cfg):
            return
        body = (markdown or "").strip()
        if not body:
            return
        outbound = self._build_outbound()
        self.store.record_sent(text=body)
        try:
            res = outbound.send(title, body, reply_to=reply_to, mention=False)
        except TypeError:
            res = outbound.send(title, body, reply_to=reply_to)
        if res.ok:
            for mid in res.message_ids:
                self.store.record_sent(message_id=mid, text=body)
            self.store.append_history("progress", title=title[:60], ok=True, preview=body[:120])
        else:
            self.store.append_history("progress", title=title[:60], ok=False, error=res.error[:200])

    def _handle_live_activity(self, step: str, key: str | None = None) -> None:
        s = (step or "").strip()
        if not s:
            return

        def _apply(turn: dict[str, Any] | None) -> None:
            if turn is None:
                return
            steps = list(turn.get("steps") or [])
            if not steps or steps[-1] != s:
                steps.append(s)
            turn["steps"] = steps[-6:]
            turn["stage"] = s
            # 工具操作只按类别计数，挂在最近一条说明下面，进度窗显示成「执行了 3 条命令」
            notes = turn.get("notes") or [{"at": time.strftime("%H:%M"), "text": ""}]
            acts = dict(notes[-1].get("acts") or {})
            kind = _act_kind(s)
            acts[kind] = acts.get(kind, 0) + 1
            turn["notes"] = [*notes[:-1], {**notes[-1], "acts": acts}]

        if key is None:
            with self._state_lock:
                _apply(self._active_turn)
            return
        with self._live_lock:
            slot = self._slots.get(key)
            if slot is not None:
                _apply(slot.turn)

    def _handle_live_progress(self, note: str, key: str) -> None:
        """进度窗：记下 Claude 的节点说明（只在内存里，做完即丢）。"""
        with self._live_lock:
            slot = self._slots.get(key)
            if slot is not None and slot.turn is not None:
                notes = slot.turn.get("notes") or []
                slot.turn["notes"] = [*notes, {"at": time.strftime("%H:%M"), "text": note}][-_PROGRESS_KEEP:]

    def _handle_live_turn(self, key: str) -> None:
        """会话开始干活。没有在途消息时说明是后台任务完成后自动唤醒的，补一个进度窗。"""
        with self._live_lock:
            slot = self._slots.get(key)
            if slot is None:
                return
            was_waiting, slot.waiting, slot.wait_noticed = slot.waiting is not None, None, False
            slot.last_used = time.time()
            if slot.in_flight > 0:
                if was_waiting and slot.turn is not None:
                    slot.turn["stage"] = "后台任务有结果了，继续处理…"
                return
            info = slot.last_info
            slot.pending.append(
                {"reply_to": info.get("reply_to") or "", "note": "后台任务完成后继续", "prompt": info.get("prompt") or "", "meta": {}, "resumable": False, "auto": True}
            )
            slot.in_flight = 1
            slot.turn = {
                **slot.last_turn,
                "prompt": add_prompt("", str(info.get("prompt") or "后台任务完成后自动继续")),
                "id": "chat",
                "cwd": key,
                "project": slot.project,
                "stage": "后台任务有结果了，继续处理…",
                "steps": [],
                "notes": [],
                "started_ts": time.time(),
                "started_at": _now_str(),
                "status": "running",
            }
            project = slot.project
        if self._claim_begin(self.registry.find_by_path(key), key, self._group_msg(), f"{project} 后台任务有结果后继续", force=True):
            self._claim_end(key)

    def _handle_live_background(self, key: str, tasks: list[str]) -> None:
        with self._live_lock:
            slot = self._slots.get(key)
            if slot is None:
                return
            slot.background, slot.background_ts = list(tasks), time.time()
            if slot.waiting is not None and slot.turn is not None:
                slot.turn["stage"] = slot.wait_stage()

    def _turn_cost(self, res: ExecutionResult, resumed_id: str = "", seen: float | None = None) -> float | None:
        """CLI 报的 total_cost_usd 是整个会话的累计值（--resume 后也接着加），换算成这一轮花了多少。

        续接的旧会话没有记录过累计值时无从换算，返回 None（不计入），好过把历史费用重复算一遍。
        """
        total = res.cost_usd
        if total is None or total <= 0:
            return total
        sid = res.session_id
        if seen is None and sid:
            seen = (self.store.get_kv("cost_seen", {}) or {}).get(sid)
        if sid:
            def _f(st):
                st = st if isinstance(st, dict) else {}
                st.pop(sid, None)
                st[sid] = total
                return dict(list(st.items())[-200:])

            self.store.update_kv("cost_seen", _f, {})
        if seen is None:
            return None if sid and sid == resumed_id else total
        return round(total - seen, 6) if total >= seen else total

    def _budget_warning_text(self, res: ExecutionResult, cfg: dict[str, Any]) -> str:
        warns: list[str] = []
        cost_warn = float(cfg.get("cost_warn_usd") or 0)
        daily_warn = float(cfg.get("daily_warn_usd") or 0)
        tok_warn = int(cfg.get("context_warn_tokens") or 0)
        turn_cost = float(res.cost_usd or 0)
        turn_tok = int((res.tokens or {}).get("total") or 0)
        today_cost = float(((self.store.usage_summary().get("today") or {}).get("cost_usd")) or 0)
        if cost_warn > 0 and turn_cost >= cost_warn:
            warns.append(f"单次消耗 `${turn_cost:.2f}`（超过 `${cost_warn:.2f}`）")
        if tok_warn > 0 and turn_tok >= tok_warn:
            warns.append(f"上下文 `{turn_tok / 1000:.0f}k tok`（建议 `/compact` 或 `/clear`）")
        if daily_warn > 0 and today_cost >= daily_warn:
            warns.append(f"今日累计 `${today_cost:.2f}`（超过日预算 `${daily_warn:.2f}`）")
        return "\n> ⚠️ **用量提醒**：" + "；".join(warns) if warns else ""

    def _compose_reply(
        self,
        res: ExecutionResult,
        cfg: dict[str, Any],
        *,
        project: str,
        route_note: str,
    ) -> tuple[str, str]:
        tag = _new_tag()
        meta_tail = []
        if res.duration_sec:
            meta_tail.append(f"{res.duration_sec:.1f}s")
        tok_total = int((res.tokens or {}).get("total") or 0)
        if tok_total:
            meta_tail.append(f"{tok_total / 1000:.1f}k tok" if tok_total >= 1000 else f"{tok_total} tok")
        if res.cost_usd is not None:
            meta_tail.append(f"${res.cost_usd:.4f}")
        if route_note:
            meta_tail.append(f"分配依据：{route_note}")
        footer = f"\n\n---\n*`#{tag}`" + (f" · {' · '.join(meta_tail)}" if meta_tail else "") + "*"
        warn_note = self._budget_warning_text(res, cfg)
        text = (res.text or "（无输出）").strip()
        misroute = ""
        if project and _MISROUTE_LINE_RE.search(text):
            misroute = "\n\n> ↪️ 看起来派错项目了：引用本条回复说「改派 项目名」，或发 `/to 项目名`。"
        head = f"**【{project}】**\n\n" if project else ""
        return tag, head + text + misroute + footer + warn_note

    def _handle_live_result(self, key: str, res: ExecutionResult) -> None:
        ended: dict[str, Any] | None = None
        with self._live_lock:
            slot = self._slots.get(key)
            if res.cost_usd is not None:
                total = res.cost_usd
                resumed_id = str(getattr(slot.session, "resumed_id", "") or "") if slot else ""
                res = dataclasses.replace(res, cost_usd=self._turn_cost(res, resumed_id, slot.cost_seen if slot else None))
                if slot is not None and total > 0:
                    slot.cost_seen = total
        spent = res
        if res.waiting and slot is not None:
            self._hold_for_background(key, slot, res)
            return
        with self._live_lock:
            slot = self._slots.get(key)
            if slot is None:
                infos: list[dict[str, Any]] = []
                keep = 0
                cfg = self.get_config()
                remaining = 0
                project = ""
                hb = None
            else:
                consumed = max(1, int(getattr(res, "consumed", 1) or 1))
                # 自动唤醒的占位随这一轮一起结束；没有用户消息参与时，不能误消掉刚发来、还没读到的消息
                autos = [x for x in slot.pending if x.get("auto")]
                if autos:
                    slot.pending = deque(x for x in slot.pending if not x.get("auto"))
                    if res.auto:
                        consumed = 0
                infos = [slot.pending.popleft() for _ in range(min(consumed, len(slot.pending)))] or autos[-1:]
                slot.in_flight = max(0, slot.in_flight - consumed - len(autos))
                if slot.held_cost or slot.held_sec:
                    res = dataclasses.replace(
                        res,
                        cost_usd=(res.cost_usd or 0.0) + slot.held_cost,
                        duration_sec=res.duration_sec + slot.held_sec,
                    )
                    slot.held_cost = slot.held_sec = 0.0
                slot.waiting = None
                remaining = slot.in_flight
                keep = sum(1 for x in slot.pending if x.get("resumable", True))
                cfg = dict(slot.cfg or self.get_config())
                project = slot.project
                slot.last_used = time.time()
                hb = slot.hb_stop if remaining == 0 else None
                if remaining == 0:
                    slot.hb_stop = None
                    slot.last_turn = {k: v for k, v in (slot.turn or {}).items() if k in ("title", "model", "effort", "permission_mode")}
                    ended, slot.turn = slot.turn, None
                elif slot.turn is not None:
                    if res.text.strip():  # 还有追加的话没做完：先记下这一段结论，最后一起进历史
                        slot.turn["answers"] = [*(slot.turn.get("answers") or []), res.text.strip()]
                    slot.turn["stage"] = f"Claude 正在处理（剩余 {remaining} 条）…"
        if hb is not None:
            hb.set()
        info = infos[0] if infos else {}
        reply_to = str(info.get("reply_to") or "")
        model = cfg.get("default_model") or ""
        self._record_live_turn(key, spent, model, project)

        res = self._bounce_misrouted(key, res, infos, cfg, project)
        self._record_job(ended, key, project, "done" if res.ok else "error", result=res.text or "", error=res.error,
                         cost_usd=res.cost_usd, tokens=int((res.tokens or {}).get("total") or 0))
        label = f"【{project}】" if project else ""
        try:
            if not res.ok:
                self.push(f"{label}Claude 对话出错", f"{label}执行失败：{res.error}", reply_to=reply_to, scope={"cwd": key, "project": project})
            else:
                self._push_live_reply(key, res, info, cfg, project, label, reply_to)
                for x in infos:
                    self._closeloop_after(x, res, project, key)
            for x in infos:
                self._fanout_done(str((x.get("meta") or {}).get("fanout") or ""), key, bool(res.ok), res.text if res.ok else res.error)
        finally:
            self._inflight_keep(key, keep if remaining else 0)
            if remaining == 0:
                self._dequeue_next(key)
            self._claim_settle(key)

    def _record_live_turn(self, key: str, res: ExecutionResult, model: str, project: str) -> None:
        if res.tokens or res.cost_usd is not None:
            self.store.record_usage(res.tokens, cost_usd=res.cost_usd, model=model)
        if res.session_id:
            sess = self.store.get_session(key)
            turns = int((sess or {}).get("turns") or 0) + 1 if sess and sess.get("session_id") == res.session_id else 1
            self.store.set_session(res.session_id, key, model, turns=turns, project=project)

    def _bounce_misrouted(self, key: str, res: ExecutionResult, entries: list[dict[str, Any]], cfg: dict[str, Any], project: str) -> ExecutionResult:
        """会话发现消息分错了项目（MISROUTE: 项目名）：把那条转给正确的项目，不用用户手动改派。"""
        m = _MISROUTE_LINE_RE.search(res.text or "") if res.ok and project else None
        if m is None:
            return res
        name = re.split(r"[\s，,。（(|]", m.group(1).strip(), maxsplit=1)[0].strip("*`「」【】")
        target = self._resolve_project(m.group(1).strip(" *`。")) or (self._resolve_project(name) if name else None)
        live = [e for e in entries if not e.get("auto") and not e.get("bounced")]
        live = [e for e in live if e.get("injected")] or live[:1]  # 主任务还在做，退回的是中途追加的那几条
        live = [e for e in live if str(e.get("note") or "").startswith(_GUESSED_NOTES) and not (e.get("meta") or {}).get("bounced")]
        if target is None or target.path == key or not live:
            return res
        for e in live:
            e["bounced"] = True
        text = "\n\n".join(str(e.get("prompt") or "") for e in live)
        if len(live) > 1:
            text = f"[以下消息由【{project}】会话转来，只处理属于本项目的部分]\n{text}"
        meta: dict[str, Any] = {}
        for e in live:
            meta.update({**(e.get("meta") or {}), "refs": [*(meta.get("refs") or []), *((e.get("meta") or {}).get("refs") or [])]})
            e["meta"] = {}  # 需求闭环跟着消息走，由新会话负责回复
        decision = {**self._dispatch_decision(target, text, f"【{project}】会话退回"), "meta": {**meta, "bounced": True}}
        self.store.append_history("bounced", project=target.name, reason=f"{project} 会话退回", preview=text[:60])
        self.store.bump_route_stat("reassigned")
        self._launch_turn(decision, live[-1].get("msg") or self._group_msg(str(live[-1].get("reply_to") or "")), cfg, text)
        rest = _MISROUTE_LINE_RE.sub("", res.text).strip()
        return dataclasses.replace(res, text=f"{rest}\n\n↪️ 这条属于 **{target.name}**，已自动转过去处理。".strip())

    def _hold_for_background(self, key: str, slot: _LiveSlot, res: ExecutionResult) -> None:
        """Claude 只是停下来等后台任务：消息仍算在途，进度窗保留，中间汇报不发钉钉。"""
        with self._live_lock:
            cfg = dict(slot.cfg or self.get_config())
            project = slot.project
            slot.last_used = time.time()
            slot.waiting = res
            slot.held_cost += res.cost_usd or 0.0
            slot.held_sec += res.duration_sec or 0.0
            if slot.turn is not None:
                slot.turn["stage"] = slot.wait_stage()
                if res.answers_user and res.text.strip():
                    slot.turn["answers"] = [*(slot.turn.get("answers") or []), res.text.strip()]
            users = [x for x in slot.pending if not x.get("auto")]
            info = dict(users[min(res.consumed, len(users)) - 1]) if users else {}
            held = users[: res.consumed]
        self._record_live_turn(key, res, cfg.get("default_model") or "", project)
        self.store.append_history("background_wait", cwd=key, preview=res.text[:120])
        res = self._bounce_misrouted(key, res, held, cfg, project)
        if res.answers_user:  # 等待期间用户又发了话，这一轮是在答复他
            self._push_live_reply(key, res, info, cfg, project, f"【{project}】" if project else "", str(info.get("reply_to") or ""))

    def _push_live_reply(self, key: str, res: ExecutionResult, info: dict[str, Any], cfg: dict[str, Any], project: str, label: str, reply_to: str) -> None:
        full_text = self._extract_and_send_files(res.text or "", project)
        title = str(info.get("prompt") or "").replace("\n", " ")[:24]
        short_text, doc_url = self._maybe_doc_reply(full_text, project, title)
        tag, body = self._compose_reply(dataclasses.replace(res, text=short_text), cfg, project=project, route_note=str(info.get("note") or ""))
        local = ""
        if doc_url:
            _t, local = self._compose_reply(dataclasses.replace(res, text=full_text + f"\n\n📄 已存为钉钉文档：{doc_url}"), cfg, project=project, route_note=str(info.get("note") or ""))
            local = local.replace(f"#{_t}", f"#{tag}")
        self.push(
            f"{label}Claude 回复",
            body,
            local_text=local,
            tag=tag,
            ref_info={
                "kind": "chat",
                "id": tag,
                "session_id": res.session_id,
                "cwd": key,
                "project": project,
                "prompt": str(info.get("prompt") or "")[:4000],
            },
            reply_to=reply_to,
        )

    def _handle_live_exit(self, key: str, code: int | None = None, stderr_tail: str = "") -> None:
        with self._live_lock:
            slot = self._slots.get(key)
            if slot is None:
                return
            had_flight = slot.in_flight > 0
            slot.session = None
            slot.in_flight = 0
            hb = slot.hb_stop
            slot.hb_stop = None
            ended, slot.turn = slot.turn, None
            info = slot.pending[-1] if slot.pending else {}
            slot.pending.clear()
            project = slot.project
            self._slots.pop(key, None)
        if had_flight:
            failed = code not in (0, None)
            self._record_job(ended, key, project, "error" if failed else "stopped", error=f"进程退出（code={code}）{stderr_tail[:240]}" if failed else "")
        if hb is not None:
            hb.set()
        if self._queues.get(key):
            self._dequeue_next(key)
        self._claim_settle(key)
        if had_flight and code not in (0, None):
            detail = f"：{stderr_tail[:240]}" if stderr_tail else ""
            label = f"【{project}】" if project else ""
            self.push(
                f"{label}Claude 会话异常退出",
                f"{label}进程退出(code={code}){detail}",
                reply_to=str(info.get("reply_to") or ""),
                scope={"cwd": key, "project": project},
            )

    def _evict_for_capacity(self, cfg: dict[str, Any], keep: str) -> bool:
        """会话数达到上限时回收最久未用的空闲会话；全部在忙则返回 False。"""
        limit = int(cfg.get("max_live_sessions") or 4)
        with self._live_lock:
            live = {k: s for k, s in self._slots.items() if s.session is not None and k != keep}
            if len(live) < limit:
                return True
            idle = sorted((s for s in live.values() if s.in_flight == 0), key=lambda s: (bool(s.background), s.last_used))
            victim = idle[0].cwd if idle else ""
        if not victim:
            return False
        self._close_slot(victim)
        self.store.append_history("slot_evicted", cwd=victim)
        return True

    @staticmethod
    def _turn_cwd(cwd: str, cfg: dict[str, Any]) -> str:
        return cwd or cfg.get("default_cwd") or os.getcwd()

    def _run_chat_turn(self, text: str, msg: GatewayMessage, cfg: dict[str, Any], forced_sid: str = "", forced_cwd: str = "",
                       project: Project | None = None, *, claimed: bool = False, **kw: Any) -> None:
        """claimed：调用方已经占过位。没占过的（控制台指定了会话）只登记、不让出。"""
        cwd = self._turn_cwd(forced_cwd, cfg)
        if not claimed and not self._claim_begin(project, cwd, msg, text, cfg=cfg, force=True):
            return
        try:
            self._chat_turn(text, msg, cfg, forced_sid, forced_cwd, project, **kw)
        finally:
            self._claim_end(cwd)

    def _chat_turn(
        self,
        text: str,
        msg: GatewayMessage,
        cfg: dict[str, Any],
        forced_sid: str = "",
        forced_cwd: str = "",
        project: Project | None = None,
        route_note: str = "",
        meta: dict[str, Any] | None = None,
    ) -> None:
        reply_to = msg.message_id if cfg.get("sender_mode") == "dws_user" else ""
        cwd = self._turn_cwd(forced_cwd, cfg)
        meta = dict(meta or {})
        if meta.get("source") and "[这是来自钉钉群的需求" not in text:
            text = text + CLOSE_LOOP_HINT.format(src=f"来源消息 {meta['source']}")
        pname = project.name if project else ""
        model = cfg.get("default_model") or ""
        effort = cfg.get("default_effort") or ""
        tool_mode = cfg.get("chat_tools") or "edit"
        perm_mode = cfg.get("permission_mode") or "acceptEdits"
        is_slash = router.is_claude_slash_command(text)
        short_title = gw_media.strip_media_hints(
            text.split("\n\n[已下载图片到本地")[0].split("\n\n[已上传图片到本地")[0].split("\n\n[已下载群文件到本地")[0]
        ).replace("\n", " ")[:48]
        meta_desc = " · ".join(x for x in ((pname,) if pname else ()) + (model, effort) if x)

        # 优先使用长驻 stream-json 会话：每个项目目录一个会话，彼此并行；同项目连续消息直接写入 stdin
        if not forced_sid and hasattr(self.executor, "open_session"):
            key = cwd
            fresh_note = self._maybe_fresh_session(key, cfg)
            if fresh_note:
                route_note = f"{route_note} · {fresh_note}" if route_note else fresh_note
            injected = False
            start_hb = False
            hb_ev: threading.Event | None = None
            started_ts = time.time()
            with self._live_lock:
                slot = self._slots.get(key)
                if slot is not None and slot.session is not None and not slot.session.matches(
                    cwd=cwd, model=model, effort=effort, tool_mode=tool_mode, permission_mode=perm_mode
                ):
                    old = slot.session
                    if slot.in_flight > 0:  # 换了模型 / 权限要重开进程，正在做的那轮到此为止
                        self._record_job(slot.turn, key, slot.project, "stopped")
                    slot.session = None
                    slot.in_flight = 0
                    slot.pending.clear()
                    slot.reset_run()
                    if slot.hb_stop is not None:
                        slot.hb_stop.set()
                        slot.hb_stop = None
                    try:
                        old.stop()
                    except Exception:
                        pass
                need_open = slot is None or slot.session is None
            if need_open and not self._evict_for_capacity(cfg, keep=key):
                limit = int(cfg.get("max_live_sessions") or 4)
                self.push(
                    "项目会话已满",
                    f"当前 {limit} 个项目都在处理中，暂时无法再开 **{pname or os.path.basename(cwd)}** 的会话。\n\n稍后重发，或发 `/stop 项目名` 停掉一个。",
                    reply_to=reply_to,
                )
                return
            with self._live_lock:
                slot = self._slots.get(key)
                if slot is None or slot.session is None:
                    sess = self.store.get_session(key)
                    sid = (sess.get("session_id") if sess else "") or ""
                    try:
                        live = self.executor.open_session(
                            cwd=cwd,
                            session_id=sid,
                            model=model,
                            effort=effort,
                            tool_mode=tool_mode,
                            permission_mode=perm_mode,
                            on_result=lambda r, _k=key: self._handle_live_result(_k, r),
                            on_session=lambda new_sid, _k=key, _m=model, _p=pname: self.store.set_session(
                                new_sid,
                                _k,
                                _m,
                                turns=int((self.store.get_session(_k) or {}).get("turns") or 0) or 1,
                                project=_p,
                            ),
                            on_activity=lambda st, _k=key: self._handle_live_activity(st, _k),
                            on_progress=lambda it, _k=key: self._handle_live_progress(it, _k),
                            on_exit=lambda c, e, _k=key: self._handle_live_exit(_k, c, e),
                            on_turn=lambda _k=key: self._handle_live_turn(_k),
                            on_background=lambda ts, _k=key: self._handle_live_background(_k, ts),
                            system_hint=MISROUTE_HINT if pname else "",
                            extra_args=self.approval_args(cfg),
                        )
                    except Exception as ex:
                        self.push("Claude 启动失败", f"无法启动{('【' + pname + '】') if pname else ''}长驻会话：{ex}", reply_to=reply_to)
                        return
                    if slot is None:
                        slot = _LiveSlot(key, pname)
                        self._slots[key] = slot
                    slot.session = live
                    slot.in_flight = 0
                    slot.pending.clear()
                if pname:
                    slot.project = pname
                was_busy = slot.in_flight > 0
                sess = self.store.get_session(key)
                prompt = text if (was_busy or is_slash or (sess and sess.get("session_id"))) else build_agent_prompt(text, cwd, project=pname) + FILE_HINT
                if was_busy and not is_slash:
                    # 任务进行中追加的话：多半是纠正 / 补充当前任务，明确告诉会话并入正在做的事，而不是另起一件
                    prompt = f"[用户在你处理当前任务期间追加的消息：如果是纠正或补充，请并入正在进行的任务继续做；如果是新的独立需求，做完当前任务后再处理]\n{text}"
                if not slot.session.send(prompt):
                    try:
                        slot.session.stop()
                    except Exception:
                        pass
                    self._slots.pop(key, None)
                    self.push("Claude 发送失败", "当前会话进程已中断，请重试发送。", reply_to=reply_to)
                    return
                injected = was_busy
                slot.in_flight += 1
                in_flight = slot.in_flight
                slot.cfg = dict(cfg)
                slot.last_used = time.time()
                slot.pending.append({"reply_to": reply_to, "note": route_note, "prompt": text, "meta": meta, "resumable": not is_slash, "injected": was_busy, "msg": msg})
                slot.last_info = {"reply_to": reply_to, "prompt": text}
                if not is_slash:
                    self._inflight_add(key, pname, text, reply_to, meta)
                if not was_busy:
                    hb_ev = threading.Event()
                    slot.hb_stop = hb_ev
                    start_hb = True
                stage = (
                    f"已实时注入新消息（{in_flight} 条进行中）…"
                    if injected
                    else ("正在执行 Claude 命令…" if is_slash else "Claude 正在分析与执行…")
                )
                prev_started = (slot.turn or {}).get("started_ts", started_ts)
                slot.turn = {
                    "id": "chat",
                    "cwd": key,
                    "project": pname,
                    "title": short_title,
                    "prompt": add_prompt(str((slot.turn or {}).get("prompt") or "") if injected else "", text),
                    "answers": list((slot.turn or {}).get("answers") or []) if injected else [],
                    "stage": stage,
                    "steps": list((slot.turn or {}).get("steps") or []) if injected else [],
                    "notes": list((slot.turn or {}).get("notes") or []) if injected else [],
                    "started_ts": prev_started if injected else started_ts,
                    "started_at": _now_str(),
                    "model": model,
                    "effort": effort,
                    "permission_mode": perm_mode,
                    "status": "running",
                }
            self._ensure_reaper()
            label = f"【{pname}】" if pname else ""
            if injected:
                self._send_progress_notice(
                    "已实时发送",
                    f"⚡ **已直接发给{label or '当前'} Claude 会话（无需排队）**\n\n> {short_title}",
                    cfg,
                    reply_to=reply_to,
                )
            else:
                self._send_progress_notice(
                    "Claude 正在处理",
                    f"⏳ **{label}{stage}**" + (f"（`{meta_desc}`）" if meta_desc else "") + f"\n\n> {short_title}",
                    cfg,
                    reply_to=reply_to,
                )
            if start_hb and hb_ev is not None and cfg.get("notify_progress", False) and self._outbound_configured(cfg):
                def _live_hb(ev: threading.Event, t0: float, desc: str, ttl: str) -> None:
                    for wait_sec in (60, 120, 120):
                        if ev.wait(wait_sec):
                            return
                        mins = max(1, int(round((time.time() - t0) / 60)))
                        self._send_progress_notice(
                            "Claude 处理中",
                            f"⏳ 仍在处理中，已运行 **{mins} 分钟**" + (f"（`{desc}`）" if desc else "") + f"\n\n> {ttl}",
                            cfg,
                        )
                    while not ev.wait(300):
                        mins = max(1, int(round((time.time() - t0) / 60)))
                        self._send_progress_notice(
                            "Claude 处理中",
                            f"⏳ 仍在处理中，已运行 **{mins} 分钟**" + (f"（`{desc}`）" if desc else "") + f"\n\n> {ttl}",
                            cfg,
                        )
                threading.Thread(target=_live_hb, args=(hb_ev, started_ts, meta_desc, short_title), name="gw-progress-heartbeat", daemon=True).start()
            return

        # 回退路径（强制引用旧 session_id 或单测 fake executor）
        if not forced_sid:
            fresh_note = self._maybe_fresh_session(cwd, cfg)
            if fresh_note:
                route_note = f"{route_note} · {fresh_note}" if route_note else fresh_note
        with self._chat_lock:
            sess = self.store.get_session(cwd)
            sid = forced_sid or (sess.get("session_id") if sess else "") or ""
            tool_mode = cfg.get("chat_tools") or "edit"
            timeout_sec = max(int(cfg.get("chat_timeout_sec") or 300), int(cfg.get("task_timeout_sec") or 1200))
            prompt = text if (sid or is_slash) else build_agent_prompt(text, cwd, project=pname)
            stage = "正在执行 Claude 命令…" if is_slash else "Claude 正在分析与执行…"
            started_ts = time.time()
            with self._state_lock:
                self._active_turn = turn = {
                    "id": "chat",
                    "cwd": cwd,
                    "project": pname,
                    "title": short_title,
                    "prompt": add_prompt("", text),
                    "stage": stage,
                    "started_ts": started_ts,
                    "started_at": _now_str(),
                    "model": model,
                    "effort": effort,
                    "permission_mode": perm_mode,
                    "status": "running",
                }
            done_ev = threading.Event()
            self._send_progress_notice(
                "Claude 正在处理",
                f"⏳ **{stage}**" + (f"（`{meta_desc}`）" if meta_desc else "") + f"\n\n> {short_title}",
                cfg,
                reply_to=reply_to,
            )

            def _heartbeat() -> None:
                for wait_sec in (60, 120, 120):
                    if done_ev.wait(wait_sec):
                        return
                    elapsed_min = max(1, int(round((time.time() - started_ts) / 60)))
                    self._send_progress_notice(
                        "Claude 处理中",
                        f"⏳ 仍在处理中，已运行 **{elapsed_min} 分钟**" + (f"（`{meta_desc}`）" if meta_desc else "") + f"\n\n> {short_title}",
                        cfg,
                    )
                while not done_ev.wait(300):
                    elapsed_min = max(1, int(round((time.time() - started_ts) / 60)))
                    self._send_progress_notice(
                        "Claude 处理中",
                        f"⏳ 仍在处理中，已运行 **{elapsed_min} 分钟**" + (f"（`{meta_desc}`）" if meta_desc else "") + f"\n\n> {short_title}",
                        cfg,
                    )

            if cfg.get("notify_progress", False) and self._outbound_configured(cfg):
                threading.Thread(target=_heartbeat, name="gw-progress-heartbeat", daemon=True).start()

            try:
                res = self.executor.run(
                    prompt,
                    cwd=cwd,
                    session_id=sid,
                    model=model,
                    effort=effort,
                    tool_mode=tool_mode,
                    permission_mode=perm_mode,
                    timeout_sec=timeout_sec,
                    task_id="chat",
                    extra_args=self.approval_args(cfg),
                )
            finally:
                done_ev.set()
                with self._state_lock:
                    self._active_turn = None
            res = dataclasses.replace(res, cost_usd=self._turn_cost(res, sid))
            if res.tokens or res.cost_usd is not None:
                self.store.record_usage(res.tokens, cost_usd=res.cost_usd, model=model)
            if res.session_id and not forced_sid:
                turns = int((sess or {}).get("turns") or 0) + 1 if sess and sess.get("session_id") == res.session_id else 1
                self.store.set_session(res.session_id, cwd, model, turns=turns, project=pname)

        self._record_job(turn, cwd, pname, "done" if res.ok else "stopped" if res.status == "cancelled" else "error", result=res.text or "",
                         error=res.error, cost_usd=res.cost_usd, tokens=int((res.tokens or {}).get("total") or 0))
        label = f"【{pname}】" if pname else ""
        if not res.ok:
            self.push(f"{label}Claude 对话出错", f"{label}执行失败：{res.error}", reply_to=reply_to, scope={"cwd": cwd, "project": pname})
            return

        tag, body = self._compose_reply(res, cfg, project=pname, route_note=route_note)
        self.push(
            f"{label}Claude 回复",
            body,
            tag=tag,
            ref_info={
                "kind": "chat",
                "id": tag,
                "session_id": res.session_id,
                "cwd": cwd,
                "project": pname,
                "prompt": text[:4000],
            },
            reply_to=reply_to,
        )

    def _start_task(
        self, prompt: str, msg: GatewayMessage, cfg: dict[str, Any], cwd_override: str = "", project: str = ""
    ) -> str:
        reply_to = msg.message_id if cfg.get("sender_mode") == "dws_user" else ""
        # 可选宿主钩子（如未来联动 autorun.py）
        if self.task_hook is not None:
            hook_res = self.task_hook(prompt, {"msg": msg, "cfg": cfg})
            if hook_res is not None:
                ok, info, ext_id = hook_res
                tag = ext_id or _new_tag()
                self.push("任务已接管" if ok else "任务未接管", info, tag=tag if ok else "", reply_to=reply_to)
                return tag

        tid = _new_tag()
        cwd = cwd_override or cfg.get("default_cwd") or os.getcwd()
        model = cfg.get("task_model") or cfg.get("default_model") or ""
        task = {
            "id": tid,
            "title": prompt.replace("\n", " ")[:100],
            "prompt": prompt,
            "status": "running",
            "cwd": cwd,
            "model": model,
            "effort": cfg.get("task_effort") or "",
            "session_id": "",
            "rounds": 1,
            "created_at": _now_str(),
            "updated_at": _now_str(),
            "finished_at": "",
            "summary": "",
            "questions": [],
            "changes": [],
            "error": "",
            "cost_usd": None,
            "pending_followups": [],
        }
        self.store.upsert_task(task)
        ref = {"kind": "task", "id": tid, "session_id": "", "cwd": cwd}
        self.push(
            f"任务接单 #{tid}",
            (f"**【{project}】**\n\n" if project else "")
            + f"已收到任务，正在后台处理：\n\n> {prompt[:200]}\n\n- 目录：`{cwd}`\n- 模型：`{model}`\n- 可用 `/stop {tid}` 中止",
            tag=tid,
            ref_info=ref,
            reply_to=reply_to,
        )
        threading.Thread(
            target=self._exec_task_worker,
            args=(tid, build_task_prompt(prompt, cwd), reply_to, cfg, msg),
            daemon=True,
        ).start()
        return tid

    def _continue_task(self, tid: str, text: str, msg: GatewayMessage, cfg: dict[str, Any]) -> None:
        reply_to = msg.message_id if cfg.get("sender_mode") == "dws_user" else ""
        task = self.store.get_task(tid)
        if not task:
            self.push("未找到任务", f"未找到任务 `#{tid}`，请直接发新消息或用 `/task`。", reply_to=reply_to)
            return
        if task.get("status") == "running":
            fups = list(task.get("pending_followups") or [])
            fups.append(text)
            task["pending_followups"] = fups
            task["updated_at"] = _now_str()
            self.store.upsert_task(task)
            self.push(
                f"已记录补充 #{tid}",
                f"任务 `#{tid}` 仍在执行中，已记下你的补充说明，本轮结束后将一并处理（或发 `/stop {tid}` 中止）。",
                tag=tid,
                reply_to=reply_to,
            )
            return
        task["status"] = "running"
        task["rounds"] = int(task.get("rounds") or 1) + 1
        task["updated_at"] = _now_str()
        self.store.upsert_task(task)
        self.push(
            f"继续处理 #{tid}",
            f"已收到你的反馈，正在继续第 {task['rounds']} 轮处理…",
            tag=tid,
            ref_info={"kind": "task", "id": tid, "session_id": task.get("session_id", ""), "cwd": task.get("cwd", "")},
            reply_to=reply_to,
        )
        threading.Thread(
            target=self._exec_task_worker,
            args=(tid, text, reply_to, cfg, msg),
            daemon=True,
        ).start()

    def _exec_task_worker(self, tid: str, prompt: str, reply_to: str, cfg: dict[str, Any], msg: GatewayMessage | None = None) -> None:
        """斜杠命令开的后台任务固定归网关：只登记，不让出。"""
        task = self.store.get_task(tid) or {}
        cwd = self._turn_cwd(str(task.get("cwd") or ""), cfg)
        if not self._claim_begin(self.registry.find_by_path(cwd), cwd, msg or self._group_msg(), str(task.get("prompt") or prompt), cfg=cfg, force=True):
            return
        try:
            self._exec_task(tid, prompt, reply_to, cfg)
            self._claim_result[cwd] = str((self.store.get_task(tid) or {}).get("status") or "failed")
        finally:
            self._claim_end(cwd)

    def _exec_task(self, tid: str, prompt: str, reply_to: str, cfg: dict[str, Any]) -> None:
        with self._task_sem:
            task = self.store.get_task(tid)
            if not task:
                return
            res: ExecutionResult = self.executor.run(
                prompt,
                cwd=task.get("cwd") or cfg.get("default_cwd") or os.getcwd(),
                session_id=task.get("session_id") or "",
                model=task.get("model") or cfg.get("task_model") or "",
                effort=task.get("effort") or cfg.get("task_effort") or "",
                tool_mode=cfg.get("task_tools") or "edit",
                permission_mode=cfg.get("permission_mode") or "acceptEdits",
                timeout_sec=int(cfg.get("task_timeout_sec") or 1200),
                task_id=tid,
                extra_args=self.approval_args(cfg),
            )
            res = dataclasses.replace(res, cost_usd=self._turn_cost(res, task.get("session_id") or ""))
            task = self.store.get_task(tid) or task
            if res.session_id:
                task["session_id"] = res.session_id
            task["status"] = res.status
            task["summary"] = res.summary
            task["questions"] = res.questions
            task["changes"] = res.changes
            task["error"] = res.error
            task["cost_usd"] = res.cost_usd
            if res.tokens or res.cost_usd is not None:
                self.store.record_usage(res.tokens, cost_usd=res.cost_usd, model=task.get("model") or cfg.get("task_model") or "")
            task["updated_at"] = _now_str()
            task["finished_at"] = _now_str()
            fups = list(task.pop("pending_followups", None) or [])
            self.store.upsert_task(task)
            ref = {"kind": "task", "id": tid, "session_id": task.get("session_id", ""), "cwd": task.get("cwd", "")}
            self.store.bind_ref(tid, ref)

            if res.status == "cancelled":
                self.push(f"任务已中止 #{tid}", f"任务 `#{tid}` 已停止。", tag=tid, ref_info=ref, reply_to=reply_to)
                return
            if not res.ok:
                self.push(
                    f"任务失败 #{tid}",
                    f"任务 `#{tid}` 执行失败：{res.error}\n\n带 `#{tid}` 回复可重试或调整需求。",
                    tag=tid,
                    ref_info=ref,
                    reply_to=reply_to,
                )
                return

            lines = []
            if res.status == "need_info":
                lines.append(f"### 需要确认 `#{tid}`")
            elif res.status == "cannot":
                lines.append(f"### 暂时无法完成 `#{tid}`")
            else:
                lines.append(f"### 任务完成 `#{tid}`")
            lines.append("")
            if res.summary:
                lines.append(f"**摘要**：{res.summary}\n")
            if res.changes:
                lines.append("**改动点**：")
                for c in res.changes[:12]:
                    lines.append(f"- {c}")
                lines.append("")
            if res.questions:
                lines.append("**需要你确认**：")
                for q in res.questions:
                    lines.append(f"- {q}")
                lines.append("")
            if not res.summary and res.text:
                lines.append(res.text)
            elif res.text and res.status == "done" and len(res.text) <= 2500:
                lines.append(res.text)
            meta = []
            if res.duration_sec:
                meta.append(f"{res.duration_sec:.1f}s")
            if res.cost_usd is not None:
                meta.append(f"${res.cost_usd:.4f}")
            lines.append(f"\n---\n*带 `#{tid}` 或直接引用回复即可继续讨论/追改" + (f" · {' · '.join(meta)}" if meta else "") + "*")
            self.push(
                f"任务{res.status} #{tid}",
                "\n".join(lines),
                tag=tid,
                ref_info=ref,
                reply_to=reply_to,
            )

            # 如本轮运行期间有补充说明，自动续跑下一轮
            if fups and res.status != "cancelled":
                joined = "\n\n".join(f"- {x}" for x in fups)
                followup_prompt = f"以下是用户在上一轮执行期间补充的说明，请继续处理：\n{joined}"
                task["status"] = "running"
                task["rounds"] = int(task.get("rounds") or 1) + 1
                task["updated_at"] = _now_str()
                self.store.upsert_task(task)
                self._exec_task_worker(tid, followup_prompt, reply_to, cfg)

    @staticmethod
    def _preview(text: str) -> str:
        t = re.sub(r"\*\*\[#gw-[0-9a-f]+\]\*\*\s*", "", text or "")
        t = re.sub(r"\*\*【[^】]*】\*\*\s*", "", t)
        t = t.split("\n---\n")[0]
        t = re.sub(r"[#>*`]+", "", t)
        return re.sub(r"\s+", " ", t).strip()[:80]

    def scope_cwd(self, cwd: str) -> str:
        """消息 / 会话目录 → 侧边栏会话目录：项目子目录归到项目根目录（避免同一项目拆成多个会话），
        非项目目录或默认目录归到通用会话（返回 ""）。"""
        cwd = str(cwd or "")
        if not cwd:
            return ""
        default_cwd = self.get_config().get("default_cwd") or os.getcwd()
        if cwd == default_cwd:
            return ""
        p = self.registry.find_by_path(cwd)
        if p is None:
            return ""
        return cwd if _path_key(_norm_path(cwd)) == _path_key(p.path) else p.path

    def sessions_overview(self) -> list[dict[str, Any]]:
        """控制台侧边栏：通用会话 + 每个有过对话 / 会话 / 运行中的项目，带状态、最近消息预览。"""
        cfg = self.get_config()
        default_cwd = cfg.get("default_cwd") or os.getcwd()
        stats: dict[str, dict[str, Any]] = {}
        for m in self.store.list_messages(800):
            k = self.scope_cwd(m.get("cwd") or "") or "__general__"
            st = stats.setdefault(k, {"count": 0, "last_ts": "", "last_text": "", "last_role": ""})
            st["count"] += 1
            st["last_ts"] = m.get("ts") or st["last_ts"]
            pv = self._preview(m.get("text") or "")
            if pv:
                st["last_text"] = pv
                st["last_role"] = m.get("role") or ""
        slots = {s["cwd"]: s for s in self.live_slots()}
        sessions = {s.get("cwd"): s for s in self.store.list_sessions() if s.get("cwd")}
        pinned = self.store.get_pinned()

        def norm_key(cwd: str) -> str:
            return self.scope_cwd(cwd) or "__general__"

        keys: dict[str, None] = {"__general__": None}
        for k in list(stats) + list(slots) + list(sessions) + ([pinned] if pinned else []):
            keys[norm_key(k) if k != "__general__" else k] = None
        out: list[dict[str, Any]] = []
        for k in keys:
            is_gen = k == "__general__"
            proj = None if is_gen else self.registry.find_by_path(k)
            raw_cwd = default_cwd if is_gen else k
            sl = slots.get(raw_cwd) or {}
            ss = sessions.get(raw_cwd) or {}
            st = stats.get(k) or {}
            out.append(
                {
                    "key": k,
                    "kind": "general" if is_gen else "project",
                    "name": "通用助手" if is_gen else (proj.name if proj else os.path.basename(k)),
                    "cwd": raw_cwd,
                    "alive": bool(sl.get("alive")),
                    "in_flight": int(sl.get("in_flight") or 0),
                    "stage": sl.get("stage") or "",
                    "background": len(sl.get("background") or ()),
                    "turns": int(ss.get("turns") or 0),
                    "session_id": str(ss.get("session_id") or "")[:8],
                    "has_session": bool(ss.get("session_id")),
                    "queued": len(self._queues.get(raw_cwd) or ()),
                    "updated_at": ss.get("updated_at") or "",
                    "msg_count": int(st.get("count") or 0),
                    "last_ts": st.get("last_ts") or ss.get("updated_at") or "",
                    "last_text": st.get("last_text") or "",
                    "last_role": st.get("last_role") or "",
                    "pinned": bool(pinned and not is_gen and pinned == k),
                }
            )
        gen = [x for x in out if x["kind"] == "general"]
        rest = sorted((x for x in out if x["kind"] != "general"), key=lambda x: (x["in_flight"] > 0, x["last_ts"]), reverse=True)
        return gen + rest

    def session_action(self, action: str, key: str) -> dict[str, Any]:
        """控制台对单个会话的操作：stop 中止 / reset 新会话 / pin 固定 / unpin 取消固定。"""
        cfg = self.get_config()
        cwd = (cfg.get("default_cwd") or os.getcwd()) if key in ("", "__general__") else key
        p = None if key in ("", "__general__") else self.registry.find_by_path(cwd)
        name = p.name if p else "通用助手"
        if action == "terminal":
            return self.open_in_terminal(key)
        if action == "stop":
            ok = self._close_slot(cwd)
            if key in ("", "__general__"):
                ok = self.executor.cancel("chat") or ok
            return {"ok": ok, "msg": f"已中止 {name}" if ok else f"{name} 当前没有在处理"}
        if action == "reset":
            self._close_slot(cwd)
            self.store.clear_session(cwd)
            return {"ok": True, "msg": f"{name} 已开启新会话"}
        if action == "pin" and p is not None:
            self.store.set_pinned(p.path)
            return {"ok": True, "msg": f"已固定到 {name}"}
        if action == "unpin":
            self.store.set_pinned("")
            return {"ok": True, "msg": "已取消固定"}
        return {"ok": False, "msg": "不支持的操作"}

    def active_turns(self) -> list[dict[str, Any]]:
        """所有项目正在进行的处理（多项目并行时 UI 可逐个展示）。"""
        out: list[dict[str, Any]] = []
        with self._live_lock:
            for s in self._slots.values():
                if isinstance(s.turn, dict) and s.in_flight > 0:
                    out.append(dict(s.turn))
        with self._state_lock:
            if isinstance(self._active_turn, dict):
                out.append(dict(self._active_turn))
        out.sort(key=lambda t: float(t.get("started_ts") or 0), reverse=True)
        return out

    def get_active_turn(self) -> dict[str, Any] | None:
        """兼容旧 UI：返回最近开始的一个进行中处理。"""
        turns = self.active_turns()
        return turns[0] if turns else None

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            stats = {
                "last_poll_at": self._last_poll_at,
                "last_error": self._poll_error or self._last_error,
                # 偶发一次会自动重试，连着几次收不到消息才值得提示
                "listen_error": self._poll_error if self._fail_count >= _LISTEN_ERROR_AFTER else "",
                "handled_count": self._handled_count,
                "sent_count": self._sent_count,
            }
        claude_ok, claude_info = self.executor.available()
        return {
            "ok": True,
            "running": self.is_running(),
            "data_dir": self.data_dir,
            "initialized": self.store.initialized,
            "config": self.public_config(),
            "owner": self.store.get_owner(),
            "active_session": self.store.get_active_session(),
            "active_turn": self.get_active_turn(),
            "active_turns": self.active_turns(),
            "overview": self.sessions_overview(),
            "live_slots": self.live_slots(),
            "sessions": self.store.list_sessions(),
            "pinned_project": self.store.get_pinned(),
            "projects": [p.brief() for p in self.registry.projects()] if self.get_config().get("smart_routing", True) else [],
            "usage": self.store.usage_summary(),
            "tasks": self.store.list_tasks(20),
            "messages": self.store.list_messages(100),
            "history": self.store.recent_history(40),
            "claude_available": claude_ok,
            "claude_info": claude_info,
            **stats,
        }
