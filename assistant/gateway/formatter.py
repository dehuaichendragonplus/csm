"""Markdown 分片（保护代码块、安全关键词补齐）与滑动窗口限流。"""
from __future__ import annotations

import collections
import threading
import time
from typing import Callable


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def ensure_keyword(text: str, keyword: str) -> str:
    kw = (keyword or "").strip()
    if not kw or kw in (text or ""):
        return text
    return f"[{kw}] {text}" if text else kw


def _split_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _is_table_sep(line: str) -> bool:
    cells = _split_table_row(line)
    if not cells:
        return False
    return all(bool(c) and all(ch in "-: " for ch in c) and "-" in c for c in cells)


def tables_to_lists(markdown: str) -> str:
    """将 GFM 管道表格转为移动端友好的要点列表（跳过代码块），避免钉钉手机端折叠表格。"""
    src = markdown or ""
    if "|" not in src:
        return src
    lines = src.splitlines()
    out: list[str] = []
    in_fence = False
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            out.append(line)
            i += 1
            continue
        if (
            not in_fence
            and "|" in line
            and i + 1 < n
            and "|" in lines[i + 1]
            and _is_table_sep(lines[i + 1])
        ):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i] and lines[i].strip() and not lines[i].lstrip().startswith("```"):
                rows.append(_split_table_row(lines[i]))
                i += 1
            if out and out[-1].strip():
                out.append("")
            for row in rows:
                non_empty = [
                    (headers[idx] if idx < len(headers) else f"列{idx + 1}", val)
                    for idx, val in enumerate(row)
                    if val and val not in ("-", "—")
                ]
                if not non_empty:
                    continue
                first_h, first_v = non_empty[0]
                if len(non_empty) == 1:
                    out.append(f"- {first_v}")
                    continue
                out.append(f"**{first_v}**" if first_h else f"- {first_v}")
                for h, v in non_empty[1:]:
                    out.append(f"- {h}：{v}" if h else f"- {v}")
                out.append("")
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def split_markdown(text: str, *, max_bytes: int = 18000, keyword: str = "") -> list[str]:
    """将长 Markdown 按行安全分片，跨片自动闭合/重开代码块，并保证每片包含安全关键词。"""
    body = (text or "").strip()
    if not body:
        return []
    kw = (keyword or "").strip()
    budget = max(256, int(max_bytes) - (_utf8_len(f"[{kw}] ") if kw else 0) - 64)

    if _utf8_len(body) <= budget:
        return [ensure_keyword(body, kw)]

    lines = body.splitlines(keepends=True)
    chunks: list[str] = []
    cur: list[str] = []
    cur_bytes = 0
    open_fence: str | None = None  # 例如 "```python" 或 "```"

    def flush(closing_fence: bool) -> None:
        nonlocal cur, cur_bytes
        if not cur:
            return
        piece = "".join(cur).rstrip("\n")
        if closing_fence and open_fence is not None:
            piece += "\n```"
        if piece.strip():
            chunks.append(ensure_keyword(piece, kw))
        cur = []
        cur_bytes = 0

    for line in lines:
        line_bytes = _utf8_len(line)
        # 单行超长：按字符切片（不破坏 UTF-8）
        if line_bytes > budget:
            if cur:
                flush(closing_fence=open_fence is not None)
                if open_fence is not None:
                    reopen = open_fence + "\n"
                    cur.append(reopen)
                    cur_bytes += _utf8_len(reopen)
            buf = ""
            buf_b = 0
            for ch in line:
                cb = _utf8_len(ch)
                if buf and buf_b + cb > budget - 32:
                    chunks.append(ensure_keyword(buf, kw))
                    buf = ch
                    buf_b = cb
                else:
                    buf += ch
                    buf_b += cb
            if buf:
                cur.append(buf)
                cur_bytes = _utf8_len("".join(cur))
            continue

        if cur and cur_bytes + line_bytes > budget:
            flush(closing_fence=open_fence is not None)
            if open_fence is not None:
                reopen = open_fence + "\n"
                cur.append(reopen)
                cur_bytes += _utf8_len(reopen)

        cur.append(line)
        cur_bytes += line_bytes

        stripped = line.lstrip()
        if stripped.startswith("```"):
            if open_fence is None:
                open_fence = stripped.strip()
            else:
                open_fence = None

    flush(closing_fence=False)
    if len(chunks) > 1:
        total = len(chunks)
        out = []
        for idx, ch in enumerate(chunks, 1):
            header = f"*({idx}/{total})*\n\n"
            out.append(ensure_keyword(header + ch, kw) if kw and kw not in ch else (header + ch))
        return out
    return chunks


class RateLimiter:
    """线程安全的滑动窗口限流器（钉钉自定义机器人上限 20 条/分钟）。"""

    def __init__(
        self,
        max_per_min: int = 18,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.max_per_min = max(1, int(max_per_min))
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._timestamps: collections.deque[float] = collections.deque()

    def acquire(self) -> None:
        while True:
            wait = 0.0
            with self._lock:
                now = self._clock()
                while self._timestamps and now - self._timestamps[0] >= 60.0:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.max_per_min:
                    self._timestamps.append(now)
                    return
                wait = max(0.05, 60.0 - (now - self._timestamps[0]))
            self._sleep(wait)
