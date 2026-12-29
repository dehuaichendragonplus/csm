"""决策推送：任务需要用户拍板时，把问题和选项发到网关群并 @ 用户，点按钮或回一句话就算答复。

每个决策一个文件 <数据目录>/decision/<编号>.json。写的人是分开的：
- triage.py decide ask 建文件；网关发出去后写 sent，用户答复后写 answer
- 发起方领走答复后写 delivered（监控会话用 watch，其他会话用 decide wait）；用户在会话里直接答了，用 decide close 写 closed
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
import urllib.parse
from typing import Any

from . import compat

ID = r"jc-[0-9a-f]{6}"
ANY_ID_RE = re.compile(rf"(?<![0-9a-z-])({ID})(?![0-9a-z])", re.I)
ID_RE = re.compile(rf"^{ID}$")
KEEP_SEC = 14 * 86400
MAX_OPTIONS = 5
MONITOR = "监控会话"


def owner(x: dict[str, Any]) -> str:
    """谁发的谁领：答复只交给发起方，别人看得到也拿不走（用户 2026-12-29 要求）。"""
    return str(x.get("owner") or MONITOR)


def path(d: str, did: str) -> str:
    return os.path.join(d, f"{did}.json")


def load(d: str, did: str) -> dict[str, Any] | None:
    if not ID_RE.match(did or ""):
        return None
    try:
        with open(path(d, did), encoding="utf-8") as f:
            js = json.load(f)
        return js if isinstance(js, dict) and js.get("id") == did else None
    except (OSError, ValueError):
        return None


def rows(d: str) -> list[dict[str, Any]]:
    try:
        names = os.listdir(d)
    except OSError:
        return []
    out = [load(d, n[:-5]) for n in names if n.endswith(".json")]
    return sorted((x for x in out if x), key=lambda x: x.get("ts") or 0)


def is_open(x: dict[str, Any]) -> bool:
    return not x.get("answer") and not x.get("closed")


def patch(d: str, did: str, **kw: Any) -> dict[str, Any] | None:
    x = load(d, did)
    if x is None:
        return None
    x.update(kw)
    compat.atomic_write_json(path(d, did), x)
    return x


def create(d: str, title: str, text: str, options: list[str], *, project: str = "", ref: str = "", session: str = "", owner: str = "") -> dict[str, Any]:
    opts = [" ".join(o.split()) for o in options if o.strip()]
    if not title.strip() or not 2 <= len(opts) <= MAX_OPTIONS:
        raise ValueError(f"要有标题和 2 到 {MAX_OPTIONS} 个选项")
    if len(set(opts)) != len(opts):
        raise ValueError("选项不能重复")
    if any(len(o) > 20 for o in opts):
        raise ValueError("选项最多 20 个字，细节写进正文")
    if any(re.search(r"[\[\]]", o) for o in opts):
        raise ValueError("选项里不能有方括号，按钮会显示坏")
    os.makedirs(d, exist_ok=True)
    for x in rows(d):  # 早就了结的顺手清掉
        if not is_open(x) and time.time() - (x.get("ts") or 0) > KEEP_SEC:
            os.remove(path(d, x["id"]))
    x = {"id": f"jc-{secrets.token_hex(3)}", "ts": time.time(), "title": title.strip(), "text": text.strip(),
         "options": opts, "project": project, "ref": ref, "session": session, "owner": owner or MONITOR}
    compat.atomic_write_json(path(d, x["id"]), x)
    return x


def parse_reply(text: str) -> tuple[str, str] | None:
    """(编号, 答复)。按钮发出「选 jc-xxxxxx 选项」，钉钉还会在前面加「@机器人」。
    只要带编号就算答复：漏认一条，网关就会把它当新任务另开会话，和提问的会话抢着做（2026-12-29 出包差点触发两次）。"""
    m = ANY_ID_RE.search(text or "")
    if not m:
        return None
    before = re.sub(r"@\S+", " ", text[: m.start()]).strip()
    before = re.sub(r"^(?:选择?|决定)$", "", before)
    return m.group(1).lower(), " ".join(x for x in (before, text[m.end():].strip(" \t\r\n:：，,")) if x)


def take_reply(d: str, text: str, mid: str) -> tuple[str, str, dict[str, Any]] | None:
    """认出带编号的答复并记下。返回 (结果, 编号, 决策)，不是决策答复返回 None。
    结果：ok 记下了；same 这条消息已经记过；missing / closed / answered / empty 没记，原因如字面。"""
    got = parse_reply(text)
    if not got:
        return None
    did, said = got
    x = load(d, did)
    if x is None:
        return "missing", did, {}
    if x.get("closed"):
        return "closed", did, x
    if x.get("answer"):
        return "same" if mid and x["answer"].get("msg") == mid else "answered", did, x
    if not said:
        return "empty", did, x
    return "ok", did, patch(d, did, answer={**match(x, said), "ts": time.time(), "msg": mid}) or x


def button(label: str, content: str) -> str:
    """钉钉 markdown 里点一下就替用户发出一句话的按钮。"""
    return f"[{label}](dtmd://dingtalkclient/sendMessage?content={urllib.parse.quote(content)})"


def render(x: dict[str, Any]) -> tuple[str, str]:
    """发到群里的正文，和本地聊天记录里不带按钮的版本。"""
    did, opts = x["id"], x["options"]
    head = f"🙋 **需要你决定**{'【' + x['project'] + '】' if x.get('project') else ''}：{x['title']}"
    body = f"{head}\n\n{x['text']}" if x.get("text") else head
    buttons = "\n\n".join(f"**{button(f'{i}. {o}', f'选 {did} {o}')}**" for i, o in enumerate(opts, 1))
    return (f"{body}\n\n{buttons}\n\n点上面的选项就行。都不合适，回复「{did} 你的意见」。",
            f"{body}\n\n" + "\n".join(f"{i}. {o}" for i, o in enumerate(opts, 1)) + f"\n\n回复「{did} 序号或意见」。")


def match(x: dict[str, Any], text: str) -> dict[str, Any]:
    """用户回的话对应哪个选项：选项原文或序号；都不是就当作自己写的意见，原样保留。"""
    s = " ".join(text.split())
    for i, o in enumerate(x["options"], 1):
        if s.rstrip("。.!！") in (o, str(i)):
            return {"option": o, "text": s}
    return {"option": "", "text": text.strip()}
