"""高风险操作的钉钉审批（Claude PreToolUse hook + 文件交换）。

- 网关启动的每个 Claude 会话都带 `--settings <approval/settings.json>`，其中 PreToolUse hook 指向本文件；
- hook 拿到工具调用后先判断风险：普通操作直接放行（不输出任何东西，走原有权限流程）；
  命中高风险规则（推送、强制重置、发版、Jenkins / GM 写操作……）时写一个审批请求文件，阻塞等待决定文件；
- 网关轮询请求目录，把审批推到钉钉，用户回「允许 / 拒绝」后写决定文件；超时一律拒绝。

本文件既是 hook 脚本（`python approval.py hook <目录> <超时秒>`，只用标准库），也被网关 import。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
import time
from typing import Any

# Bash 命令里的高风险模式（对外发布、不可逆、影响共享环境）
RISKY_BASH: list[tuple[str, str]] = [
    (r"\bgit\s+push\b", "推送代码到远端"),
    (r"\bgit\s+reset\s+--hard\b", "强制重置工作区"),
    (r"\bgit\s+clean\s+-[a-z]*f", "删除未跟踪文件"),
    (r"\bgit\s+(checkout|restore)\s+(--\s+)?\.(\s|$)", "丢弃全部本地改动"),
    (r"\bgit\s+branch\s+-D\b", "强制删除分支"),
    (r"\bgit\s+tag\s+-d\b|\bgit\s+push\s+.*--delete\b", "删除标签 / 远端分支"),
    (r"\brm\s+-[a-z]*r[a-z]*f?\s+(/|~|\$HOME)(\s|$)", "删除根目录 / 主目录"),
    (r"\bgh\s+release\s+(create|upload|edit|delete)\b", "GitHub 发版"),
    (r"\bgh\s+pr\s+(merge|close)\b", "合并 / 关闭 PR"),
    (r"\bgh\s+repo\s+(delete|edit)\b", "修改 / 删除仓库"),
    (r"\bnpm\s+publish\b|\bpip\s+upload\b|\btwine\s+upload\b", "发布包"),
    (r"\bfastlane\b|\bxcrun\s+altool\b|\bdeliver\b\s", "提交商店"),
    (r"\bkubectl\s+(apply|delete|scale|rollout)\b|\bhelm\s+(install|upgrade|uninstall)\b", "修改集群"),
    (r"\b(drop|truncate)\s+(table|database)\b", "删除数据库表"),
    (r"\bcurl\b[^|]*\s-X\s*(DELETE|PUT)\b", "调用删除 / 覆盖接口"),
]

# MCP 工具名里的高风险模式（GM 正式服写操作、Jenkins 构建、Jira 改状态等）
RISKY_MCP: list[tuple[str, str]] = [
    (r"^mcp__gm-prod__apply_", "GM 正式服写操作"),
    (r"^mcp__jenkins__jenkins_(trigger_build|stop_build|delete_|update_job_config|safe_restart|quiet_down|create_job|copy_job|rename_job|disable_job|enable_job|replay_build|toggle_node_offline)", "Jenkins 写操作"),
    (r"^mcp__jira__jira_(delete_issue|transition_issue|batch_create)", "Jira 改状态 / 删除"),
]


def classify(tool_name: str, tool_input: Any, extra_bash: list[str] | None = None) -> str:
    """命中高风险规则时返回原因，否则返回空字符串。"""
    name = str(tool_name or "")
    inp = tool_input if isinstance(tool_input, dict) else {}
    if name == "Bash":
        cmd = " ".join(str(inp.get("command") or "").split())
        for pat, why in RISKY_BASH:
            if re.search(pat, cmd, re.I):
                return why
        for pat in extra_bash or []:
            try:
                if re.search(pat, cmd, re.I):
                    return f"命中自定义规则 {pat}"
            except re.error:
                continue
        return ""
    for pat, why in RISKY_MCP:
        if re.search(pat, name):
            return why
    return ""


def describe(tool_name: str, tool_input: Any) -> str:
    inp = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Bash":
        return str(inp.get("command") or "")[:600]
    try:
        return f"{tool_name} {json.dumps(inp, ensure_ascii=False)[:500]}"
    except Exception:
        return str(tool_name)


# ---------- 文件协议 ----------
def req_path(d: str, rid: str) -> str:
    return os.path.join(d, f"req-{rid}.json")


def dec_path(d: str, rid: str) -> str:
    return os.path.join(d, f"dec-{rid}.json")


def _atomic_write(path: str, data: dict[str, Any]) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def list_requests(d: str) -> list[dict[str, Any]]:
    out = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for n in names:
        if not (n.startswith("req-") and n.endswith(".json")):
            continue
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                js = json.load(f)
            if isinstance(js, dict) and js.get("id"):
                out.append(js)
        except Exception:
            continue
    return out


def decide(d: str, rid: str, allow: bool, reason: str = "") -> bool:
    if not os.path.isfile(req_path(d, rid)):
        return False
    _atomic_write(dec_path(d, rid), {"id": rid, "allow": bool(allow), "reason": reason, "ts": time.time()})
    return True


def cleanup(d: str, rid: str) -> None:
    for p in (req_path(d, rid), dec_path(d, rid)):
        try:
            os.remove(p)
        except OSError:
            pass


def write_settings(data_dir: str, timeout_sec: int, python_exe: str = "") -> tuple[str, str]:
    """生成 Claude `--settings` 文件，返回 (settings 路径, 审批目录)。"""
    d = os.path.join(data_dir, "approval")
    os.makedirs(d, exist_ok=True)
    exe = python_exe or sys.executable or "python3"
    hook = os.path.abspath(__file__)
    cmd = f'"{exe}" "{hook}" hook "{d}" {int(timeout_sec)}'
    settings = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash|mcp__.*",
                    "hooks": [{"type": "command", "command": cmd, "timeout": int(timeout_sec) + 30}],
                }
            ]
        }
    }
    path = os.path.join(d, "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            if json.load(f) == settings:
                return path, d
    except Exception:
        pass
    _atomic_write(path, settings)
    return path, d


# ---------- hook 入口 ----------
def _emit(decision: str, reason: str) -> None:
    sys.stdout.write(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": decision,
                    "permissionDecisionReason": reason,
                }
            },
            ensure_ascii=False,
        )
    )
    sys.stdout.flush()


def run_hook(d: str, timeout_sec: int, stdin_text: str, poll: float = 1.0) -> int:
    try:
        payload = json.loads(stdin_text or "{}")
    except ValueError:
        return 0
    name = str(payload.get("tool_name") or "")
    inp = payload.get("tool_input")
    extra: list[str] = []
    try:
        with open(os.path.join(d, "rules.json"), encoding="utf-8") as f:
            extra = [str(x) for x in (json.load(f) or {}).get("extra_bash") or []]
    except Exception:
        pass
    why = classify(name, inp, extra)
    if not why:
        return 0  # 普通操作：不干预
    if os.path.isfile(os.path.join(d, "disabled")):
        return 0
    rid = "ap-" + secrets.token_hex(3)
    os.makedirs(d, exist_ok=True)
    _atomic_write(
        req_path(d, rid),
        {
            "id": rid,
            "ts": time.time(),
            "tool": name,
            "detail": describe(name, inp),
            "reason": why,
            "cwd": str(payload.get("cwd") or os.getcwd()),
            "session_id": str(payload.get("session_id") or ""),
        },
    )
    end = time.time() + max(1, timeout_sec)
    try:
        while time.time() < end:
            p = dec_path(d, rid)
            if os.path.isfile(p):
                try:
                    with open(p, encoding="utf-8") as f:
                        dec = json.load(f)
                except Exception:
                    time.sleep(poll)
                    continue
                if dec.get("allow"):
                    _emit("allow", f"用户已在钉钉批准：{why}")
                else:
                    _emit("deny", f"用户在钉钉拒绝了这个操作（{why}）{('：' + dec['reason']) if dec.get('reason') else ''}。不要换个方式绕过，向用户说明后停下。")
                return 0
            time.sleep(poll)
        _emit("deny", f"钉钉审批超时（{why}），操作未执行。请向用户说明需要审批后再继续。")
        return 0
    finally:
        cleanup(d, rid)


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "hook":
        sys.exit(run_hook(sys.argv[2], int(sys.argv[3] or 600), sys.stdin.read()))
    sys.exit(0)
