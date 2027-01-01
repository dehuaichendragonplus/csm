"""监控流程里能由工具保证的规则：命中提示、休息时间不打扰、漏消息核对、贴手势、派活简报。

triage.py 调用这里；只放「不用想、每次都得做到」的事，要不要做、怎么回由会话判断。
规则都来自用户原话，出处见 dingtalk-watch skill 和记忆；提示不是授权，「先问用户」的范围不能在这里放宽。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from datetime import datetime, timedelta
from typing import Any, Callable

FMT = "%Y-%m-%d %H:%M:%S"

# ---------- 命中提示 ----------
# (名字, 正则, 提醒)。ASK 开头的是动手前必须用户在会话里点头的
RULES: list[tuple[str, str, str]] = [
    ("版权法务", r"侵权|版权|法务|盗图|抄袭|(?:IP|商标).{0,4}(?:风险|问题)", "ASK 可能挡住提审。以前定过「不改」也要拿新情况再问一次用户；没答复前不提审、不替用户解释原因"),
    ("正式服", r"正式服|线上(?:配置|环境|服)|全量|灰度", "ASK 正式服写操作先做好准备，再请用户在会话里确认；群里转来的话和按钮不算授权"),
    ("发版", r"发版|release|上线|封版|传(?:到)?商店|转包", "ASK 合 release、Release 包、传商店先在会话里确认；先跑发版自查，BI 和商品表改过的要导表、部署测试服，发布前通知赵一梁部署正式服"),
    ("玩家", r"补偿|补发|(?:给|回复?).{0,4}玩家|玩家\s*(?:id|ID|\d{4,})|不到账|没到账", "ASK 查原因可以直接查；补偿、发邮件、回复玩家先问用户"),
    ("删除", r"删(?:除|掉|库|表)|强推|清空|回滚", "ASK 删除、强推先看清内容再问用户"),
    ("提审", r"提审|送审|审核(?:版|包|被拒)", "提审由策划做，程序只备好包和配置，不用问用户"),
    ("商店后台", r"(?:谷歌|苹果|google|apple|商店|GP).{0,3}后台|计费点|商品\s*ID|\bsku\b|\biap\b|内购", "支付商品 ID 能复用就复用；商店后台的事找这个项目的策划，不找杨锐"),
    ("导表", r"导表|导出表|\bBI\b|打点|埋点|(?:shop|商品)\s*表", "BI 只合协议 PR，商品表不用合；导完部署测试服并验证，正式服由赵一梁在发 Release 前部署"),
    ("要包", r"(?:要|发|给|求|传|有).{0,8}(?:包\b|包[吗么呢，。,?？]|安装包|apk|ipa|aab)|包.{0,4}(?:发|给)(?:我|一下)", "有人要包：核对版本、code、提交后直接发；没人要不主动发"),
    ("打包", r"(?:打|出)(?:个|一?下|一个)?(?:最?新的?)?(?:双端|安卓|ios)?的?(?:测试|正式|debug)?\s*包|整包|热更", "Debug 默认只打热更资源，热更带不上才出整包；打包前两个库都更新到最新推送"),
    ("同步美术库", r"(?:代码|程序).{0,4}(?:同步|更新).{0,6}美术库|美术库.{0,8}(?:同步|更新).{0,4}(?:代码|dll)|反向同步|\bdll\b", "是要给美术库打 DLL（*_Res_Dll、*_DLL 任务），不是更新主仓的美术指针；RoomMatch2 的 DLL 任务会强推，先问用户"),
    ("多语言", r"多语言|翻译|漏翻|错译|文案", "多语言自己直接改；改在线表前先看是不是公式，只补空的和确认有错的"),
    ("去掉的功能", r"like\s*us|(?:FB|facebook|脸书).{0,3}(?:登录|绑定)|保存进度|ironsource|amazon|亚马逊", "这些功能所有项目都要去掉，出包后解包核对"),
    ("SDK", r"\bSDK\b", "SDK 自己的问题提到「NewSDK使用」群找 SDK 同事，不在项目里绕"),
    ("性能视觉", r"卡顿|掉帧|内存|闪退|崩溃|错位|重叠|遮挡|溢出", "查出一处就按同一原因扫全部界面或关卡；连续玩多关也要测，不只测回大厅后"),
]
_RULES = [(n, re.compile(p, re.I), m) for n, p, m in RULES]


def hints(text: str) -> list[str]:
    """这条消息碰到了哪些定过的规则。只看对方写的正文，不看引用的旧话。"""
    return [f"{'【先问用户】' if m.startswith('ASK ') else ''}{n}：{m.removeprefix('ASK ')}" for n, r, m in _RULES if r.search(text or "")]


# ---------- 该谁去做 ----------
ASK_RE = re.compile(r"[?？]|(?:怎么|如何|为什么|为啥|哪个|哪里|哪些|多少|什么时候|是不是|有没有|能不能|是否)|(?:说明|介绍|核对|确认)(?:一下|下)|(?:吗|呢|没有?|(?<![什这那怎多])么)[\s。，,]*$|吗(?=[\s。，,])", re.M)
DO_RE = re.compile(r"(?:^|[，,。；;\s]|请|麻烦|帮忙?|需要|要)(?:你|把|先|再)?(?:改|修|加上?|新增|去掉|删|换|替换|调整|移植|接入|优化|(?:打|出)(?:个|一下|一个)?(?:最?新的?)?(?:双端|安卓|ios)?的?(?:测试|正式|debug)?\s*包|导表|更新|合)|改成|改为|换成|对调|挪过来|搬过来|去掉(?=就|吧|一下)|bug|报错|没反应", re.I)
SELF_RE = re.compile(r"我(?:来|去|先|再)?(?:看看|看下|查一?下|处理|沟通|问问)")  # 「之后我看看怎么处理」是他自己去做，不是在问
PLEAD_RE = re.compile(r"请.{0,8}(?:改|换|对调|加|去掉|删)|麻烦|帮忙|希望|要改[一二两三四五六七八九十\d]|需要(?:你|程序)")  # 长消息里真的在托人做事
QUERY_MAX = 120  # 长篇多半是说明或答复，里面顺带一个问号
QUERY_NOTE = "纯查询：现在就派后台分身去查并拟好回复，不排队、不等手上的事做完（用户 2026-12-31）"


def _bare(text: str) -> str:
    return re.sub(r"\[(?:图片|文件|语音|视频)[^\]]*\](?:\([^)]*\))?|https?://\S+", " ", text or "").strip()


def _long(text: str) -> bool:
    return len(_bare(text)) > QUERY_MAX


def is_query(text: str) -> bool:
    """只是在问，没有要改东西。拿不准的不算，交给会话判断。"""
    text = _bare(text)
    return not _long(text) and bool(ASK_RE.search(text)) and not DO_RE.search(text) and not (SELF_RE.search(text) and not re.search(r"[?？]", text))


IMAGE_NOTE = "只有图片没有文字：先下载看图再定项目和处理，dws chat +chat-messages --group <会话ID> --limit 3 --no-reactions --download-resources --output-dir <新目录> --format json；定了用 correct 记下项目"


def only_image(text: str) -> bool:
    """正文只有图片，没有可判断的文字。"""
    rest = re.sub(r"\[图片消息\](?:\([^)]*\))?|注意：如需下载使用dws chat message download-media命令下载", "", text or "")
    return "[图片消息]" in (text or "") and not rest.strip()


# 四个去处。总控只留秒级的事，要查的派出去，要改的排队；拿不准时往「先问」和「总控看一眼」靠，不往「派出去改」靠
NOW, AGENT, SESSION, ASK_USER = "总控当场做", "后台分身查", "排给项目会话", "先问用户"
PACK_RE = re.compile(r"打包|(?:打|出)(?:个|一?下|一个)?(?:最?新的?)?(?:双端|安卓|ios)?的?(?:测试|正式|debug)?\s*(?:整)?包|热更", re.I)
WANT_PKG = "要包："
SYMPTOM_RE = re.compile(r"卡住了|进不去|打不开|闪退|崩溃|白屏|黑屏")  # 长消息里常只是顺带提到，不算
BLOCK_RE = re.compile(r"阻碍|阻塞|挡住|紧急|加急|尽快|马上要|赶紧|急用|着急|在等你|等着(?:你|用|发|测|提)|今天(?:必须|就要|要(?:提审|上线|发版))")
RELEASE_RE = re.compile(r"发版|提审|送审|上线|release|正式包", re.I)
URGENT = ("马上", "今天", "不急")


def _word(text: str, n: int = 24) -> str:
    """消息里截一段当标题。会拼进命令行，只留文字和数字，别人写的引号、反引号、$ 一律去掉。"""
    text = re.sub(r"<@[^>]*>|[@＠]\S+|\[[^\]]*\](?:\([^)]*\))?|https?://\S+", " ", text or "")
    return re.sub(r"[^\w\u4e00-\u9fff.]+", " ", text).strip()[:n].strip() or "看这条消息"


def brief_cmd(kind: str, project: str, msg: str, text: str, n: int = 24) -> str:
    """接在 triage.py 后面就能跑的命令；没定项目的不给，免得照着跑派错。"""
    if not project:
        return ""
    return f"go --kind {kind} --project {shlex.quote(project)} --title {shlex.quote(_word(text, n))}" + (f" --msg {shlex.quote(msg)}" if msg else "")


def urgency(text: str, *, why: str = "", releasing: bool = False, asked_before: bool = False) -> tuple[str, str]:
    """(马上 / 今天 / 不急, 理由)。只排先后，不改变该不该问用户。"""
    m = BLOCK_RE.search(text or "") or (None if _long(text) else SYMPTOM_RE.search(text or ""))
    if why == "打包失败":
        return URGENT[0], "包没打出来，后面都在等"
    if m:
        return URGENT[0], f"对方说「{m.group(0)}」"
    if asked_before:
        return URGENT[0], "同一个人之前问的还没回"
    if releasing:
        return URGENT[1], "这个项目今天要发版"
    if RELEASE_RE.search(text or ""):
        return URGENT[1], "和发版有关"
    return URGENT[2], ""


def lane(text: str, *, why: str = "", project: str = "", action: str = "", msg: str = "", jira: str = "", names: list[str] | None = None,
         open_tasks: list[dict[str, Any]] | None = None) -> dict[str, str]:
    """这条该谁做：去处、理由、要多久、下一步命令。project 没把握（action 不是 dispatch）时提醒先定项目，不替人拍板。"""
    text = re.sub(r"注意：如需下载[^\n]*", "", text or "")
    rules = hints(text)
    ask = [h.split("：")[0].removeprefix("【先问用户】") for h in rules if h.startswith("【先问用户】")]
    doing = [x for x in open_tasks or [] if x.get("status") == "open"]
    unsure = "" if action == "dispatch" else f"；项目没把握（猜是 {project}），先看上下文定下来" if project else "；还没定是哪个项目，先看上下文"

    def out(to: str, reason: str, cost: str, cmd: str = "") -> dict[str, str]:
        return {"to": to, "why": reason, "cost": cost, **({"cmd": cmd} if cmd else {})}

    def session(reason: str) -> dict[str, str]:
        ref = shlex.quote(jira or msg)
        if doing:
            reason += f"；项目里在做「{doing[0].get('title') or '未命名'}」，go 会并给那个会话一起做；另一个分支或独立大功能加 --alone 排队"
        cmd = brief_cmd("fix", project, msg, text)
        return out(SESSION, reason + unsure, "几十分钟起", cmd + (f" --ref {ref}" if cmd and jira else ""))

    if why == "我自己说的":
        return out(NOW, "用户本人说的，多半在拍板：" + (f"转给在做「{doing[0].get('title') or '未命名'}」的会话" if doing else "对照在做的事，无关就不处理"), "秒级")
    if why == "打包失败":
        return out(AGENT, "只读翻日志找根因，查清再交给触发它的会话修", "几分钟", brief_cmd("query", project, msg, "打包失败查根因"))
    if jira:
        return session("Jira 单收到就派，先读单确认没解决、经办人还是用户" + (f"；碰到「{'、'.join(ask)}」的那部分先问用户" if ask else ""))
    if only_image(text):
        return out(NOW, IMAGE_NOTE, "秒级")
    others = re.findall(r"[@＠]([^\s@＠，,：:（(]+)", re.sub(r"<@[^>]*>", "", text))
    if others and why not in ("单聊", "@我") and not any(n in text for n in names or []):
        return out(NOW, f"是对 {others[0]} 说的，看一眼有没有要我接的" + (f"；碰到「{'、'.join(ask)}」，要动手先问用户" if ask else ""), "秒级")
    if is_query(text) and action == "general" and not rules:
        return out(NOW, "在问你，但不像项目上的事，看一眼直接答或问用户", "秒级")
    if is_query(text):
        return out(AGENT, QUERY_NOTE + (f"；只查可以直接派，涉及「{'、'.join(ask)}」，答复或动手前先问用户" if ask else "") + unsure, "几分钟", brief_cmd("query", project, msg, text))
    if ask:
        return out(ASK_USER, f"碰到「{'、'.join(ask)}」：只是通知就不用动，要动手先问用户；要查的先派分身只读查清", "等用户")
    if only_ack(text):
        return out(NOW, "只是应一声，不用处理", "秒级")
    if _long(text) and not jira and not PLEAD_RE.search(text) and not why.startswith("机器人"):
        return out(NOW, "长说明或进度，逐条看；里面真有要改的再拆出来派" + unsure, "一两分钟")
    if not _long(text) and PACK_RE.search(text) and DO_RE.search(text):
        return out(NOW, "打测试包由总控触发；打包前的核对、出包后的核包派后台分身" + unsure, "触发是秒级", brief_cmd("pack", project, msg, text))
    if any(h.startswith(WANT_PKG) for h in rules):
        return out(NOW, "有人要包：有现成核过的直接发；没核过就派后台分身核，别在前台下载" + unsure, "秒级")
    if any(h.startswith("同步美术库：") for h in rules):
        return out(NOW, "触发给美术库打 DLL 的任务（会强推的先问用户）" + unsure, "触发是秒级")
    if DO_RE.search(text):
        return session("要改东西")
    if why.startswith("机器人"):
        return out(AGENT, "玩家问题或告警：先只读查根因" + unsure, "几分钟", brief_cmd("query", project, msg, text))
    if doing and why in ("答我的提问", "我在等TA回话"):
        return out(NOW, f"答复转给在做「{doing[0].get('title') or '未命名'}」的会话", "秒级")
    return out(NOW, "没看出要查或要改什么，看一眼上下文；真有活再派" + unsure, "秒级")


# ---------- 休息时间不打扰 ----------
NIGHT_FROM, NIGHT_TO = 19, 9  # 用户 2027-01-01：19 点到次日 9 点、节假日，活照做，但不在别的群和单聊里发任何东西
# 国务院办公厅 2026-11-05 公布的 2027 年安排（国办发明电〔2026〕10号）。每年 11 月公布下一年的，到时补上；没补时只认周末
HOLIDAYS = [("2027-01-01", "2027-01-03"), ("2027-02-05", "2027-02-13"), ("2027-04-03", "2027-04-05"), ("2027-05-01", "2027-05-05"),
            ("2027-06-09", "2027-06-09"), ("2027-09-15", "2027-09-15"), ("2027-10-01", "2027-10-07")]
MAKEUP = {"2027-01-31", "2027-02-14", "2027-05-08", "2027-09-26", "2027-10-09"}  # 调休上班的周末


def is_rest_day(now: datetime) -> bool:
    d = now.strftime("%Y-%m-%d")
    return any(x <= d <= y for x, y in HOLIDAYS) or (now.weekday() >= 5 and d not in MAKEUP)


def is_night(now: datetime) -> bool:
    return now.hour >= NIGHT_FROM or now.hour < NIGHT_TO or is_rest_day(now)


def night_end(now: datetime) -> datetime:
    """下一个上班日的 9 点。"""
    day = (now + timedelta(days=1) if now.hour >= NIGHT_TO else now).replace(hour=NIGHT_TO, minute=0, second=0, microsecond=0)
    while is_rest_day(day):
        day += timedelta(days=1)
    return day


class Night:
    """休息时间（19:00～9:00、周末、节假日）其他群的活照做，但不回复、不贴手势；欠的回复到上班时一次交出来。用户临时放开用 off()，到这段休息结束自动恢复。"""

    # 这几类是正在做的事的后续，不算新活
    KEEP = ("我自己说的", "答我的提问", "打包失败", "打包完成")

    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, "triage_night.json")

    def _read(self) -> dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, d: dict[str, Any]) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def on(self, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        return is_night(now) and now.strftime(FMT) >= str(self._read().get("off_until") or "")

    def off(self, now: datetime | None = None) -> str:
        now = now or datetime.now()
        until = night_end(now).strftime(FMT) if is_night(now) else night_end(now.replace(hour=NIGHT_FROM)).strftime(FMT)
        self._write({**self._read(), "off_until": until})
        return until

    def resume(self) -> None:
        self._write({**self._read(), "off_until": ""})

    def hold(self, line: dict[str, Any], now: datetime | None = None) -> bool:
        """休息时间来的记下来，返回 True，上班后补回复；监听照常输出，只是带上「只做不回」。"""
        if line.get("why_mine") in self.KEEP or not self.on(now):
            return False
        d = self._read()
        held = [x for x in d.get("held") or [] if x.get("msg") != line.get("msg")]
        held.append({k: line.get(k) for k in ("time", "chat", "sender", "msg", "why_mine", "jira", "lane", "urgent", "same_as")} | {"project": (line.get("route") or {}).get("project"), "text": (line.get("text") or "")[:300]})
        self._write({**d, "held": held})
        return True

    def release(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """上班（或临时放开）后把欠回复的一次交出来，只交一次。"""
        d = self._read()
        if not d.get("held") or self.on(now):
            return []
        self._write({**d, "held": []})
        return sorted(d["held"], key=lambda x: next((i for i, u in enumerate(URGENT) if str(x.get("urgent") or "").startswith(u)), len(URGENT)))  # 急的在前，同样急的按时间


# ---------- 漏消息核对 ----------
SWEEP_NOISE = re.compile(r"通知群?$|^工作通知|运动|考勤|DING|小钉|通勤助手")
SWEEP_MAX = 24 * 3600
SWEEP_FRESH = 240  # 监听等研判最多 150 秒，更新的消息留给下次，免得把还没推的当成漏掉的


def list_all(start: str, end: str, run: Callable[..., Any] = subprocess.run) -> tuple[list[dict[str, Any]], bool]:
    """直接向钉钉要这段时间的全部消息，不经过监听。返回 (消息, 是否取全)。"""
    try:
        ps = run(["dws", "chat", "message", "list-all", "--start", start, "--end", end, "--page-all", "--no-reactions", "--format", "json"],
                 capture_output=True, text=True, timeout=150, stdin=subprocess.DEVNULL)
        d = json.loads(ps.stdout or "{}", strict=False)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return [], False
    if d.get("success") is not True:
        return [], False
    rows = [{**m, "chat": c.get("title") or m.get("conversationTitle") or ""} for c in (d.get("result") or {}).get("conversationMessagesList") or [] for m in c.get("messages") or []]
    page = d.get("paging") or {}
    return rows, not page.get("truncated") and not page.get("hasMore") and not (d.get("result") or {}).get("hasMore")


def sweep(data_dir: str, me: str, gateway_group: str, heard: set[str], log: list[dict[str, Any]], *, since: str = "", now: datetime | None = None,
          fetch: Callable[[str, str], tuple[list[dict[str, Any]], bool]] = list_all) -> dict[str, Any]:
    """上次核对以来，监听没推过的别人的话全列出来。没取全就不挪起点，下次从原处再来。"""
    now = now or datetime.now()
    path = os.path.join(data_dir, "triage_sweep.json")
    try:
        with open(path, encoding="utf-8") as f:
            last = str(json.load(f).get("at") or "")
    except (OSError, ValueError, AttributeError):
        last = ""
    floor = (now - timedelta(seconds=SWEEP_MAX)).strftime(FMT)
    start = since or max(last, floor) or floor
    end = now.strftime(FMT)
    fresh = (now - timedelta(seconds=SWEEP_FRESH)).strftime(FMT)
    rows, full = fetch(start, end)
    pushed = {x.get("msg") for x in log if x.get("action") != "skip"}
    skipped = {x.get("msg"): x.get("reason") for x in log if x.get("action") == "skip"}
    out: list[dict[str, Any]] = []
    done: set[str] = set()
    for m in sorted(rows, key=lambda m: m.get("createTime") or ""):
        mid, chat = m.get("openMessageId") or m.get("messageId") or "", m.get("chat") or ""
        if not mid or mid in done or mid in pushed or m.get("sender") == me or m.get("openConversationId") == gateway_group:
            continue
        text = str(m.get("content") or m.get("text") or "").strip()
        if not text or m.get("sendType") == "robot" or SWEEP_NOISE.search(chat):
            continue
        done.add(mid)
        if mid in heard and (m.get("createTime") or "") > fresh:
            continue
        x = {"time": m.get("createTime"), "chat": chat, "sender": m.get("sender"), "msg": mid, "heard": mid in heard, "text": text[:300]}
        if mid in skipped:
            x["skipped"] = skipped[mid]
        out.append(x)
    if full:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"at": fresh}, f)
    return {"from": start, "to": end, "complete": full, "not_heard": sum(not x["heard"] for x in out), "messages": out,
            "note": ("" if full else "没取全，下次会从同一处重查；") + "heard=false 是监听没收到的；逐条看有没有该我做的，有就按新消息处理"}


# ---------- 群里少发消息 ----------
ACK_RE = re.compile(r"(?:<@[^>]*>|@\S+|\s)*(?:收到|好的?|ok|嗯+|明白|了解|谢谢|辛苦|马上|稍等|(?:正在|在|我)?(?:处理|做|看|查|改|修|打包)(?:中|了|着|一下)?|这就\S{0,4})[\s，,。.!！~、]*", re.I)


def only_ack(text: str) -> bool:
    """整条都是「收到」「正在处理」这类没有信息的话，应该贴手势而不是发文字。"""
    return bool(text.strip()) and not ACK_RE.sub("", text).strip()


# ---------- 重挂监听时的汇总 ----------
DONE_RE = re.compile(r"好了|完成|已修|修好|已推|已合|搞定|出的|已发|换好|改好|改成了|通过了|已.{0,6}(?:部署|导|发布|更新|上传|配|换|改)")
UNDONE_RE = re.compile(r"还没|没有|未|正在|准备|等.{0,12}(?:好|完)|好了(?:我|再|叫|发|告诉)|先别|不用|开打|排队")
ALIKE_MINE, ALIKE_THEIRS = 0.25, 0.2  # 拿 2026-12-31 的 80 多条待办试出来的：再低就开始乱配
SAME_TALK_SEC = 10 * 60


def _pairs(text: str) -> set[str]:
    text = re.sub(r"\W", "", text or "")
    return {text[i:i + 2] for i in range(len(text) - 1) if re.search(r"[\u4e00-\u9fff]", text[i:i + 2])}


def evidence(item: dict[str, Any], said: list[dict[str, Any]], me: str) -> str:
    """待办记下之后，有没有哪句话看着像已经做完（我答应的）或已经答复（等别人的）。只是线索，勾掉之前要核实。
    said：{time, chat, sender, text, projects}。同步提醒卡片会原样念一遍待办，发在自己单聊里，不算。"""
    want, mine = _pairs(item.get("what") or ""), item.get("dir") == "out"
    who = [x for x in re.split(r"[、,，/\s]+", item.get("to") or "") if x]
    best, line = 0.0, ""
    for e in said:
        if (e.get("time") or "") <= (item.get("created") or "") or e.get("chat") == me or (item.get("project") and item["project"] not in e.get("projects", ())):
            continue
        if (e.get("sender") not in (me, "Claude")) if mine else ((e.get("sender") or "").split("（")[0] not in who):
            continue
        for part in re.split(r"[\n。；;]|(?<=\S)- ", e.get("text") or ""):
            if len(part.strip()) < 6 or mine and (not DONE_RE.search(part) or UNDONE_RE.search(part)):
                continue
            got = len(want & _pairs(part)) / max(4, len(want))
            if got > best:
                best, line = got, f"{(e.get('time') or '')[5:16]} {e.get('chat')} {e.get('sender')}：{' '.join(part.split())[:80]}"
    return line if best >= (ALIKE_MINE if mine else ALIKE_THEIRS) else ""


def ago(due: str, now: datetime) -> str:
    try:
        m = int((now - datetime.strptime(due, FMT)).total_seconds() // 60)
    except ValueError:
        return ""
    span = f"{abs(m)} 分钟" if abs(m) < 60 else f"{abs(m) // 60} 小时" if abs(m) < 2880 else f"{abs(m) // 1440} 天"
    return f"超时 {span}" if m > 0 else f"还有 {span}"


def talks(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一个人在同一个群里接连说的并成一条，消息 ID 全留着。"""
    out: list[dict[str, Any]] = []
    for x in rows:
        last = next((y for y in reversed(out) if (y["chat"], y["sender"], y["heard"]) == (x.get("chat"), x.get("sender"), x.get("heard"))), None)
        try:
            near = last is not None and (datetime.strptime(x["time"], FMT) - datetime.strptime(last["until"], FMT)).total_seconds() <= SAME_TALK_SEC
        except (KeyError, TypeError, ValueError):
            near = False
        if last is not None and near:
            last["text"] += " ／ " + (x.get("text") or "")
            last["until"] = x["time"]
            last["msgs"].append(x["msg"])
        else:
            out.append({"time": x.get("time"), "until": x.get("time"), "chat": x.get("chat"), "sender": x.get("sender"), "heard": x.get("heard"), "text": x.get("text") or "", "msgs": [x.get("msg")],
                        **({"skipped": x["skipped"]} if x.get("skipped") else {})})
    for x in out:
        x.pop("until")
    return out


def digest(raw: dict[str, Any], items: dict[str, dict[str, Any]], said: list[dict[str, Any]], unanswered: list[dict[str, Any]], closed: set[str], me: str, now: datetime | None = None) -> dict[str, Any]:
    """把 round 查到的东西分成「现在要动手 / 等别人 / 可能已完成待核实」，结论放最前。哪一格坏了原样留在 broken 里，不当成没事。
    raw：round 各格的结果；items：待办编号 → 原始记录；closed：已经关掉的任务的来源。"""
    now = now or datetime.now()
    broken = {k: v["error"] for k, v in raw.items() if isinstance(v, dict) and v.get("error")}
    todo: list[tuple[int, str, str]] = []
    wait: list[tuple[str, str]] = []
    maybe: list[str] = []
    for k, ok, fix in (("health", "正常", "监听"), ("judge", "正常", "需求研判"), ("share", "正常", "共享盘")):
        if isinstance(raw.get(k), str) and raw[k] != ok:
            todo.append((0, "", f"{fix}：{raw[k]}"))
    for x in raw.get("stale") if isinstance(raw.get("stale"), list) else []:
        todo.append((0 if x["blocking"] else 1, "", f"占位停了：{x['project']}「{x['title']}」" + ("会话已归档" if x["archived"] else f"会话 {x['hours']} 小时没动") + (f"，后面排着 {'、'.join(x['blocking'])}" if x["blocking"] else "")
                     + (f"；它最后说：{x['last']}" if x["last"] else "") + f"。核对后做完的 task close --ref {x['ref']}，在等答复的推给用户"))
    for x in unanswered:
        todo.append((1, x["time"], f"还没回：{x['time'][5:16]} {x['chat']} {x['sender']}「{x['text']}」 msg={x['msg']}"))
    rows = raw.get("pending")
    if isinstance(rows, dict) and not rows.get("error"):
        broken["pending"] = str(rows.get("msg") or rows)[:200]
    late = owed = 0
    for x in rows if isinstance(rows, list) else []:
        src = items.get(x.get("id") or "", {})
        project, title = x.get("project") or src.get("project") or "", " ".join(str(x.get("title") or x.get("text") or "").split())[:90]
        line = title if title.startswith(project) else f"{project} {title}"
        if x["type"] in ("我答应的", "等别人的"):
            when = ago(x.get("due") or "", now)
            line = f"[{when}] {line}" + (f"（{x['to']}）" if x.get("to") not in (None, "", "自己") else "") + f" promise={x.get('id')}"
            proof = evidence({**src, "what": src.get("what") or x.get("title"), "to": src.get("to") or x.get("to")}, said, me) if src else ""
            if proof:
                maybe.append(f"{line} ← {proof}")
            elif x["type"] == "等别人的":
                owed += when.startswith("超时")
                wait.append((x.get("due") or "", line))
            else:
                late += when.startswith("超时")
                ask = "【先问用户】" if re.search(r"先?(?:找你|问用户|问你)确认|先问用户|正式服", title) else ""
                todo.append((2, x.get("due") or "", ask + line))
        elif x["type"] == "新需求" and closed & set(x.get("ids") or [x.get("id")]):
            maybe.append(f"新需求 {line} msg={x.get('id')} ← 登记过的任务已经关掉")
        else:
            todo.append((3, "", f"{x['type']} {line}" + (f"（{x['sender']}）" if x.get("sender") else "") + (f" id={x['id']}" if x.get("id") else "")))
    sweep = raw.get("sweep") if isinstance(raw.get("sweep"), dict) else {}
    seen = talks(sweep.get("messages") or [])
    missed = [x for x in seen if not x["heard"]]
    if sweep and not sweep.get("error") and not sweep.get("complete"):
        broken["sweep"] = "漏消息没查全，下次从同一处重查"
    for x in raw.get("decisions") if isinstance(raw.get("decisions"), list) else []:
        wait.append(("", f"等用户定：{x.get('project') or ''} {x.get('title')} id={x.get('id')}"))
    sync = raw.get("todo_sync")
    if isinstance(sync, str) and re.search(r"(?<!\d)[1-9]\d* ?[个条]?失败|失败(?:[:：]? ?)[1-9]|Traceback|Error|没装", sync):
        broken["todo_sync"] = sync[-300:]
    if raw.get("review_due") is True:
        todo.append((4, "", "该复盘了：跑 review"))
    todo.sort(key=lambda x: x[:2])
    wait.sort()
    head = f"现在要动手 {len(todo)} 件" + (f"（超时 {late} 件）" if late else "") + (f"，监听没收到的话 {len(missed)} 段" if missed else "") + f"；等别人 {len(wait)} 件" + (f"（超时 {owed} 件，可以催）" if owed else "") + f"；可能已完成待核实 {len(maybe)} 件"
    return {"conclusion": head + (f"；有 {len(broken)} 项没查成：{'、'.join(broken)}" if broken else ""), **({"broken": broken} if broken else {}),
            "do_now": [x[2] for x in todo], "missed": missed, "waiting": [x[1] for x in wait], "maybe_done": maybe,
            "working": [f"{x.get('project')} {x.get('title')}（{'在做' if x.get('status') == 'open' else '排队'}）{x.get('session') or ''}".strip() for x in raw.get("tasks") or []] if isinstance(raw.get("tasks"), list) else [],
            "heard_not_pushed": [f"{(x['time'] or '')[5:16]} {x['chat']} {x['sender']}：{' '.join(x['text'].split())[:100]}" + (f"（判过无关：{x['skipped']}）" if x.get("skipped") else "") + f" msg={x['msgs'][0]}" for x in seen if x["heard"]],
            "next": "先做 do_now，再逐条看 missed 和 heard_not_pushed 有没有该我做的；maybe_done 看过证据、核实了才用 done 勾掉；working 里已经交付的 close"}


# ---------- 派活简报 ----------
WORKER_ROOT = "/Volumes/Work/"  # 这个盘是算力机的本机硬盘，总控上看到的是共享盘


TOOL_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def real_path(path: str) -> str:
    """监控工具自己的仓库在总控上用，登记的却是 Work 盘里的旧目录，换成正在用的这份。"""
    return TOOL_REPO if os.path.basename(path.rstrip("/")) == "SyncManager" else path


def where(path: str) -> str:
    """会话开在哪台机器（用户 2027-01-01 定：开在总控，命令走普通 SSH；算力机上的远程服务会被系统拦住读不了盘）。"""
    if path.startswith(WORKER_ROOT):
        return (f"开会话参数（不放进简报）：cwd={path} use_worktree=false，开在总控，不带 target 和 host。"
                "连不上算力机就先排队并告诉用户，不在共享盘上直接干活。")
    return f"开会话参数（不放进简报）：cwd={path}（项目在总控本机，不在算力机上）。"


COMMON = [
    "不要自己发钉钉，不改正式服和商店后台；汇报先说结论，没验证的写明没验证。",
    "{git}",
    "动手前先读项目自己的 CLAUDE.md：`{path}/CLAUDE.md` 和下一层同名工程目录里的那份，后者不会自动加载。",
    "能从本项目、在线表、兄弟项目查到依据的直接做并写明依据；界面问题照迁移来源项目的同一个界面做；多语言自己改。只有查不到依据的数值和玩法取舍才报我去问。",
    "工作区里别人没提交的改动不动、不还原、不带进提交。",
]
GIT_WORKER = ("项目在算力机上，你在总控：读写文件、git、搜索、Unity 一律用普通 SSH 执行，如 `ssh -n mac-worker 'git -C {path} …'`；本机的同名目录是共享盘，不在上面跑 git 和搜索。"
              "连接会断：隔几秒重试；长任务用 nohup 放后台写日志，再用短连接看进度。提交信息用中文、从标准输入传。遇到 index.lock 先查谁占用，不直接删。")
GIT_LOCAL = "项目就在总控本机：git 用 `git -C {path} …` 直接跑，不经过算力机。提交信息用中文。遇到 index.lock 先查谁占用，不直接删。"
BRIEF: dict[str, list[str]] = {
    "check": [
        "只读，后台跑，不发消息。先用 `jenkins_get_build_status` 看这次构建的参数：只打热更资源的没有新安装包，改为核对资源版本号和构建日志，不下载旧包。",
        "用 `mcp__gm-prod__list_app_packages` 拿下载链接（带下载码，会过期，不写进文件和汇报），从标准输入交给工具："
        "`python3 {tool} pkg - --version 版本号 --code 号 --since \"构建开始时间\" <<'E'`，一行一个链接。版本号和 code 取自这次构建所用提交里的 app_version.py，不拿包里读出来的反推。",
        "再看构建日志：主仓和美术库实际检出的提交，是不是要发的那两个。",
        "交回：工具输出的结论、检出的提交、有问题的逐条说明；拟好一段给对方的通知，由总控发。",
    ],
    "query": ["只读：不改文件、不切分支、不提交、不开关 Unity、不改在线表和后台。写清看的是哪个提交。", "交回：结论、证据（文件和行号）、不确定的地方，以及一段拟好的回复（同事聊天的口吻，短）。"],
    "fix": [
        "先复现、确认根因再改；没找到原因就如实汇报，不改。",
        "Unity：先看项目的编辑器开没开，开着就复用；全机最多 3 个（Jenkins 打包也算）。做完退出 Play Mode，不强杀编辑器。我们自己游戏的隐私页可以直接点同意。",
        "顺序固定：改完 → 写测试用例 → 编辑器里按用例跑过 → 提交 → 推送（先 Res 后主仓）。没过不推。",
        "数据、视觉、性能都验：界面至少长屏、普通、平板三种比例截图；查出一处问题，按同一原因扫全部界面或关卡。内存要测连续玩多关、中途不回大厅。",
        "涉及商品：支付商品 ID 能复用就复用；多个商品共用一个 ID 时，要能认出买的是哪一个。",
        "推完给提交号、改了什么、怎么测的、要不要出整包（热更带不上才出）。",
    ],
    "pack": [
        "打包前：改动都验证过并已推送；程序库和美术库都更新到打包分支最新，主仓记录的美术库提交要对得上；版本号和 code 只增不减。",
        "Debug 默认只打热更资源；SDK、原生插件、清单、ProjectSettings、首包资源、版本号有变，或测试手上没有能热更的整包，才出整包，并写明原因。",
        "打完核对：检出的提交、包名、版本、code、签名、资源目录、没有 ironSource 和测试残留；构建成功不等于包是好的。",
        "Release 包、合 release、传商店没有用户在会话里点头不做。",
    ],
}


MERGE = [
    "手上的活先收到一个断点：跑到一半的用例跑完，没提交的改动别丢，再重排顺序。",
    "和没做完的放在一起看：同一个界面、同一批文件、同一个原因的合并改；互不相干的按急缓排，挡着提审、打包、测试的在前。",
    "编辑器尽量少进：几项一起改完、一起编译，进一次 Play Mode 把各项用例都跑掉。一起跑出问题分不清是哪项的，再拆开单独跑。",
    "合并的是编辑器时间，不是验收：每项各有用例、各自单独提交。一项没过不拖住别的，过了的先推。",
    "已经验证完、别人在等的先推，不为等这一项压着。",
    "这项要在另一个分支或版本做、范围特别大、或会拖住正在等的包：先不做，汇报说明，由我另外排。",
    "汇报逐项写：来源、提交号、怎么测的、没验证什么；合并或调过顺序的说一句。",
]


def merge_brief(project: str, path: str, title: str, msg: dict[str, Any] | None = None) -> str:
    """给正在改同一个项目的会话加一项。第一行对方会先看到，要能单独看懂。"""
    head, _, body = brief("fix", project, path, title, msg).partition("\n")
    return "\n".join([f"新增一项，和你手上的一起安排：{head}", body, "怎么和手上的活合并："] + [f"{i}. {x}" for i, x in enumerate(MERGE, 1)])


def brief(kind: str, project: str, path: str, title: str, msg: dict[str, Any] | None = None) -> str:
    """派活简报的固定部分；目标、完成标准、已查到的事实由派活的人补。"""
    src = f"来源：{msg.get('create_time')} {msg.get('chat')} {msg.get('sender')}（{msg.get('message_id')}）\n原话：{(msg.get('content') or '')[:1500]}\n" if msg else ""
    rules = hints((msg or {}).get("content") or title)
    git = (GIT_WORKER if path.startswith(WORKER_ROOT) else GIT_LOCAL).format(path=path)
    lines = [x.format(path=path, git=git, tool=os.path.join(TOOL_REPO, "assistant", "triage.py")) for x in COMMON + BRIEF[kind]]
    goal = {"query": "目标：查清原话里问的事，能直接答复对方\n完成标准：每个问题都有结论和证据，查不到的写明还差什么", "check": "目标：核对这次构建出的包能不能交出去\n完成标准：每个包都有结论"}.get(kind, "目标：<补上>\n完成标准：<补上>\n已查到：<补上，没有就删掉>")
    return "\n".join([f"【{project}】{title}", src + goal, "必须遵守："] + [f"{i}. {x}" for i, x in enumerate(lines, 1)]
                     + (["这件事碰到的规则："] + [f"- {x}" for x in rules] if rules else []))
