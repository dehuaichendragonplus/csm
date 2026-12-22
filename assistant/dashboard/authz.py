"""自主任务授权规则（纯函数，不碰状态和文件）。autorun 负责执行，这里只回答「谁授权、授了什么、实际会怎样」。

权属：
  - 授权人只有一个：本机登录的钉钉本人。钉钉卡片只认本人点击，电脑面板只监听本机。
  - 全局一套，所有项目共用；自动接单只对「授权项目」生效，手动派活不受限。
流程（三道关，前一道没过就到不了下一道）：
  1. 接单与开工 start ：哪些来源、哪些项目允许引擎自己接活，接到后要不要我先点「确认开工」；手动派活本身就是开工授权
  2. 验收       accept：点一次「通过」= 授权合并、推送、Jira、重构建
  3. 回群       reply ：始终单独确认，不能设成自动
动作级别：L1 我预先授权、自动执行；L2 我确认后执行；L3 禁止。
优先级：禁止 > 前置动作没完成 > 编译 / 校验没过或仓库限制自动合并 > 级别。以执行那一刻的设置为准。
"""
ACTIONS = ["merge", "push", "jira", "reply", "rebuild"]
ACTION_NAMES = {"merge": "合并到本地基线分支", "push": "推送到远端", "jira": "Jira 评论并流转已解决",
                "reply": "回群引用原消息 @ 提需求的人",
                "rebuild": "用原参数重新触发 Jenkins 构建"}
SHORT = {"merge": "合并", "push": "推送", "jira": "Jira", "reply": "回群", "rebuild": "重构建"}
LEVEL_NAMES = {"L1": "自动执行", "L2": "我确认后执行", "L3": "禁止"}
CATS = {"req": "钉钉新需求", "jira": "新 Jira 单", "build": "构建失败自愈", "res": "资源到达接力", "reopen": "QA 打回续做"}
CAT_SWITCH = {"req": "auto_req", "jira": "auto_jira", "build": "auto_build", "res": "auto_res", "reopen": "auto_reopen"}
MODE_NAMES = {"off": "不接", "confirm": "接单，我确认后开工", "auto": "接单并自动开工"}
GATES = {"start": "开工", "accept": "验收", "reply": "回群", "settings": "修改授权"}
VIAS = {"card": "钉钉卡片", "panel": "电脑面板", "auto": "按预先授权自动执行"}


def choices(action):
    """回群会直接发到别人的群里，发出去收不回：只能确认或禁止，不提供自动"""
    return ["L2", "L3"] if action == "reply" else ["L1", "L2", "L3"]


def normalize_levels(levels):
    """缺失、写错、或该动作不允许的级别，一律当作「我确认后执行」"""
    levels = levels or {}
    return {a: levels.get(a) if levels.get(a) in choices(a) else "L2" for a in ACTIONS}


def cat_mode(settings, cat):
    if not settings.get(CAT_SWITCH[cat]):
        return "off"
    return "confirm" if (settings.get("start_confirm") or {}).get(cat, True) else "auto"


def plan(candidates, levels, deps_of):
    """待审任务还能授权什么。返回 {"approve": 点「通过」执行的动作, "reply": 能否回群, "off": {动作: 不能执行的原因}}。
    前置动作被禁止时，后面的也执行不了：直接不给选，免得执行到一半才报错。"""
    levels = normalize_levels(levels)
    ok, off = [], {}
    for a in ACTIONS:
        if a not in candidates:
            continue
        blocked = [d for d in deps_of(a) if d in off]
        if levels[a] == "L3":
            off[a] = "已在任务授权里禁止"
        elif blocked:
            off[a] = f"要先{SHORT[blocked[0]]}，而{SHORT[blocked[0]]}不能执行"
        else:
            ok.append(a)
    return {"approve": [a for a in ok if a != "reply"], "reply": "reply" in ok, "off": off}


def _action_effect(a, lv, limited):
    """返回 (实际效果, 是否有不经确认就生效的部分)"""
    if lv[a] == "L3":
        return "任何任务都不会执行这一步", False
    if a == "reply":
        return "只有你点「通过并回群」才会发，发之前能看到并修改原文", False
    if a != "merge" and lv["merge"] == "L3":
        tail = "；构建修复和资源接力不经过合并，不受影响" if a in ("push", "rebuild") else ""
        return "合并已禁止，需求和 Jira 任务走不到这一步" + tail, a == "push" and lv[a] == "L1"
    if a in ("jira", "rebuild") and lv["push"] == "L3":
        tail = "；环境问题导致的构建失败不用推送，仍可重试" if a == "rebuild" else ""
        return "推送已禁止，有代码改动的任务走不到这一步" + tail, a == "rebuild" and lv[a] == "L1"
    if lv[a] == "L2":
        return "你点「通过」后执行", False
    if a == "merge":
        return ("编译和校验都通过就直接合并，不经你确认" +
                (f"；这些仓库限制了自动合并，仍要你确认：{'、'.join(limited)}" if limited else "")), True
    if a == "push":
        if lv["merge"] == "L1":
            return "合并后直接推送，不经你确认", True
        return "需求和 Jira 任务：你点「通过」合并后一起推送；构建修复和资源接力不经过合并，会不经你确认直接推送", True
    if a == "jira":
        if lv["merge"] == "L1" and lv["push"] == "L1":
            return "推送后直接评论并流转，不经你确认", True
        return "要等合并和推送完成，所以实际跟着你的「通过」一起执行", False
    if lv["push"] == "L1":
        return "环境问题自动重试；代码修复推送后自动重新构建，都不经你确认", True
    return "环境问题不经你确认自动重试（同一任务 6 小时一次）；代码修复跟着你的「通过」执行", True


def describe(settings, owner="我", repos=()):
    """设置页用：权属 + 三道关的当前设置和叠加后的实际效果"""
    lv = normalize_levels(settings.get("levels"))
    projects = [p for p in settings.get("projects") or [] if p]
    limited = list(dict.fromkeys(f"{r.get('project')}/{r.get('label')}" for r in repos if not r.get("allow_auto_merge")))
    cats = []
    for c, name in CATS.items():
        mode = cat_mode(settings, c)
        active = mode != "off" and bool(projects)
        if mode == "off":
            effect = "不自动接，只能手动派活"
        elif not projects:
            effect = "不生效：还没有授权项目"
        elif mode == "confirm":
            effect = "先发钉钉卡片，你点「确认开工」才动手"
        else:
            effect = "接到就直接开工，不经你确认"
        cats.append({"key": c, "switch": CAT_SWITCH[c], "name": name, "mode": mode, "active": active, "effect": effect})
    acts = []
    for a in ACTIONS:
        effect, risk = _action_effect(a, lv, limited)
        acts.append({"key": a, "name": ACTION_NAMES[a], "level": lv[a], "gate": "reply" if a == "reply" else "accept",
                     "choices": choices(a), "effect": effect, "risk": risk})
    return {"owner": owner or "我", "projects": projects, "paused": bool(settings.get("paused")), "cats": cats, "actions": acts,
            "level_names": LEVEL_NAMES, "mode_names": MODE_NAMES, "gate_names": GATES, "via_names": VIAS}


def diff(old, new):
    """两份设置之间授权相关的变化，写成人能看懂的一行行；没变化返回 []"""
    out = []
    for c, name in CATS.items():
        a, b = cat_mode(old, c), cat_mode(new, c)
        if a != b:
            out.append(f"{name}：{MODE_NAMES[a]} → {MODE_NAMES[b]}")
    lo, ln = normalize_levels(old.get("levels")), normalize_levels(new.get("levels"))
    for a in ACTIONS:
        if lo[a] != ln[a]:
            out.append(f"{SHORT[a]}：{LEVEL_NAMES[lo[a]]} → {LEVEL_NAMES[ln[a]]}")
    po, pn = old.get("projects") or [], new.get("projects") or []
    if add := [p for p in pn if p not in po]:
        out.append("新增授权项目：" + "、".join(add))
    if rm := [p for p in po if p not in pn]:
        out.append("移除授权项目：" + "、".join(rm))
    return out
