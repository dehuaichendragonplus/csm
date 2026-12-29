"""智能项目分配：把一条钉钉文字 / 语音转写判定到本机的某个项目工作目录。

两段式（规则初筛 → AI 终审）：
1. 规则（毫秒级、零成本）：Jira 单号 / 绝对路径 / 项目名 / 别名 / 派生简称（含语音谐音归一化）/ 关键词，只产出候选和线索
2. AI：用分诊模型（route_model，默认 Haiku）结合初筛线索、截图、项目画像、最近上下文、纠错样本做最终判断；
   提到项目名不等于要派给它（「网关把 x11 的消息分错了」是工具的事），所以规则命中也要过 AI。
   AI 不可用时才直接采用规则结果。截图里的单号 / 群名会再用规则核对一遍

所有项目共用一个群，几条线会交错着聊：把最近对话按时间编号给 AI，先认出这条在接哪一条（reply_to），再定项目；
一条消息里说了几个项目的不同事情时，按项目拆成几部分（parts）。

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

from .media import split_local_images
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
    basis: str = ""           # AI 的依据类型：explicit 点明了 / content 内容对得上 / context 只是承接上文
    projects: list[Project] = dataclasses.field(default_factory=list)  # 要在多个项目分别做时的全部目标
    parts: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict)  # 项目路径 → {text: 属于它的部分, kind}
    leftover: list[str] = dataclasses.field(default_factory=list)  # 拆分后认不出归属的部分，要告诉用户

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
        timeline: list[dict[str, Any]] | None = None,
        upcoming: list[str] | None = None,
        examples: list[dict[str, Any]] | None = None,
        active: list[dict[str, Any]] | None = None,
        sticky: Project | None = None,
        sticky_age_sec: float | None = None,
        sticky_window_sec: float = 600.0,
    ) -> Assignment:
        projects = self.registry.projects()
        if not projects:
            return Assignment(source="none", reason="未登记任何项目", general=True)

        text, images = split_local_images(text)  # 本地缓存路径不是线索，图片内容才是
        hits = self.rule_hits(text)
        strong = [h for h in hits if h[1] in ("jira", "path")]
        rule: Assignment | None = None
        if len(strong) == 1 or len(hits) == 1:
            p, kind, why = (strong or hits)[0]
            rule = Assignment(project=p, confidence=1.0 if strong else 0.95, source=kind, reason=why)

        sticky_live = sticky is not None and sticky_age_sec is not None and sticky_age_sec <= sticky_window_sec
        kw = self.keyword_scores(text)
        candidates = [h[0] for h in hits] if len(hits) > 1 else []
        if self.ai_call is not None:
            ai = self._ai_assign(
                text, projects, kw, hits, images, timeline or [], upcoming or [], examples or [], active or [],
            )
            if ai is not None and rule is not None:
                if ai.project is rule.project and len(ai.projects) < 2:
                    return dataclasses.replace(rule, kind=ai.kind, basis="explicit")
                if len(ai.projects) < 2 and (ai.project is None or ai.confidence < 0.8 or ai.basis not in ("explicit", "content") or ai.source == "image"):
                    return rule  # 文字里明明点了名，AI 却说不上来 / 没把握 / 拿不出依据 / 只是看截图：以点名为准
            if ai is not None:
                if not ai.candidates:
                    ai.candidates = candidates or [k[0] for k in kw[:3]]
                return ai

        # AI 不可用 / 失败的兜底：直接采用规则初筛
        if rule is not None:
            return rule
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
        kw: list[tuple[Project, float, list[str]]],
        hits: list[tuple[Project, str, str]],
        n_images: int,
        timeline: list[dict[str, Any]],
        upcoming: list[str],
        examples: list[dict[str, Any]],
        active: list[dict[str, Any]],
        images_after: bool = False,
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
        talk_txt = "\n".join(
            f"[{i}] {r.get('ago', '')}前 {'用户' if r.get('role') == 'user' else '回复'}〔{r.get('project') or '通用/未定'}〕{r.get('text') or ''}"
            for i, r in enumerate(timeline, 1)
        ) or "（无）"
        next_txt = "\n".join(f"- {' '.join(split_local_images(t)[0].split())[:120]}" for t in upcoming)
        ex_txt = "\n".join(
            f"- 「{t[:60]}」→ {e.get('project')}"
            for e in examples[-15:]
            if len(t := split_local_images(str(e.get("text") or ""))[0].replace("[图片]", "").strip()) >= 4  # 只有图片的样本没有参考意义
        ) or "（无）"
        clues = [f"- {p.name}：{why}" for p, _k, why in hits]
        named = {p.path for p, _k, _w in hits}
        clues += [f"- {p.name}：命中关键词 {'、'.join(words[:3])}（弱线索）" for p, _s, words in kw[:3] if p.path not in named]
        cand_txt = "\n".join(clues) or "（没有命中任何规则）"
        active_lines = []
        for x in active:
            ap = x.get("project")
            if ap is None:
                continue
            mins = int(float(x.get("age_sec") or 0) // 60)
            tasks = "；".join(str(t).replace("\n", " ")[:80] for t in (x.get("tasks") or []) if t) or "（未知）"
            active_lines.append(f"- {ap.name}（已进行 {mins} 分钟）：{tasks}")
        active_txt = "\n".join(active_lines) or "（无）"
        img_note = f"（附 {n_images} 张截图，见下方图片）" if n_images else ""
        if images_after:
            img_note = f"（下方 {n_images} 张截图是紧跟着发来的，可能就是这条说的「这个」，也可能是另一件事）"
        return (
            "你是消息路由器。用户在钉钉里给本机多个项目（游戏项目和内部工具）派活，请判断下面这条消息应该交给哪个项目处理。\n"
            "只输出一个 JSON，不要调用任何工具，不要输出其他文字：\n"
            '{"image": {"kind": "chat|jira|game|tool_ui|other", "title": "图里聊天窗口的群名 / 页面标题，照抄", "ids": "图里正文卡片的 Jira 单号，照抄"}'
            "（没有截图就写 null）, "
            '"basis": "explicit|content|context", "reply_to": 接的是「最近对话」里哪一条的编号（不接任何一条写 0）, "reason": "一句话依据", '
            '"project": "项目名 或 __general__ 或 空字符串", "confidence": 0~1, "kind": "followup 或 new", "parts": [{"project": "项目名", "text": "属于它的那部分原话", "kind": "followup 或 new"}]}\n'
            "规则：\n"
            "- basis：消息或截图里直接出现项目名 / 群名 / 单号 → explicit；内容（功能、界面、问题）对得上某个项目 → content；"
            "只是因为刚聊过或正在忙 → context；\n"
            "- 消息多是语音转写，项目名常被写成谐音或近似词（如「Magic X11」是 MergeX11、「Think Manager」是 SyncManager、"
            "「负的 Floor」是 FoodFlow），按读音还原后算 explicit；\n"
            "- 「规则初筛的线索」里点了名 / 有单号的项目通常就是答案；但要看清是「在这个项目里做事」还是「只是提到它」"
            "（如「参考 A 的做法改 B」→ B；「网关把 A 的消息分错了」→ 网关所在的工具项目）；\n"
            "- 说的是你 / 这个助手自己的表现（分错会话要查原因、回复太长、进度不显示、用量提醒）→ 简介里写着负责这个网关的那个工具项目，不是 __general__；\n"
            "- 与任何项目无关的通用问题（天气、闲聊、通用知识、电脑/网络设置等）→ project=\"__general__\"；\n"
            "- 用户不希望每条消息都被追问归属，请像熟悉他手头所有项目的同事一样果断判断；\n"
            "- 所有项目共用一个群，几条线会交错着聊，不能默认接最后一条：先按话题（功能、界面、人、单号、上一条回复里问的问题）"
            "在「最近对话」和「正在处理中的任务」里找这条真正在接的那条，写进 reply_to，再归给它的项目；"
            "话题对不上任何一条就是新话题（reply_to=0）；话题看不出来时（「好的」「继续」「提交吧」）才接离得最近、正等用户答复的那条；\n"
            "- parts：一条消息里说了几个项目的不同事情，或要在几个项目里分别做同一件事时，按项目拆开逐个列出"
            "（只是提到、参考、对比别的项目不算）；只涉及一个项目时给空数组；\n"
            "- 先看这条消息本身说的是什么，再看上下文：每条都要重新判断，不能只因为某项目刚聊过或正在忙就归给它；"
            "内容明显是另一个产品的功能 / 界面（例如在说网关、会话窗口、任务进度显示这类工具本身）→ 归给那个产品，kind=new；\n"
            "- 消息附了截图时先看图：图里的群名、标题、项目名、Jira 单号、游戏界面比「刚聊过哪个项目」更可靠；"
            "截图拍的是会话控制台 / 网关 / 桌面工具界面（kind=tool_ui）时，问题在工具本身，不要归给界面里列出的那些项目；"
            "图里明显是另一个项目 → 归给那个项目，kind=new；「这个」「也」「顺便」这类词不代表和上一条是同一个项目；\n"
            "- 「最近对话」里出现的 Jira 单号前缀 / 项目名是重要线索；用户说「分错了」时，不要再选被否定的项目，"
            "从回复里找真正的归属；\n"
            "- 结合项目简介判断消息说的是哪个产品的功能 / 界面 / 模块，能对上唯一一个项目时 confidence ≥ 0.85；\n"
            "- 用户经常边看边说：对「正在处理中的任务」的纠正、补充、追加要求（「不对」「还有」「另外」「也要」「我的意思是」"
            "，或内容明显在说某个进行中任务的细节）→ 归给那个正在处理的项目，confidence 给 0.85~0.95，"
            "这样话会实时并入它的当前会话；\n"
            "- kind：对正在处理中任务的纠正 / 补充 / 追问 → followup；与进行中任务无关的新需求（如另一张单子、另一件事）→ new；\n"
            "- 用户纠正过的样本优先级最高；\n"
            "- 只有确实可能属于两个以上项目、且上下文无法区分时，才把 confidence 降到 0.5 以下。\n\n"
            f"## 项目列表\n" + "\n".join(lines) + "\n\n"
            f"## 规则初筛的线索（只是字面命中，最终由你判断）\n{cand_txt}\n\n"
            f"## 正在处理中的任务（可以接收纠正 / 补充）\n{active_txt}\n\n"
            f"## 最近对话（从旧到新；〔〕里是当时分到的项目，不一定分对了）\n{talk_txt}\n\n"
            f"## 用户纠正过的样本\n{ex_txt}\n\n"
            + (f"## 紧跟着又发来的消息（可能在解释上一条，也可能是另一件事，只作参考）\n{next_txt}\n\n" if next_txt else "")
            + f"## 待判定消息{img_note}\n{text.strip()[:1500]}"
        )

    def _ai_assign(self, text, projects, kw, hits, images, timeline, upcoming, examples, active) -> Assignment | None:
        images = list(images)[-3:]
        after = [] if images else [p for t in upcoming[:1] for p in split_local_images(t)[1]][:2]  # 先说话、后补截图
        prompt = self.build_ai_prompt(text, projects, kw, hits, len(images or after), timeline, upcoming, examples, active, bool(after))
        try:
            raw = (self.ai_call(prompt, images or after) if images or after else self.ai_call(prompt)) if self.ai_call else ""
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
        basis = str(data.get("basis") or "").strip().lower()
        # 截图里的单号 / 群名是硬证据：AI 只凭「刚聊过」下的结论与它矛盾时，以截图为准；消息文字点了名的听 AI 的
        img = data.get("image") if images and isinstance(data.get("image"), dict) else {}
        if str(img.get("kind") or "").lower() in ("chat", "jira"):
            found = [h for f in ("ids", "title") for h in self.rule_hits(str(img.get(f) or ""))[:2]]
            by_id = [h for h in found if h[1] == "jira"] or found
            if len({h[0].path for h in by_id}) == 1:
                p, _k, why = by_id[0]
                same = bool(name) and self.registry.find_by_name(name) is p
            else:
                p, why, same = None, "", False
            if p is not None and (same or (not hits and (basis in ("", "context") or not name))):
                return Assignment(project=p, confidence=max(0.95, conf if same else 0), source="image", reason=f"截图里{why}", kind=kind if same else "new", basis="explicit")
        if basis == "context":
            conf = min(conf, 0.8)  # 只是承接上文，没有实际线索：照样派，但回复里会提示可改派
        if not name and basis == "context":
            # 认出了在接哪一条，却没写项目：按那一条的项目算
            try:
                name = str(timeline[int(data.get("reply_to") or 0) - 1].get("project") or "") if int(data.get("reply_to") or 0) > 0 else ""
            except (TypeError, ValueError, IndexError):
                name = ""
            conf = 0.7 if name else conf
        multi, parts, leftover = self._parse_parts(data)
        if len(multi) >= 2:
            return Assignment(project=multi[0], confidence=conf, source="ai", reason=reason, kind=kind, basis=basis, projects=multi, parts=parts, leftover=leftover)
        if name == GENERAL:
            return Assignment(source="general", confidence=conf, reason=reason or "通用问题", general=True, kind=kind, basis=basis)
        proj = self.registry.find_by_name(name) if name else None
        if proj is None:
            return Assignment(source="ai", confidence=min(conf, 0.3), reason=reason or "AI 未能确定项目", kind=kind)
        return Assignment(project=proj, confidence=conf, source="ai", reason=reason, kind=kind, basis=basis)


    def _parse_parts(self, data: dict[str, Any]) -> tuple[list[Project], dict[str, dict[str, str]], list[str]]:
        multi: list[Project] = []
        parts: dict[str, dict[str, str]] = {}
        leftover: list[str] = []
        for x in data.get("parts") or data.get("projects") or []:
            x = x if isinstance(x, dict) else {"project": x}
            p = self.registry.find_by_name(str(x.get("project") or ""))
            text = str(x.get("text") or "").strip()
            if p is None:
                leftover += [text] if text else []
                continue
            if p.path not in parts:
                multi.append(p)
                parts[p.path] = {"text": text, "kind": str(x.get("kind") or "").strip().lower()}
            elif text:
                parts[p.path]["text"] = f"{parts[p.path]['text']}；{text}".strip("；")
        return multi, parts, leftover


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


def make_cli_ai_call(executor: Any, *, model: str = "haiku", cwd: str = "", timeout_sec: int = 90, attempt_sec: int = 30, on_usage=None, on_error=None,
                     retry_delays: tuple[float, ...] = (3, 8, 15)) -> Callable[[str], str]:
    """用网关现有 ClaudeExecutor 以无工具模式调用小模型做路由判定。

    CLI 自动升级时会有几十秒找不到命令，所以失败要等一会儿重试；正常几秒就有结果，偶尔会整个卡死，
    所以单次只等 attempt_sec，别让一次卡死耗光总时限 timeout_sec。原因通过 on_error(错误, 是否已放弃) 上报。"""

    def _call(prompt: str, images: list[str] | None = None) -> str:
        deadline = time.monotonic() + timeout_sec
        for delay in (*retry_delays, None):
            res = _once(prompt, images, max(10, int(min(attempt_sec, deadline - time.monotonic()))))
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

    def _once(prompt: str, images: list[str] | None, limit: int) -> Any:
        res = executor.run(
            prompt,
            cwd=cwd,
            model=model,
            effort="",
            tool_mode="none",
            timeout_sec=limit,
            task_id=f"route-{int(time.time() * 1000)}",
            **({"images": images} if images else {}),
        )
        if on_usage is not None and (getattr(res, "tokens", None) or getattr(res, "cost_usd", None) is not None):
            try:
                on_usage(res)
            except Exception:
                pass
        return res

    return _call
