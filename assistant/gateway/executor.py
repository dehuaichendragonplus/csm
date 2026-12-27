"""Claude CLI 执行器（纯标准库，支持多轮 --resume、任务进程跟踪与安全中止）。"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import threading
import time
import uuid
from typing import Any

from . import compat
from .media import image_blocks


READONLY_TOOLS = [
    "Read",
    "Grep",
    "Glob",
    "LS",
    "Bash(git log:*)",
    "Bash(git show:*)",
    "Bash(git status:*)",
    "Bash(git diff:*)",
    "Bash(ls:*)",
    "Bash(find:*)",
    "Bash(grep:*)",
    "Bash(rg:*)",
    "Bash(cat:*)",
    "Bash(head:*)",
    "Bash(tail:*)",
]
DENY_EDIT_TOOLS = ["Edit", "Write", "MultiEdit", "NotebookEdit"]

MISROUTE_HINT = (
    "消息由钉钉网关自动分配到本项目，可能分错。如果某条用户消息（先看完它附带的截图）明显属于另一个项目，"
    "不要在这里处理、也不要去改或查那个项目，在回复里单独写一行「MISROUTE: 项目名」，网关会把那条消息转过去；"
    "正在做的本项目任务照常继续。用户明确要求在这里跨项目操作或对比时除外。"
)
WAIT_HINT = (
    "后台任务约定：如果你结束这一轮只是为了等后台任务（run_in_background 的命令、Monitor、后台子代理等）的结果，"
    "活还没做完、收到完成通知后会继续，就把回复的第一行写成「WAITING: 一句话说明在等什么」。"
    "这种回复只显示在进度窗，不会发给用户，所以最终回复要写全结论，不要假设用户看过中间说明；"
    "等待期间用户追加了消息，照常把答复写在这一行后面，会发给用户。"
    "活已经做完、需要用户确认或操作、或者后台只是留着开发服务器这类常驻进程时，不要写 WAITING，正常回复。"
)
_WAITING_RE = re.compile(r"^[\s*_`>]*WAITING[*_`]*\s*[:：][*_`]*\s*", re.I)


def strip_waiting(text: str) -> tuple[str, bool]:
    """去掉回复开头的 WAITING 标记，返回 (正文, 是否带标记)。"""
    body, n = _WAITING_RE.subn("", text or "", count=1)
    return body.strip(), n > 0


_JSON_BLOCK_RE = re.compile(r"```json\s*(\{[\s\S]*?\})\s*```", re.I)


@dataclasses.dataclass
class ExecutionResult:
    ok: bool
    text: str
    session_id: str = ""
    cost_usd: float | None = None
    tokens: dict[str, int] = dataclasses.field(default_factory=lambda: {"input": 0, "output": 0, "cache_create": 0, "cache_read": 0, "total": 0})
    duration_sec: float = 0.0
    status: str = "done"  # "done" | "need_info" | "cannot" | "error" | "cancelled"
    summary: str = ""
    questions: list[str] = dataclasses.field(default_factory=list)
    changes: list[str] = dataclasses.field(default_factory=list)
    error: str = ""
    consumed: int = 1  # 本次 result 处理了几条用户消息（执行中追加的会被并进当前轮，只回一个 result）
    waiting: bool = False  # 只是停下来等后台任务，活还没做完：consumed 是目前挂着、等最终结论的消息条数
    answers_user: bool = False  # waiting 时用户又发来消息，这一轮是在答复他，要发出去
    auto: bool = False  # 没有对应的用户消息（后台任务完成后自动唤醒的一轮）


def _friendly_error(msg: str) -> str:
    s = (msg or "").strip()
    if any(k in s for k in ("authenticate", "Not logged in", "login", "OAuth")):
        return "本机 claude CLI 未登录，请先在终端运行 `claude` 完成登录后重试。"
    return s[:600]


def extract_tokens(out: dict[str, Any] | None) -> dict[str, int]:
    """从 claude -p --output-format json 提取 Token 用量（优先 usage，回退 modelUsage）。"""
    empty = {"input": 0, "output": 0, "cache_create": 0, "cache_read": 0, "total": 0}
    if not isinstance(out, dict):
        return empty
    u = out.get("usage")
    inp = out_t = cc = cr = 0
    if isinstance(u, dict):
        inp = int(u.get("input_tokens") or 0)
        out_t = int(u.get("output_tokens") or 0)
        cc = int(u.get("cache_creation_input_tokens") or 0)
        cr = int(u.get("cache_read_input_tokens") or 0)
    mu = out.get("modelUsage")
    if (inp + out_t + cc + cr) == 0 and isinstance(mu, dict):
        for v in mu.values():
            if not isinstance(v, dict):
                continue
            inp += int(v.get("inputTokens") or v.get("input_tokens") or 0)
            out_t += int(v.get("outputTokens") or v.get("output_tokens") or 0)
            cc += int(v.get("cacheCreationInputTokens") or v.get("cache_creation_input_tokens") or 0)
            cr += int(v.get("cacheReadInputTokens") or v.get("cache_read_input_tokens") or 0)
    return {
        "input": inp,
        "output": out_t,
        "cache_create": cc,
        "cache_read": cr,
        "total": inp + out_t + cc + cr,
    }


def parse_structured_tail(text: str) -> dict[str, Any]:
    """如果 Claude 在结尾附了 ```json 状态块，提取 status / summary / questions / changes。"""
    matches = list(_JSON_BLOCK_RE.finditer(text or ""))
    if not matches:
        return {}
    try:
        js = json.loads(matches[-1].group(1))
        return js if isinstance(js, dict) else {}
    except ValueError:
        return {}


def build_agent_prompt(user_prompt: str, cwd: str, project: str = "") -> str:
    route_hint = (
        f"本条消息由钉钉网关智能分配到项目「{project}」。如果需求明显不属于这个项目，不要改动任何文件，"
        "回复里单独写一行 `MISROUTE: 项目名`，网关会转过去。\n"
        if project
        else ""
    )
    return (
        f"你是用户的 Claude 工作助手（默认工作目录：{cwd or '未指定'}）。\n"
        f"{route_hint}"
        "请自己判断用户消息的意图，无需用户切换模式：\n"
        "- 如果是提问、讨论、头脑风暴、查资料或解释代码：直接清晰回答，不要擅自改动文件；\n"
        "- 如果是需要处理的工作、改代码、修 bug、排查问题或执行命令：直接在工作目录里动手完成，并简要说明做了什么与验证结果；\n"
        "- 如果信息不足或涉及重要决策：不要瞎猜，直接把需要用户确认的问题列清楚。\n\n"
        f"用户消息：\n{user_prompt.strip()}"
    )


def build_task_prompt(user_prompt: str, cwd: str) -> str:
    return (
        f"你正在通过钉钉网关接收并处理用户的任务。工作目录：{cwd or '（未指定）'}。\n"
        "请直接完成任务；如果信息不足或需要用户确认决策，不要瞎改，把问题写清楚。\n"
        "回复末尾请附一个简短的 ```json 代码块，格式：\n"
        '{"status": "done|need_info|cannot", "summary": "一句话总结", "changes": ["改动点"], "questions": ["待确认问题"]}\n\n'
        f"用户任务：\n{user_prompt.strip()}"
    )


class ClaudeExecutor:
    def __init__(self, claude_bin: str = ""):
        self.claude_bin = (claude_bin or "").strip()
        self._lock = threading.Lock()
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._cancelled: set[str] = set()

    def available(self) -> tuple[bool, str]:
        exe = compat.find_executable(self.claude_bin or "claude")
        if not exe:
            return False, "未检测到本机 claude CLI"
        return True, exe

    def cancel(self, task_id: str) -> bool:
        with self._lock:
            self._cancelled.add(task_id)
            proc = self._procs.get(task_id)
        if proc is None:
            return False
        compat.terminate_process_tree(proc, timeout=5.0)
        return True

    def run(
        self,
        prompt: str,
        *,
        cwd: str = "",
        session_id: str = "",
        model: str = "",
        effort: str = "",
        tool_mode: str = "readonly",  # "none" | "readonly" | "edit"
        permission_mode: str = "acceptEdits",
        timeout_sec: int = 300,
        task_id: str = "",
        extra_args: list[str] | None = None,
        images: list[str] | None = None,
    ) -> ExecutionResult:
        ok, exe_or_err = self.available()
        if not ok:
            return ExecutionResult(ok=False, text="", status="error", error=exe_or_err)

        work_dir = cwd if cwd and os.path.isdir(cwd) else os.getcwd()
        blocks = image_blocks(images or [])
        if blocks:  # 带图只能走 stream-json 输入
            cmd = [exe_or_err, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
            payload = json.dumps(
                {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt}, *blocks]}}, ensure_ascii=False
            ) + "\n"
        else:
            cmd = [exe_or_err, "-p", prompt, "--output-format", "json"]
            payload = None
        if session_id:
            cmd += ["--resume", session_id]
        if model:
            cmd += ["--model", model]
        if effort in ("low", "medium", "high", "xhigh", "max"):
            cmd += ["--effort", effort]
        if tool_mode == "none":
            # 纯文本判定：--tools 只关内置工具，MCP 不关掉会多带几十万 token，还会诱使模型去调工具
            cmd += ["--tools", "", "--strict-mcp-config"]
        elif tool_mode == "edit":
            pm = permission_mode if permission_mode in ("acceptEdits", "auto", "bypassPermissions") else "acceptEdits"
            if pm == "bypassPermissions":
                cmd += ["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"]
            elif pm == "auto":
                cmd += ["--permission-mode", "auto"]
            else:
                cmd += [
                    "--permission-mode",
                    "acceptEdits",
                    "--append-system-prompt",
                    (
                        f"沙盒约束：当前处于「仅当前目录」模式，只允许在工作目录 {work_dir} 内创建、修改或删除文件；"
                        "不要修改、删除或写入该目录之外的任何路径。若任务必须改动目录外的文件，先停下来向用户说明并请求确认。"
                    ),
                ]
        else:
            cmd += ["--allowedTools", *READONLY_TOOLS, "--disallowedTools", *DENY_EDIT_TOOLS]
        if extra_args:
            cmd += list(extra_args)

        started = time.monotonic()
        with self._lock:
            self._cancelled.discard(task_id)
        try:
            proc = subprocess.Popen(
                compat.wrap_cmd(cmd),
                cwd=work_dir,
                env=compat.build_utf8_env(base=compat.clean_child_env()),
                stdin=subprocess.PIPE if payload else subprocess.DEVNULL,  # 不给输入时要关掉，否则 CLI 会先等 3 秒 stdin
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                **compat.popen_kwargs_new_group(),
            )
        except OSError as ex:
            return ExecutionResult(ok=False, text="", status="error", error=f"启动 claude CLI 失败：{ex}")

        if task_id:
            with self._lock:
                self._procs[task_id] = proc
        try:
            stdout, stderr = proc.communicate(input=payload, timeout=max(10, int(timeout_sec)))
        except subprocess.TimeoutExpired:
            compat.terminate_process_tree(proc, timeout=5.0)
            dur = time.monotonic() - started
            return ExecutionResult(
                ok=False,
                text="",
                status="error",
                duration_sec=dur,
                error=f"执行超时（超过 {timeout_sec} 秒）",
            )
        finally:
            if task_id:
                with self._lock:
                    self._procs.pop(task_id, None)

        dur = time.monotonic() - started
        with self._lock:
            was_cancelled = task_id in self._cancelled
            self._cancelled.discard(task_id)
        if was_cancelled:
            return ExecutionResult(ok=False, text="", status="cancelled", duration_sec=dur, error="已按指令中止")

        try:
            if payload:
                stdout = next((ln for ln in reversed((stdout or "").splitlines()) if '"type":"result"' in ln.replace(" ", "")), "")
                if not stdout:
                    raise ValueError("no result")
            out = json.loads(stdout or "{}")
        except ValueError:
            err = _friendly_error(stderr or stdout or "claude CLI 无输出")
            return ExecutionResult(ok=False, text="", status="error", duration_sec=dur, error=err)

        sid = str(out.get("session_id") or session_id or "").strip()
        cost = out.get("total_cost_usd")
        tokens = extract_tokens(out)
        if out.get("is_error"):
            return ExecutionResult(
                ok=False,
                text="",
                session_id=sid,
                cost_usd=cost,
                tokens=tokens,
                duration_sec=dur,
                status="error",
                error=_friendly_error(str(out.get("result") or "")),
            )

        text = str(out.get("result") or "").strip()
        tail = parse_structured_tail(text)
        st = str(tail.get("status") or "done").lower()
        if st not in ("done", "need_info", "cannot"):
            st = "done"
        questions = [str(q).strip() for q in (tail.get("questions") or []) if str(q).strip()]
        changes = [str(c).strip() for c in (tail.get("changes") or []) if str(c).strip()]
        summary = str(tail.get("summary") or "").strip()
        return ExecutionResult(
            ok=True,
            text=text,
            session_id=sid,
            cost_usd=cost,
            tokens=tokens,
            duration_sec=dur,
            status=st,
            summary=summary,
            questions=questions,
            changes=changes,
        )

    def open_session(
        self,
        *,
        cwd: str = "",
        session_id: str = "",
        model: str = "",
        effort: str = "",
        tool_mode: str = "edit",
        permission_mode: str = "acceptEdits",
        on_result=None,
        on_session=None,
        on_activity=None,
        on_progress=None,
        on_exit=None,
        on_turn=None,
        on_background=None,
        system_hint: str = "",
        extra_args: list[str] | None = None,
    ) -> "PersistentClaudeSession":
        ok, exe_or_err = self.available()
        if not ok:
            raise RuntimeError(exe_or_err)
        return PersistentClaudeSession(
            exe=exe_or_err,
            cwd=cwd,
            session_id=session_id,
            model=model,
            effort=effort,
            tool_mode=tool_mode,
            permission_mode=permission_mode,
            on_result=on_result,
            on_session=on_session,
            on_activity=on_activity,
            on_progress=on_progress,
            on_exit=on_exit,
            on_turn=on_turn,
            on_background=on_background,
            system_hint=system_hint,
            extra_args=extra_args,
        )


def _summarize_tool_use(name: str, inp: Any) -> str:
    n = str(name or "").strip() or "Tool"
    d = inp if isinstance(inp, dict) else {}
    target = ""
    if n in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit"):
        fp = str(d.get("file_path") or d.get("path") or "").strip()
        target = os.path.basename(fp) if fp else ""
    elif n == "Bash":
        cmd = " ".join(str(d.get("command") or "").split())
        target = cmd[:46] + ("…" if len(cmd) > 46 else "")
    elif n in ("Grep", "Glob"):
        pat = str(d.get("pattern") or "").strip()
        target = pat[:36]
    elif n == "WebSearch":
        target = str(d.get("query") or "").strip()[:36]
    elif n == "WebFetch":
        target = str(d.get("url") or "").strip()[:40]
    elif d.get("description"):
        target = str(d.get("description")).strip()[:36]
    return f"{n} {target}".strip()


def progress_notes(ev: dict[str, Any]) -> list[str]:
    """取出 Claude 边做边说的节点说明，供进度窗显示；命令、工具输出和子代理里的话都不要。"""
    msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
    blocks = msg.get("content")
    if ev.get("type") != "assistant" or ev.get("parent_tool_use_id") or not isinstance(blocks, list):
        return []
    texts = [strip_waiting(str(b.get("text") or ""))[0] for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
    return [t[:600] for t in texts if t]


def _with_system_hint(cmd: list[str], hint: str) -> None:
    """--append-system-prompt 只认一个：已有就接在后面。"""
    if "--append-system-prompt" in cmd:
        cmd[cmd.index("--append-system-prompt") + 1] += "\n" + hint
    else:
        cmd += ["--append-system-prompt", hint]


def _append_permission_args(
    cmd: list[str],
    *,
    work_dir: str,
    tool_mode: str,
    permission_mode: str,
) -> None:
    if tool_mode == "none":
        cmd += ["--tools", ""]
    elif tool_mode == "edit":
        pm = permission_mode if permission_mode in ("acceptEdits", "auto", "bypassPermissions") else "acceptEdits"
        if pm == "bypassPermissions":
            cmd += ["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"]
        elif pm == "auto":
            cmd += ["--permission-mode", "auto"]
        else:
            cmd += [
                "--permission-mode",
                "acceptEdits",
                "--append-system-prompt",
                (
                    f"沙盒约束：当前处于「仅当前目录」模式，只允许在工作目录 {work_dir} 内创建、修改或删除文件；"
                    "不要修改、删除或写入该目录之外的任何路径。若任务必须改动目录外的文件，先停下来向用户说明并请求确认。"
                ),
            ]
    else:
        cmd += ["--allowedTools", *READONLY_TOOLS, "--disallowedTools", *DENY_EDIT_TOOLS]


class PersistentClaudeSession:
    """长驻 stream-json Claude 会话：支持在当前轮执行中直接向 stdin 实时注入后续消息，无需排队。"""

    def __init__(
        self,
        *,
        exe: str,
        cwd: str = "",
        session_id: str = "",
        model: str = "",
        effort: str = "",
        tool_mode: str = "edit",
        permission_mode: str = "acceptEdits",
        on_result=None,
        on_session=None,
        on_activity=None,
        on_progress=None,
        on_exit=None,
        on_turn=None,
        on_background=None,
        system_hint: str = "",
        extra_args: list[str] | None = None,
    ):
        self.cwd = cwd if cwd and os.path.isdir(cwd) else os.getcwd()
        self.session_id = (session_id or "").strip()
        self.model = (model or "").strip()
        self.effort = (effort or "").strip()
        self.tool_mode = (tool_mode or "edit").strip()
        self.permission_mode = (permission_mode or "acceptEdits").strip()
        self._on_result = on_result
        self._on_session = on_session
        self._on_activity = on_activity
        self._on_progress = on_progress
        self._on_exit = on_exit
        self._on_turn = on_turn  # 开始干活（含后台任务完成后的自动唤醒）
        self._on_background = on_background  # 后台任务清单有变化
        self.resumed_id = self.session_id  # 续接的旧会话：CLI 报的累计费用会接着旧值往上加
        self._write_lock = threading.Lock()
        self._closed = False
        self._stderr_lines: list[str] = []
        self._sent_ids: set[str] = set()  # 已写入 stdin、尚未被吸收的消息
        self._absorbed = 0  # 上一个 result 之后被吸收的条数
        self._held = 0  # 已吸收、但在等后台任务出结论的条数
        self._in_turn = False
        self._background: list[str] = []  # 正在跑的后台任务说明
        self._wake_due = False  # 后台任务已完成、通知还没被当前轮读到 → 本轮结束后会自动再起一轮

        cmd = [
            exe,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--replay-user-messages",  # 消息真正被吸收时回显（带原 uuid），用来数每个 result 处理了几条
        ]
        if self.session_id:
            cmd += ["--resume", self.session_id]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort in ("low", "medium", "high", "xhigh", "max"):
            cmd += ["--effort", self.effort]
        _append_permission_args(
            cmd,
            work_dir=self.cwd,
            tool_mode=self.tool_mode,
            permission_mode=self.permission_mode,
        )
        _with_system_hint(cmd, WAIT_HINT + (f"\n{system_hint}" if system_hint else ""))
        if extra_args:
            cmd += list(extra_args)

        self._proc = subprocess.Popen(
            compat.wrap_cmd(cmd),
            cwd=self.cwd,
            env=compat.build_utf8_env(base=compat.clean_child_env()),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **compat.popen_kwargs_new_group(),
        )
        threading.Thread(target=self._pump_stderr, name="gw-claude-stderr", daemon=True).start()
        threading.Thread(target=self._pump_stdout, name="gw-claude-stdout", daemon=True).start()

    def is_alive(self) -> bool:
        return not self._closed and self._proc.poll() is None

    def matches(self, *, cwd: str, model: str, effort: str, tool_mode: str, permission_mode: str) -> bool:
        work_dir = cwd if cwd and os.path.isdir(cwd) else os.getcwd()
        return (
            self.is_alive()
            and self.cwd == work_dir
            and self.model == (model or "").strip()
            and self.effort == (effort or "").strip()
            and self.tool_mode == (tool_mode or "edit").strip()
            and self.permission_mode == (permission_mode or "acceptEdits").strip()
        )

    def send(self, prompt: str) -> bool:
        if not self.is_alive() or self._proc.stdin is None:
            return False
        mid = str(uuid.uuid4())
        payload = json.dumps(
            {"type": "user", "uuid": mid, "message": {"role": "user", "content": prompt}},
            ensure_ascii=False,
        )
        try:
            with self._write_lock:
                self._sent_ids.add(mid)
                self._proc.stdin.write(payload + "\n")
                self._proc.stdin.flush()
            return True
        except Exception:
            self._sent_ids.discard(mid)
            return False

    def release_held(self) -> None:
        """宿主不再等后台任务、已自行收尾：挂着的消息不再计入下一个 result。"""
        self._held = 0

    def _track_state(self, ev: dict[str, Any]) -> None:
        """跟踪「在干活 / 后台还有什么在跑 / 会不会自动唤醒」。"""
        kind, sub = ev.get("type"), ev.get("subtype")
        if kind == "system" and sub == "background_tasks_changed":
            tasks = ev.get("tasks") if isinstance(ev.get("tasks"), list) else []
            self._background = [str(t.get("description") or t.get("task_type") or "后台任务").strip()[:80] for t in tasks if isinstance(t, dict)]
            if self._on_background:
                self._on_background(list(self._background))
        elif kind == "system" and sub == "task_notification":
            self._wake_due = True
        elif ev.get("parent_tool_use_id"):
            return  # 子代理内部的事件不代表主会话在干活
        elif kind == "assistant" and not self._in_turn:
            self._in_turn = True
            self._wake_due = False
            if self._on_turn:
                self._on_turn()
        elif kind == "user" and self._in_turn:
            self._wake_due = False  # 工具结果返回时，排队的完成通知会一并被读到

    def _settle(self, res: ExecutionResult) -> None:
        """一轮结束：算清处理了几条消息，是真做完了还是在等后台任务。"""
        fresh, self._absorbed = self._absorbed, 0
        res.text, marked = strip_waiting(res.text)
        res.auto = self._held + fresh == 0
        res.waiting = bool(res.ok and marked and (self._background or self._wake_due))
        if res.waiting:
            res.answers_user = self._held > 0 and fresh > 0
            self._held += fresh
            res.consumed = self._held
        else:
            res.consumed, self._held = max(1, self._held + fresh), 0
        self._in_turn = False

    def stop(self) -> None:
        self._closed = True
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
        except Exception:
            pass
        compat.terminate_process_tree(self._proc, timeout=5.0)

    def _pump_stderr(self) -> None:
        if self._proc.stderr is None:
            return
        try:
            for line in self._proc.stderr:
                s = line.strip()
                if s:
                    self._stderr_lines.append(s)
                    if len(self._stderr_lines) > 30:
                        self._stderr_lines.pop(0)
        except Exception:
            pass

    def _pump_stdout(self) -> None:
        if self._proc.stdout is not None:
            try:
                for line in self._proc.stdout:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        ev = json.loads(s)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    sid = str(ev.get("session_id") or "").strip()
                    if sid and sid != self.session_id:
                        self.session_id = sid
                        if self._on_session:
                            self._on_session(sid)
                    self._track_state(ev)
                    # 解析 Claude 中间工具调用步骤，供桌面端实时进度卡片展示
                    if ev.get("type") == "assistant" and self._on_activity:
                        msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                        for blk in (msg_obj.get("content") or []):
                            if isinstance(blk, dict) and blk.get("type") == "tool_use":
                                step = _summarize_tool_use(blk.get("name") or "", blk.get("input"))
                                if step:
                                    self._on_activity(step)
                    if self._on_progress:
                        for note in progress_notes(ev):
                            self._on_progress(note)
                    if ev.get("type") == "user" and ev.get("uuid") in self._sent_ids:
                        self._sent_ids.discard(ev["uuid"])
                        self._absorbed += 1
                    if ev.get("type") != "result":
                        continue
                    dur = float(ev.get("duration_ms") or 0) / 1000.0
                    cost = ev.get("total_cost_usd")
                    tokens = extract_tokens(ev)
                    if ev.get("is_error"):
                        res = ExecutionResult(
                            ok=False,
                            text="",
                            session_id=self.session_id,
                            cost_usd=cost,
                            tokens=tokens,
                            duration_sec=dur,
                            status="error",
                            error=_friendly_error(str(ev.get("result") or "")),
                        )
                    else:
                        text = str(ev.get("result") or "").strip()
                        tail = parse_structured_tail(text)
                        st = str(tail.get("status") or "done").lower()
                        if st not in ("done", "need_info", "cannot"):
                            st = "done"
                        res = ExecutionResult(
                            ok=True,
                            text=text,
                            session_id=self.session_id,
                            cost_usd=cost,
                            tokens=tokens,
                            duration_sec=dur,
                            status=st,
                            summary=str(tail.get("summary") or "").strip(),
                            questions=[str(q).strip() for q in (tail.get("questions") or []) if str(q).strip()],
                            changes=[str(c).strip() for c in (tail.get("changes") or []) if str(c).strip()],
                        )
                    self._settle(res)
                    if self._on_result:
                        self._on_result(res)
            except Exception:
                pass
        code = self._proc.wait()
        was_closed = self._closed
        self._closed = True
        if self._on_exit and not was_closed:
            err_tail = " | ".join(self._stderr_lines[-3:])
            self._on_exit(code, err_tail)
