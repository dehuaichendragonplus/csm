"""工种判定：以钉钉通讯录的职位 / 部门为准，不靠 AI 从提交记录或聊天样例里猜。

策划也会提交配置、用 Claude 写工具，只看仓库和记忆很容易被当成程序；通讯录里的职位是客观依据。
职位只在本机缓存（people_titles.json），查不到时不下结论。
"""
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

import platform_compat

TITLES_FILE = os.path.join(platform_compat.default_data_dir(), "people_titles.json")
TITLE_TTL = 7 * 86400
MAX_LOOKUP = 25

# 顺序即优先级：「系统策划」「测试开发」「技术美术」要先于「开发 / 技术」命中
_ROLES = (
    ("策划", r"策划|数值|关卡|game\s*design"),
    ("美术", r"美术|原画|动效|动画|特效|建模|UI\s*设计|GUI|UX|视觉|平面|设计师|\bartist\b|\bTA\b"),
    ("QA", r"测试|质量|\bQA\b|\btester\b"),
    ("运营", r"运营|投放|市场|发行|商务|客服|社区|增长"),
    ("程序", r"程序|开发|研发|前端|后端|客户端|服务器|服务端|工程师|架构|运维|U3D|Unity|developer|engineer|programmer"),
)
_SELF_NOTE = re.compile(r"^\s*(?:我是|我的工种是|我的职位是|(?:工种|职位|岗位)\s*[：:])\s*(.+)$")


def role_of(*texts):
    """依次看每段文字（职位优先、部门其次），返回 策划/美术/QA/运营/程序；都看不出返回空串"""
    for t in texts:
        for role, pat in _ROLES:
            if t and re.search(pat, str(t), re.I):
                return role
    return ""


def my_role(prof, notes=""):
    """本人工种：本人补充里写明的 > 钉钉职位 > 钉钉部门"""
    for line in (notes or "").splitlines():
        m = _SELF_NOTE.match(line)
        if m and role_of(m.group(1)):
            return role_of(m.group(1))
    prof = prof or {}
    return role_of(prof.get("title"), prof.get("dept_name"))


def _dws(args, dws_bin=None):
    """返回 result 列表；命令失败返回 None（与「查无此人」的空列表区分开）"""
    exe = dws_bin or platform_compat.find_executable("dws")
    if not exe:
        return None
    try:
        p = platform_compat.run_utf8([exe, "contact", "user", *args, "-f", "json"], timeout=20)
        js = json.loads(p.stdout or "")
    except Exception:
        return None
    if p.returncode != 0 or not isinstance(js, dict) or not js.get("success"):
        return None
    rows = js.get("result") or []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else None


def search_title(name, odid=""):
    """按姓名查职位；有 openDingTalkId 时必须对上，没有时要求同名的人只有一个。查询失败返回 None"""
    rows = _dws(["search", "--query", name])
    if rows is None:
        return None
    if odid:
        hit = [r for r in rows if r.get("openDingTalkId") == odid]
    else:
        hit = [r for r in rows if name in (r.get("name"), r.get("nick"))]
    return str(hit[0].get("title") or "").strip() if len(hit) == 1 else ""


def detect_self():
    """本人的职位与直属部门；查询失败返回 None"""
    rows = _dws(["get-self"])
    if not rows:
        return None
    m = rows[0].get("orgEmployeeModel") or {}
    depts = [str(d.get("deptName") or "") for d in m.get("depts") or [] if isinstance(d, dict)]
    out = {"dept_name": "、".join(d for d in depts if d)}
    name = str(m.get("orgUserName") or "")
    title = search_title(name, str(m.get("openDingTalkId") or "")) if name else ""
    if title is not None:       # 只有职位没查到时，不要用空值冲掉已有的职位
        out["title"] = title
    return out


def load_titles():
    try:
        with open(TITLES_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def titles():
    """已缓存的 {姓名: 职位}"""
    return {k: v["title"] for k, v in load_titles().items() if isinstance(v, dict) and v.get("title")}


def ensure_titles(people, now=None):
    """people: [(姓名, openDingTalkId)]。补查缺失或过期的职位并落盘，查询失败的下次再试"""
    now = now or time.time()
    cache = load_titles()
    todo = {}
    for name, odid in people:
        old = cache.get(name) or {}
        fresh = now - old.get("at", 0) < TITLE_TTL and (not odid or old.get("odid") == odid)
        if name and not fresh and not todo.get(name):
            todo[name] = odid
    todo = list(todo.items())[:MAX_LOOKUP]
    if not todo:
        return titles()
    with ThreadPoolExecutor(max_workers=4) as ex:
        found = list(ex.map(lambda p: search_title(*p), todo))
    for (name, odid), title in zip(todo, found):
        if title is not None:
            cache[name] = {"title": title, "odid": odid or "", "at": now}
    try:
        tmp = TITLES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
        os.replace(tmp, TITLES_FILE)
    except OSError:
        pass
    return titles()
