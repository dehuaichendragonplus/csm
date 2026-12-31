"""监控流程里能由工具保证的规则：命中提示、夜间攒消息、漏消息核对、贴手势、派活简报。

triage.py 调用这里；只放「不用想、每次都得做到」的事，要不要做、怎么回由会话判断。
规则都来自用户原话，出处见 dingtalk-watch skill 和记忆；提示不是授权，「先问用户」的范围不能在这里放宽。
"""
from __future__ import annotations

import json
import os
import re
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
ASK_RE = re.compile(r"[?？]|(?:怎么|如何|为什么|为啥|哪个|哪里|哪些|多少|什么时候|是不是|有没有|能不能|是否)|(?:吗|呢|没有?)[\s。，,]*$", re.M)
DO_RE = re.compile(r"(?:^|[，,。；;\s]|请|麻烦|帮忙?|需要|要)(?:你|把|先|再)?(?:改|修|加上?|新增|去掉|删|换|替换|调整|移植|接入|优化|(?:打|出)(?:个|一下|一个)?(?:最?新的?)?(?:双端|安卓|ios)?的?(?:测试|正式|debug)?\s*包|导表|更新|合)|改成|改为|换成|对调|bug|报错|没反应", re.I)
QUERY_MAX = 120  # 长篇多半是说明或答复，里面顺带一个问号
QUERY_NOTE = "纯查询：现在就派后台分身去查并拟好回复，不排队、不等手上的事做完（用户 2026-12-31）"


def is_query(text: str) -> bool:
    """只是在问，没有要改东西。拿不准的不算，交给会话判断。"""
    text = re.sub(r"\[(?:图片|文件|语音|视频)[^\]]*\](?:\([^)]*\))?|https?://\S+", " ", text or "")
    return len(text.strip()) <= QUERY_MAX and bool(ASK_RE.search(text)) and not DO_RE.search(text)


IMAGE_NOTE = "只有图片没有文字：先下载看图再定项目和处理，dws chat +chat-messages --group <会话ID> --limit 3 --no-reactions --download-resources --output-dir <新目录> --format json；定了用 correct 记下项目"


def only_image(text: str) -> bool:
    """正文只有图片，没有可判断的文字。"""
    rest = re.sub(r"\[图片消息\](?:\([^)]*\))?|注意：如需下载使用dws chat message download-media命令下载", "", text or "")
    return "[图片消息]" in (text or "") and not rest.strip()


def note(text: str) -> str:
    """推送里那句「现在该怎么做」；没有要提醒的返回空。"""
    return IMAGE_NOTE if only_image(text) else QUERY_NOTE if is_query(text) else ""


# ---------- 夜间不接活 ----------
NIGHT_FROM, NIGHT_TO = 20, 9


def is_night(now: datetime) -> bool:
    return now.hour >= NIGHT_FROM or now.hour < NIGHT_TO


def night_end(now: datetime) -> datetime:
    day = now + timedelta(days=1) if now.hour >= NIGHT_FROM else now
    return day.replace(hour=NIGHT_TO, minute=0, second=0, microsecond=0)


class Night:
    """20:00～9:00 其他群的消息只记不办，9 点后一次交出来。用户临时放开用 off()，到当晚结束自动恢复。"""

    # 这几类是正在做的事的后续，不算新活
    KEEP = ("我自己说的", "答我的提问", "打包失败")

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
        """该攒着就记下来，返回 True；监听仍然输出，只是带上「只记不办」。"""
        if line.get("why_mine") in self.KEEP or not self.on(now):
            return False
        d = self._read()
        held = [x for x in d.get("held") or [] if x.get("msg") != line.get("msg")]
        held.append({k: line.get(k) for k in ("time", "chat", "sender", "msg", "why_mine", "jira")} | {"project": (line.get("route") or {}).get("project"), "text": (line.get("text") or "")[:300]})
        self._write({**d, "held": held})
        return True

    def release(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """天亮（或临时放开）后把攒的一次交出来，只交一次。"""
        d = self._read()
        if not d.get("held") or self.on(now):
            return []
        self._write({**d, "held": []})
        return d["held"]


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


# ---------- 派活简报 ----------
WORKER_ROOT, WORKER_HOST = "/Volumes/Work/", "算力机"  # 这个盘是算力机的本机硬盘；名字是桌面端里存的 SSH 连接名


TOOL_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def real_path(path: str) -> str:
    """监控工具自己的仓库在总控上用，登记的却是 Work 盘里的旧目录，换成正在用的这份。"""
    return TOOL_REPO if os.path.basename(path.rstrip("/")) == "SyncManager" else path


def where(path: str) -> str:
    """会话开在哪台机器（用户 2026-12-31 定：新任务都开到算力机，不再经共享盘）。"""
    if path.startswith(WORKER_ROOT):
        return (f"开会话参数（不放进简报）：target=ssh host={WORKER_HOST} cwd={path} use_worktree=false。"
                "连不上算力机就先排队并告诉用户，不改开到总控的共享盘上。")
    return f"开会话参数（不放进简报）：cwd={path}（项目在总控本机，不在算力机上）。"


COMMON = [
    "不要自己发钉钉，不改正式服和商店后台；汇报先说结论，没验证的写明没验证。",
    "{git}",
    "动手前先读项目自己的 CLAUDE.md：`{path}/CLAUDE.md` 和下一层同名工程目录里的那份，后者不会自动加载。",
    "能从本项目、在线表、兄弟项目查到依据的直接做并写明依据；界面问题照迁移来源项目的同一个界面做；多语言自己改。只有查不到依据的数值和玩法取舍才报我去问。",
    "工作区里别人没提交的改动不动、不还原、不带进提交。",
]
GIT_WORKER = "先看 `hostname`：是 dedeMacBook-Pro 就说明你在算力机上，git、搜索、Unity 都在本机直接跑；不是就在总控上，git 一律用 `ssh -n mac-worker 'git -C {path} …'`，大范围搜索也 ssh 过去跑。提交信息用中文、从标准输入传。遇到 index.lock 先查谁占用，不直接删。"
GIT_LOCAL = "项目就在总控本机：git 用 `git -C {path} …` 直接跑，不经过算力机。提交信息用中文。遇到 index.lock 先查谁占用，不直接删。"
BRIEF: dict[str, list[str]] = {
    "query": ["只读：不改文件、不切分支、不提交、不开关 Unity、不改在线表和后台。写清看的是哪个提交。", "交回：结论、证据（文件和行号）、不确定的地方。"],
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


def brief(kind: str, project: str, path: str, title: str, msg: dict[str, Any] | None = None) -> str:
    """派活简报的固定部分；目标、完成标准、已查到的事实由派活的人补。"""
    src = f"来源：{msg.get('create_time')} {msg.get('chat')} {msg.get('sender')}（{msg.get('message_id')}）\n原话：{(msg.get('content') or '')[:1500]}\n" if msg else ""
    rules = hints((msg or {}).get("content") or title)
    git = (GIT_WORKER if path.startswith(WORKER_ROOT) else GIT_LOCAL).format(path=path)
    lines = [x.format(path=path, git=git) for x in COMMON + BRIEF[kind]]
    return "\n".join([f"【{project}】{title}", src + "目标：<补上>\n完成标准：<补上>\n已查到：<补上，没有就删掉>", "必须遵守："] + [f"{i}. {x}" for i, x in enumerate(lines, 1)]
                     + (["这件事碰到的规则："] + [f"- {x}" for x in rules] if rules else []))
