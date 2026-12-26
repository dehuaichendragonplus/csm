"""GatewayService：独立可运行的钉钉 ↔ Claude Agent 双向网关核心服务。"""
from __future__ import annotations

import os
import re
import secrets
import threading
import time
from datetime import datetime
from typing import Any, Callable

from . import config as cfg_mod
from . import media as gw_media
from . import router
from .executor import ClaudeExecutor, ExecutionResult, build_agent_prompt, build_task_prompt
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


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_tag() -> str:
    return "gw-" + secrets.token_hex(2)


class GatewayService:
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
        self._last_error = ""
        self._fail_count = 0
        self._running = False
        self._handled_count = 0
        self._sent_count = 0
        self._active_turn: dict[str, Any] | None = None
        self._live_lock = threading.RLock()
        self._live_session: Any = None
        self._live_in_flight = 0
        self._live_heartbeat_stop: threading.Event | None = None
        self._live_reply_to = ""
        self._live_cfg: dict[str, Any] = {}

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
        if new_gid != old_gid:
            self.store.reset_for_group(new_gid)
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
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="dingtalk-claude-gateway", daemon=True)
        self._thread.start()
        self.store.append_history("start", group_id=cfg.get("group_id", ""), sender_mode=cfg["sender_mode"])
        return True, "网关已启动"

    def stop(self) -> tuple[bool, str]:
        self._stop_event.set()
        self._running = False
        self._close_live_session()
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
                wait = max(2, int(cfg.get("poll_interval_sec") or 4))
            else:
                self._fail_count += 1
                idx = min(self._fail_count - 1, len(_BACKOFF_STEPS) - 1)
                wait = _BACKOFF_STEPS[idx]
                with self._state_lock:
                    self._last_error = err
            self._stop_event.wait(wait)
        self._running = False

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
    ) -> OutboundResult:
        """主动推送消息到网关群，并始终写入本地聊天记录（即使未绑定钉钉群也能在聊天窗口正常对话）。"""
        cfg = self.get_config()
        body = (markdown or "").strip()
        if tag and f"#{tag}" not in body:
            body = f"**[#{tag}]** {body}"
        if tag and ref_info:
            self.store.bind_ref(tag.lower(), ref_info)

        if not self._outbound_configured(cfg):
            self.store.append_message(
                role="assistant",
                source="claude",
                sender=cfg.get("bot_name") or "Claude",
                title=title,
                text=body,
                tag=tag,
                synced=False,
                sync_error="",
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
                text=body,
                tag=tag,
                msg_id=res.message_ids[0] if res.message_ids else "",
                synced=True,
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
                text=body,
                tag=tag,
                synced=False,
                sync_error=res.error[:200],
            )
        return res

    def send_from_ui(
        self,
        text: str,
        *,
        sync_to_group: bool = True,
        quoted_tag: str = "",
        image_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """从控制台聊天窗口直接发消息（支持粘贴/拖拽截图）给 Claude，并可选同步到已绑定的钉钉群。"""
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

    def _close_live_session(self) -> bool:
        with self._live_lock:
            sess = self._live_session
            self._live_session = None
            was_busy = self._live_in_flight > 0 or sess is not None
            self._live_in_flight = 0
            hb = self._live_heartbeat_stop
            self._live_heartbeat_stop = None
        if hb is not None:
            hb.set()
        with self._state_lock:
            self._active_turn = None
        if sess is not None:
            try:
                sess.stop()
            except Exception:
                pass
        return was_busy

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

            matched, cleaned = router.strip_prefix(msg.text, cfg.get("require_prefix", ""))
            if not matched or not cleaned:
                continue
            with self._state_lock:
                self._handled_count += 1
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

    def handle_message(self, msg: GatewayMessage, text: str) -> None:
        cfg = self.get_config()
        cmd = router.parse_command(text)
        if cmd is not None:
            self._handle_command(cmd, msg, cfg)
            return

        # 优先检查引用消息或显式 #gw-xxxx 标签
        ref_key = router.extract_ref_tag(text) or router.extract_ref_tag(msg.quoted_text)
        ref = self.store.lookup_ref(ref_key) if ref_key else None
        if ref is None and msg.quoted_message_id:
            ref = self.store.lookup_ref(msg.quoted_message_id)

        if ref and ref.get("kind") == "task" and ref.get("id"):
            self._continue_task(str(ref["id"]), text, msg, cfg)
            return

        # 默认进入当前群多轮对话
        session_id = str(ref.get("session_id") or "") if ref else ""
        cwd = str(ref.get("cwd") or "") if ref else ""
        threading.Thread(
            target=self._run_chat_turn,
            args=(text, msg, cfg, session_id, cwd),
            daemon=True,
        ).start()

    def _handle_command(self, cmd: router.ParsedCommand, msg: GatewayMessage, cfg: dict[str, Any]) -> None:
        reply_to = msg.message_id if cfg.get("sender_mode") == "dws_user" else ""
        if cmd.name == "help":
            self.push("网关帮助", router.format_help(cfg), reply_to=reply_to)
            return
        if cmd.name == "status":
            st_md = router.format_status(
                running=self.is_running(),
                cfg=cfg,
                active_session=self.store.get_active_session(),
                tasks=self.store.list_tasks(20),
                last_error=self._last_error,
                usage=self.store.usage_summary(),
            )
            self.push("网关状态", st_md, reply_to=reply_to)
            return
        if cmd.name == "new":
            self.reset_session()
            self.push("已开启新会话", "当前会话上下文已清空，下条消息将开启全新的 Claude 会话。", reply_to=reply_to)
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

    def _handle_live_activity(self, step: str) -> None:
        s = (step or "").strip()
        if not s:
            return
        with self._state_lock:
            if self._active_turn is None:
                return
            steps = list(self._active_turn.get("steps") or [])
            if not steps or steps[-1] != s:
                steps.append(s)
            self._active_turn["steps"] = steps[-6:]
            self._active_turn["stage"] = s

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

    def _handle_live_result(self, res: ExecutionResult) -> None:
        with self._live_lock:
            self._live_in_flight = max(0, self._live_in_flight - 1)
            remaining = self._live_in_flight
            cfg = dict(self._live_cfg or self.get_config())
            reply_to = self._live_reply_to
            hb = self._live_heartbeat_stop if remaining == 0 else None
            if remaining == 0:
                self._live_heartbeat_stop = None
        if hb is not None:
            hb.set()
        with self._state_lock:
            if remaining == 0:
                self._active_turn = None
            elif self._active_turn is not None:
                self._active_turn["stage"] = f"Claude 正在处理（剩余 {remaining} 条）…"

        model = cfg.get("default_model") or ""
        cwd = cfg.get("default_cwd") or os.getcwd()
        if res.tokens or res.cost_usd is not None:
            self.store.record_usage(res.tokens, cost_usd=res.cost_usd, model=model)
        if res.session_id:
            sess = self.store.get_active_session()
            turns = int((sess or {}).get("turns") or 0) + 1 if sess and sess.get("session_id") == res.session_id else 1
            self.store.set_active_session(res.session_id, cwd, model, turns=turns)

        if not res.ok:
            self.push("Claude 对话出错", f"执行失败：{res.error}", reply_to=reply_to)
            return

        tag = _new_tag()
        meta_tail = []
        if res.duration_sec:
            meta_tail.append(f"{res.duration_sec:.1f}s")
        tok_total = int((res.tokens or {}).get("total") or 0)
        if tok_total:
            meta_tail.append(f"{tok_total / 1000:.1f}k tok" if tok_total >= 1000 else f"{tok_total} tok")
        if res.cost_usd is not None:
            meta_tail.append(f"${res.cost_usd:.4f}")
        footer = f"\n\n---\n*`#{tag}`" + (f" · {' · '.join(meta_tail)}" if meta_tail else "") + "*"
        warn_note = self._budget_warning_text(res, cfg)
        body = (res.text or "（无输出）").strip() + footer + warn_note
        self.push(
            "Claude 回复",
            body,
            tag=tag,
            ref_info={"kind": "chat", "id": tag, "session_id": res.session_id, "cwd": cwd},
            reply_to=reply_to,
        )

    def _handle_live_exit(self, code: int, stderr_tail: str) -> None:
        with self._live_lock:
            had_flight = self._live_in_flight > 0
            self._live_session = None
            self._live_in_flight = 0
            hb = self._live_heartbeat_stop
            self._live_heartbeat_stop = None
            reply_to = self._live_reply_to
        if hb is not None:
            hb.set()
        with self._state_lock:
            self._active_turn = None
        if had_flight and code not in (0, None):
            detail = f"：{stderr_tail[:240]}" if stderr_tail else ""
            self.push("Claude 会话异常退出", f"进程退出(code={code}){detail}", reply_to=reply_to)

    def _run_chat_turn(
        self,
        text: str,
        msg: GatewayMessage,
        cfg: dict[str, Any],
        forced_sid: str = "",
        forced_cwd: str = "",
    ) -> None:
        reply_to = msg.message_id if cfg.get("sender_mode") == "dws_user" else ""
        cwd = forced_cwd or cfg.get("default_cwd") or os.getcwd()
        model = cfg.get("default_model") or ""
        effort = cfg.get("default_effort") or ""
        tool_mode = cfg.get("chat_tools") or "edit"
        perm_mode = cfg.get("permission_mode") or "acceptEdits"
        is_slash = router.is_claude_slash_command(text)
        short_title = gw_media.strip_media_hints(
            text.split("\n\n[已下载图片到本地")[0].split("\n\n[已上传图片到本地")[0].split("\n\n[已下载群文件到本地")[0]
        ).replace("\n", " ")[:48]
        meta_desc = " · ".join(x for x in (model, effort) if x)

        # 优先使用长驻 stream-json 会话：连续多条消息直接写入 stdin，无需排队等上一条完成
        if not forced_sid and hasattr(self.executor, "open_session"):
            injected = False
            start_hb = False
            hb_ev: threading.Event | None = None
            started_ts = time.time()
            with self._live_lock:
                live = self._live_session
                if live is not None and not live.matches(
                    cwd=cwd, model=model, effort=effort, tool_mode=tool_mode, permission_mode=perm_mode
                ):
                    old = live
                    self._live_session = None
                    old_hb = self._live_heartbeat_stop
                    self._live_heartbeat_stop = None
                    if old_hb is not None:
                        old_hb.set()
                    old.stop()
                    live = None
                if live is None:
                    sess = self.store.get_active_session()
                    sid = (sess.get("session_id") if sess and sess.get("cwd") == cwd else "") or ""
                    try:
                        live = self.executor.open_session(
                            cwd=cwd,
                            session_id=sid,
                            model=model,
                            effort=effort,
                            tool_mode=tool_mode,
                            permission_mode=perm_mode,
                            on_result=self._handle_live_result,
                            on_session=lambda new_sid: self.store.set_active_session(
                                new_sid,
                                cwd,
                                model,
                                turns=int((self.store.get_active_session() or {}).get("turns") or 0) or 1,
                            ),
                            on_activity=self._handle_live_activity,
                            on_exit=self._handle_live_exit,
                        )
                        self._live_session = live
                        self._live_in_flight = 0
                    except Exception as ex:
                        self.push("Claude 启动失败", f"无法启动长驻会话：{ex}", reply_to=reply_to)
                        return
                was_busy = self._live_in_flight > 0
                sess = self.store.get_active_session()
                prompt = text if (was_busy or is_slash or (sess and sess.get("session_id") and sess.get("cwd") == cwd)) else build_agent_prompt(text, cwd)
                if not live.send(prompt):
                    # 若进程刚好退出，重建一次后重发
                    try:
                        live.stop()
                    except Exception:
                        pass
                    self._live_session = None
                    self._live_in_flight = 0
                    self.push("Claude 发送失败", "当前会话进程已中断，请重试发送。", reply_to=reply_to)
                    return
                injected = was_busy
                self._live_in_flight += 1
                in_flight = self._live_in_flight
                self._live_reply_to = reply_to
                self._live_cfg = dict(cfg)
                if not was_busy:
                    hb_ev = threading.Event()
                    self._live_heartbeat_stop = hb_ev
                    start_hb = True
            stage = (
                f"已实时注入新消息（{in_flight} 条进行中）…"
                if injected
                else ("正在执行 Claude 命令…" if is_slash else "Claude 正在分析与执行…")
            )
            with self._state_lock:
                self._active_turn = {
                    "id": "chat",
                    "title": short_title,
                    "stage": stage,
                    "started_ts": started_ts if not injected else (self._active_turn or {}).get("started_ts", started_ts),
                    "started_at": _now_str(),
                    "model": model,
                    "effort": effort,
                    "permission_mode": perm_mode,
                    "status": "running",
                }
            if injected:
                self._send_progress_notice(
                    "已实时发送",
                    f"⚡ **已直接发给当前 Claude 会话（无需排队）**\n\n> {short_title}",
                    cfg,
                    reply_to=reply_to,
                )
            else:
                self._send_progress_notice(
                    "Claude 正在处理",
                    f"⏳ **{stage}**" + (f"（`{meta_desc}`）" if meta_desc else "") + f"\n\n> {short_title}",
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
        with self._chat_lock:
            sess = self.store.get_active_session()
            sid = forced_sid or (sess.get("session_id") if sess else "") or ""
            tool_mode = cfg.get("chat_tools") or "edit"
            timeout_sec = max(int(cfg.get("chat_timeout_sec") or 300), int(cfg.get("task_timeout_sec") or 1200))
            prompt = text if (sid or is_slash) else build_agent_prompt(text, cwd)
            stage = "正在执行 Claude 命令…" if is_slash else "Claude 正在分析与执行…"
            started_ts = time.time()
            with self._state_lock:
                self._active_turn = {
                    "id": "chat",
                    "title": short_title,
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
                )
            finally:
                done_ev.set()
                with self._state_lock:
                    self._active_turn = None
            if res.tokens or res.cost_usd is not None:
                self.store.record_usage(res.tokens, cost_usd=res.cost_usd, model=model)
            if res.session_id and not forced_sid:
                turns = int((sess or {}).get("turns") or 0) + 1 if sess and sess.get("session_id") == res.session_id else 1
                self.store.set_active_session(res.session_id, cwd, model, turns=turns)

        if not res.ok:
            self.push("Claude 对话出错", f"执行失败：{res.error}", reply_to=reply_to)
            return

        tag = _new_tag()
        meta_tail = []
        if res.duration_sec:
            meta_tail.append(f"{res.duration_sec:.1f}s")
        tok_total = int((res.tokens or {}).get("total") or 0)
        if tok_total:
            meta_tail.append(f"{tok_total / 1000:.1f}k tok" if tok_total >= 1000 else f"{tok_total} tok")
        if res.cost_usd is not None:
            meta_tail.append(f"${res.cost_usd:.4f}")
        footer = f"\n\n---\n*`#{tag}`" + (f" · {' · '.join(meta_tail)}" if meta_tail else "") + "*"
        warn_note = self._budget_warning_text(res, cfg)
        body = (res.text or "（无输出）").strip() + footer + warn_note
        self.push(
            "Claude 回复",
            body,
            tag=tag,
            ref_info={"kind": "chat", "id": tag, "session_id": res.session_id, "cwd": cwd},
            reply_to=reply_to,
        )

    def _start_task(self, prompt: str, msg: GatewayMessage, cfg: dict[str, Any]) -> str:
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
        cwd = cfg.get("default_cwd") or os.getcwd()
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
            f"已收到任务，正在后台处理：\n\n> {prompt[:200]}\n\n- 目录：`{cwd}`\n- 模型：`{model}`\n- 可用 `/stop {tid}` 中止",
            tag=tid,
            ref_info=ref,
            reply_to=reply_to,
        )
        threading.Thread(
            target=self._exec_task_worker,
            args=(tid, build_task_prompt(prompt, cwd), reply_to, cfg),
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
            args=(tid, text, reply_to, cfg),
            daemon=True,
        ).start()

    def _exec_task_worker(self, tid: str, prompt: str, reply_to: str, cfg: dict[str, Any]) -> None:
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
            )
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

    def get_active_turn(self) -> dict[str, Any] | None:
        with self._state_lock:
            return dict(self._active_turn) if isinstance(self._active_turn, dict) else None

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            stats = {
                "last_poll_at": self._last_poll_at,
                "last_error": self._last_error,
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
            "usage": self.store.usage_summary(),
            "tasks": self.store.list_tasks(20),
            "messages": self.store.list_messages(100),
            "history": self.store.recent_history(40),
            "claude_available": claude_ok,
            "claude_info": claude_info,
            **stats,
        }
