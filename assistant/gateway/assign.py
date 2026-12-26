"""智能项目分配：把一条钉钉文字 / 语音转写判定到本机的某个项目工作目录。

两段式：
1. 规则（毫秒级、零成本、确定性）：Jira 单号 → 绝对路径 → 项目名 / 别名 / 派生简称（含语音谐音归一化）
2. AI（仅规则判不出或多项目冲突时）：用 Haiku 结合项目画像、最近上下文、纠错样本给出 {project, confidence, reason}

输出 Assignment，由 service 按置信度决定：直接派发 / 问一句 / 走通用会话。
AI 调用通过注入的 `ai_call(prompt) -> str` 完成，便于单测与替换。
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import time
from typing import Any, Callable

from .projects import Project, ProjectRegistry, derive_short_aliases, normalize_text

JIRA_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]{1,9})-(\d{1,6})(?![A-Za-z0-9])")
ABS_PATH_RE = re.compile(
    r"(?:(?:~|/(?:Volumes|Users|home|opt|private|tmp))(?:/[^\s`'\"，。；、)）]+)+"
    r"|(?<![A-Za-z0-9])[A-Za-z]:[\\/](?:[^\s`'\"，。；、)）\\/]+[\\/]?)+)"  # Windows：D:\\Work\\MergeX11 / D:/Work/MergeX11
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_WORD_RE = re.compile(r"[a-z][a-z0-9_]{2,}")

# 纠正 / 补充当前任务的口吻（「不对」「还有」「另外」「我的意思是」「顺便」……）
FOLLOWUP_RE = re.compile(
    r"^(不对|不是|错了|等等|等一下|还有|另外|再|也|顺便|补充|我的意思|我是说|应该是|改成|换成|算了|先别|别|不要|对了|然后|还要|记得|注意)"
    r"|(也要|也得|也需要|还要|别忘了|搞错了|弄错了|不是这个|不是那个|我说的是)"
)

GENERAL = "__general__"  # AI 判定为与任何项目无关的通用问题（天气、闲聊、通用知识）


@dataclasses.dataclass
class Assignment:
    project: Project | None = None
    confidence: float = 0.0
    source: str = ""          # jira | path | alias | ai | sticky | general | ai_failed | none
    reason: str = ""
    candidates: list[Project] = dataclasses.field(default_factory=list)
    general: bool = False     # True：通用问题，走默认目录会话
    kind: str = ""            # followup：纠正 / 补充进行中的任务；new：新的独立需求（项目忙时排队）
    projects: list[Project] = dataclasses.field(default_factory=list)  # 要在多个项目分别做时的全部目标

    @property
    def label(self) -> str:
        return self.project.name if self.project else ""


def _alias_pattern(alias: str) -> re.Pattern[str]:
    """别名 → 允许字符间有可选空格、且两侧不是字母数字的正则（mergex11 可命中「merge x 11」）。"""
    chars = [re.escape(c) for c in normalize_text(alias) if c.strip()]
    body = r"\s?".join(chars)
    return re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9])")


class ProjectAssigner:
    def __init__(
        self,
        registry: ProjectRegistry,
        *,
        ai_call: Callable[[str], str] | None = None,
    ):
        self.registry = registry
        self.ai_call = ai_call
        self._alias_cache_sig: tuple = ()
        self._alias_index: list[tuple[re.Pattern[str], str, Project, str]] = []

    # ---------- 规则段 ----------
    def _aliases(self) -> list[tuple[re.Pattern[str], str, Project, str]]:
        projects = self.registry.projects()
        sig = tuple((p.path, p.name, tuple(p.aliases)) for p in projects)
        if sig == self._alias_cache_sig:
            return self._alias_index
        shorts = derive_short_aliases(projects)
        idx: list[tuple[re.Pattern[str], str, Project, str]] = []
        for p in projects:
            seen: set[str] = set()
            for kind, words in (("name", [p.name]), ("alias", p.aliases), ("short", shorts.get(p.path, []))):
                for w in words:
                    key = normalize_text(w)
                    if len(key) < 2 or key in seen:
                        continue
                    seen.add(key)
                    idx.append((_alias_pattern(key), key, p, kind))
        idx.sort(key=lambda t: len(t[1]), reverse=True)  # 长别名优先，避免 x11 抢在 mergex11 前
        self._alias_index, self._alias_cache_sig = idx, sig
        return idx

    def rule_hits(self, text: str) -> list[tuple[Project, str, str]]:
        """返回 [(项目, 依据类型, 依据说明)]，按出现优先级去重。"""
        hits: list[tuple[Project, str, str]] = []
        seen: set[str] = set()

        def add(p: Project | None, kind: str, why: str) -> None:
            if p and p.path not in seen:
                seen.add(p.path)
                hits.append((p, kind, why))

        projects = self.registry.projects()
        by_jira = {p.jira.upper(): p for p in projects if p.jira}
        for m in JIRA_RE.finditer(text or ""):
            key = m.group(1).upper()
            if key in by_jira:
                add(by_jira[key], "jira", f"Jira 单号 {key}-{m.group(2)}")
        for m in ABS_PATH_RE.finditer(text or ""):
            p = self.registry.find_by_path(os.path.expanduser(m.group(0)))
            add(p, "path", f"路径 {m.group(0)[:60]}")

        norm = normalize_text(text, keep_spaces=True)
        masked = norm
        for pat, key, p, kind in self._aliases():
            m = pat.search(masked)
            if not m:
                continue
            masked = masked[: m.start()] + " " * (m.end() - m.start()) + masked[m.end():]
            add(p, "alias", f"提到「{key}」")
        return hits

    def keyword_scores(self, text: str) -> list[tuple[Project, float, list[str]]]:
        """用项目关键词画像给文本打分，作为 AI 段的线索与 AI 不可用时的候选排序。"""
        norm = normalize_text(text, keep_spaces=True)
        grams: set[str] = set()
        for seg in _CJK_RE.findall(norm):
            for n in (2, 3, 4):
                for i in range(len(seg) - n + 1):
                    grams.add(seg[i : i + n])
        grams.update(_WORD_RE.findall(norm))
        out: list[tuple[Project, float, list[str]]] = []
        for p in self.registry.projects():
            hit = [(k, w) for k, w in p.keywords.items() if k.lower() in grams]
            if not hit:
                continue
            score = sum(w for _, w in hit)
            out.append((p, score, [k for k, _ in sorted(hit, key=lambda kv: kv[1], reverse=True)[:5]]))
        out.sort(key=lambda t: t[1], reverse=True)
        return out

    # ---------- 主入口 ----------
    def assign(
        self,
        text: str,
        *,
        recent: list[dict[str, Any]] | None = None,
        examples: list[dict[str, Any]] | None = None,
        active: list[dict[str, Any]] | None = None,
        sticky: Project | None = None,
        sticky_age_sec: float | None = None,
        sticky_window_sec: float = 600.0,
        replies: list[dict[str, Any]] | None = None,
    ) -> Assignment:
        projects = self.registry.projects()
        if not projects:
            return Assignment(source="none", reason="未登记任何项目", general=True)

        hits = self.rule_hits(text)
        strong = [h for h in hits if h[1] in ("jira", "path")]
        if len(strong) == 1 or (strong and len({h[0].path for h in strong}) == 1):
            p, kind, why = strong[0]
            return Assignment(project=p, confidence=1.0, source=kind, reason=why)
        if len(hits) == 1:
            p, kind, why = hits[0]
            return Assignment(project=p, confidence=0.95, source=kind, reason=why)

        sticky_live = sticky is not None and sticky_age_sec is not None and sticky_age_sec <= sticky_window_sec
        kw = self.keyword_scores(text)
        # 多个项目同时被点名（如「把 X11 的配置同步到 Cooking3」）或没有任何点名 → AI 判定
        candidates = [h[0] for h in hits] if len(hits) > 1 else []
        if self.ai_call is not None:
            ai = self._ai_assign(
                text, projects, candidates, kw, recent or [], examples or [], sticky if sticky_live else None, active or [],
                replies or [],
            )
            if ai is not None:
                if not ai.candidates:
                    ai.candidates = candidates or [k[0] for k in kw[:3]]
                return ai

        # AI 不可用 / 失败的兜底
        if candidates:
            return Assignment(confidence=0.4, source="none", reason="同时提到多个项目", candidates=candidates)
        busy = [x["project"] for x in (active or [])]
        if len(busy) == 1 and is_followup(text):
            return Assignment(project=busy[0], confidence=0.85, source="active", reason="补充 / 纠正正在进行的任务")
        if self.ai_call is not None and not is_followup(text):
            # AI 本该判断却失败了：沿用上一条等于瞎猜（曾把工具自身的需求塞进游戏项目），交给上层去问
            return Assignment(confidence=0.3, source="ai_failed", reason="AI 判断暂时不可用", candidates=[k[0] for k in kw[:2]])
        if sticky_live and sticky is not None:
            return Assignment(project=sticky, confidence=0.7, source="sticky", reason="沿用上一条消息的项目")
        if kw:
            top = kw[0]
            second = kw[1][1] if len(kw) > 1 else 0.0
            conf = 0.6 if top[1] > max(2.0, second * 2) else 0.35
            return Assignment(
                project=top[0] if conf >= 0.6 else None,
                confidence=conf,
                source="keyword",
                reason=f"关键词：{'、'.join(top[2][:3])}",
                candidates=[k[0] for k in kw[:3]],
            )
        return Assignment(source="none", confidence=0.0, reason="没有项目线索", general=True)

    # ---------- AI 段 ----------
    def build_ai_prompt(
        self,
        text: str,
        projects: list[Project],
        candidates: list[Project],
        kw: list[tuple[Project, float, list[str]]],
        recent: list[dict[str, Any]],
        examples: list[dict[str, Any]],
        sticky: Project | None,
        active: list[dict[str, Any]] | None = None,
        replies: list[dict[str, Any]] | None = None,
    ) -> str:
        kw_map = {p.path: words for p, _s, words in kw}
        lines = []
        for p in projects:
            top_kw = _clean_keywords(list(p.keywords)[:24])[:10]
            parts = [f"- {p.name}"]
            if p.aliases:
                parts.append(f"别名:{'/'.join(p.aliases[:5])}")
            if p.jira:
                parts.append(f"Jira:{p.jira}")
            if top_kw:
                parts.append(f"近期关键词:{'、'.join(top_kw)}")
            if p.description:
                parts.append(f"简介:{p.description[:240]}")
            if p.path in kw_map:
                parts.append(f"【本条命中关键词:{'、'.join(kw_map[p.path])}】")
            lines.append(" | ".join(parts))
        recent_txt = "\n".join(
            f"- {r.get('ago', '')}前 → {r.get('project') or '通用'}：{str(r.get('text') or '')[:60]}" for r in recent[-6:]
        ) or "（无）"
        ex_txt = "\n".join(f"- 「{str(e.get('text') or '')[:60]}」→ {e.get('project')}" for e in examples[-15:]) or "（无）"
        cand_txt = "、".join(p.name for p in candidates) if candidates else "（无）"
        sticky_txt = sticky.name if sticky else "（无）"
        active_lines = []
        for x in active or []:
            ap = x.get("project")
            if ap is None:
                continue
            mins = int(float(x.get("age_sec") or 0) // 60)
            tasks = "；".join(str(t).replace("\n", " ")[:80] for t in (x.get("tasks") or []) if t) or "（未知）"
            active_lines.append(f"- {ap.name}（已进行 {mins} 分钟）：{tasks}")
        active_txt = "\n".join(active_lines) or "（无）"
        reply_txt = "\n".join(
            f"- [{r.get('project') or '通用'}] {' '.join(str(r.get('text') or '').split())[:300]}" for r in replies or []
        ) or "（无）"
        return (
            "你是消息路由器。用户在钉钉里给本机多个项目（游戏项目和内部工具）派活，请判断下面这条消息应该交给哪个项目处理。\n"
            "只输出一个 JSON，不要调用任何工具，不要输出其他文字：\n"
            '{"project": "项目名 或 __general__ 或 空字符串", "confidence": 0~1, "reason": "一句话依据", '
            '"kind": "followup 或 new", "projects": ["仅当要在多个项目里分别做同一件事时，列出全部项目名，否则空数组"]}\n'
            "规则：\n"
            "- 与任何项目无关的通用问题（天气、闲聊、通用知识、电脑/网络设置等）→ project=\"__general__\"；\n"
            "- 用户不希望每条消息都被追问归属，请像熟悉他手头所有项目的同事一样果断判断；\n"
            "- 承接上文的消息（「再改一下」「那个按钮往左挪」「Build 并重启」、截图、对上一条回复的追问/反馈）"
            "且最近几分钟有对话的项目，直接归给该项目，confidence 给 0.85~0.95；\n"
            "- 先看这条消息本身说的是什么，再看上下文：每条都要重新判断，不能只因为某项目刚聊过或正在忙就归给它；"
            "内容明显是另一个产品的功能 / 界面（例如在说网关、会话窗口、任务进度显示这类工具本身）→ 归给那个产品，kind=new；\n"
            "- 「最近的回复」里出现的 Jira 单号前缀 / 项目名是重要线索；用户说「分错了」时，不要再选被否定的项目，"
            "从回复里找真正的归属；\n"
            "- 结合项目简介判断消息说的是哪个产品的功能 / 界面 / 模块，能对上唯一一个项目时 confidence ≥ 0.85；\n"
            "- 用户经常边看边说：对「正在处理中的任务」的纠正、补充、追加要求（「不对」「还有」「另外」「也要」「我的意思是」"
            "，或内容明显在说某个进行中任务的细节）→ 归给那个正在处理的项目，confidence 给 0.85~0.95，"
            "这样话会实时并入它的当前会话；\n"
            "- kind：对正在处理中任务的纠正 / 补充 / 追问 → followup；与进行中任务无关的新需求（如另一张单子、另一件事）→ new；\n"
            "- 用户纠正过的样本优先级最高；\n"
            "- 只有确实可能属于两个以上项目、且上下文无法区分时，才把 confidence 降到 0.5 以下。\n\n"
            f"## 项目列表\n" + "\n".join(lines) + "\n\n"
            f"## 规则段已点名的候选\n{cand_txt}\n\n"
            f"## 正在处理中的任务（可以接收纠正 / 补充）\n{active_txt}\n\n"
            f"## 最近对话所在项目\n{sticky_txt}\n\n"
            f"## 最近路由记录\n{recent_txt}\n\n"
            f"## 最近的回复（方括号里是回复所在会话，不一定是正确归属）\n{reply_txt}\n\n"
            f"## 用户纠正过的样本\n{ex_txt}\n\n"
            f"## 待判定消息\n{text.strip()[:1500]}"
        )

    def _ai_assign(self, text, projects, candidates, kw, recent, examples, sticky, active=None, replies=None) -> Assignment | None:
        prompt = self.build_ai_prompt(text, projects, candidates, kw, recent, examples, sticky, active, replies)
        try:
            raw = self.ai_call(prompt) if self.ai_call else ""
        except Exception:
            return None
        data = _parse_json_obj(raw)
        if not data:
            return None
        name = str(data.get("project") or "").strip()
        try:
            conf = max(0.0, min(1.0, float(data.get("confidence") or 0)))
        except (TypeError, ValueError):
            conf = 0.0
        reason = str(data.get("reason") or "").strip()[:80]
        kind = str(data.get("kind") or "").strip().lower()
        kind = kind if kind in ("followup", "new") else ""
        multi: list[Project] = []
        for n in data.get("projects") or []:
            p = self.registry.find_by_name(str(n)) if n else None
            if p is not None and all(p.path != q.path for q in multi):
                multi.append(p)
        if name == GENERAL:
            return Assignment(source="general", confidence=conf, reason=reason or "通用问题", general=True, kind=kind)
        proj = self.registry.find_by_name(name) if name else None
        if proj is None:
            return Assignment(source="ai", confidence=min(conf, 0.3), reason=reason or "AI 未能确定项目", kind=kind, projects=multi if len(multi) >= 2 else [])
        return Assignment(project=proj, confidence=conf, source="ai", reason=reason, kind=kind, projects=multi if len(multi) >= 2 else [])


def is_followup(text: str) -> bool:
    return bool(FOLLOWUP_RE.search(normalize_text(text or "", keep_spaces=True).strip()[:40]))


def _clean_keywords(words: list[str]) -> list[str]:
    """去掉被更长关键词包含的 n-gram 碎片（「度小棋」被「深度小棋盘」覆盖时只留后者）。"""
    out: list[str] = []
    for w in sorted(words, key=len, reverse=True):
        if any(w in o for o in out):
            continue
        out.append(w)
    order = {w: i for i, w in enumerate(words)}
    return sorted(out, key=lambda w: order.get(w, 0))


def _parse_json_obj(raw: str) -> dict[str, Any] | None:
    s = (raw or "").strip()
    if not s:
        return None
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def make_cli_ai_call(executor: Any, *, model: str = "haiku", cwd: str = "", timeout_sec: int = 60, on_usage=None, on_error=None,
                     retry_delays: tuple[float, ...] = (3, 8, 15)) -> Callable[[str], str]:
    """用网关现有 ClaudeExecutor 以无工具模式调用小模型做路由判定。

    CLI 自动升级时会有几十秒找不到命令，所以失败要等一会儿重试；原因通过 on_error(错误, 是否已放弃) 上报。"""

    def _call(prompt: str) -> str:
        deadline = time.monotonic() + timeout_sec
        for delay in (*retry_delays, None):
            res = _once(prompt)
            if getattr(res, "ok", False):
                return res.text
            final = delay is None or time.monotonic() + delay > deadline
            if on_error is not None:
                try:
                    on_error(str(getattr(res, "error", "") or "未知错误"), final)
                except Exception:
                    pass
            if final:
                break
            time.sleep(delay)
        return ""

    def _once(prompt: str) -> Any:
        res = executor.run(
            prompt,
            cwd=cwd,
            model=model,
            effort="",
            tool_mode="none",
            timeout_sec=timeout_sec,
            task_id=f"route-{int(time.time() * 1000)}",
        )
        if on_usage is not None and (getattr(res, "tokens", None) or getattr(res, "cost_usd", None) is not None):
            try:
                on_usage(res)
            except Exception:
                pass
        return res

    return _call
