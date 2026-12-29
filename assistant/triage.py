#!/usr/bin/env python3
"""钉钉消息分诊工具：判断一条群聊 / 单聊消息是不是找我的、属于哪个项目、该在哪个目录里处理。

只读：不发消息、不改助手的数据（watch 只写自己的游标文件）。项目判定直接复用网关的 ProjectAssigner
（规则初筛 → AI 终审），这里补的是钉钉群特有的线索：群名、引用、同会话上文、图片识别结果，
再和「需求研判」（ai_reqs.json）的结论互相印证，两边对不上时交给人定，不硬派。

用法：
  python3 assistant/triage.py route --msg <消息ID>        # 判一条已收到的消息
  python3 assistant/triage.py route --chat 群名 "正文"     # 判一段文字
  python3 assistant/triage.py watch                       # 持续输出找我的新消息（每行一个 JSON）
  python3 assistant/triage.py eval -n 40                  # 用历史消息和需求研判的项目对比
route / eval 加 --no-ai 只用规则。

action：dispatch 直接派到 path；ask 归属没把握，先问；general 和具体项目无关。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dashboard.platform_compat import default_data_dir  # noqa: E402
from gateway.assign import ProjectAssigner, make_cli_ai_call  # noqa: E402
from gateway.executor import ClaudeExecutor  # noqa: E402
from gateway.projects import ProjectRegistry  # noqa: E402

BOT_RE = re.compile(r"千问小钉|助手|员工关怀|钉钉运动|钉钉电话|包包下载|小龙|机器人|jenkins|^claude$|考勤", re.I)
QUOTE_RE = re.compile(r"\n?\[引用\]\s*([^:：\s]+)\s*[:：]\s*", re.S)
NOISE_RE = re.compile(r"\(mediaId=[^)]*\)|\bfileId:\s*\S+|注意：如需下载[^\n]*")
CONTEXT_SEC = 2 * 3600
CONTEXT_MAX = 10
VERDICT_WAIT_SEC = 150  # 需求研判约 20 秒一批，等不到也照样放行
TAIL_BYTES = 800_000
MAX_AGE_SEC = 24 * 3600  # 监听停过再开时最多补看这么久，更早的不再当新消息


def _load(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _ts(e: dict[str, Any]) -> float:
    try:
        return datetime.strptime(e.get("create_time") or e.get("t") or "", "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return 0.0


def split_quote(content: str) -> tuple[str, str, str]:
    """拆成 (本人写的正文, 被引用的人, 被引用的内容)。"""
    m = QUOTE_RE.search(content or "")
    if not m:
        return (content or "").strip(), "", ""
    return content[: m.start()].strip(), m.group(1), content[m.end():].strip()


class Triage:
    def __init__(self, data_dir: str = "", *, use_ai: bool = True, ai_call: Callable[[str], str] | None = None, registry: ProjectRegistry | None = None):
        self.dir = data_dir or default_data_dir()
        cfg = _load(os.path.join(self.dir, "gateway", "config.json"), {})
        self.auto = float(cfg.get("route_auto_threshold") or 0.85)
        self.gateway_group = str(cfg.get("group_id") or "")
        me = str(_load(os.path.join(self.dir, "profile.json"), {}).get("user_name") or "").strip()
        self.me = me
        self.names = [n for n in (me, me[1:] if len(me) == 3 else "") if n]
        self.registry = registry or ProjectRegistry(cfg.get("project_sources") or [self.dir], cfg.get("projects_extra"))
        if ai_call is None and use_ai:
            ai_call = make_cli_ai_call(ClaudeExecutor(cfg.get("claude_bin") or ""), model=cfg.get("route_model") or "haiku", cwd=self.dir)
        self.assigner = ProjectAssigner(self.registry, ai_call=ai_call)

    # ---------- 数据 ----------
    def events(self, tail: int = TAIL_BYTES) -> list[dict[str, Any]]:
        """最近的消息，按消息 ID 去重（同一条 @我 的消息会从两个订阅各来一次）。"""
        out: dict[str, dict[str, Any]] = {}
        try:
            with open(os.path.join(self.dir, "logs", "events.jsonl"), "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - tail))
                raw = f.read().decode("utf-8", "ignore")
        except OSError:
            return []
        for ln in raw.splitlines():
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if e.get("message_id"):
                old = out.setdefault(e["message_id"], e)
                old["mentioned"] = bool(old.get("mentioned") or e.get("mentioned") or e.get("kind") == "at-me")
        return list(out.values())

    def verdicts(self) -> dict[str, Any]:
        return _load(os.path.join(self.dir, "ai_reqs.json"), {})

    # ---------- 是不是找我的 ----------
    def ignored(self, e: dict[str, Any]) -> bool:
        """自己发的、机器人发的、网关所在群（那边网关自己会处理）。"""
        return e.get("sender") == self.me or bool(BOT_RE.search(e.get("sender") or "")) or (
            bool(self.gateway_group) and e.get("conversation_id") == self.gateway_group)

    def mine(self, e: dict[str, Any], v: dict[str, Any] | None = None) -> str:
        """返回「为什么算找我的」，不是则返回空串。"""
        body, quoted, _ = split_quote(e.get("content") or "")
        if e.get("kind") == "all-direct":
            return "单聊"
        if e.get("mentioned"):
            return "@我"
        if (quoted or e.get("quoted_sender")) in self.names:
            return "引用我"
        if any(n in body for n in self.names):
            return "点名"
        if v and v.get("is_req") and v.get("owner") in self.names:
            return "研判归我"
        return ""

    # ---------- 属于哪个项目 ----------
    def _timeline(self, e: dict[str, Any], evs: list[dict[str, Any]], vs: dict[str, Any], hint: bool) -> list[dict[str, Any]]:
        now = _ts(e)
        rows = [x for x in evs if x.get("conversation_id") == e.get("conversation_id") and x.get("message_id") != e.get("message_id")
                and 0 <= now - _ts(x) <= CONTEXT_SEC]
        rows.sort(key=_ts)
        out = []
        for x in rows[-CONTEXT_MAX:]:
            body = " ".join(NOISE_RE.sub("", split_quote(x.get("content") or "")[0]).split())
            proj = (vs.get(x["message_id"]) or {}).get("project") if hint else ""
            out.append({"role": "assistant" if x.get("sender") == self.me else "user", "project": proj or "",
                        "text": f"{x.get('sender')}：{body[:160]}", "ago": f"{int((now - _ts(x)) // 60)}分钟"})
        return out

    def route(self, e: dict[str, Any], evs: list[dict[str, Any]] | None = None, *, hint: bool = True) -> dict[str, Any]:
        """hint=False：不看需求研判的结论（评测时用，避免拿答案当线索）。"""
        vs = self.verdicts()
        v = vs.get(e.get("message_id") or "") or {}
        body, quoted, quote = split_quote(e.get("content") or "")
        img = _load(os.path.join(self.dir, "img_desc.json"), {}).get(e.get("message_id") or "", "")
        text = NOISE_RE.sub("", body)
        if img:
            text += f"\n（图片内容：{img[:400]}）"
        if quote:
            text += f"\n（引用 {quoted}：{NOISE_RE.sub('', quote)[:400]}）"
        # 群名只放进上文给 AI 参考，不进正文：「roommatch核心讨论」里也常聊 FindTM2，进正文会被规则当成点了名
        chat = (e.get("chat") or "") if e.get("kind") != "all-direct" else ""
        timeline = self._timeline(e, evs if evs is not None else self.events(), vs, hint)
        if chat:
            timeline.insert(0, {"role": "user", "project": "", "ago": "", "text": f"（消息都来自钉钉群「{chat}」。群名只作参考，一个群常聊几个项目，上文正在聊的项目优先）"})
        a = self.assigner.assign(text, timeline=timeline)
        conf = a.confidence
        said = {h[0].path for h in self.assigner.rule_hits(NOISE_RE.sub("", body) + "\n" + quote)}
        weak = {h[0].path for h in self.assigner.rule_hits(f"{chat}\n{img}")}
        if a.project is not None and a.project.path in weak - said:
            conf = min(conf, 0.8)  # 只有群名 / 图片描述里出现过这个项目，本人没点名：不够直接派

        names = [p.name for p in a.projects] or ([a.project.name] if a.project else [])
        out = {"project": a.label, "path": a.project.path if a.project else "", "projects": names, "confidence": round(conf, 2),
               "source": a.source, "reason": a.reason, "candidates": [p.name for p in a.candidates[:3] if p.name not in names]}
        other = self.registry.find_by_name(v.get("project") or "") if hint else None
        clash = other is not None and a.project is not None and other.name not in names
        if clash and conf >= self.auto:
            out.update(action="ask", reason=f"分诊认为是 {a.label}（{a.reason}），需求研判认为是 {other.name}", candidates=[a.label, other.name])
        elif clash or (other is not None and a.project is None):
            out.update(project=other.name, path=other.path, projects=[other.name], confidence=0.85, source="req", reason="采用需求研判的项目", action="dispatch")
        elif a.project is not None and (conf >= self.auto or other is not None):
            out["action"] = "dispatch"
        elif a.general and a.source == "general":
            out["action"] = "general"
        else:
            out["action"] = "ask"
            named = [h[0].name for h in self.assigner.rule_hits(chat)]
            out["candidates"] = list(dict.fromkeys(names + out["candidates"] + named))[:4]
        return out


def watch(t: Triage, cursor: str, interval: float = 5.0) -> None:
    done = set(_load(cursor, [])) if os.path.exists(cursor) else None
    if done is None:  # 第一次运行只看新消息
        done = {e["message_id"] for e in t.events()}

    def save() -> None:
        tmp = cursor + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(done), f)
        os.replace(tmp, cursor)

    save()
    first: dict[str, float] = {}
    down = False
    while True:
        try:
            with open(os.path.join(t.dir, "logs", "monitor.pid"), encoding="utf-8") as f:
                os.kill(int(f.read()), 0)
            down = False
        except (OSError, ValueError):
            if not down:
                print(json.dumps({"error": "钉钉助手的监听进程没在运行，收不到新消息"}, ensure_ascii=False), flush=True)
            down = True
        evs, vs = t.events(), t.verdicts()
        for e in evs:
            mid = e["message_id"]
            if mid in done or time.time() - _ts(e) > MAX_AGE_SEC:
                continue
            seen = first.setdefault(mid, time.time())
            if not t.ignored(e):
                v = vs.get(mid)
                if v is None and time.time() - seen < VERDICT_WAIT_SEC:
                    continue
                why = t.mine(e, v)
                if why:
                    try:
                        r = t.route(e, evs)
                    except Exception as ex:  # 分诊失败也不能吞消息
                        r = {"action": "ask", "reason": f"分诊出错：{ex!r}"[:200]}
                    print(json.dumps({"time": e.get("create_time"), "chat": e.get("chat"), "sender": e.get("sender"), "why_mine": why,
                                      "text": (e.get("content") or "")[:900], "route": r,
                                      "req": {k: v.get(k) for k in ("is_req", "title", "todo", "why", "merge_into")} if v else None,
                                      "msg": mid, "conv": e.get("conversation_id"), "odid": e.get("sender_odid")}, ensure_ascii=False), flush=True)
            done.add(mid)
            first.pop(mid, None)
            save()
        time.sleep(interval)


def evaluate(t: Triage, n: int) -> int:
    evs, vs = t.events(3_000_000), t.verdicts()
    known = lambda e: t.registry.find_by_name((vs.get(e["message_id"]) or {}).get("project") or "")  # noqa: E731
    rows = [e for e in evs if not t.ignored(e) and t.mine(e, vs.get(e["message_id"])) and known(e)][-n:]
    with ThreadPoolExecutor(8) as pool:
        res = list(pool.map(lambda e: t.route(e, evs, hint=False), rows))
    same = wrong = 0
    for e, r in zip(rows, res):
        want = known(e).name
        ok = want in r["projects"]
        same += ok
        bad = not ok and r["action"] == "dispatch"
        wrong += bad
        if not ok:
            print(f"{'✗ 会派错' if bad else '? 会先问'} 研判={want} 分诊={r['project'] or r['action']} {r['confidence']} {r['source']}｜{e['chat']}｜{e['sender']}：{e['content'][:90]!r}｜{r['reason']}")
    print(f"共 {len(rows)} 条，与研判一致 {same}，不一致且会直接派出 {wrong}，其余会先问")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="钉钉消息分诊")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("route", help="判断一条消息属于哪个项目")
    r.add_argument("text", nargs="?", default="")
    r.add_argument("--msg", default="", help="消息 ID（从助手的消息日志里取原文和上下文）")
    r.add_argument("--chat", default="", help="群名")
    r.add_argument("--no-ai", action="store_true")
    w = sub.add_parser("watch", help="持续输出找我的新消息和归属")
    w.add_argument("--cursor", default="", help="游标文件，默认放在助手数据目录")
    ev = sub.add_parser("eval", help="用历史消息对比需求研判的项目")
    ev.add_argument("-n", type=int, default=40)
    ev.add_argument("--no-ai", action="store_true")
    a = ap.parse_args()
    t = Triage(use_ai=not getattr(a, "no_ai", False))
    if a.cmd == "watch":
        watch(t, a.cursor or os.path.join(t.dir, "triage_cursor.json"))
        return 0
    if a.cmd == "eval":
        return evaluate(t, a.n)
    if a.msg:
        evs = t.events(3_000_000)
        e = next((x for x in evs if x["message_id"] == a.msg), None)
        if e is None:
            print("找不到这条消息", file=sys.stderr)
            return 1
        out = {"why_mine": t.mine(e, t.verdicts().get(a.msg)), **t.route(e, evs)}
    elif a.text:
        out = t.route({"content": a.text, "chat": a.chat, "kind": "all-group"}, [])
    else:
        ap.error("要给正文或 --msg")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
