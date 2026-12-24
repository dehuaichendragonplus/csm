"""越用越聪明：从日常使用中持续学习（全部本地计算，不消耗 token）。

1. 隐式反馈：引用回复、面板回复、自动执行 → 是我的；判给我但 7 天没动 → 弱否定
2. 人物关系：谁常给我派活、谁的消息很少涉及我（角色由画像提炼时 AI 顺带归纳）
3. 模块归属：按提交说明里的模块词统计各仓库「这块是谁写的」
4. 相似先例：每条待研判消息附 2~3 条最相近的已确认判定，代替整表纠正记录
5. 本地预过滤：同群同人同模板的消息被稳定判为「不是我的」后直接跳过 AI
6. 低置信度一键确认（标记在 server 里，这里只给阈值）
7. 每周复盘：研判准确率、漏判、误判；准确率下降时触发画像重新提炼
8. 结果回流：已处理需求关联到我随后的提交，下次同类需求直接指向上次改的地方
"""
import hashlib
import json
import math
import os
import re
import subprocess
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import platform_compat

DATA_DIR = platform_compat.default_data_dir()
STATE_FILE = os.path.join(DATA_DIR, "learning.json")
MODULE_FILE = os.path.join(DATA_DIR, "module_index.json")

LOOKBACK_DAYS = 90
STALE_DAYS = 7                  # 判给我但这么多天没处理 → 弱否定
RULE_MIN_SAMPLES = 6            # 同一模板至少这么多次一致判「不是我的」才学成规则
ASK_LOW, ASK_HIGH = 0.35, 0.65  # 置信度落在这个区间的交给我一键确认
MODULE_TTL = 12 * 3600
REFRESH_SEC = 600

_lock = threading.Lock()
_snap = {"at": 0.0, "labels": {}, "rules": {}, "people": [], "review": {}, "cases": [], "outcomes": {}}
_modules = {"at": 0.0, "repos": {}}

CJK_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
EN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")
CC_PREFIX = re.compile(r"^\s*(\w+)(?:\(([^)]{1,40})\))?!?\s*[:：]\s*")
STOP = set("""修复 新增 优化 更新 提交 调整 增加 删除 支持 问题 功能 相关 处理 修改 完善 实现 配置 代码 文件 版本 一下 以及 导致 显示 不能 没有 可以 需要 进行 现在 已经 这个 那个 我们 你们 他们 时候 然后 因为 所以 但是 如果 还是 就是 一个 一些 什么 怎么 自己 已经 目前
玩家 价格 里的 一直 可能 设备 内存 地区 发布 来源 情绪 类型 负面 正面 最近 游戏 时间 帮忙 看下 看看 一下子
feat fix chore docs refactor test style perf build merge update add remove the and for with from into""".split())


# ---------------- 基础工具 ----------------

def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _ts(e):
    s = (e.get("create_time") or e.get("t") or "")[:19]
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return 0.0


def body(text):
    """去掉转发/引用/链接/图片后的正文"""
    t = (text or "").split("\n[转发]")[0].split("\n[引用]")[0]
    t = re.sub(r"\[图片\s+mediaId=[^\]]+\]", " ", t)
    return re.sub(r"https?://\S+", " ", t).strip()


def grams(text, lo=2, hi=4):
    """中文 2~4 字片段 + 英文单词，用于相似度与模块匹配"""
    out = set()
    for run in CJK_RUN.findall(text or ""):
        for n in range(lo, hi + 1):
            for i in range(0, max(0, len(run) - n + 1)):
                out.add(run[i:i + n])
    out |= {w.lower() for w in EN_WORD.findall(text or "")}
    return {g for g in out if g not in STOP}


def signature(e):
    """消息模板签名：同群 + 同发送者 + 首行骨架（数字归一）。机器人播报、固定格式通知会落到同一签名"""
    first = body(e.get("content")).split("\n", 1)[0].strip()
    first = re.sub(r"\d+", "#", first)
    first = re.sub(r"\s+", " ", first)[:24]
    return f'{e.get("chat") or ""}|{e.get("sender") or ""}|{first}'


# ---------------- 1. 隐式反馈 ----------------

def implicit_labels(events, verdicts, overrides, handled, replies, tasks, me, now=None):
    """从日常操作推断「是不是我的」：mid -> {"label": bool, "src": str, "w": 权重}"""
    now = now or time.time()
    me = set(me or [])
    out = {}
    by_conv = defaultdict(list)
    for e in events:
        by_conv[e.get("conversation_id")].append(e)
    # 我在群里引用回复了某条消息
    for e in events:
        if e.get("sender") not in me or not e.get("quoted_sender"):
            continue
        q = (e.get("content") or "").split("\n[引用] ", 1)
        if len(q) < 2:
            continue
        qtext = q[1].split(":", 1)[-1].split("：", 1)[-1].strip()[:20]
        if not qtext:
            continue
        cands = [c for c in by_conv.get(e.get("conversation_id"), [])
                 if c.get("sender") == e["quoted_sender"] and _ts(c) <= _ts(e) and qtext in (c.get("content") or "")]
        if cands:
            out[cands[-1]["message_id"]] = {"label": True, "src": "我引用回复了", "w": 1.0}
    for mid in (replies or {}):
        out[mid] = {"label": True, "src": "我在面板里回复了", "w": 1.0}
    for t in tasks or []:
        for mid in ((t.get("meta") or {}).get("ids") or []):
            out[mid] = {"label": True, "src": "进了自动执行", "w": 1.0}
    # 判给我但长期没动：弱否定
    ev_by_id = {e.get("message_id"): e for e in events}
    for mid, v in (verdicts or {}).items():
        if mid in out or mid in (overrides or {}) or mid in (handled or {}):
            continue
        if not v.get("is_req") or v.get("fallback") or v.get("merge_into"):
            continue
        e = ev_by_id.get(mid)
        if e and now - _ts(e) > STALE_DAYS * 86400:
            out[mid] = {"label": False, "src": f"判给我但 {STALE_DAYS} 天未处理", "w": 0.5}
    return out


def merged_labels(implicit, overrides):
    """手动认领/否决优先于隐式信号"""
    out = dict(implicit or {})
    for mid, val in (overrides or {}).items():
        out[mid] = {"label": bool(val), "src": "手动认领" if val else "手动否决", "w": 1.5}
    return out


# ---------------- 2. 人物关系 ----------------

def people_stats(events, labels, verdicts, me, top=8):
    """每个发送者：消息数、判给我的数、我回复 TA 的数"""
    me = set(me or [])
    st = defaultdict(lambda: {"n": 0, "mine": 0, "replied": 0, "projects": Counter(), "samples": [], "odid": ""})
    for e in events:
        s = e.get("sender") or ""
        if not s or s in me or e.get("kind") == "all-direct":
            continue
        d = st[s]
        d["n"] += 1
        d["odid"] = e.get("sender_odid") or d["odid"]
        mid = e.get("message_id")
        lab = labels.get(mid)
        v = verdicts.get(mid) or {}
        if (lab and lab["label"]) or (not lab and v.get("is_req") and not v.get("fallback")):
            d["mine"] += 1
        if e.get("chat"):
            d["projects"][e["chat"]] += 1
        b = body(e.get("content"))
        if b and len(d["samples"]) < 3 and len(b) > 6:
            d["samples"].append(b[:60].replace("\n", " "))
    for e in events:
        if e.get("sender") in me and e.get("quoted_sender") in st:
            st[e["quoted_sender"]]["replied"] += 1
    rows = [{"name": k, "n": v["n"], "mine": v["mine"], "replied": v["replied"], "odid": v["odid"],
             "chats": [c for c, _ in v["projects"].most_common(2)], "samples": v["samples"]}
            for k, v in st.items() if v["n"] >= 3]
    rows.sort(key=lambda r: (r["mine"] + r["replied"], r["n"]), reverse=True)
    return rows[:40]


def people_line(rows):
    give = [r for r in rows if r["mine"] + r["replied"] >= 2][:6]
    rare = [r for r in rows if r["n"] >= 15 and r["mine"] == 0 and r["replied"] == 0][:5]
    parts = []
    if give:
        parts.append("常给我派活：" + "、".join(f'{r["name"]}({r["mine"]}/{r["n"]})' for r in give))
    if rare:
        parts.append("很少涉及我：" + "、".join(f'{r["name"]}(0/{r["n"]})' for r in rare))
    return "；".join(parts)


def people_source(rows, limit=15, titles=None):
    """给画像提炼用的人物材料：角色以钉钉职位为准，没有职位的才由 AI 归纳"""
    titles = titles or {}
    return "\n".join(f'{r["name"]}｜{"钉钉职位 " + titles[r["name"]] + "｜" if titles.get(r["name"]) else ""}常在 {"、".join(r["chats"])}｜{r["n"]} 条，判给我 {r["mine"]}，我回复 {r["replied"]}｜例：'
                     + " / ".join(r["samples"]) for r in rows[:limit])


# ---------------- 3. 模块归属 ----------------

def _git(args, cwd, timeout=60):
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        return p.stdout if p.returncode == 0 else ""
    except Exception:
        return ""


def build_module_index(repo, days=730):
    """统计仓库提交说明里的模块词：词 -> {作者: 次数}，只保留有区分度的词"""
    out = _git(["log", "--all", f"--since={days}.days", "--no-merges", "--format=%ae\t%an\t%s"], repo, timeout=120)
    rows = [l.split("\t", 2) for l in out.splitlines() if l.count("\t") >= 2]
    total = len(rows)
    terms = defaultdict(Counter)
    names = {}
    for email, name, subj in rows:
        names[email.lower()] = name
        m = CC_PREFIX.match(subj)
        g = grams(subj[m.end():] if m else subj)
        if m and m.group(2):
            g.add(m.group(2).strip().lower())
        for t in g:
            terms[t][email.lower()] += 1
    cap = max(8, int(total * 0.06))  # 太常见的词没有区分度
    keep = {t: dict(c) for t, c in terms.items() if 3 <= sum(c.values()) <= cap}
    return {"total": total, "terms": keep, "names": names}


def ensure_modules(repos_by_project, force=False):
    """repos_by_project: {项目: [仓库路径]}；按 HEAD 变化与 12 小时有效期增量重建"""
    cache = _load(MODULE_FILE, {"repos": {}})
    changed = False
    for proj, repos in repos_by_project.items():
        for r in repos:
            head = _git(["rev-parse", "HEAD"], r, timeout=10).strip()
            old = cache["repos"].get(r) or {}
            if not force and old.get("head") == head and time.time() - old.get("at", 0) < MODULE_TTL * 14:
                continue
            if not force and old and time.time() - old.get("at", 0) < MODULE_TTL:
                continue
            idx = build_module_index(r)
            cache["repos"][r] = {"project": proj, "head": head, "at": time.time(), **idx}
            changed = True
    if changed:
        try:
            _save(MODULE_FILE, cache)
        except OSError:
            pass
    with _lock:
        _modules.update(at=time.time(), repos=cache["repos"])
    return cache["repos"]


def _core_text(text):
    """模块匹配只看正文：去掉机器人卡片里「•设备/价格/地区…」这类元数据行"""
    return "\n".join(l for l in body(text).splitlines() if not l.strip().startswith(("•", "·", "-")))


def _overlap(a, b):
    return any(a[i:i + 2] in b for i in range(len(a) - 1))


def module_hint(text, project, my_ids, max_terms=2):
    """消息提到的模块在本项目仓库里主要是谁写的"""
    if not project:
        return ""
    with _lock:
        repos = [v for v in _modules["repos"].values() if v.get("project") == project]
    if not repos:
        return ""
    g = grams(_core_text(text))
    found = []
    for idx in repos:
        for t in g & set(idx["terms"]):
            c = idx["terms"][t]
            found.append((len(t) * 2 - math.log(1 + sum(c.values())), t, c, idx["names"]))
    if not found:
        return ""
    found.sort(reverse=True)
    mine_ids = {m.lower() for m in my_ids or []}
    seen, parts = set(), []
    for _, t, c, names in found:
        if any(_overlap(t, s) for s in seen):  # 同一个词的重叠片段只取一个
            continue
        seen.add(t)
        tot = sum(c.values())
        is_me = lambda a: a in mine_ids or names.get(a, "").lower() in mine_ids
        mine = sum(n for a, n in c.items() if is_me(a))
        others = [(names.get(a, a.split("@")[0]), n) for a, n in Counter(c).most_common() if not is_me(a)][:2]
        parts.append(f"『{t}』{tot} 次提交：我 {mine}" + "".join(f"、{n} {k}" for n, k in others))
        if len(parts) >= max_terms:
            break
    return "；".join(parts)


# ---------------- 4. 相似先例 ----------------

def build_cases(events, labels, verdicts, project_of, outcomes):
    ev = {e.get("message_id"): e for e in events}
    cases = []
    for mid, lab in labels.items():
        e = ev.get(mid)
        if not e:
            continue
        v = verdicts.get(mid) or {}
        b = body(e.get("content"))
        cases.append({"id": mid, "chat": e.get("chat") or "", "sender": e.get("sender") or "",
                      "project": project_of(e.get("chat") or "", e.get("content") or ""),
                      "label": lab["label"], "src": lab["src"], "text": b[:40].replace("\n", " "),
                      "grams": grams(b), "title": v.get("title") or "",
                      "outcome": (outcomes.get(mid) or {}).get("commits") or []})
    return cases


def similar_cases(e, cases, project="", k=3, min_score=2.5):
    g = grams(body(e.get("content")))
    scored = []
    for c in cases:
        if c["id"] == e.get("message_id"):
            continue
        s = 0.0
        if c["chat"] == e.get("chat"):
            s += 1.5
        if c["sender"] and c["sender"] == e.get("sender"):
            s += 1.5
        if project and c["project"] == project:
            s += 0.5
        if g and c["grams"]:
            s += 5 * len(g & c["grams"]) / max(1, len(g | c["grams"]))
        if s >= min_score:
            scored.append((s, c))
    scored.sort(key=lambda x: -x[0])
    return [c for _, c in scored[:k]]


def case_line(c):
    tag = "是我的" if c["label"] else "不是我的"
    s = f'[{c["chat"]}·{c["sender"]}]「{c["text"]}」→ {tag}（{c["src"]}）'
    if c["label"] and c.get("outcome"):
        s += "；上次处理改了：" + "；".join(c["outcome"][:2])
    return s


# ---------------- 5. 本地预过滤 ----------------

def learn_rules(events, verdicts, labels, prev_rules, epoch_ts=0.0):
    """同一模板（签名）被稳定判为「不是我的」→ 学成跳过规则。只学否定，人工认领过一次就失效"""
    ev = {e.get("message_id"): e for e in events}
    stat = defaultdict(lambda: {"neg": 0, "pos": 0, "human_pos": 0, "last": ""})
    for mid, e in ev.items():
        sig = signature(e)
        lab = labels.get(mid)
        v = verdicts.get(mid) or {}
        if lab:
            if lab["label"]:
                stat[sig]["pos"] += 1
                stat[sig]["human_pos"] += 1
            else:
                stat[sig]["neg"] += 1
        elif v and not v.get("fallback") and not v.get("auto_rule") and (v.get("ts") or 0) >= epoch_ts:
            if v.get("is_req"):
                stat[sig]["pos"] += 1
            else:
                stat[sig]["neg"] += 1
        else:
            continue
        stat[sig]["last"] = max(stat[sig]["last"], (e.get("create_time") or "")[:16])
    rules = {}
    for sig, s in stat.items():
        old = (prev_rules or {}).get(sig) or {}
        if s["neg"] >= RULE_MIN_SAMPLES and s["pos"] == 0:
            rules[sig] = {"n": s["neg"], "last": s["last"], "disabled": bool(old.get("disabled")),
                          "since": old.get("since") or datetime.now().strftime("%Y-%m-%d %H:%M")}
        elif old.get("disabled"):
            rules[sig] = {**old, "n": s["neg"], "stale": True}  # 记住我手动撤销过的
    return rules


def rule_for(e):
    with _lock:
        r = _snap["rules"].get(signature(e))
    return signature(e) if r and not r.get("disabled") and not r.get("stale") else ""


# ---------------- 7. 每周复盘 ----------------

def _week_start(now):
    d = datetime.fromtimestamp(now)
    return (d - timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def review(events, verdicts, labels, now=None):
    now = now or time.time()
    ws = _week_start(now)
    ev = {e.get("message_id"): e for e in events}

    def period(a, b):
        judged = hit = wrong = missed = auto = 0
        for mid, v in verdicts.items():
            e = ev.get(mid)
            if not e or not (a <= _ts(e) < b) or v.get("fallback"):
                continue
            if v.get("auto_rule"):
                auto += 1
            lab = labels.get(mid)
            if v.get("is_req") and not v.get("merge_into"):
                judged += 1
                if lab and not lab["label"]:
                    wrong += 1
                elif lab and lab["label"]:
                    hit += 1
            elif lab and lab["label"]:
                missed += 1
        labeled = hit + wrong
        prec = round(hit / labeled, 2) if labeled else None
        return {"judged": judged, "confirmed": hit, "wrong": wrong, "missed": missed, "auto_skipped": auto,
                "precision": prec, "labeled": labeled}

    cur, prev = period(ws, now + 1), period(ws - 7 * 86400, ws)
    return {"this": cur, "last": prev, "text": review_text(cur, prev)}


def review_text(cur, prev):
    def f(p):
        s = f'判给我 {p["judged"]} 条，确认 {p["confirmed"]}、误判 {p["wrong"]}、漏判 {p["missed"]}'
        if p["precision"] is not None:
            s += f'，准确率 {int(p["precision"] * 100)}%'
        if p["auto_skipped"]:
            s += f'，本地规则跳过 {p["auto_skipped"]} 条'
        return s
    return f"本周：{f(cur)}；上周：{f(prev)}"


def quality_drop(rev):
    """准确率明显下降或漏判偏多 → 值得重新提炼画像"""
    cur = (rev or {}).get("this") or {}
    if cur.get("labeled", 0) >= 8 and (cur.get("precision") or 1) < 0.7:
        return f'本周研判准确率降到 {int(cur["precision"] * 100)}%'
    if cur.get("missed", 0) >= 3:
        return f'本周漏判 {cur["missed"]} 条'
    return ""


# ---------------- 8. 结果回流 ----------------

def _handled_ts(val, ref_ts):
    """handled 记录为 'MM-DD HH:MM'，按消息时间补年份"""
    try:
        y = datetime.fromtimestamp(ref_ts).year
        t = datetime.strptime(f"{y}-{val}", "%Y-%m-%d %H:%M").timestamp()
        return t if t >= ref_ts - 86400 else datetime.strptime(f"{y + 1}-{val}", "%Y-%m-%d %H:%M").timestamp()
    except Exception:
        return ref_ts + 3 * 86400


def record_outcomes(events, labels, verdicts, handled, repos_by_project, authors, project_of, known):
    """已处理且属于我的需求 → 消息之后到处理后 1 天内我在该项目的提交"""
    out = dict(known or {})
    ev = {e.get("message_id"): e for e in events}
    for mid, hv in (handled or {}).items():
        if mid in out:
            continue
        e = ev.get(mid)
        lab = labels.get(mid)
        v = verdicts.get(mid) or {}
        if not e or not ((lab and lab["label"]) or (not lab and v.get("is_req"))):
            continue
        proj = v.get("project") or project_of(e.get("chat") or "", e.get("content") or "")
        a, b = _ts(e), _handled_ts(hv, _ts(e)) + 86400
        subs = []
        for r in repos_by_project.get(proj, []):
            for au in authors:
                o = _git(["log", "--all", "--no-merges", f"--since=@{int(a)}", f"--until=@{int(b)}",
                          f"--author={au}", "--format=%s", "-n", "10"], r, timeout=30)
                subs += [s.strip()[:60] for s in o.splitlines() if s.strip()]
        out[mid] = {"project": proj, "title": v.get("title") or body(e.get("content"))[:30],
                    "commits": list(dict.fromkeys(subs))[:5], "at": time.time()}
    return out


# ---------------- 汇总刷新 ----------------

def profile_epoch(notes, distilled_at):
    return hashlib.sha1(f"{notes}|{distilled_at}".encode()).hexdigest()[:12]


def refresh(ctx, force=False):
    """ctx: events, verdicts, overrides, handled, replies, tasks, me, my_ids, project_of, repos_by_project,
    authors, notes, distilled_at。每 REFRESH_SEC 秒最多重算一次"""
    with _lock:
        if not force and time.time() - _snap["at"] < REFRESH_SEC:
            return dict(_snap)
    st = _load(STATE_FILE, {})
    epoch = profile_epoch(ctx.get("notes", ""), ctx.get("distilled_at", ""))
    if st.get("epoch") != epoch:  # 画像变了：之前 AI 的判定不再作为规则依据，规则重新学
        st.update(epoch=epoch, epoch_ts=time.time() if st.get("epoch") else 0.0)
    events, verdicts = ctx.get("events") or [], ctx.get("verdicts") or {}
    imp = implicit_labels(events, verdicts, ctx.get("overrides"), ctx.get("handled"), ctx.get("replies"),
                          ctx.get("tasks"), ctx.get("me"))
    labels = merged_labels(imp, ctx.get("overrides"))
    try:
        ensure_modules(ctx.get("repos_by_project") or {})
    except Exception:
        pass
    outcomes = st.get("outcomes") or {}
    try:
        outcomes = record_outcomes(events, labels, verdicts, ctx.get("handled"), ctx.get("repos_by_project") or {},
                                   ctx.get("authors") or [], ctx["project_of"], outcomes)
    except Exception:
        pass
    rules = learn_rules(events, verdicts, labels, st.get("rules") or {}, st.get("epoch_ts") or 0.0)
    rows = people_stats(events, labels, verdicts, ctx.get("me"))
    rev = review(events, verdicts, labels)
    cases = build_cases(events, labels, verdicts, ctx["project_of"], outcomes)
    st.update(rules=rules, outcomes=outcomes, review=rev, implicit=len(imp), labels=len(labels),
              updated_at=datetime.now().strftime("%Y-%m-%d %H:%M"))
    try:
        _save(STATE_FILE, st)
    except OSError:
        pass
    with _lock:
        _snap.update(at=time.time(), labels=labels, rules=rules, people=rows, review=rev, cases=cases,
                     outcomes=outcomes, my_ids=list(ctx.get("my_ids") or []))
        return dict(_snap)


def snapshot():
    with _lock:
        return dict(_snap)


def set_rule(sig, disabled):
    st = _load(STATE_FILE, {})
    r = (st.get("rules") or {}).get(sig)
    if not r:
        return False
    r["disabled"] = bool(disabled)
    _save(STATE_FILE, st)
    with _lock:
        if sig in _snap["rules"]:
            _snap["rules"][sig]["disabled"] = bool(disabled)
    return True


def hints(e, project):
    """给研判提示词的逐条线索：模块归属 + 相似先例"""
    with _lock:
        cases, my_ids = _snap["cases"], _snap.get("my_ids") or []
    out = []
    m = module_hint(e.get("content"), project, my_ids)
    if m:
        out.append(f"模块线索: {m}")
    sim = similar_cases(e, cases, project)
    if sim:
        out.append("相似先例: " + " | ".join(case_line(c) for c in sim))
    return out


def payload():
    s = _load(STATE_FILE, {})
    snap = snapshot()
    rules = [{"sig": k, **v} for k, v in (s.get("rules") or {}).items()]
    rules.sort(key=lambda r: (bool(r.get("disabled") or r.get("stale")), -r.get("n", 0)))
    with _lock:
        mods = {r: {"project": v.get("project"), "total": v.get("total"), "terms": len(v.get("terms") or {})}
                for r, v in _modules["repos"].items()}
    return {"updated_at": s.get("updated_at") or "", "review": s.get("review") or {}, "rules": rules,
            "implicit": s.get("implicit", 0), "labels": s.get("labels", 0),
            "outcomes": len(s.get("outcomes") or {}), "people": snap.get("people") or [],
            "people_line": people_line(snap.get("people") or []), "modules": mods}
