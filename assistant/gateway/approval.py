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

# 审查规则目录。level：critical=很危险，high=比较危险，normal=日常操作（默认不审，可在设置里单独打开）。
# 同一条命令按目录顺序匹配，所以「强制推送」要排在「普通推送」前面。
LEVELS = {"critical": "很危险", "high": "比较危险", "normal": "日常"}
_LEVEL_RANK = {"normal": 1, "high": 2, "critical": 3}
MODES = {"off": "全部跳过", "critical": "只审很危险", "high": "危险都审"}

RULES: list[dict[str, str]] = [
    # ---- 很危险：不可逆 / 影响线上 / 影响别人 ----
    {"id": "git_force_push", "kind": "bash", "level": "critical", "group": "Git", "label": "强制推送（覆盖远端历史）",
     "pattern": r"\bgit\s+push\b.*(\s--force(-with-lease)?\b|\s-[a-z]*f[a-z]*\b|\s\+[^\s]+)", "example": "git push -f"},
    {"id": "git_push_delete", "kind": "bash", "level": "critical", "group": "Git", "label": "删除远端分支 / 标签",
     "pattern": r"\bgit\s+push\b.*(\s--delete\b|\s-d\b|\s:[^\s]+)", "example": "git push origin --delete feat/x"},
    {"id": "rm_root", "kind": "bash", "level": "critical", "group": "系统", "label": "删除根目录 / 主目录",
     "pattern": r"\brm\s+-[a-z]*r[a-z]*f?\s+(/|~|\$HOME)(\s|$)", "example": "rm -rf ~"},
    {"id": "gh_repo", "kind": "bash", "level": "critical", "group": "GitHub", "label": "删除 / 修改仓库设置",
     "pattern": r"\bgh\s+repo\s+(delete|edit|rename|archive)\b", "example": "gh repo delete"},
    {"id": "store_submit", "kind": "bash", "level": "critical", "group": "发布", "label": "提交应用商店",
     "pattern": r"\bfastlane\b|\bxcrun\s+altool\b|\bdeliver\b\s", "example": "fastlane release"},
    {"id": "k8s", "kind": "bash", "level": "critical", "group": "系统", "label": "修改集群（kubectl / helm）",
     "pattern": r"\bkubectl\s+(apply|delete|scale|rollout|edit|patch)\b|\bhelm\s+(install|upgrade|uninstall|rollback)\b", "example": "kubectl delete pod"},
    {"id": "db_drop", "kind": "bash", "level": "critical", "group": "系统", "label": "删除数据库表 / 库",
     "pattern": r"\b(drop|truncate)\s+(table|database|schema)\b", "example": "DROP TABLE users"},
    {"id": "gm_prod_write", "kind": "mcp", "level": "critical", "group": "GM", "label": "GM 正式服写操作（发邮件、改活动、发热更…）",
     "pattern": r"^mcp__gm-prod__apply_", "example": "mcp__gm-prod__apply_send_mail"},
    {"id": "jira_delete", "kind": "mcp", "level": "critical", "group": "Jira", "label": "删除 Jira 工单",
     "pattern": r"^mcp__jira__jira_delete_issue", "example": "jira_delete_issue"},
    # ---- 比较危险：会丢本地改动 / 对外发布 / 触发共享流水线 ----
    {"id": "git_reset_hard", "kind": "bash", "level": "high", "group": "Git", "label": "强制重置工作区（丢本地改动）",
     "pattern": r"\bgit\s+reset\s+--hard\b", "example": "git reset --hard"},
    {"id": "git_clean", "kind": "bash", "level": "high", "group": "Git", "label": "删除未跟踪文件",
     "pattern": r"\bgit\s+clean\s+-[a-z]*f", "example": "git clean -fd"},
    {"id": "git_discard_all", "kind": "bash", "level": "high", "group": "Git", "label": "丢弃全部本地改动",
     "pattern": r"\bgit\s+(checkout|restore)\s+(--\s+)?\.(\s|$)", "example": "git checkout ."},
    {"id": "git_branch_delete", "kind": "bash", "level": "high", "group": "Git", "label": "强制删除本地分支",
     "pattern": r"\bgit\s+branch\s+-D\b", "example": "git branch -D feat/x"},
    {"id": "gh_release", "kind": "bash", "level": "high", "group": "GitHub", "label": "GitHub 发版（创建 / 修改 / 删除 Release）",
     "pattern": r"\bgh\s+release\s+(create|upload|edit|delete)\b", "example": "gh release create v1.2"},
    {"id": "gh_pr_merge", "kind": "bash", "level": "high", "group": "GitHub", "label": "合并 / 关闭 PR",
     "pattern": r"\bgh\s+pr\s+(merge|close)\b", "example": "gh pr merge 12"},
    {"id": "pkg_publish", "kind": "bash", "level": "high", "group": "发布", "label": "发布 npm / PyPI 包",
     "pattern": r"\bnpm\s+publish\b|\bpip\s+upload\b|\btwine\s+upload\b", "example": "npm publish"},
    {"id": "curl_delete", "kind": "bash", "level": "high", "group": "系统", "label": "调用删除 / 覆盖接口（curl DELETE / PUT）",
     "pattern": r"\bcurl\b[^|]*\s-X\s*(DELETE|PUT)\b", "example": "curl -X DELETE ..."},
    {"id": "jenkins_write", "kind": "mcp", "level": "high", "group": "Jenkins", "label": "Jenkins 写操作（触发 / 停止构建、改任务）",
     "pattern": r"^mcp__jenkins__jenkins_(trigger_build|stop_build|delete_|update_job_config|safe_restart|quiet_down|create_job|copy_job|rename_job|disable_job|enable_job|replay_build|toggle_node_offline)", "example": "jenkins_trigger_build"},
    # ---- 日常：默认不审 ----
    {"id": "git_push", "kind": "bash", "level": "normal", "group": "Git", "label": "普通推送（非强制）",
     "pattern": r"\bgit\s+push\b", "example": "git push"},
    {"id": "git_tag_delete", "kind": "bash", "level": "normal", "group": "Git", "label": "删除本地标签",
     "pattern": r"\bgit\s+tag\s+-d\b", "example": "git tag -d v1.0"},
    {"id": "jira_transition", "kind": "mcp", "level": "normal", "group": "Jira", "label": "Jira 流转状态 / 批量建单",
     "pattern": r"^mcp__jira__jira_(transition_issue|batch_create)", "example": "jira_transition_issue"},
]
_RULES_BY_ID = {r["id"]: r for r in RULES}


def default_enabled(mode: str = "high") -> list[str]:
    """某个总档位下默认启用的规则编号。"""
    th = _LEVEL_RANK.get(mode)
    if not th:
        return []
    return [r["id"] for r in RULES if _LEVEL_RANK[r["level"]] >= th]


def effective_enabled(mode: str, overrides: dict[str, Any] | None = None) -> list[str]:
    """总档位 + 单条开关 → 实际启用的规则编号。「全部跳过」时一律为空。"""
    if mode not in MODES or mode == "off":
        return []
    on = set(default_enabled(mode))
    for rid, val in (overrides or {}).items():
        if rid in _RULES_BY_ID:
            (on.add if val else on.discard)(rid)
    return [r["id"] for r in RULES if r["id"] in on]


def catalog() -> dict[str, Any]:
    """给设置页用的规则目录（不含正则以外的内部信息）。"""
    return {
        "modes": [{"id": k, "label": v} for k, v in MODES.items()],
        "levels": LEVELS,
        "rules": [{k: r[k] for k in ("id", "kind", "level", "group", "label", "example")} for r in RULES],
        "defaults": {m: default_enabled(m) for m in MODES},
    }


def classify(tool_name: str, tool_input: Any, extra_bash: list[str] | None = None, enabled: list[str] | None = None) -> str:
    """命中启用的审查规则时返回原因，否则返回空字符串。enabled=None 时用默认档位（危险都审）。"""
    name = str(tool_name or "")
    inp = tool_input if isinstance(tool_input, dict) else {}
    on = set(default_enabled("high") if enabled is None else enabled)
    kind = "bash" if name == "Bash" else "mcp"
    target = " ".join(str(inp.get("command") or "").split()) if kind == "bash" else name
    for r in RULES:
        if r["kind"] != kind:
            continue
        if re.search(r["pattern"], target, re.I if kind == "bash" else 0):
            # 命中更具体但未启用的规则（例如关掉了强制推送）时继续看后面的通用规则
            if r["id"] in on:
                return r["label"]
    if kind == "bash":
        for pat in extra_bash or []:
            try:
                if re.search(pat, target, re.I):
                    return f"命中自定义规则 {pat}"
            except re.error:
                continue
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
    enabled: list[str] | None = None
    try:
        with open(os.path.join(d, "rules.json"), encoding="utf-8") as f:
            js = json.load(f) or {}
        extra = [str(x) for x in js.get("extra_bash") or []]
        if isinstance(js.get("enabled"), list):
            enabled = [str(x) for x in js["enabled"]]
    except Exception:
        pass
    why = classify(name, inp, extra, enabled)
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
