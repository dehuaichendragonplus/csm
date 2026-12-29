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
    "project": "project",
    "proj": "project",
    "p": "project",
    "switch": "project",
    "projects": "projects",
    "ps": "projects",
    "to": "to",
    "mv": "to",
    "approve": "approve",
    "allow": "approve",
    "deny": "deny",
    "reject": "deny",
    "restart": "restart",
    "stats": "stats",
    "schedule": "schedule",
    "cron": "schedule",
    "every": "schedule",
    "digest": "digest",
    "queue": "queue",
    "q": "queue",
    "resume": "resume",
    "term": "resume",
}

# 自然语言的切换 / 改派（仅整句匹配，避免误伤正常需求）
SWITCH_RE = re.compile(r"^\s*(?:切换|切到|切去|进入|打开|去)(?:到|去)?\s*(?P<name>[^，,。]{2,30}?)\s*(?:项目|工程|仓库|目录)?\s*$")
REASSIGN_RE = re.compile(
    r"^\s*(?:改派|转派|转给|转到|派给|交给|改到|这(?:个|条)?(?:是|应该是|属于))\s*(?:到|给)?\s*(?P<name>[^，,。]{2,30}?)\s*(?:的|项目|那边)?\s*[。.!！]?\s*$"
)
# 「上面的截图是 FindTM2 的任务」「刚才那条是 x11 的」：指着前面的消息说归属
REASSIGN_REF_RE = re.compile(
    r"^\s*(?:(?:上面|上边|上一条|刚才|刚刚|前面|这|那)(?:的|这|那|个|条|张|些|几|两)*(?:截图|图片|图|消息|任务|需求|单子)?\s*都?(?:应该是|是|属于)\s*)+"
    r"(?P<name>[^，,。是]{2,30}?)\s*(?:的|项目|那边)+(?:截图|任务|需求|问题|消息|单子)?\s*[。.!！]?\s*$"
)
CHOICE_RE = re.compile(r"^\s*(?P<n>[0-9])\s*[号个]?\s*$")

# 识别像 /compact、/init、/review、/plugin:skill 这类 Claude CLI 命令（排除 /Volumes/Work/... 等路径）
CLAUDE_SLASH_RE = re.compile(r"^/[A-Za-z][A-Za-z0-9_:-]*(?:\s|$)")


@dataclasses.dataclass
class ParsedCommand:
    name: str  # help/status/new/cwd/model/tasks/stop/task/project/projects/to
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


def strip_bot_mention(text: str, bot_name: str) -> str:
    """去掉开头的「@机器人」。在群里点按钮，钉钉发出来的话会自动带上它，不去掉「允许 / 选项 / 数字」都认不出来
    （2026-12-28 点了「允许」却按超时拒绝）。"""
    name = (bot_name or "").strip()
    return re.sub(rf"^(?:\s*@{re.escape(name)}(?=\s|$))+\s*", "", text or "") if name else text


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


def match_switch(text: str) -> str:
    m = SWITCH_RE.match(text or "")
    return m.group("name") if m else ""


def match_reassign(text: str) -> str:
    m = REASSIGN_REF_RE.match(text or "") or REASSIGN_RE.match(text or "")
    return m.group("name") if m else ""


def match_choice(text: str) -> int | None:
    m = CHOICE_RE.match(text or "")
    return int(m.group("n")) if m else None


def format_help(cfg: dict[str, Any]) -> str:
    prefix = cfg.get("require_prefix") or ""
    pf_hint = f"\n- 当前触发前缀：`{prefix}`" if prefix else ""
    smart = ""
    if cfg.get("smart_routing", True):
        smart = (
            "\n**智能项目分配（多项目并行）**\n"
            "- 直接说需求或发语音，网关会自动判断归属项目（提到项目名/别名/简称如 `x11`、Jira 单号、路径最准），各项目独立会话并行\n"
            "- 判断不准时会问你，回复数字即可；通用问题（天气等）走通用助手\n"
            "- 引用某条回复继续说：自动回到那条回复所在的项目\n"
            "- `/project <项目>`（或说「切换到 x11」）：固定当前项目；`/project off` 取消固定\n"
            "- `/projects`：查看可分配项目与各项目会话状态\n"
            "- `/to <项目>`（或引用后说「改派 cooking3」）：把派错的消息改派到别的项目，网关会记住这次纠正\n"
            "- `/stop <项目>`：只停某个项目；`/new <项目>`：只重开某个项目的会话\n"
            "- 一句话点名多个项目要分别做（如「x11 和 cooking3 都加上埋点」）：自动拆成子任务并行，最后汇总\n"
            "- 项目正在忙时：纠正 / 补充实时并入当前任务；新需求自动排队（`/queue` 查看，回「插队」立即发）\n"
            "- `/stats`：分诊统计（追问率、改派率）\n"
        )
    return (
        "### Claude 网关说明\n\n"
        "- 直接发消息即可：Claude 会自动判断是讨论咨询还是动手执行任务（支持多轮上下文）\n"
        "- 引用或带 `#gw-xxxx` 回复：继续讨论或追改对应内容\n"
        "- `/clear`：清空会话上下文与本地聊天记录，重新开始\n"
        "- `/new`（`/reset`）：开启新会话（保留历史记录）\n"
        "- `/model [模型名]`：查看或切换模型（如 `sonnet` / `opus` / `fable` / `haiku`）\n"
        "- `/effort [级别]`：查看或切换思考深度（`low` / `medium` / `high` / `xhigh` / `max`）\n"
        "- `/cwd [目录]`：查看或切换工作目录\n"
        "- `/status`：查看当前状态、模型、思考度与目录\n"
        "- `/stop`：中止当前正在执行的任务\n"
        "- 高风险操作（推送、发版、Jenkins / GM 正式服写操作…）会先发审批，回「允许 / 拒绝」；`全部允许` 一次放行\n"
        "- `/restart`：build 并重启 CSM（`/restart nobuild` 只重启），进行中的任务重启后自动续接\n"
        "- 定时任务：直接说「每天 10 点 x11 看下昨晚 Jenkins 构建」；`/schedule` 查看 / 删除；`/digest on 9:30` 每日简报，`/digest` 立即看\n"
        "- `/resume <项目>`：给出在电脑终端接着同一会话聊的命令\n"
        "- 回复太长时钉钉里只发结论，完整内容存成钉钉文档；Claude 可以把截图 / 文件直接发到群\n"
        "- 带 `[来源消息 xxx]` 的需求（控制台「交给智能会话」）做完会自动引用原消息回复提需求的人\n"
        "- **其他任意 `/命令`**（如 `/compact`、`/init`、`/review`、自定义 Skill/Command）：会**原样透传给 Claude CLI 执行**"
        f"{pf_hint}\n{smart}"
    )


def format_projects(
    projects: list[Any],
    sessions: list[dict[str, Any]],
    live: list[dict[str, Any]],
    pinned: str = "",
) -> str:
    """项目看板：可分配项目 + 各项目会话 / 运行状态。"""
    live_by = {x.get("cwd"): x for x in live}
    sess_by = {x.get("cwd"): x for x in sessions}
    lines = ["### 项目看板", ""]
    if pinned:
        lines.append(f"📌 当前固定项目：**{pinned}**（`/project off` 取消）\n")
    active = [p for p in projects if p.path in live_by or p.path in sess_by]
    if active:
        lines.append("**有会话的项目**")
        for p in active:
            lv = live_by.get(p.path) or {}
            ss = sess_by.get(p.path) or {}
            if lv.get("in_flight"):
                st = f"⏳ 处理中（{lv['in_flight']} 条）" + (f" · {str(lv.get('stage') or '')[:30]}" if lv.get("stage") else "")
            elif lv.get("alive"):
                st = "🟢 空闲（进程常驻）"
            else:
                st = "💤 已回收（可续接）"
            turns = ss.get("turns")
            lines.append(f"- **{p.name}** · {st}" + (f" · {turns} 轮" if turns else ""))
        lines.append("")
    lines.append("**可分配项目**（名称 / 别名）")
    for p in projects:
        alias = "、".join(p.aliases[:3])
        lines.append(f"- {p.name}" + (f"（{alias}）" if alias else "") + ("" if p.source != "scan" else " · 自动发现"))
    return "\n".join(lines)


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
