"""周报总结模块（由 server.py 调用）

数据源：钉钉 AI 表格「成都三部周报」（只读）
  - 周报表：每人每周一条（工作具体内容 / 产出成果 / 下周计划 / 问题&思考），关联周期表
  - 周期表：开始日期 / 结束日期 / 状态
功能：
  - 按周汇总全组周报（每 10 分钟同步一次）
  - 汇总项目列表可增删（存 weekly_state.json），AI 按这些项目合并总结
  - 当前周一键「AI 总结 → 写入钉钉文档」：首次新建文档，之后覆盖同一篇
"""
import json
import os
import subprocess
import tempfile
import threading
import time
from datetime import datetime

import agent
import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(platform_compat.default_data_dir(), "weekly_state.json")

DEFAULT_CFG = {
    "base_id": "dQPGYqjpJYMzZZOqFZge59P9Jakx1Z5N",
    "report_table": "hERWDMS",
    "cycle_table": "WKtCnZt",
    "fields": {"title": "01ZM8y7", "content": "PhCNi73", "plan": "6a7i9Sv", "output": "eJ0T64s",
               "issues": "cu6KNDc", "cycle": "BCdoNzc", "group": "aKucfN8", "created": "wFPBK5W"},
    "cycle_fields": {"start": "0blXALe", "end": "ckY1a3R", "status": "dbEIaQ7"},
    "doc_title": "成都三部周报总结",
    # 写入的钉钉文档文件夹 ID；留空 = 我的文档（个人空间，不对外可见）
    "doc_folder": "",
    "weeks_shown": 12,
}

st_lock = threading.Lock()
cache = {"weeks": [], "at": None, "error": None}


def load_state(default_projects):
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.pop("projects", None)  # 项目列表已统一到 state.json（顶部项目标签）
    st.setdefault("summaries", {})  # cycle_id -> {status, text, at, error, doc_url, doc_id, published_at}
    for s in st["summaries"].values():
        if s.get("status") in ("running", "publishing"):
            s["status"], s["error"] = "error", "后台重启，任务被中断"
    for s in st.get("my_drafts", {}).values():
        if s.get("status") in ("drafting", "submitting"):
            s["status"] = "draft" if s.get("content") else "error"
            s["error"] = "后台重启，任务被中断"
    return st


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def dws(args, timeout=120):
    p = subprocess.run(["dws"] + args + ["-f", "json"], capture_output=True, text=True, timeout=timeout)
    try:
        js = json.loads(p.stdout)
    except ValueError:
        raw = (p.stderr or p.stdout or "dws 无输出").strip()
        try:
            e = json.loads(raw[raw.index("{"):])
            e = e.get("error", e)
            raise RuntimeError(e.get("message") or raw[-300:])
        except (ValueError, AttributeError):
            raise RuntimeError(raw[-300:])
    if js.get("ok") is False or js.get("error"):
        err = js.get("error") or js
        msg = err.get("message") if isinstance(err, dict) else None
        raise RuntimeError(msg or json.dumps(err, ensure_ascii=False)[:400])
    return js.get("data", js)


def md(cell):
    if isinstance(cell, dict):
        return (cell.get("markdown") or cell.get("text") or "").strip()
    return (cell or "").strip() if isinstance(cell, str) else ""


def fetch_weeks(cfg):
    f, cf = cfg["fields"], cfg["cycle_fields"]
    cyc = dws(["aitable", "+record-query", "--base-id", cfg["base_id"], "--table-id", cfg["cycle_table"], "--all"])
    recs = dws(["aitable", "+record-query", "--base-id", cfg["base_id"], "--table-id", cfg["report_table"], "--all"],
               timeout=300)
    today = datetime.now().strftime("%Y-%m-%d")
    weeks = {}
    for c in cyc.get("records", []):
        cells = c["cells"]
        start, end = (cells.get(cf["start"]) or "")[:10], (cells.get(cf["end"]) or "")[:10]
        if not start or start > today:
            continue
        weeks[c["recordId"]] = {"id": c["recordId"], "start": start, "end": end,
                                "label": f"{start} 至 {end}", "current": start <= today <= end,
                                "status": (cells.get(cf["status"]) or {}).get("name", ""), "entries": []}
    uid_name = {}
    for r in recs.get("records", []):
        c = r["cells"]
        t = ((c.get(f["title"]) or {}).get("value") or [""])[0].split(" * ")[0].strip()
        uid = ((c.get("ClK5Fkd") or c.get(cfg.get("creator_field", "ClK5Fkd")) or [{}])[0] or {}).get("userId")
        if t and uid:
            uid_name[uid] = t
    for r in recs.get("records", []):
        cells = r["cells"]
        cid = ((cells.get(f["cycle"]) or {}).get("linkedRecordIds") or [None])[0]
        if cid not in weeks:
            continue
        title = ((cells.get(f["title"]) or {}).get("value") or [""])[0]
        group = ", ".join(v.get("name", "") for v in (cells.get(f["group"]) or {}).get("value") or [])
        weeks[cid]["entries"].append({
            "id": r["recordId"], "group": group,
            "person": title.split(" * ")[0].strip()
            or uid_name.get(((cells.get("ClK5Fkd") or [{}])[0] or {}).get("userId"), "（未署名）"),
            "content": md(cells.get(f["content"])), "output": md(cells.get(f["output"])),
            "plan": md(cells.get(f["plan"])), "issues": md(cells.get(f["issues"])),
            "created": (cells.get(f["created"]) or "")[:16].replace("T", " ")})
    out = sorted(weeks.values(), key=lambda w: w["start"], reverse=True)[:cfg["weeks_shown"]]
    for w in out:
        w["entries"].sort(key=lambda e: (e["group"], e["person"]))
    return out


def sync_loop(cfg):
    while True:
        refresh(cfg)
        time.sleep(600)


def refresh(cfg):
    try:
        try:
            weeks = fetch_weeks(cfg)
        except Exception:
            time.sleep(3)  # 钉钉接口偶发超时，重试一次
            weeks = fetch_weeks(cfg)
        with st_lock:
            cache.update(weeks=weeks, at=datetime.now().strftime("%H:%M:%S"), error=None)
    except Exception as ex:
        with st_lock:
            cache["error"] = f"{ex}"


def payload(st, projects):
    with st_lock:
        return {"weeks": cache["weeks"], "at": cache["at"], "error": cache["error"],
                "projects": projects, "summaries": st["summaries"],
                "record_url": "https://alidocs.dingtalk.com/notable/record?dentryUuid=" + DEFAULT_CFG["base_id"]
                              + "&sheetId=" + DEFAULT_CFG["report_table"] + "&rowId={id}&viewId=",
                "table_url": "https://alidocs.dingtalk.com/i/nodes/" + DEFAULT_CFG["base_id"]
                             + "?iframeQuery=entrance%3Ddata%26sheetId%3D" + DEFAULT_CFG["report_table"]}


def build_prompt(week, projects):
    blocks = []
    for e in week["entries"]:
        parts = [f"### {e['person']}（{e['group']}）"]
        for k, name in (("content", "工作具体内容"), ("output", "产出成果"), ("plan", "下周计划"), ("issues", "问题&思考")):
            if e[k]:
                parts.append(f"【{name}】\n{e[k]}")
        blocks.append("\n".join(parts))
    plist = "、".join(projects) if projects else "（未指定，按内容自行归类）"
    return f"""下面是「成都三部」{week['label']} 这一周全组成员提交的周报原文（{len(week['entries'])} 份）。
请把它们**按项目合并**成一份团队周报总结，用中文 Markdown 输出，不要输出任何解释性前言。

只按以下项目分节（顺序照抄，没有任何相关内容的项目直接省略）：{plist}
不属于以上项目的工作统一放进最后的「其他 / 通用」一节（工具链、流程、公共模块等）。
项目名的别名要归一（如 MX11=MergeX11、bubble word3=BubbleWord3、smash=SmashBlast1、jigsaw=JigsawPuzzle1 等）。

输出结构：
# 成都三部周报总结（{week['label']}）
## 本周概览
3~5 条要点：重点进展、发版/提审、风险。
## <项目名>
- **本周进展**：合并去重后的条目，每条末尾括号标注负责人
- **产出成果**：（无则省略）
- **问题与风险**：（无则省略）
- **下周计划**：
（每个项目重复以上结构）
## 其他 / 通用
## 需关注的问题
跨项目的阻塞、风险、需要协调的事项；没有就写「无」。

要求：忠于原文，不编造；同一件事多人提到只写一次并标注所有相关人；保持简洁。

=== 周报原文 ===
{chr(10).join(blocks)}
"""


def summarize(cfg, st, cycle_id, projects, publish=False):
    with st_lock:
        week = next((w for w in cache["weeks"] if w["id"] == cycle_id), None)
        cur = st["summaries"].get(cycle_id) or {}
        if not week:
            return False, "找不到该周"
        if not week["entries"]:
            return False, "这一周还没有人提交周报"
        if cur.get("status") in ("running", "publishing"):
            return False, "正在处理中"
        cur.update(status="running", started=datetime.now().strftime("%m-%d %H:%M:%S"), error=None,
                   projects=list(projects), entry_count=len(week["entries"]))
        st["summaries"][cycle_id] = cur
        save_state(st)

    def work():
        ok, text, _, cost = agent.call_claude(build_prompt(week, projects), HERE, tools=False, timeout=600, purpose="weekly")
        with st_lock:
            cur.update(status="done" if ok else "error", finished=datetime.now().strftime("%m-%d %H:%M:%S"))
            if ok:
                cur.update(text=text.strip(), cost=cost)
            else:
                cur["error"] = text
            save_state(st)
        if not ok:
            agent.notify("Claude - 周报总结失败", week["label"], text, None, "Basso")
            return
        if publish:
            do_publish(cfg, st, cycle_id)
        else:
            agent.notify("Claude - 周报总结完成", week["label"], f"{len(week['entries'])} 份周报已按项目合并",
                         "Claude 任务完成：本周周报总结好了")

    threading.Thread(target=work, daemon=True).start()
    return True, "已开始总结"


def find_key(o, keys):
    """在 dws 回执里按优先级递归找第一个非空字段"""
    for k in keys:
        stack = [o]
        while stack:
            x = stack.pop(0)
            if isinstance(x, dict):
                if isinstance(x.get(k), str) and x[k]:
                    return x[k]
                stack.extend(x.values())
            elif isinstance(x, list):
                stack.extend(x)
    return None


def do_publish(cfg, st, cycle_id):
    with st_lock:
        cur = st["summaries"].get(cycle_id) or {}
        week = next((w for w in cache["weeks"] if w["id"] == cycle_id), {"label": cycle_id})
        text = cur.get("text")
        if not text:
            return False, "还没有总结内容"
        cur["status"] = "publishing"
        save_state(st)
    name = f"{cfg['doc_title']} {week['label']}"
    body = text + f"\n\n---\n由监控后台根据「成都三部周报」AI 表格自动汇总，{datetime.now():%Y-%m-%d %H:%M} 生成。\n"
    fd, path = tempfile.mkstemp(suffix=".md", prefix="weekly_", dir=HERE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        if cur.get("doc_id"):
            dws(["doc", "update", "--node", cur["doc_id"], "--mode", "overwrite", "--content-file", path,
                 "--yes", "--force"])
            res = {}
        else:
            args = ["doc", "+create", "--name", name, "--content", "@" + os.path.basename(path), "--yes"]
            if cfg.get("doc_folder"):
                args += ["--folder", cfg["doc_folder"]]
            p = subprocess.run(["dws"] + args + ["-f", "json"], capture_output=True, text=True, timeout=180, cwd=HERE)
            try:
                js = json.loads(p.stdout)
            except ValueError:
                raise RuntimeError((p.stderr or p.stdout).strip()[-400:])
            doc_id = find_key(js, ("nodeId", "dentryUuid", "docId", "docKey"))
            url = find_key(js, ("docUrl", "url"))
            if not doc_id:
                raise RuntimeError("未拿到文档 ID：" + json.dumps(js, ensure_ascii=False)[:300])
            cur.update(doc_id=doc_id, doc_url=url)
        with st_lock:
            cur.update(status="done", published_at=datetime.now().strftime("%m-%d %H:%M"), error=None)
            save_state(st)
        agent.notify("Claude - 周报已写入钉钉文档", name, cur.get("doc_url") or cur.get("doc_id") or "",
                     "Claude 任务完成：本周周报总结已写入钉钉文档")
        return True, cur.get("doc_url") or "已写入"
    except Exception as ex:
        with st_lock:
            cur.update(status="done", error=f"写入钉钉文档失败：{ex}")
            save_state(st)
        agent.notify("Claude - 周报写入失败", name, str(ex), None, "Basso")
        return False, str(ex)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
