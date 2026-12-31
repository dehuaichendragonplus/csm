"""钉钉需求的 AI 研判与提炼（由 server.py 调用）

流程：
  1. 规则粗筛（monitor.classify，读取时重算，规则改了历史消息也跟着更新）
  2. 候选 = 规则命中 ∪ @我 ∪ 别人发给我的单聊 ∪ 项目群里带关键词且没 @他人 的消息
  3. 每 20 秒把还没研判的候选按批（≤12 条，带同会话上文）交给 `claude -p`，
     判定是不是需要我处理的需求，并提炼成「标题 / 要点 / 我要做什么 / 优先级 / 截止」
  4. 结果存 ai_reqs.json；AI 确认的新需求弹横幅（用提炼后的标题）
  AI 不可用（如 CLI 未登录）时退回规则结果，并对规则命中的新消息照常通知。
"""
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta

import agent
import handling
import media
import learning
import workprofile
import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA_DIR = platform_compat.default_data_dir()
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import monitor_dws as base  # noqa: E402

EVENTS = os.path.join(DATA_DIR, "logs", "events.jsonl")
STORE = os.path.join(DATA_DIR, "ai_reqs.json")
LOOKBACK_DAYS = 3
BATCH = 12
NOTIFY_WINDOW_MIN = 30  # 只对这么久以内的消息弹通知，避免补研判历史时刷屏

lock = threading.Lock()
verdicts = {}  # message_id -> verdict
status = {"state": "starting", "msg": "", "at": None, "pending": 0}
_cfg = base.load_config()
_me = []


def load():
    global verdicts
    try:
        with open(STORE, encoding="utf-8") as f:
            verdicts = json.load(f)
    except Exception:
        verdicts = {}
    load_img_desc()


def save():
    tmp = STORE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(verdicts, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STORE)


def set_me(names):
    global _me
    _me = [n for n in names if n]


# 由 server 注入：我负责的项目列表、文本归属项目
PROJECTS = lambda: []
PROJECT_OF = lambda *t: ""
ALIASES = lambda: []          # [(项目名, [别名...])]，server 注入
IMG_STORE = os.path.join(DATA_DIR, "img_desc.json")
img_desc = {}                 # message_id → AI 识图描述（纯图片消息靠它判断项目和内容）
OVERRIDES = lambda: {}  # message_id -> True(认领为我的)/False(不是我的)
HANDLE_OVERRIDES = lambda: {}  # 需求根消息 id -> 我改过的处理方式（handling.MODES 的键）
GATEWAY_BOT = lambda: ("", "")  # 由 server 注入：(AI 网关所在群的会话 id, 网关机器人的名字)
ACK = lambda e: None    # 由 server 注入：在原消息上贴「OK」，告诉提需求的人已收到
CONTEXT = lambda: {}    # 由 server 注入：{"state": state.json, "tasks": [自动执行任务]}
UI_RE = re.compile(r"psd|psb|figma|效果图|设计稿|换皮|换界面|界面替换|替换界面|ui\s*替换|替换\s*ui|切图|还原.{0,6}界面|界面.{0,6}还原|新界面|改版界面", re.I)


DESIGN_FILE_RE = re.compile(r"\[文件\]\s*([^\n]+?\.(?:psd|psb|fig|sketch|xd))(?=\s|$)", re.I)
# 钉钉给媒体 / 文件消息附带的随机 id 和下载提示：不是正文，匹配关键词前要去掉（随机串里会碰巧出现 psd）
MEDIA_NOISE_RE = re.compile(r"\(mediaId=[^)]*\)|\bfileId:\s*\S+|注意：如需下载[^\n]*")
COMPANION_SECS = 600          # 设计稿前后这么久内、同一个人发的纯图片，算它的效果图


def design_file(e):
    """消息是设计稿文件（PSD / PSB / Figma / Sketch / XD）时返回文件名，否则空"""
    m = DESIGN_FILE_RE.search(e.get("content") or "")
    return m.group(1).strip() if m else ""


def ui_reskin(e):
    """我负责项目里的 PSD/效果图换界面需求：返回项目名，否则空。
    美术直接把设计稿文件发到群里（没有文字、没有 @）也算——文件消息以「[文件]」开头，不能先当系统提示丢掉。"""
    text = MEDIA_NOISE_RE.sub(" ", base.match_text(e.get("content") or ""))
    if not (design_file(e) or UI_RE.search(text)):
        return ""
    if my_role() not in ("", "程序"):   # 按效果图换界面是程序的活，策划/美术等工种不套用这条规则
        return ""
    p = PROJECT_OF(e.get("chat") or "", e.get("content") or "")
    return p if p and p in (PROJECTS() or []) else ""


def my_role():
    prof = workprofile.identity.load_profile(workprofile.PROFILE_FILE)
    return workprofile.jobtitle.my_role(prof, workprofile.load_user().get("notes") or "")


def _ts(e):
    try:
        return datetime.strptime((e.get("create_time") or "")[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


def reskin_hint(e, ctx):
    """给 AI 的换界面线索。设计稿文件本身：说明它就是换界面需求；紧跟设计稿的纯图片：指回设计稿那条。
    没有这条线索时，AI 只看到「一个文件」「一张无上下文的图」，会判成不是需求。"""
    name = design_file(e)
    if name and ui_reskin(e):
        return (f"  设计稿线索: 美术在「{ui_reskin(e)}」的群里发了设计稿文件「{name}」，没有另外的文字说明。"
                f"按效果图替换 / 还原界面是程序的工作：在{(_me or ['我'])[0]}负责的项目里，除非上文明确说是给别人的，"
                f"判 true，title 写成「{ui_reskin(e)} 按设计稿换界面：{os.path.splitext(name)[0][:12]}」\n")
    if not base.MEDIA_RE.search(e.get("content") or "") and "(mediaId=" not in (e.get("content") or ""):
        return ""
    if MEDIA_NOISE_RE.sub(" ", base.match_text(e.get("content") or "")).replace("[图片消息]", "").strip():
        return ""          # 图片带了文字说明：让 AI 按文字判
    t = _ts(e)
    for c in reversed(ctx or []):
        tc = _ts(c)
        if (design_file(c) and ui_reskin(c) and c.get("sender") == e.get("sender") and t is not None and tc is not None
                and abs(t - tc) <= COMPANION_SECS):
            return (f"  设计稿线索: 这张图紧跟同一个人发的设计稿文件「{design_file(c)}」，是它的效果图；"
                    f"和那条是同一个换界面需求，merge_into 填 {c.get('message_id')}\n")
    return ""


def my_aliases():
    """我的名字及去掉姓的叫法（未配置身份时返回空列表，绝不硬编码他人）"""
    out = []
    for n in (_me or []):
        n = str(n or "").strip()
        if not n:
            continue
        out.append(n)
        if len(n) == 3:
            out.append(n[1:])
    return out


def addressed_to_me(e):
    """群消息是否明确指向我：@我、正文点名、引用了我的消息。单聊一律算。"""
    if e.get("kind") == "all-direct" or e.get("mentioned"):
        return True
    text = e.get("content") or ""
    names = my_aliases()
    if any(f"@{n}" in text for n in names):
        return True
    m = re.search(r"\[引用\]\s*([^:：\s]+)\s*[:：]", text)
    if m and m.group(1) in names:
        return True
    return any(n in base.match_text(text) for n in names)


NOISE_REASONS = ("忽略会话", "忽略发送者", "自己发的", "系统提示", "仅图片/链接", "Jira 工作通知")
JIRA_NOTIF_HEAD_RE = re.compile(r"^\s*#\s*JIRA\b", re.I)
JIRA_BROWSE_RE = re.compile(r"/browse/[A-Z][A-Z0-9]*-\d+")


def is_jira_notification(e):
    """Jira 机器人/工作通知消息：已在「我的 Jira」面板独立追踪，不再重复放入「钉钉新需求」。"""
    text = str(e.get("content") or "")
    if JIRA_NOTIF_HEAD_RE.search(text):
        return True
    chat = str(e.get("chat") or "")
    sender = str(e.get("sender") or "")
    if ("工作通知" in chat or "工具人小龙" in sender) and JIRA_BROWSE_RE.search(text):
        return True
    return False


def is_gateway_bot(e):
    """AI 网关机器人在网关群里发的回复和进度播报：是助手在向我汇报，不是谁提的需求（常会 @我，规则和 AI 都容易误判）"""
    group, bot = GATEWAY_BOT()
    return bool(group and bot and e.get("conversation_id") == group and (e.get("sender") or "") == bot)


def scan_new_jira_notices(path, offset):
    """增量读取事件日志 offset 之后新增的完整行，判断其中是否有 Jira 工作通知。

    返回 (是否有新 Jira 通知, 新 offset)。offset 为 None 时只记录当前末尾，不回放历史；
    文件被截断/轮转时从头读；末尾未写完的半行留到下次。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return False, 0
    if offset is None:
        return False, size
    if size < offset:
        offset = 0
    if size == offset:
        return False, offset
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read(size - offset)
    end = chunk.rfind(b"\n")
    if end < 0:
        return False, offset
    found = False
    for raw in chunk[:end].splitlines():
        try:
            e = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(e, dict) and is_jira_notification(e):
            found = True
    return found, offset + end + 1


def rule_eval(e):
    """用当前规则重算一条消息：(是否规则命中, 原因, 是否候选)

    是否「该我处理」由 AI 结合工作画像判定；规则只排除纯噪声（候选=False），
    其余消息都进 AI 候选，规则命中与否只作为 AI 不可用时的兜底和给 AI 的提示。"""
    if is_jira_notification(e):
        return False, "Jira 工作通知", False
    if is_gateway_bot(e):
        return False, "网关机器人播报", False
    kind, sender, text, chat = e.get("kind"), e.get("sender") or "", e.get("content") or "", e.get("chat") or ""
    is_direct = kind == "all-direct"
    me = list(_me or [])
    if not is_direct and not addressed_to_me(e):
        # 群里没 @我、没点名、没引用我：不是我要处理的（我负责项目的换界面需求除外）
        if sender in me:
            return False, "自己发的", False
        if any(k in chat for k in _cfg["ignore_chats"]) or any(s and s in sender for s in _cfg["ignore_senders"]):
            return False, "忽略会话" if any(k in chat for k in _cfg["ignore_chats"]) else "忽略发送者", False
        if design_file(e) and ui_reskin(e):      # 设计稿文件以「[文件]」开头，要赶在噪声过滤之前认出来
            return True, f"PSD/换界面需求（{ui_reskin(e)}）", True
        if base.NOISE_PREVIEW.match(text) or not base.match_text(text).strip():
            return False, "系统提示" if base.NOISE_PREVIEW.match(text) else "仅图片/链接", False
        if ui_reskin(e):
            return True, f"PSD/换界面需求（{ui_reskin(e)}）", True
        return False, "群聊未指向我", True
    if is_direct and sender in me:
        return False, "自己发的", False
    if is_direct and any(s in sender for s in _cfg["ignore_senders"]):
        return False, "忽略发送者", False
    if e.get("mentioned") and not any(f"@{n}" in text for n in me):
        text = f"@{me[0]} " + text
    ok, reason = base.classify(chat, "" if is_direct else sender, text, 1, _cfg, me)
    if not ok and ui_reskin(e) and (reason not in ("忽略会话", "系统提示")
                                    or (reason == "系统提示" and design_file(e))):
        return True, f"PSD/换界面需求（{ui_reskin(e)}）", True
    if ok:
        return True, reason, True
    return False, reason, reason not in NOISE_REASONS


def recent_events(days=LOOKBACK_DAYS):
    if not os.path.exists(EVENTS):
        return []
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    out = []
    with open(EVENTS, encoding="utf-8") as f:
        for line in f.readlines()[-20000 if days > LOOKBACK_DAYS else -8000:]:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if (e.get("create_time") or e.get("t") or "")[:10] >= since:
                out.append(e)
    return out


def clean(text, n=600):
    t = base.MEDIA_RE.sub("[图片]", text or "")
    t = re.sub(r"\n{2,}", "\n", t).strip()
    return t if len(t) <= n else t[:n] + "…"


def corrections():
    """把我在面板上手动认领/否决的消息整理成画像里的纠正记录"""
    ov = OVERRIDES() or {}
    hov = HANDLE_OVERRIDES() or {}
    if not ov and not hov:
        return []
    out = []
    for e in recent_events(days=30):
        mid = e.get("message_id")
        line = f'[{e.get("chat")}] {e.get("sender") or ""}：{clean(e.get("content"), 60).replace(chr(10), " ")}'
        if mid in ov:
            out.append(f'{"认领为我的" if ov[mid] else "判为不是我的"}：{line}')
        if handling.normalize(hov.get(mid)):
            out.append(f'处理方式改为「{handling.MODES[handling.normalize(hov[mid])]}」：{line}')
    return out


def repos_by_project():
    out = {}
    for d in workprofile.local_repos():
        name = os.path.basename(d)
        if not workprofile.is_work(name, workprofile._path_key(d), PROJECT_OF):
            continue
        p = PROJECT_OF(name)
        if p:
            out.setdefault(p, []).append(d)
    return out


def my_ids():
    prof = workprofile.identity.load_profile(workprofile.PROFILE_FILE)
    return [x.lower() for x in dict.fromkeys([prof.get("git_email"), prof.get("git_name"), *(my_aliases() or _me)]) if x]


def learn(force=False):
    """刷新本地学习结果（隐式反馈、人物、模块、先例、规则、复盘、结果回流），不调用 AI"""
    try:
        c = CONTEXT() or {}
        st = c.get("state") or {}
        u = workprofile.load_user()
        mc = workprofile.load_memory_cache()
        prof = workprofile.identity.load_profile(workprofile.PROFILE_FILE)
        return learning.refresh({
            "events": recent_events(days=learning.LOOKBACK_DAYS), "verdicts": dict(verdicts),
            "overrides": st.get("override") or {}, "handled": st.get("handled") or {},
            "replies": st.get("replies") or {}, "tasks": c.get("tasks") or [],
            "me": my_aliases() or _me, "my_ids": my_ids(), "project_of": PROJECT_OF,
            "repos_by_project": repos_by_project(),
            "authors": [a for a in (prof.get("git_email"), prof.get("git_name")) if a],
            "notes": u.get("notes") or "", "distilled_at": str(mc.get("at") or "")}, force=force)
    except Exception as ex:
        status["learn_error"] = str(ex)[:200]
        return learning.snapshot()


def profile_text(force=False):
    try:
        return workprofile.get(my_aliases() or _me, PROJECT_OF, PROJECTS(), dict(verdicts), EVENTS,
                               corrections=corrections(), force=force)
    except Exception as ex:
        return f"（工作画像生成失败：{ex}）"


def hint_lines(e):
    try:
        hs = learning.hints(e, PROJECT_OF(e.get("chat") or "", e.get("content") or ""))
    except Exception:
        hs = []
    return "".join(f"  {h}\n" for h in hs)


def load_img_desc():
    try:
        with open(IMG_STORE, encoding="utf-8") as f:
            img_desc.update(json.load(f))
    except (OSError, ValueError):
        pass


def describe_images(batch):
    """批次里带图片的消息先下载图片让 Sonnet 看一遍，把画面里的项目名 / 界面 / 关键文字写进研判输入。
    没有这一步，「[图片]确实领不了」这种消息 AI 只能按群名瞎猜项目、乱合并到别的需求。"""
    changed = False
    for e in batch:
        mid = e["message_id"]
        if mid in img_desc:
            continue
        imgs = [it for it in media.extract_media(e.get("content") or "") if it["kind"] == "image"][:3]
        if not imgs:
            continue
        paths = []
        for it in imgs:
            it.update(message_id=mid, conversation_id=e.get("conversation_id") or "")
            ok, res = media.download_item(it)
            if ok:
                paths.append(res)
        if not paths:
            continue        # 下载失败不写缓存，下轮再试（media 自带失败冷却）
        ok, text, _, _ = agent.call_claude(
            "用 Read 工具看下面这些图片，然后只输出一到两句中文描述，不要别的话：画面属于哪个游戏/项目"
            "（照抄图里出现的游戏名、包名、项目代号，如「玩家反馈 · merge_match」），是什么界面，图里的关键文字和数字（玩家 ID 等）。\n"
            + "\n".join(paths), media.CACHE_DIR, tools=True, timeout=180, purpose="refine", lean=True)
        if ok and text.strip():
            img_desc[mid] = text.strip()[:400]
            changed = True
    if changed:
        try:
            with open(IMG_STORE, "w", encoding="utf-8") as f:
                json.dump(dict(list(img_desc.items())[-500:]), f, ensure_ascii=False)
        except OSError:
            pass


def alias_lines():
    rows = [f"{n}={'/'.join(a)}" for n, a in (ALIASES() or []) if a]
    return "；".join(rows) or "（未配置）"


MERGE_DROP_NOTE = "｜跨群合并把握不足，已拆开"


def resolve_id(tgt, known):
    """AI 抄消息 id 时会丢掉末尾的「==」或截短几位：能唯一对上已有的 id 就纠正过来，对不上的原样返回"""
    if not tgt or tgt in known:
        return tgt
    key = str(tgt).rstrip("=")
    hits = [k for k in known if k.rstrip("=") == key]
    if len(hits) != 1 and len(key) >= 12:
        hits = [k for k in known if k.startswith(key)]
    return hits[0] if len(hits) == 1 else tgt


def same_project(a, b):
    """两个项目名是不是同一个项目：AI 提炼时会写成「roommatch（ProjectASMR2）」这样的变体，不能只比字符串"""
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    ta, tb = (set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", x)) for x in (a, b))
    if (a in tb or b in ta) and min(len(a), len(b)) >= 3:      # 一个名字完整出现在另一个里（按词，不按子串：RoomMatch ≠ RoomMatch2）
        return True
    pa, pb = PROJECT_OF(a), PROJECT_OF(b)
    return bool(pa) and pa == pb


def reguard(by_id):
    """之前被拆开的合并，用现在的规则重新过一遍：id 抄错的纠正、同项目的认出来之后，能并回去的并回去。
    返回并回去的条数。只做合并，不调用 AI。"""
    n = 0
    for mid in sorted((m for m, v in verdicts.items() if v.get("merge_dropped") and not v.get("merge_into") and m in by_id),
                      key=lambda m: by_id[m].get("create_time") or ""):
        v = verdicts[mid]
        tgt = resolve_id(v["merge_dropped"], verdicts)
        if tgt not in verdicts or tgt == mid or root_of(tgt) == mid:      # 目标不存在，或并过去会绕成一圈
            continue
        v2 = guard_merge(by_id[mid], {**v, "merge_into": tgt}, by_id)
        if v2.get("merge_into"):
            v.update(merge_into=tgt, why=(v.get("why") or "").replace(MERGE_DROP_NOTE, ""))
            v.pop("merge_dropped", None)
            n += 1
    return n


def guard_merge(e, v, by_id):
    """跨会话合并守卫：merge_into 指向别的群/单聊里的需求时，只有 AI 把握很高（≥0.8）且项目一致才保留，
    否则拆成独立需求。避免多项目反馈群里一句「确实领不了」被并进另一个群的同名问题，再被当成 QA 打回去返工。"""
    tgt = v.get("merge_into")
    if not tgt:
        return v
    t = by_id.get(tgt)
    same_conv = t is not None and t.get("conversation_id") == e.get("conversation_id")
    if same_conv:
        return v
    root = root_of(tgt)
    # 那条需求已经有消息在本会话里了（之前合并进去的）：这段讨论就是在说它，不算跨群
    if e.get("conversation_id") and any(root_of(m) == root and (by_id.get(m) or {}).get("conversation_id") == e["conversation_id"]
                                        for m, x in verdicts.items() if x.get("merge_into") and m != e.get("message_id")):
        return v
    conf = v.get("confidence") if isinstance(v.get("confidence"), (int, float)) else 0
    tv = verdicts.get(root) or {}
    tproj = (tv.get("merged") or {}).get("project") or tv.get("project") or ""
    if conf >= 0.8 and same_project(tproj, v.get("project")):
        return v
    v = dict(v, merge_into="", merge_dropped=tgt)
    v["why"] = ((v.get("why") or "") + MERGE_DROP_NOTE)[:60]
    return v


def verdict_note(mid, overrides):
    """上文某条消息之前是怎么判的：让同一段讨论的后续消息沿用，不用每条从头判一遍"""
    if overrides.get(mid) is not None:
        return "〔我已确认：是我的需求〕" if overrides[mid] else "〔我已确认：不是我的〕"
    v = verdicts.get(mid)
    if not v or v.get("fallback"):
        return ""
    if not v.get("is_req"):
        return "〔已判：不是我的〕"
    root = root_of(mid)
    rv = verdicts.get(root) or v
    return f"〔已判为需求 id={root}：{(rv.get('merged') or {}).get('title') or rv.get('title') or ''}〕"


def build_prompt(batch, context, open_reqs=None, profile=None):
    me = _me[0] if _me else "我"
    items = []
    ov = OVERRIDES() or {}
    for e in batch:
        ctx = "\n".join(f"    [{c.get('create_time', '')[11:16]}] {c.get('sender') or ''}：{clean(c.get('content'), 160)}"
                        f"{verdict_note(c.get('message_id'), ov)}"
                        for c in context.get(e["message_id"], []))
        items.append(f"""- id: {e['message_id']}
  会话: {e.get('chat')}（{'单聊' if e.get('kind') == 'all-direct' else '群聊'}）
  发送者: {e.get('sender')}
  时间: {e.get('create_time')}
  是否@我: {'是' if e.get('mentioned') else '否'}
{hint_lines(e)}{reskin_hint(e, context.get(e['message_id']))}  同会话上文:
{ctx or '    （无）'}
  消息原文:
    {clean(e.get('content')).replace(chr(10), chr(10) + '    ')}""" + (f"""
  图片内容（AI 识图）: {img_desc[e['message_id']]}""" if e['message_id'] in img_desc else ""))
    return f"""判断下面每条钉钉消息是否是需要「{me}」本人处理/跟进/回复确认的工作，并提炼需求。

{me}的工作画像：
{profile if profile is not None else profile_text()}

判定：
- 先看消息属于哪个项目、要哪个工种做，再对照画像；「模块线索」显示这块代码主要是谁写的，「相似先例」是{me}确认过的同类判定，两者优先参考。在{me}负责的项目里、属于{me}工种的判 true，不论是否 @{me}（含机器人播报、玩家反馈）；其他工种的事、点名别人做的、画像外的项目判 false；拿不准判 false 并给低 confidence。
- 是需求：要{me}做某事、改某处、出包/提审、修 bug、给东西、确认方案、评估工时，或决策直接落到{me}的工作上。
- 不是需求：闲聊、纯通知、别人之间的对话、{me}自己发的、无需动作的信息同步、测试通过类反馈、无上下文的纯图片、泛泛提醒、只是抄送{me}。
- 是需求的再判处理方式 handle：dev＝要改代码、配置或资源，或要出包、提审；verify＝对方在问一个事实（有没有、是不是、为什么、现在是什么值），要到项目里查了才能答；reply＝看对话上下文就能答复或确认，不用查项目；promise＝对方只是要一个时间点或一个承诺，眼下没有要动手的事。画像的纠正记录里{me}改过处理方式的同类消息优先参考；拿不准就留空。
- 「同会话上文」里带〔已判…〕〔我已确认…〕的，是这段讨论里前面消息的判定。当前消息如果是同一件事的延续（补充、回应、确认、追问、改口），沿用上文：上文是需求就用 merge_into 指向那个 id；上文不是{me}的，这条也判 false。不要因为换了一句话就另起一条需求，只有出现了新的、不同的事才单独判。
- confidence 是你对 is_req 这个结论的把握。消息明确 @ 了别人或点名别人去做、又没有 @{me} 的，判 false 且 confidence ≥ 0.8，除非画像或先例表明这类事实际由{me}做。沿用上文判定的，confidence 跟上文一致地高。只有确实看不出该谁做时才给 0.4~0.6。
- 结合上文理解指代；同一件事的后续消息（含对「已有待处理需求」的补充、追问、范围调整）用 merge_into 指向最早那条 id。
- 项目以消息正文和「图片内容」里出现的游戏名/包名为准（项目别名：{alias_lines()}）。群名里同时出现多个项目（如「MX5&mx11&colorbean1玩家反馈群」）时，群名不能用来定项目。
- merge_into 到别的会话（另一个群/单聊）里的需求，必须有明确依据：引用了那条消息，或是同一个玩家 ID / 同一项目的同一个具体问题。只是措辞相近（如都提到「领不了」「任务」）不算；看不出内容的纯图片不要合并，项目也留空。

只输出一个 JSON 数组，不要任何其他文字。每条消息一个对象：
{{"id": "...", "is_req": true/false, "confidence": 0~1,
  "title": "≤20 字的需求标题（动宾结构，如「RoomMatch2 去 SDK 重新提审美国」）",
  "summary": "1~2 句说清要做什么、范围、约束",
  "todo": ["{me}需要做的具体动作，1~4 条"],
  "project": "项目名（不确定留空）",
  "priority": "高/中/低",
  "due": "截止时间（原文有才填，否则空）",
  "merge_into": "同一件事中更早那条的 id，没有就空",
  "owner": "这件事该谁去做（人名）",
  "handle": "dev / verify / reply / promise，拿不准留空",
  "why": "≤15 字判定依据"}}
is_req 为 false 时 title/summary/todo 可留空。

已有的待处理需求（近 3 天，可作为 merge_into 目标）：
{chr(10).join(f"- id: {r['id']} | {r['chat']} | {r['title']}" for r in (open_reqs or [])) or '（无）'}

消息列表：
{chr(10).join(items)}
"""


def parse_json_array(text):
    m = re.search(r"\[.*\]", text or "", re.S)
    if not m:
        raise ValueError("AI 未返回 JSON：" + (text or "")[:200])
    return json.loads(m.group(0))


def root_of(mid, vs=None):
    """沿 merge_into 链找到需求的根消息 id"""
    vs = vs if vs is not None else verdicts
    seen = set()
    while mid in vs and vs[mid].get("merge_into") and vs[mid]["merge_into"] in vs and mid not in seen:
        seen.add(mid)
        mid = vs[mid]["merge_into"]
    return mid


def open_reqs(evs):
    """已研判为需求的根消息，供新消息合并"""
    by_id = {e["message_id"]: e for e in evs}
    out = []
    for mid, v in verdicts.items():
        if v.get("is_req") and not v.get("merge_into") and mid in by_id:
            m = v.get("merged") or v
            out.append({"id": mid, "chat": by_id[mid].get("chat"), "title": m.get("title") or ""})
    return out[-40:]


def consolidate_prompt(items):
    msgs = "\n".join(f"[{e.get('create_time', '')[5:16]}] {e.get('sender') or ''}（{e.get('chat')}）：{clean(e.get('content'), 500)}"
                     for e in items)
    me = _me[0] if _me else "我"
    return f"""下面几条钉钉消息已判定为同一个需求（按时间排序）。请把它们合并成**一个**需要{me}处理的需求，以最新的决策为准（前面被推翻的方案不要写成待办）。
只输出一个 JSON 对象，不要其他文字：
{{"title": "≤20 字的需求标题", "summary": "2~3 句：最终要做什么、范围、约束", "todo": ["{me}要做的具体动作，2~6 条"],
  "priority": "高/中/低", "due": "截止时间（原文有才填）", "project": "项目名"}}

消息：
{msgs}
"""


def consolidate(evs):
    """对有子消息的需求，用全部消息重新提炼一份合并后的需求；子消息变化才重算"""
    by_id = {e["message_id"]: e for e in evs}
    groups = {}
    for mid, v in list(verdicts.items()):
        if v.get("is_req") and mid in by_id:
            groups.setdefault(root_of(mid), []).append(mid)
    for root, ids in groups.items():
        if len(ids) < 2 or root not in verdicts:
            continue
        ids = sorted(ids, key=lambda i: by_id[i].get("create_time") or "")
        if (verdicts[root].get("merged") or {}).get("ids") == ids:
            continue
        ok, text, _, _ = agent.call_claude(consolidate_prompt([by_id[i] for i in ids]), HERE, tools=False,
                                           timeout=300, purpose="refine")
        if not ok:
            raise RuntimeError(text)
        m = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        m["ids"] = ids
        m["at"] = datetime.now().strftime("%m-%d %H:%M")
        with lock:
            verdicts[root]["merged"] = m
            save()
        return True  # 一次只做一组，下一轮继续
    return False


def candidates():
    evs = recent_events()
    by_conv = {}
    out = []
    for e in evs:
        by_conv.setdefault(e.get("conversation_id"), []).append(e)
        ok, reason, cand = rule_eval(e)
        e["rule_req"], e["rule_reason"], e["candidate"] = ok, reason, cand
        if cand:
            out.append(e)
    context = {}
    for e in out:
        conv = by_conv.get(e.get("conversation_id"), [])
        i = next((k for k, c in enumerate(conv) if c.get("message_id") == e["message_id"]), 0)
        context[e["message_id"]] = conv[max(0, i - 6):i]
    return out, context


# 播报类机器人：研判偶尔会把它们算成我的需求，但贴表情没有意义
ACK_BOT_RE = re.compile(r"千问小钉|助手|员工关怀|钉钉运动|钉钉电话|包包下载|小龙|机器人|jenkins|^claude$|考勤", re.I)


def should_ack(e, v):
    """其他群里的这条消息要不要贴「OK」：AI 判定是派给我的，并且是新需求，或是明确找我（@ / 点名 / 引用）的补充。
    并进已有需求的闲聊不贴；规则兜底的判定不够准，也不贴；补收和过时的不贴，免得隔很久才冒出一个「收到」。"""
    if e.get("kind") != "all-group" or e.get("backfill") or not v or not v.get("is_req") or v.get("fallback"):
        return False
    sender, t = e.get("sender") or "", _ts(e)
    if not sender or sender in (_me or []) or ACK_BOT_RE.search(sender):
        return False
    if t is None or time.time() - t > NOTIFY_WINDOW_MIN * 60:
        return False
    if not any(n and n in (v.get("owner") or "") for n in (_me or [])):
        return False
    return not v.get("merge_into") or addressed_to_me(e)


def ack(e, v):
    try:
        if should_ack(e, v):
            ACK(e)
    except Exception as ex:      # 贴表情失败不能影响研判和提醒
        print(f"[refine] 贴表情失败：{ex!r}", file=sys.stderr, flush=True)


def notify_req(e, v=None):
    created = (e.get("create_time") or "")[:19]
    try:
        if datetime.now() - datetime.strptime(created, "%Y-%m-%d %H:%M:%S") > timedelta(minutes=NOTIFY_WINDOW_MIN):
            return
    except ValueError:
        return
    who = f'{e.get("chat")} · {e.get("sender") or ""}'
    if v:
        agent.notify(f'Claude - 新需求（{v.get("priority") or "中"}）', who, v.get("title") or "",
                     f'Claude 请确认：{e.get("sender") or e.get("chat")} 提了需求，{v.get("title") or ""}')
    else:
        agent.notify("Claude - 钉钉项目需求", who, clean(e.get("content"), 80).replace("\n", " "),
                     f'Claude 请确认：{e.get("chat")} 有新需求')


def notify_update(e, v):
    """已有需求收到补充、追问或范围调整时的横幅"""
    created = (e.get("create_time") or "")[:19]
    try:
        if datetime.now() - datetime.strptime(created, "%Y-%m-%d %H:%M:%S") > timedelta(minutes=NOTIFY_WINDOW_MIN):
            return
    except ValueError:
        return
    root = verdicts.get(root_of(e["message_id"])) or {}
    title = (root.get("merged") or {}).get("title") or root.get("title") or v.get("title") or ""
    who = f'{e.get("chat")} · {e.get("sender") or ""}'
    agent.notify("Claude - 需求有更新", who,
                 (f"【{title}】" if title else "") + clean(e.get("content"), 70).replace("\n", " "),
                 f'Claude 请确认：{e.get("sender") or e.get("chat")} 更新了需求{("，" + title) if title else ""}')


def _whoami():
    try:
        p = platform_compat.run_dws(["auth", "status", "-f", "json"], timeout=60)
        return json.loads(p.stdout).get("user_name", "")
    except Exception:
        return ""


READY = threading.Event()  # 判定结果与「我是谁」已加载：需求列表等它就绪再生成，避免首轮为空又要等下一轮


def loop():
    load()
    set_me([_whoami()] + _cfg.get("my_names", []))
    READY.set()
    notified = set(verdicts.keys())  # 启动前已研判过的不再通知
    first = True
    backoff_until = 0
    while True:
        try:
            learn()
            cands, context = candidates()
            if first and reguard({c["message_id"]: c for c in cands}):   # 启动时把以前误拆的合并并回去
                with lock:
                    save()
            todo = [e for e in cands if e["message_id"] not in verdicts]
            skipped = []
            for e in todo:  # 本地学到的「稳定不是我的」模板直接判，不调 AI
                sig = learning.rule_for(e)
                if sig and workprofile.confirmed():
                    verdicts[e["message_id"]] = {"is_req": False, "confidence": 0.9, "why": "本地学习规则",
                                                 "auto_rule": sig, "ts": time.time(),
                                                 "at": datetime.now().strftime("%m-%d %H:%M")}
                    skipped.append(e["message_id"])
            if skipped:
                with lock:
                    save()
                todo = [e for e in todo if e["message_id"] not in skipped]
            with lock:
                status["pending"] = len(todo)
            if first:  # 启动时历史候选只研判、不通知
                notified |= {e["message_id"] for e in cands}
                first = False
            if not workprofile.confirmed():  # 首次引导未完成：不做 AI 研判，只按规则兜底提醒
                with lock:
                    status.update(state="need_profile", msg=workprofile.user_problem() or "请先完成首次引导：授权 Claude 并确认工作画像")
                for e in cands:
                    if e["rule_req"] and e["message_id"] not in notified:
                        notify_req(e)
                        notified.add(e["message_id"])
                time.sleep(20)
                continue
            if todo and time.time() >= backoff_until:
                batch = sorted(todo, key=lambda e: e.get("create_time") or "")[:BATCH]
                with lock:
                    status.update(state="running", msg=f"研判中 {len(batch)} 条")
                try:
                    describe_images(batch)
                except Exception as ex:          # 识图失败不影响研判
                    status.update(msg=f"识图失败：{str(ex)[:80]}")
                ok, text, _, _ = agent.call_claude(build_prompt(batch, context, open_reqs(cands)), HERE, tools=False, timeout=300,
                                                   purpose="refine")
                if not ok:
                    raise RuntimeError(text)
                res = {r.get("id"): r for r in parse_json_array(text) if isinstance(r, dict)}
                now = datetime.now().strftime("%m-%d %H:%M")
                by_id = {c["message_id"]: c for c in cands}
                with lock:
                    for e in batch:
                        v = res.get(e["message_id"]) or {"is_req": e["rule_req"], "fallback": True,
                                                          "why": "AI 未返回，沿用规则"}
                        if v.get("merge_into"):
                            v["merge_into"] = resolve_id(v["merge_into"], set(verdicts) | set(by_id))
                            if v["merge_into"] == e["message_id"]:
                                v["merge_into"] = ""
                        v = guard_merge(e, v, by_id)
                        v["handle"] = handling.normalize(v.get("handle")) if v.get("is_req") else ""
                        v["at"] = now
                        v["ts"] = time.time()
                        verdicts[e["message_id"]] = v
                    save()
                    status.update(state="ok", msg="", at=now, pending=max(0, len(todo) - len(batch)))
                mine = {x.lower() for x in (PROJECTS() or [])}
                for e in batch:
                    v = verdicts.get(e["message_id"])
                    proj = ((v or {}).get("project") or PROJECT_OF(e.get("chat") or "", e.get("content") or "") or "").lower()
                    if mine and proj not in mine:      # 不是我的项目（或认不出项目）：和面板一样不展示，也不弹横幅
                        notified.add(e["message_id"])
                        continue
                    if v and v.get("is_req") and e["message_id"] not in notified:
                        ack(e, v)
                        if v.get("merge_into"):
                            notify_update(e, v)
                        else:
                            notify_req(e, v)
                    notified.add(e["message_id"])
                continue  # 还有积压就马上下一批
            if time.time() >= backoff_until and consolidate(cands):
                continue
            if time.time() < backoff_until:  # AI 不可用：规则命中的新消息照常通知
                for e in cands:
                    if e["rule_req"] and e["message_id"] not in notified:
                        notify_req(e)
                        notified.add(e["message_id"])
        except Exception as ex:
            backoff_until = time.time() + 300
            with lock:
                status.update(state="error", msg=str(ex)[:300], at=datetime.now().strftime("%m-%d %H:%M"))
        time.sleep(20)


def snapshot():
    with lock:
        return dict(verdicts), dict(status)
