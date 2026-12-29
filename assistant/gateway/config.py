"""网关独立配置管理（config.json）。"""
from __future__ import annotations

import copy
import os
from typing import Any

from . import compat


CONFIG_FILENAME = "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "group_id": "",
    "group_name": "",
    "poll_interval_sec": 4,
    "sender_mode": "webhook",  # "webhook" | "dws_user"
    "webhook_url": "",         # 完整 Webhook URL 或纯 access_token
    "webhook_secret": "",      # 可选：加签密钥 SEC...
    "webhook_keyword": "",     # 可选：自定义关键词
    "notify_at_me": True,      # Webhook 回复时 @本人 userId 增强手机端提醒
    "notify_progress": False,  # 默认关闭：避免每发一条消息就在钉钉群多刷一条进度消息
    "ack_emoji": "OK",         # 收到群消息后立刻在该消息上贴的表情（钉钉表情名），留空 = 不贴
    "ack_other_groups": True,  # 其他群里同事派给我的需求，研判成立后也贴（以本人身份）
    "bot_name": "Claude",      # 仅用于显示与自发过滤匹配
    "allowed_sender_ids": [],
    "allowed_sender_names": [],
    "allow_self": True,
    "default_cwd": "",
    "default_model": "sonnet",
    "default_effort": "high",    # "" | "low" | "medium" | "high" | "xhigh" | "max"
    "task_model": "sonnet",      # 兼容旧配置字段，统一模式默认跟随 default_model
    "task_effort": "high",       # 兼容旧配置字段，统一模式默认跟随 default_effort
    "chat_tools": "edit",        # 默认任务模式：可自行判断讨论/查代码/动手执行（"edit" | "readonly" | "none"）
    "task_tools": "edit",        # 兼容旧配置字段
    "permission_mode": "acceptEdits",
    "max_concurrent_tasks": 1,
    "chat_timeout_sec": 300,
    "task_timeout_sec": 1200,
    "require_prefix": "",
    "reply_with_prefix": True,
    "max_msg_bytes": 18000,
    "rate_limit_per_min": 18,
    "cost_warn_usd": 1.0,
    "daily_warn_usd": 10.0,
    "context_warn_tokens": 400000,
    "asr_cmd": "",             # 可选：自定义本地语音转文字命令（支持 {audio} 占位符）
    "dws_bin": "",
    "claude_bin": "",
    # ---- 智能项目分配（多项目并行会话） ----
    "smart_routing": True,         # 开启后按消息内容自动分配到本机项目目录，各项目独立会话并行
    "project_sources": [compat.default_assistant_data_dir()],  # 只读：含 projects.json / module_index.json 的目录或文件
    "projects_extra": [],          # 手工补充项目：[{"name", "path", "aliases", "keywords", "description"}]
    "scan_sibling_repos": True,    # 自动把已登记项目同级目录下的其他 git 仓库也纳入候选
    "route_ai": True,              # 规则判不出时用 AI 判定
    "route_model": "haiku",        # 分诊用的模型，与 default_model 互不影响
    "route_auto_threshold": 0.85,  # ≥ 此置信度直接派发
    "route_ask_threshold": 0.5,    # 介于两者之间：问一句（回数字确认）；低于：列候选反问
    "route_sticky_sec": 600,       # 多久内的短消息默认承接上一条的项目
    "route_media_hold_sec": 45,    # 单独发来的图片：等多久后面的文字说明再一起分配（实测语音说明常隔 20 多秒）
    "approval_enabled": True,      # 高风险操作（推送 / 发版 / Jenkins / GM 正式服写操作…）先在钉钉审批
    "approval_timeout_sec": 600,   # 审批等待时长，超时自动拒绝
    "approval_extra_bash": [],     # 额外需要审批的 Bash 正则
    "approval_mode": "high",       # 审查总档位：off=全部跳过 / critical=只审很危险 / high=危险都审
    "approval_rules": {},          # 单条规则开关覆盖 {规则编号: true/false}，见 approval.RULES
    "resume_on_restart": True,     # 重启后自动续接中断的任务
    "restart_delay_sec": 20,       # /restart 发起后延迟多久执行（先让回复发出去）
    "restart_script": "",          # 自定义重启脚本（默认用 CSM 仓库的 scripts/rebuild-restart-mac.sh）
    "closeloop_auto": True,        # 带来源消息的需求做完且状态明确时，自动回原群
    "queue_new_requests": True,    # 项目忙时新需求排队（纠正 / 补充仍实时注入）
    "long_reply_doc": True,        # 长回复存成钉钉文档，群里只发结论
    "long_reply_chars": 2500,
    "long_reply_summary_chars": 600,
    "send_file_max_mb": 50,
    "max_live_sessions": 4,        # 最多同时保持的项目会话进程数
    "live_idle_sec": 1800,         # 空闲多久回收会话进程（保留 session_id，可续接）
    "session_fresh_idle_sec": 14400,  # 一个会话多久没对话后，下一条消息自动开新会话（0 = 永远续接）
}

_VALID_SENDER_MODES = {"webhook", "dws_user"}
_VALID_CHAT_TOOLS = {"readonly", "none", "edit"}
_VALID_TASK_TOOLS = {"edit", "readonly"}
_VALID_PERM_MODES = {"acceptEdits", "auto", "bypassPermissions", "default"}
_VALID_EFFORTS = {"", "low", "medium", "high", "xhigh", "max"}


def _clamp_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        f = float(value)
    except Exception:
        f = default
    return max(lo, min(hi, f))


def config_path(data_dir: str) -> str:
    return os.path.join(os.path.abspath(data_dir), CONFIG_FILENAME)


def _clean_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        parts = [p.strip() for p in value.replace("，", ",").replace("\n", ",").split(",")]
        return [p for p in parts if p]
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except Exception:
        n = default
    return max(lo, min(hi, n))


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        for k in DEFAULT_CONFIG:
            if k in raw:
                cfg[k] = raw[k]
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["allow_self"] = bool(cfg["allow_self"])
    cfg["notify_at_me"] = bool(cfg["notify_at_me"])
    cfg["notify_progress"] = bool(cfg["notify_progress"])
    cfg["ack_other_groups"] = bool(cfg["ack_other_groups"])
    cfg["reply_with_prefix"] = bool(cfg["reply_with_prefix"])
    cfg["smart_routing"] = bool(cfg["smart_routing"])
    cfg["scan_sibling_repos"] = bool(cfg["scan_sibling_repos"])
    cfg["route_ai"] = bool(cfg["route_ai"])
    cfg["project_sources"] = _clean_str_list(cfg.get("project_sources"))
    cfg["projects_extra"] = [x for x in (cfg.get("projects_extra") or []) if isinstance(x, dict)] if isinstance(cfg.get("projects_extra"), list) else []
    cfg["route_model"] = str(cfg.get("route_model") or "haiku").strip() or "haiku"
    cfg["route_auto_threshold"] = _clamp_float(cfg.get("route_auto_threshold"), 0.85, 0.3, 1.0)
    cfg["route_ask_threshold"] = min(_clamp_float(cfg.get("route_ask_threshold"), 0.5, 0.0, 1.0), cfg["route_auto_threshold"])
    cfg["route_sticky_sec"] = _clamp_int(cfg.get("route_sticky_sec"), 600, 0, 86400)
    cfg["route_media_hold_sec"] = _clamp_int(cfg.get("route_media_hold_sec"), 45, 0, 300)
    if cfg["route_media_hold_sec"] == 20:  # 旧默认值已落盘，且界面上改不了：跟着升到新默认值
        cfg["route_media_hold_sec"] = 45
    cfg["approval_timeout_sec"] = _clamp_int(cfg.get("approval_timeout_sec"), 600, 30, 3600)
    cfg["approval_extra_bash"] = _clean_str_list(cfg.get("approval_extra_bash"))
    _mode = str(cfg.get("approval_mode") or "high").strip()
    if _mode not in ("off", "critical", "high"):
        _mode = "high"
    if cfg.get("approval_enabled") is False and "approval_mode" not in (raw or {}):
        _mode = "off"  # 老配置：只关过总开关
    cfg["approval_mode"] = _mode
    _rules = cfg.get("approval_rules") if isinstance(cfg.get("approval_rules"), dict) else {}
    cfg["approval_rules"] = {str(k): bool(v) for k, v in _rules.items() if str(k).strip()}
    cfg["restart_delay_sec"] = _clamp_int(cfg.get("restart_delay_sec"), 20, 5, 600)
    cfg["long_reply_chars"] = _clamp_int(cfg.get("long_reply_chars"), 2500, 500, 100000)
    cfg["long_reply_summary_chars"] = _clamp_int(cfg.get("long_reply_summary_chars"), 600, 100, 3000)
    cfg["send_file_max_mb"] = _clamp_int(cfg.get("send_file_max_mb"), 50, 1, 500)
    cfg["approval_enabled"] = cfg["approval_mode"] != "off"
    for _k in ("resume_on_restart", "closeloop_auto", "queue_new_requests", "long_reply_doc"):
        cfg[_k] = bool(cfg.get(_k, True))
    cfg["max_live_sessions"] = _clamp_int(cfg.get("max_live_sessions"), 4, 1, 12)
    cfg["live_idle_sec"] = _clamp_int(cfg.get("live_idle_sec"), 1800, 60, 86400)
    cfg["session_fresh_idle_sec"] = _clamp_int(cfg.get("session_fresh_idle_sec"), 14400, 0, 30 * 86400)
    for k in (
        "group_id",
        "group_name",
        "webhook_url",
        "webhook_secret",
        "webhook_keyword",
        "ack_emoji",
        "bot_name",
        "default_cwd",
        "default_model",
        "default_effort",
        "task_model",
        "task_effort",
        "require_prefix",
        "asr_cmd",
        "dws_bin",
        "claude_bin",
    ):
        cfg[k] = str(cfg.get(k) or "").strip()
    if cfg["sender_mode"] not in _VALID_SENDER_MODES:
        cfg["sender_mode"] = "webhook"
    if cfg["chat_tools"] not in _VALID_CHAT_TOOLS:
        cfg["chat_tools"] = "edit"
    if cfg["task_tools"] not in _VALID_TASK_TOOLS:
        cfg["task_tools"] = "edit"
    if cfg["permission_mode"] not in _VALID_PERM_MODES:
        cfg["permission_mode"] = "acceptEdits"
    if cfg["default_effort"] not in _VALID_EFFORTS:
        cfg["default_effort"] = "high"
    if cfg["task_effort"] not in _VALID_EFFORTS:
        cfg["task_effort"] = "high"
    cfg["allowed_sender_ids"] = _clean_str_list(cfg.get("allowed_sender_ids"))
    cfg["allowed_sender_names"] = _clean_str_list(cfg.get("allowed_sender_names"))
    cfg["poll_interval_sec"] = _clamp_int(cfg.get("poll_interval_sec"), 4, 2, 120)
    cfg["max_concurrent_tasks"] = _clamp_int(cfg.get("max_concurrent_tasks"), 1, 1, 4)
    cfg["chat_timeout_sec"] = _clamp_int(cfg.get("chat_timeout_sec"), 300, 30, 1800)
    cfg["task_timeout_sec"] = _clamp_int(cfg.get("task_timeout_sec"), 1200, 60, 7200)
    cfg["max_msg_bytes"] = _clamp_int(cfg.get("max_msg_bytes"), 18000, 2000, 19500)
    cfg["rate_limit_per_min"] = _clamp_int(cfg.get("rate_limit_per_min"), 18, 1, 20)
    cfg["context_warn_tokens"] = _clamp_int(cfg.get("context_warn_tokens"), 400000, 0, 5_000_000)
    for fk, default_v in (("cost_warn_usd", 1.0), ("daily_warn_usd", 10.0)):
        try:
            fv = float(cfg.get(fk))
        except Exception:
            fv = default_v
        cfg[fk] = round(max(0.0, min(1000.0, fv)), 4)
    if not cfg["bot_name"]:
        cfg["bot_name"] = "Claude"
    return cfg


def load_config(data_dir: str) -> dict[str, Any]:
    path = config_path(data_dir)
    raw = compat.read_json(path, {})
    return normalize_config(raw if isinstance(raw, dict) else {})


def save_config(data_dir: str, cfg: dict[str, Any]) -> dict[str, Any]:
    norm = normalize_config(cfg)
    compat.atomic_write_json(config_path(data_dir), norm)
    return norm


def merge_config_patch(
    current: dict[str, Any],
    patch: dict[str, Any],
    *,
    preserve_secrets: bool = True,
) -> dict[str, Any]:
    """合并配置补丁：秘密字段留空时默认保留旧值，除非显式传 clear_webhook_url/clear_webhook_secret。"""
    merged = normalize_config(current)
    if not isinstance(patch, dict):
        return merged
    for k in DEFAULT_CONFIG:
        if k not in patch:
            continue
        if preserve_secrets and k in ("webhook_url", "webhook_secret"):
            val = str(patch.get(k) or "").strip()
            if val:
                merged[k] = val
            continue
        if preserve_secrets and k in ("group_id", "group_name"):
            val = str(patch.get(k) or "").strip()
            if val:
                merged[k] = val
            continue
        merged[k] = patch[k]
    if "approval_enabled" in patch and "approval_mode" not in patch:
        merged["approval_mode"] = "high" if patch["approval_enabled"] else "off"
    if patch.get("clear_webhook_url"):
        merged["webhook_url"] = ""
    if patch.get("clear_webhook_secret"):
        merged["webhook_secret"] = ""
    if patch.get("clear_group"):
        merged["group_id"] = ""
        merged["group_name"] = ""
    return normalize_config(merged)


def public_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """返回可安全暴露给前端/API 的脱敏配置。"""
    norm = normalize_config(cfg)
    out = dict(norm)
    raw_url = out.pop("webhook_url", "")
    raw_secret = out.pop("webhook_secret", "")
    out["has_webhook_url"] = bool(raw_url)
    out["webhook_url_masked"] = compat.mask_webhook_url(raw_url)
    out["has_webhook_secret"] = bool(raw_secret)
    out["webhook_secret_masked"] = compat.mask_secret(raw_secret)
    from . import approval  # 延迟导入，避免循环
    out["approval_catalog"] = approval.catalog()
    out["approval_effective"] = approval.effective_enabled(out["approval_mode"], out["approval_rules"])
    return out
