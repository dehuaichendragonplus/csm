"""消息指令解析、引用标签提取与回复文案模板。"""
from __future__ import annotations

import dataclasses
import re
from typing import Any


REF_TAG_RE = re.compile(r"#?(gw-[a-z0-9]{4,8})\b", re.I)

COMMAND_ALIASES = {
    "help": "help",
    "h": "help",
    "status": "status",
    "st": "status",
    "new": "new",
    "reset": "new",
    "clear": "clear",
    "cwd": "cwd",
    "cd": "cwd",
    "model": "model",
    "effort": "effort",
    "tasks": "tasks",
    "ls": "tasks",
    "stop": "stop",
    "cancel": "stop",
    "task": "task",
    "do": "task",
    "run": "task",
}

# 识别像 /compact、/init、/review、/plugin:skill 这类 Claude CLI 命令（排除 /Volumes/Work/... 等路径）
CLAUDE_SLASH_RE = re.compile(r"^/[A-Za-z][A-Za-z0-9_:-]*(?:\s|$)")


@dataclasses.dataclass
class ParsedCommand:
    name: str  # help/status/new/cwd/model/tasks/stop/task
    arg: str = ""


def strip_prefix(text: str, prefix: str) -> tuple[bool, str]:
    """如配置了 require_prefix，则要求消息以前缀开头并返回去掉前缀后的正文。"""
    raw = (text or "").strip()
    pf = (prefix or "").strip()
    if not pf:
        return True, raw
    if not raw.startswith(pf):
        return False, raw
    return True, raw[len(pf) :].strip()


def parse_command(text: str) -> ParsedCommand | None:
    s = (text or "").strip()
    if not s.startswith("/"):
        return None
    parts = s[1:].split(None, 1)
    if not parts:
        return None
    cmd = parts[0].lower().split("@", 1)[0]
    canonical = COMMAND_ALIASES.get(cmd)
    if not canonical:
        return None
    arg = parts[1].strip() if len(parts) > 1 else ""
    return ParsedCommand(name=canonical, arg=arg)


def is_claude_slash_command(text: str) -> bool:
    """判断是否为透传给 Claude CLI 的斜杠命令（不匹配 /a/b/c 这类文件路径）。"""
    s = (text or "").strip()
    return bool(CLAUDE_SLASH_RE.match(s))


def extract_ref_tag(text: str) -> str:
    m = REF_TAG_RE.search(text or "")
    return m.group(1).lower() if m else ""


def format_help(cfg: dict[str, Any]) -> str:
    prefix = cfg.get("require_prefix") or ""
    pf_hint = f"\n- 当前触发前缀：`{prefix}`" if prefix else ""
    return (
        "### Claude 网关说明\n\n"
        "- 直接发消息即可：Claude 会自动判断是讨论咨询还是动手执行任务（支持多轮上下文）\n"
        "- 引用或带 `#gw-xxxx` 回复：继续讨论或追改对应内容\n"
        "- `/clear`：清空会话上下文与本地聊天记录，重新开始\n"
        "- `/new`（`/reset`）：开启新会话（保留历史记录）\n"
        "- `/model [模型名]`：查看或切换模型（如 `sonnet` / `opus` / `haiku`）\n"
        "- `/effort [级别]`：查看或切换思考深度（`low` / `medium` / `high` / `xhigh` / `max`）\n"
        "- `/cwd [目录]`：查看或切换工作目录\n"
        "- `/status`：查看当前状态、模型、思考度与目录\n"
        "- `/stop`：中止当前正在执行的任务\n"
        "- **其他任意 `/命令`**（如 `/compact`、`/init`、`/review`、自定义 Skill/Command）：会**原样透传给 Claude CLI 执行**"
        f"{pf_hint}"
    )


def format_status(
    *,
    running: bool,
    cfg: dict[str, Any],
    active_session: dict[str, Any] | None,
    tasks: list[dict[str, Any]],
    last_error: str = "",
    usage: dict[str, Any] | None = None,
) -> str:
    run_tasks = [t for t in tasks if t.get("status") == "running"]
    sess_desc = (
        f"`{active_session['session_id'][:8]}…`（{active_session.get('turns', 1)} 轮）"
        if active_session and active_session.get("session_id")
        else "无（下条消息将开启新会话）"
    )
    pm_labels = {
        "acceptEdits": "沙盒(仅当前目录)",
        "auto": "自动模式",
        "bypassPermissions": "跳过所有权限",
    }
    pm_text = pm_labels.get(str(cfg.get("permission_mode") or "acceptEdits"), str(cfg.get("permission_mode") or "acceptEdits"))
    lines = [
        "### Claude 网关状态",
        "",
        f"- 运行状态：{'🟢 运行中' if running else '⚪ 已停止'}",
        f"- 绑定群：`{cfg.get('group_name') or cfg.get('group_id') or '未设置'}`",
        f"- 发送方式：`{cfg.get('sender_mode')}`",
        f"- 工作目录：`{cfg.get('default_cwd') or '当前进程目录'}`",
        f"- 模型：`{cfg.get('default_model') or '默认'}` · 思考度：`{cfg.get('default_effort') or '默认'}` · 权限：`{pm_text}`",
        f"- 当前会话：{sess_desc}",
        f"- 运行中任务：{len(run_tasks)} 个",
    ]
    if run_tasks:
        for t in run_tasks:
            lines.append(f"  - `#{t['id']}` {t.get('title', '')[:40]}")
    if usage:
        td = usage.get("today") or {}
        tot = usage.get("total") or {}
        lines.append(
            f"- 今日用量：{int(td.get('total') or 0):,} tok · ${float(td.get('cost_usd') or 0):.4f}（{int(td.get('calls') or 0)} 次）"
        )
        lines.append(
            f"- 累计用量：{int(tot.get('total') or 0):,} tok · ${float(tot.get('cost_usd') or 0):.4f}（{int(tot.get('calls') or 0)} 次）"
        )
    if last_error:
        lines.append(f"- 最近异常：{last_error[:200]}")
    return "\n".join(lines)


def format_tasks(tasks: list[dict[str, Any]]) -> str:
    if not tasks:
        return "暂无网关任务记录。"
    icons = {
        "running": "⏳",
        "done": "✅",
        "need_info": "❓",
        "cannot": "⚠️",
        "error": "❌",
        "cancelled": "🛑",
    }
    lines = ["### 最近任务", ""]
    for t in tasks[:10]:
        icon = icons.get(str(t.get("status") or ""), "•")
        title = (t.get("title") or "").replace("\n", " ")[:48]
        lines.append(f"- {icon} `#{t['id']}` **{t.get('status')}** · {title}")
    lines.append("\n带 `#gw-xxxx` 回复可继续讨论或追改。")
    return "\n".join(lines)
