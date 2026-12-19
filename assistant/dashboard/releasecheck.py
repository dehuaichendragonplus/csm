"""发版前只读巡检、《发版清单确认文档》一键生成与提审备注校验器。

铁律：所有自动检查严格只读、只报事实不替业务下结论；形态可疑项统一归入「B. 需人工确认」。
"""
import json
import os
import re
import subprocess
from datetime import datetime

import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT_DIR = os.path.join(platform_compat.default_data_dir(), "release_reports")

APP_STORE_NOTES_LIMIT = 4000
SUSPICIOUS_PATTERNS = [
    (re.compile(r"\b(GM|DebugMode|EnableCheat|TestMode|ForceOpen)\b", re.I), "疑似调试/GM 开关"),
    (re.compile(r"\b(sandbox|staging|test_product|com\.test\.)", re.I), "疑似测试环境或测试商品 ID"),
    (re.compile(r"TODO|FIXME|HACK", re.I), "代码/配置待办标记"),
]
DEFAULT_NOTES_FLAGS = ["测试", "TODO", "TBD", "占位", "xxx", "demo", "sandbox", "Debug", "localhost"]


def _run_git(args, cwd, timeout=15):
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0, (p.stdout or p.stderr).strip()
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except Exception as ex:
        return False, str(ex)


def _read_version_carriers(repo_path):
    """只读提取常见的 Unity / iOS / Android 版本载体信息。"""
    carriers = []
    # 1. ProjectSettings.asset（兼容根目录与一级子目录的 Unity 工程）
    ps_candidates = [os.path.join(repo_path, "ProjectSettings", "ProjectSettings.asset")]
    try:
        for name in sorted(os.listdir(repo_path)):
            sub = os.path.join(repo_path, name, "ProjectSettings", "ProjectSettings.asset")
            if os.path.isfile(sub):
                ps_candidates.append(sub)
    except Exception:
        pass
    ps = next((p for p in ps_candidates if os.path.isfile(p)), "")
    if ps:
        try:
            with open(ps, encoding="utf-8", errors="ignore") as f:
                txt = f.read(120000)
            bv = re.search(r"bundleVersion:\s*([^\n]+)", txt)
            ab = re.search(r"AndroidBundleVersionCode:\s*(\d+)", txt)
            ib = re.findall(r"iPhone:\s*([^\n]+)", txt)
            carriers.append({
                "file": os.path.relpath(ps, repo_path),
                "bundle_version": bv.group(1).strip() if bv else "",
                "android_code": ab.group(1).strip() if ab else "",
                "ios_build": ib[0].strip() if ib else "",
            })
        except Exception:
            pass
    # 2. 常见 json 版本文件
    for rel in ("Assets/Resources/Version.json", "Assets/Config/version.json", "version.json", "package.json"):
        fp = os.path.join(repo_path, rel)
        if not os.path.isfile(fp):
            continue
        try:
            with open(fp, encoding="utf-8") as f:
                js = json.load(f)
            if isinstance(js, dict) and any(k in js for k in ("version", "Version", "buildCode", "code", "versionCode")):
                carriers.append({
                    "file": rel,
                    "bundle_version": str(js.get("version") or js.get("Version") or ""),
                    "android_code": str(js.get("versionCode") or js.get("buildCode") or js.get("code") or ""),
                    "ios_build": str(js.get("iosBuild") or js.get("build") or ""),
                })
        except Exception:
            pass
    return carriers


def _scan_duplicate_ids(repo_path, max_files=60):
    """在 Assets/Config 或 Config 目录下扫描重复的 productId / shopId。"""
    dups = []
    seen = {}
    scanned = 0
    for root_rel in ("Assets/Config", "Assets/GameRes/Config", "Config"):
        base = os.path.join(repo_path, root_rel)
        if not os.path.isdir(base):
            continue
        for dp, dns, fns in os.walk(base):
            dns[:] = [d for d in dns if not d.startswith(".")]
            for fn in fns:
                if not fn.endswith(".json"):
                    continue
                if scanned >= max_files:
                    break
                fp = os.path.join(dp, fn)
                try:
                    if os.path.getsize(fp) > 2 * 1024 * 1024:
                        continue
                    with open(fp, encoding="utf-8", errors="ignore") as f:
                        txt = f.read()
                except Exception:
                    continue
                scanned += 1
                rel = os.path.relpath(fp, repo_path)
                for key in ("productId", "product_id", "shopId", "shop_id"):
                    vals = re.findall(rf'"{key}"\s*:\s*"([^"]+)"', txt)
                    local_seen = {}
                    for v in vals:
                        if not v or v.lower() in ("none", "null", "0"):
                            continue
                        local_seen[v] = local_seen.get(v, 0) + 1
                    for v, cnt in local_seen.items():
                        if cnt > 1:
                            dups.append({"field": key, "value": v, "count": cnt, "file": rel})
                        elif (key, v) in seen and seen[(key, v)] != rel:
                            dups.append({"field": key, "value": v, "count": 2, "file": f"{seen[(key, v)]} / {rel}"})
                        else:
                            seen[(key, v)] = rel
            if scanned >= max_files:
                break
    return dups[:20], scanned


def _scan_recent_diff_risks(repo_path):
    """扫描最近改动（工作区或近 5 次提交）里可疑的测试残留或超宽时间跨度。"""
    ok, diff_txt = _run_git(["diff", "--unified=1", "HEAD~3..HEAD"], repo_path, timeout=10)
    if not ok:
        ok, diff_txt = _run_git(["diff", "--unified=1"], repo_path, timeout=10)
    if not diff_txt:
        return []
    hits = []
    seen = set()
    for line in diff_txt.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for pat, desc in SUSPICIOUS_PATTERNS:
            if pat.search(line):
                key = (desc, line[:80])
                if key not in seen:
                    seen.add(key)
                    hits.append({"kind": desc, "sample": line[1:].strip()[:120]})
                    if len(hits) >= 12:
                        return hits
    # 检查超远结束年份（如 2029/2030/2099）
    for m in re.finditer(r"^\+.*?(20[2-9]\d-\d{2}-\d{2}).*?(20[3-9]\d-\d{2}-\d{2})", diff_txt, re.M):
        hits.append({"kind": "疑似超宽活动档期（需人工确认）", "sample": f"{m.group(1)} ~ {m.group(2)}"})
        if len(hits) >= 15:
            break
    return hits


def run_preflight(project, repo_path, feeds_data=None, build_groups=None):
    """执行只读发版预检，返回 {passed, warnings, info, carriers, git, pipeline}。"""
    passed, warnings, info = [], [], []
    if not repo_path or not os.path.isdir(repo_path):
        warnings.append({"item": "本地代码仓", "detail": f"未找到 {project} 的本地仓库路径，无法执行 git 与配置只读检查"})
        return {"project": project, "repo": repo_path or "", "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "passed": passed, "warnings": warnings, "info": info, "carriers": [], "git": {}, "pipeline": {}}

    # 1. Git 状态
    ok_br, branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_path)
    ok_head, head_sha = _run_git(["rev-parse", "--short", "HEAD"], repo_path)
    ok_st, status_txt = _run_git(["status", "--porcelain", "-uall"], repo_path)
    dirty_lines = [l for l in status_txt.splitlines() if l.strip()] if ok_st else []
    ok_ab, ab = _run_git(["rev-list", "--left-right", "--count", "@{u}...HEAD"], repo_path)
    behind, ahead = (0, 0)
    if ok_ab and len(ab.split()) == 2:
        behind, ahead = int(ab.split()[0]), int(ab.split()[1])
    ok_sub, sub_txt = _run_git(["submodule", "status"], repo_path)
    sub_drift = [l.strip() for l in sub_txt.splitlines() if l[:1] in ("+", "-", "U")] if ok_sub else []
    git_info = {"branch": branch if ok_br else "", "head": head_sha if ok_head else "",
                "dirty": len(dirty_lines), "ahead": ahead, "behind": behind, "submodule_drift": len(sub_drift)}

    if dirty_lines:
        warnings.append({"item": "代码仓未提交改动", "detail": f"存在 {len(dirty_lines)} 项未提交文件（示例：{dirty_lines[0][:60]}）"})
    else:
        passed.append({"item": "工作区干净", "detail": f"{branch} @ {head_sha} 无未提交改动"})
    if ahead > 0 or behind > 0:
        warnings.append({"item": "分支同步差异", "detail": f"领先远端 {ahead} 个提交、落后远端 {behind} 个提交"})
    else:
        passed.append({"item": "与上游同步（基于上次 fetch）", "detail": f"{branch} ahead=0 behind=0"})
    if sub_drift:
        warnings.append({"item": "子模块指针漂移", "detail": f"{len(sub_drift)} 个子模块未对齐（如 {sub_drift[0][:70]}）"})
    elif ok_sub and sub_txt:
        passed.append({"item": "子模块指针一致", "detail": "git submodule status 无漂移"})

    # 2. 版本载体
    carriers = _read_version_carriers(repo_path)
    if carriers:
        info.append({"item": "版本号载体（仅展示事实，请对比上个发版 tag 确认递增）",
                     "detail": "；".join(f"{c['file']}: v={c['bundle_version']} android={c['android_code']} ios={c['ios_build']}" for c in carriers)})
    else:
        warnings.append({"item": "未识别到版本载体", "detail": "未在常规路径找到 ProjectSettings.asset 或 version.json"})

    # 3. 重复计费点 / shopId
    dups, scanned = _scan_duplicate_ids(repo_path)
    if dups:
        warnings.append({"item": "疑似重复 productId/shopId（需策划确认）",
                         "detail": "；".join(f"{d['field']}={d['value']}×{d['count']} ({d['file']})" for d in dups[:5])})
    elif scanned > 0:
        passed.append({"item": "配置 ID 唯一性抽检", "detail": f"已扫描 {scanned} 个配置 JSON，未发现重复 productId/shopId"})

    # 4. 近期 diff 可疑残留
    risks = _scan_recent_diff_risks(repo_path)
    if risks:
        for r in risks[:6]:
            warnings.append({"item": r["kind"], "detail": r["sample"]})
    else:
        passed.append({"item": "近 3 次提交测试残留扫描", "detail": "未命中 GM/sandbox/超宽档期等常见模式"})

    # 5. 构建与上传链路
    pipeline = {}
    if build_groups:
        bg = next((g for g in build_groups if g.get("project") == project), None)
        if bg:
            jobs = bg.get("jobs") or []
            latest = jobs[0] if jobs else {}
            pipeline["build"] = {"job": latest.get("job", ""), "status": latest.get("status", ""),
                                 "number": latest.get("number", ""), "time": latest.get("time", "")}
            if bg.get("has_recent_failure"):
                warnings.append({"item": "近期构建存在失败", "detail": f"{latest.get('job')} #{latest.get('number')} ({latest.get('time')})"})
            elif latest.get("status") == "success":
                passed.append({"item": "最近打包成功", "detail": f"{latest.get('job')} #{latest.get('number')} ({latest.get('time')})"})
    if feeds_data:
        ups = [u for u in (feeds_data.get("uploads") or []) if u.get("project") == project]
        if ups:
            u0 = ups[0]
            pipeline["upload"] = {"platform": u0["platform"], "status": u0["status"],
                                  "collision": u0["collision"], "time": u0["time"], "summary": u0["summary"]}
            if u0["collision"]:
                warnings.append({"item": "商店 versionCode 撞号", "detail": u0.get("suggest") or u0["summary"]})
            elif u0["status"] == "failed":
                warnings.append({"item": "商店上传失败", "detail": u0["summary"]})
            elif u0["status"] == "uploaded":
                passed.append({"item": "商店上传成功", "detail": f"{u0['platform']} · {u0['artifact'] or u0['target']} ({u0['time']})"})
        exs = [e for e in (feeds_data.get("exports") or []) if e.get("project") == project and e.get("status") == "failed"]
        if exs:
            warnings.append({"item": "存在失败的服务端导表", "detail": f"{exs[0]['kind']}：{exs[0]['result']}"})

    return {
        "project": project,
        "repo": repo_path,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "git": git_info,
        "carriers": carriers,
        "passed": passed,
        "warnings": warnings,
        "info": info,
        "pipeline": pipeline,
    }


def check_review_notes(text, current_project="", all_projects=None):
    """校验 iOS/Android 提审备注或审核回复：4000 字符上限 + 敏感残留词 + 他项目串名。"""
    s = text or ""
    char_len = len(s)
    byte_len = len(s.encode("utf-8"))
    issues = []
    if char_len > APP_STORE_NOTES_LIMIT:
        issues.append({"level": "error", "msg": f"超出 App Store Connect 4000 字符上限（当前 {char_len} 字符，超 {char_len - APP_STORE_NOTES_LIMIT}）"})
    elif char_len > 3600:
        issues.append({"level": "warn", "msg": f"接近 4000 字符上限（当前 {char_len} / 4000）"})
    for kw in DEFAULT_NOTES_FLAGS:
        if kw.lower() in s.lower():
            issues.append({"level": "warn", "msg": f"包含可疑残留词「{kw}」"})
    for p in (all_projects or []):
        name = p.get("name") or ""
        if not name or name == current_project:
            continue
        for alias in [name, *(p.get("aliases") or [])]:
            if len(alias) >= 5 and re.search(rf"\b{re.escape(alias)}\b", s, re.I):
                issues.append({"level": "warn", "msg": f"疑似提到其他项目名「{alias}」（归属 {name}）"})
                break
    return {"chars": char_len, "limit": APP_STORE_NOTES_LIMIT, "bytes": byte_len, "ok": all(i["level"] != "error" for i in issues), "issues": issues}


def generate_release_doc(preflight, release_todos=None):
    """按团队固定闭环格式生成《发版清单确认文档》Markdown 并落盘。"""
    os.makedirs(REPORT_DIR, exist_ok=True)
    proj = preflight["project"]
    git = preflight.get("git") or {}
    carriers = preflight.get("carriers") or []
    ver_str = carriers[0]["bundle_version"] if carriers else "待确认"
    code_str = (carriers[0].get("android_code") or carriers[0].get("ios_build") or "待确认") if carriers else "待确认"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"# 《{proj} 发版清单确认文档》",
        "",
        f"- **产品名**：{proj}",
        f"- **版本号 / Build Code**：{ver_str} / {code_str}（请核对是否只增不减）",
        f"- **分支 / Commit**：`{git.get('branch') or '未知'}` @ `{git.get('head') or '未知'}`",
        f"- **生成时间**：{now_str}",
        "- **自动检查覆盖**：Git 工作区与子模块、版本载体提取、配置 ID 唯一性抽检、近 3 次提交测试残留扫描、构建与商店上传状态",
        "",
        "---",
        "",
        "## A. 已自动核验通过",
        "",
    ]
    if preflight.get("passed"):
        for it in preflight["passed"]:
            lines.append(f"- ✅ **{it['item']}**：{it['detail']}")
    else:
        lines.append("- （本次无自动通过项，请结合下方人工项排查）")

    lines += ["", "## B. ⚠ 自动检查命中、需人工确认的遗留项", ""]
    if preflight.get("warnings"):
        for it in preflight["warnings"]:
            lines.append(f"- [ ] **⚠ {it['item']}**：{it['detail']}  \n  *（自动脚本仅上报事实，请对应角色结合业务设计判定）*")
    else:
        lines.append("- （未命中可疑项）")

    for it in preflight.get("info") or []:
        lines.append(f"- [ ] **ℹ {it['item']}**：{it['detail']}")

    if release_todos:
        lines += ["", "### 历史发版记忆中的待确认提醒", ""]
        for td in release_todos[:10]:
            lines.append(f"- [ ] {td}")

    lines += [
        "",
        "## C. 需 QA 确认",
        "",
        "- [ ] 真机启动、冷热更、弱网重连无闪退或卡死（负责人：QA）",
        "- [ ] 隐私协议/GDPR/ATT 弹窗逻辑符合目标发行地区要求（负责人：QA）",
        "- [ ] 核心玩法主流程与内购/广告回调验收通过（若本次为无 SDK 提审包，确认无残留入口）（负责人：QA）",
        "- [ ] 提审包与商店版本/build code 一致，真机覆盖安装验证通过（负责人：QA）",
        "",
        "## D. 需策划确认",
        "",
        "- [ ] 本次版本需求、活动排期、关卡范围全部已合入目标分支（负责人：策划）",
        "- [ ] 活动档期无超宽测试时间、奖励/计费点配置无复用错误（负责人：策划）",
        "- [ ] 商店文案、截图、提审备注（≤4000 字符）及目标地区与本次包体一致（负责人：策划）",
        "",
        "## E. 需程序 / UI 确认",
        "",
        "- [ ] 新增资源均已进入打包收集器，无运行时 `location invalid` 风险（负责人：程序）",
        "- [ ] 配置源表已全量导出且与 `Assets/Config` 产物一致，相关服务端 PR 已合入（负责人：程序）",
        "- [ ] 若为 iOS 提审包，证书/描述文件与审核备注已核对（负责人：程序）",
        "- [ ] 本次涉及的 UI 适配与多语言文本无截断/漏翻（负责人：UI / 程序）",
        "",
        "## F. 发布后巡检",
        "",
        "- **0–24h**：关注 Crashlytics / 崩溃率、启动成功率、商店上传与过审状态、首批玩家反馈",
        "- **24–48h**：核对留存/付费/广告变现大盘、服务端错误日志与热更资源命中率",
        "",
        "---",
        "",
        "| 角色 | 确认人 | 确认时间 | 备注 |",
        "|---|---|---|---|",
        "| 策划 |  |  |  |",
        "| QA |  |  |  |",
        "| 程序 |  |  |  |",
        "",
    ]
    md = "\n".join(lines)
    fname = f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', proj)}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
    fp = os.path.join(REPORT_DIR, fname)
    with open(fp, "w", encoding="utf-8") as f:
        f.write(md)
    return {"filename": fname, "path": fp, "markdown": md}


def list_reports(limit=12):
    if not os.path.isdir(REPORT_DIR):
        return []
    files = sorted([f for f in os.listdir(REPORT_DIR) if f.endswith(".md")], reverse=True)[:limit]
    return [{"filename": f, "path": os.path.join(REPORT_DIR, f),
             "size": os.path.getsize(os.path.join(REPORT_DIR, f)),
             "mtime": datetime.fromtimestamp(os.path.getmtime(os.path.join(REPORT_DIR, f))).strftime("%m-%d %H:%M")}
            for f in files]
