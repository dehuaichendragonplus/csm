"""项目规则：把你对自主任务的打回 / 放弃理由 / 补充说明，提炼成可长期复用的项目规则，下次派活自动带上。

规则存在 dashboard/autorun_rules/<项目>.md，一行一条（`- 规则内容  〔来源 任务号 日期〕`），可以在面板里直接编辑。
"""
import json
import os
import re
import threading
from datetime import datetime

import agent

import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
RULES_DIR = os.path.join(platform_compat.default_data_dir(), "autorun_rules")
MAX_RULES = 40
_lock = threading.Lock()

LEARN_PROMPT = """你在帮用户维护「项目长期规则」：AI 在后台自主处理任务时必须遵守的约定。
下面是他对一次自主任务的反馈。请判断里面有没有**可以推广到这个项目以后其他任务**的规则。

项目：{project}
任务：{title}
反馈类型：{kind}
反馈原文：
{text}

已有规则：
{existing}

要求：
- 只提炼长期有效、可推广的约定（代码规范、框架用法、目录禁区、提交习惯、命名、哪些东西不要动、验证方式等）；
- 只针对这一次任务的具体修改意见（「这里改成 3」「按钮挪到左边」）不是规则，不要提炼；
- 和已有规则重复或被已有规则覆盖的不要再写；与已有规则冲突时，在 replace 里给出要被替换的旧规则原文；
- 每条规则一句话，祈使句，具体可执行，不超过 60 字；
- 拿不准的宁可不写。

只输出一个 JSON：{{"rules": ["新规则", ...], "replace": [{{"old": "旧规则原文", "new": "新规则"}}], "reason": "一句话说明"}}"""


def path_of(project):
    safe = re.sub(r"[^\w\-.]", "_", project or "未识别")
    return os.path.join(RULES_DIR, safe + ".md")


def read(project):
    p = path_of(project)
    if not os.path.exists(p):
        return ""
    with open(p, encoding="utf-8") as f:
        return f.read()


def items(project):
    return [l[2:].strip() for l in read(project).splitlines() if l.startswith("- ")]


def bare(rule):
    return re.sub(r"\s*〔[^〕]*〕\s*$", "", rule).strip()


def save(project, text):
    os.makedirs(RULES_DIR, exist_ok=True)
    lines = [l.rstrip() for l in (text or "").splitlines() if l.strip()]
    lines = [l if l.startswith("- ") else "- " + l.lstrip("-* ").strip() for l in lines]
    with _lock, open(path_of(project), "w", encoding="utf-8") as f:
        f.write("\n".join(lines[:MAX_RULES]) + ("\n" if lines else ""))


def prompt_block(project):
    rs = [bare(r) for r in items(project)]
    if not rs:
        return ""
    return ("\n\n本项目长期规则（来自负责人过去对自主任务的反馈，必须遵守；与任务要求冲突时在 questions 里说明）：\n"
            + "\n".join(f"- {r}" for r in rs))


def all_projects():
    if not os.path.isdir(RULES_DIR):
        return {}
    out = {}
    for fn in sorted(os.listdir(RULES_DIR)):
        if fn.endswith(".md"):
            proj = fn[:-3]
            out[proj] = items(proj)
    return out


def learn(project, title, tid, kind, text, on_done=None):
    """后台提炼，不阻塞审批"""
    text = (text or "").strip()
    if len(text) < 6:
        return

    def work():
        existing = items(project)
        ok, out, _, cost = agent.call_claude(
            LEARN_PROMPT.format(project=project, title=title, kind=kind, text=text[:3000],
                                existing="\n".join(f"- {bare(r)}" for r in existing) or "（暂无）"),
            HERE, tools=False, timeout=180, purpose="rules")
        added, replaced = [], []
        if ok:
            m = re.search(r"\{.*\}", out, re.S)
            try:
                js = json.loads(m.group(0)) if m else {}
            except ValueError:
                js = {}
            tag = f"〔来源 {tid} {datetime.now().strftime('%m-%d')}〕"
            cur = list(existing)
            for r in js.get("replace") or []:
                old, new = (r.get("old") or "").strip(), (r.get("new") or "").strip()
                for n, x in enumerate(cur):
                    if old and new and bare(x) == old:
                        cur[n] = f"{new}  {tag}"
                        replaced.append((old, new))
            have = {bare(x) for x in cur}
            for r in js.get("rules") or []:
                r = str(r).strip()
                if r and r not in have and len(r) <= 120:
                    cur.append(f"{r}  {tag}")
                    added.append(r)
            if added or replaced:
                save(project, "\n".join("- " + x for x in cur))
        if on_done:
            on_done(ok, added, replaced, cost, out if not ok else "")

    threading.Thread(target=work, daemon=True).start()
