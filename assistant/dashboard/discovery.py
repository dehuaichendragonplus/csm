"""本机项目只读自动探索与可选 AI 归类（纯标准库）。

两阶段流程：
1. 只读快扫：扫描用户确认过的目录（深度上限 3，不跟随软链，跳过敏感与噪声目录），
   采集 Git 元数据、LFS、工程标识、文件后缀分布与近期提交活跃度。
2. 可选 AI 归类：仅将轻量元数据交给只读 claude -p 做同项目聚合、类型校正与工作画像推断；
   无 claude CLI 或输出异常时无损回退启发式结果。
"""
import hashlib
import json
import os
import re
import time

import platform_compat

SKIP_DIRS = {
    ".git", ".svn", ".hg", ".ssh", ".gnupg", ".aws", ".kube", ".docker",
    "keychains", "node_modules", "library", "temp", "logs", "builds", "build",
    "dist", "obj", "bin", "cache", ".cache", "__pycache__", ".venv", "venv",
    ".trash", "$recycle.bin", "system volume information", "appdata",
    "google", "chrome", "safari", "firefox", "edge", "slack", "wechat",
    "deriveddata", "pods", ".serena", ".superpowers", ".claude-auto",
}

EXT_BUCKETS = {
    "code": {".cs", ".ts", ".tsx", ".js", ".jsx", ".py", ".go", ".cpp", ".c", ".h", ".java", ".kt", ".swift", ".lua"},
    "art": {".png", ".jpg", ".jpeg", ".tga", ".psd", ".fbx", ".blend", ".spine", ".anim", ".mat", ".mp3", ".wav", ".ogg", ".shader"},
    "level": {".unity", ".prefab", ".asset", ".umap", ".uasset", ".level", ".tmx"},
    "config": {".xlsx", ".xls", ".csv", ".tsv", ".bytes"},
}

BACKUP_PAT = re.compile(r"(^|[_.\-\s])(bak|backup|old|copy|archive|tmp|verify|test\d*)($|[_.\-\s])", re.I)


def candidate_roots(csm_project_dirs: list[str] | None = None) -> list[dict]:
    """返回本机实际存在的候选扫描目录列表（绝不盲扫全盘）。"""
    seen = set()
    out = []

    def add(p: str, source: str, selected: bool) -> None:
        if not p:
            return
        full = os.path.abspath(os.path.expanduser(p))
        if not os.path.isdir(full):
            return
        norm = platform_compat.normalize_path(full)
        if norm in seen:
            return
        seen.add(norm)
        out.append({"path": full, "source": source, "selected": selected})

    for d in csm_project_dirs or []:
        add(d, "csm", True)

    home = os.path.expanduser("~")
    if platform_compat.is_windows():
        defaults = [
            "C:\\Work", "D:\\Work", "E:\\Work", "F:\\Work",
            os.path.join(home, "Work"),
            os.path.join(home, "Projects"),
            os.path.join(home, "Documents"),
        ]
    else:
        defaults = [
            "/Volumes/Work",
            os.path.join(home, "Work"),
            os.path.join(home, "Projects"),
            os.path.join(home, "Documents"),
        ]
    for d in defaults:
        add(d, "default", True)
    return out


def _is_skipped_dir(name: str) -> bool:
    low = name.lower()
    if low in SKIP_DIRS:
        return True
    if low.startswith(".") and low not in (".", ".."):
        return True
    return False


def _has_lfs(repo_path: str) -> bool:
    ga = os.path.join(repo_path, ".gitattributes")
    if not os.path.isfile(ga):
        return False
    try:
        with open(ga, encoding="utf-8", errors="ignore") as f:
            content = f.read(65536)
        return "filter=lfs" in content
    except OSError:
        return False


def _inspect_git(repo_path: str) -> dict:
    info = {
        "is_git": os.path.exists(os.path.join(repo_path, ".git")),
        "remote_url": "",
        "branch": "",
        "last_commit_ts": 0,
        "last_commit_days": 9999,
        "recent_commits": [],
    }
    if not info["is_git"]:
        return info
    git_bin = platform_compat.find_executable("git")
    if not git_bin:
        return info
    try:
        p = platform_compat.run_utf8([git_bin, "-C", repo_path, "remote", "get-url", "origin"], timeout=5)
        if p.returncode == 0:
            info["remote_url"] = (p.stdout or "").strip()
    except Exception:
        pass
    try:
        p = platform_compat.run_utf8([git_bin, "-C", repo_path, "rev-parse", "--abbrev-ref", "HEAD"], timeout=5)
        if p.returncode == 0:
            info["branch"] = (p.stdout or "").strip()
    except Exception:
        pass
    try:
        p = platform_compat.run_utf8([git_bin, "-C", repo_path, "log", "-n", "5", "--format=%ct|%s"], timeout=5)
        if p.returncode == 0 and (p.stdout or "").strip():
            lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
            first_ts = lines[0].split("|", 1)[0]
            if first_ts.isdigit():
                info["last_commit_ts"] = int(first_ts)
                info["last_commit_days"] = max(0, int((time.time() - info["last_commit_ts"]) // 86400))
            info["recent_commits"] = [ln.split("|", 1)[1][:100] for ln in lines if "|" in ln]
    except Exception:
        pass
    return info


_PLUGIN_DIR_PAT = re.compile(r"(^|/)(plugins|thirdparty|third_party|textmesh pro|dotween|packages|samples|editor default resources|demigiant|gizmos)(/|$)", re.I)


def _unity_source_stats(repo_path: str, max_files: int = 60000) -> dict | None:
    """找到仓库内的 Unity 工程（根或子目录，深度<=3），统计 Assets 下自有 .cs 源码数与 .dll 数。

    程序库有大量自有源码；美术/策划库只放 DLL，几乎没有自有源码。找不到 Unity 工程返回 None。
    """
    roots = []
    base_depth = repo_path.rstrip(os.sep).count(os.sep)
    for cur, dirs, _files in os.walk(repo_path, followlinks=False):
        if os.path.isdir(os.path.join(cur, "Assets")) and os.path.isdir(os.path.join(cur, "ProjectSettings")):
            roots.append(cur)
            dirs[:] = []
            continue
        if cur.rstrip(os.sep).count(os.sep) - base_depth >= 3:
            dirs[:] = []
        else:
            dirs[:] = [d for d in dirs if not _is_skipped_dir(d) and not d.startswith(".") and not os.path.islink(os.path.join(cur, d))]
    if not roots:
        return None
    best = None  # 仓库里有多个 Unity 工程时，取自有源码最多的那个（有任一程序工程即视为程序库）
    for root in roots[:6]:
        assets = os.path.join(root, "Assets")
        own_cs = dll = seen = 0
        for cur, dirs, files in os.walk(assets, followlinks=False):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(cur, d))]
            rel = os.path.relpath(cur, assets).replace(os.sep, "/")
            in_plugin = bool(_PLUGIN_DIR_PAT.search(rel))
            for fn in files:
                ext = os.path.splitext(fn)[1].lower()
                if ext == ".dll":
                    dll += 1
                elif ext == ".cs" and not in_plugin:
                    own_cs += 1
                seen += 1
            if seen >= max_files:
                break
        if best is None or own_cs > best["own_cs"]:
            best = {"unity_root": root, "own_cs": own_cs, "dll": dll}
    return best


def _sample_files(repo_path: str, max_files: int = 800, max_depth: int = 4) -> tuple[dict, dict]:
    ext_counts = {"code": 0, "art": 0, "level": 0, "config": 0, "other": 0}
    markers = {
        "unity": os.path.isdir(os.path.join(repo_path, "Assets")) and os.path.isdir(os.path.join(repo_path, "ProjectSettings")),
        "unreal": False,
        "luban": os.path.isdir(os.path.join(repo_path, "Defines")) or os.path.isdir(os.path.join(repo_path, "Datas")),
        "has_lfs": _has_lfs(repo_path),
        "unity_stats": _unity_source_stats(repo_path),
    }
    if markers["unity_stats"]:
        markers["unity"] = True
    seen = 0
    base_depth = repo_path.rstrip(os.sep).count(os.sep)
    for cur, dirs, files in os.walk(repo_path, followlinks=False):
        depth = cur.rstrip(os.sep).count(os.sep) - base_depth
        if depth >= max_depth:
            dirs[:] = []
        else:
            dirs[:] = [d for d in dirs if not _is_skipped_dir(d) and not os.path.islink(os.path.join(cur, d))]
        for fn in files:
            ext = os.path.splitext(fn)[1].lower()
            if ext == ".uproject":
                markers["unreal"] = True
            matched = False
            for bucket, exts in EXT_BUCKETS.items():
                if ext in exts:
                    ext_counts[bucket] += 1
                    matched = True
                    break
            if not matched:
                ext_counts["other"] += 1
            seen += 1
            if seen >= max_files:
                return ext_counts, markers
    return ext_counts, markers


def infer_repo_type(ext_counts: dict, markers: dict) -> tuple[str, list[str]]:
    scores = {
        "code": int(ext_counts.get("code") or 0),
        "art": int(ext_counts.get("art") or 0),
        "level": int(ext_counts.get("level") or 0),
        "config": int(ext_counts.get("config") or 0),
    }
    reasons = []
    if markers.get("has_lfs"):
        reasons.append("含 Git LFS")
    if markers.get("unity"):
        reasons.append("Unity 工程")
    if markers.get("unreal"):
        reasons.append("Unreal 工程")
    if markers.get("luban"):
        scores["config"] += 5
        reasons.append("配置表目录特征")

    # 公司约定：程序库有自有源码；美术库/策划库没有源码、只引用 DLL（美术与策划共用美术库）
    st = markers.get("unity_stats")
    if st:
        if st["own_cs"] >= 100:
            reasons.append(f"Unity 工程含 {st['own_cs']} 个自有源码，判为程序库")
            return "code", reasons
        reasons.append(f"Unity 工程仅 {st['own_cs']} 个自有源码、{st['dll']} 个 DLL，判为美术库")
        return "art", reasons
    # 整个引擎工程（Unity/Unreal）或含脚本的仓库，资源本来就在代码仓里，统一视为代码仓；
    # 只有「没有任何脚本、也不是引擎工程」的纯资源/配置仓才归 art/level/config
    if markers.get("unity") or markers.get("unreal") or scores["code"] > 0:
        reasons.append("工程内含代码与资源，按代码仓处理")
        return "code", reasons
    best_type = "code"
    best_score = -1
    for t in ("art", "level", "config", "code"):
        if scores[t] > best_score:
            best_score = scores[t]
            best_type = t
    if best_score <= 0 and markers.get("has_lfs"):
        best_type = "art"
    label_map = {"code": "代码特征为主", "art": "资源文件为主", "level": "场景/关卡特征为主", "config": "配置表特征为主"}
    reasons.append(label_map[best_type])
    return best_type, reasons


def _norm_token(text: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(text or "").lower())


def _match_template(folder_name: str, remote_url: str, template_projects: list[dict] | None) -> dict | None:
    """按项目名/别名/Jira Key 匹配仓库；命中多个时取最长（最具体）的别名，避免 mx1 抢 mx11。"""
    blob = f"{folder_name} {remote_url}".lower()
    blob_norm = _norm_token(blob)
    best, best_len = None, 0
    for proj in template_projects or []:
        name = str(proj.get("name") or "")
        cands = [name.lower()] + [str(a).lower() for a in (proj.get("aliases") or []) if a]
        jira = str(proj.get("jira") or "").strip().lower()
        if len(jira) >= 3:
            cands.append(jira)
        for a in cands:
            if not a:
                continue
            an = _norm_token(a)
            hit = a in blob or (len(an) >= 3 and an in blob_norm)
            if hit and len(an) > best_len:
                best, best_len = proj, len(an)
    return best


def _default_policy_for_type(repo_type: str, has_lfs: bool) -> dict:
    if repo_type == "code":
        return {"lfs_mode": "skip", "checks": ["compile_cs"], "allow_auto_merge": True}
    if repo_type == "art":
        return {"lfs_mode": "on_demand" if has_lfs or True else "skip", "checks": ["unity_meta"], "allow_auto_merge": False}
    if repo_type == "level":
        return {"lfs_mode": "on_demand", "checks": ["unity_meta", "json_valid"], "allow_auto_merge": False}
    return {"lfs_mode": "skip", "checks": ["json_valid"], "allow_auto_merge": True}


def _repo_id(path: str) -> str:
    h = hashlib.sha1(platform_compat.normalize_path(path).encode("utf-8")).hexdigest()[:8]
    return f"repo_{h}"


def _infer_work_profile(groups: list[dict]) -> str:
    counts = {"code": 0, "art": 0, "level": 0, "config": 0}
    for g in groups:
        for r in g.get("repos") or []:
            t = r.get("type")
            if t in counts:
                counts[t] += 1
    total = sum(counts.values())
    if total == 0:
        return "综合（未发现本地仓库）"
    top = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    if len([k for k, v in top if v > 0]) >= 3 or (top[0][1] == top[1][1] and top[1][1] > 0):
        return "综合"
    label = {"code": "偏代码开发", "art": "偏美术资源", "level": "偏关卡/场景", "config": "偏配置表"}
    return label.get(top[0][0], "综合")


def _discover_repo_roots(root: str, max_depth: int = 3) -> list[str]:
    found = []
    if not os.path.isdir(root):
        return found
    base_depth = root.rstrip(os.sep).count(os.sep)
    for cur, dirs, files in os.walk(root, followlinks=False):
        if os.path.islink(cur):
            dirs[:] = []
            continue
        is_repo = os.path.exists(os.path.join(cur, ".git"))
        is_unity = os.path.isdir(os.path.join(cur, "Assets")) and os.path.isdir(os.path.join(cur, "ProjectSettings"))
        if is_repo or is_unity:
            found.append(os.path.abspath(cur))
            dirs[:] = []
            continue
        depth = cur.rstrip(os.sep).count(os.sep) - base_depth
        if depth >= max_depth:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not _is_skipped_dir(d) and not os.path.islink(os.path.join(cur, d))]
    return found


def scan_projects(
    roots: list[str],
    template_projects: list[dict] | None = None,
    ignored_paths: list[str] | None = None,
    existing_paths: list[str] | None = None,
    max_depth: int = 3,
) -> list[dict]:
    ignored_norm = {platform_compat.normalize_path(p) for p in (ignored_paths or []) if p}
    existing_norm = {platform_compat.normalize_path(p) for p in (existing_paths or []) if p}
    seen_norm = set()
    repo_entries = []

    for root in roots or []:
        for repo_path in _discover_repo_roots(os.path.abspath(os.path.expanduser(root)), max_depth=max_depth):
            norm = platform_compat.normalize_path(repo_path)
            if norm in seen_norm or norm in ignored_norm:
                continue
            seen_norm.add(norm)
            git_info = _inspect_git(repo_path)
            ext_counts, markers = _sample_files(repo_path)
            repo_type, reasons = infer_repo_type(ext_counts, markers)
            if git_info["is_git"] and git_info["last_commit_days"] <= 30:
                reasons.insert(0, f"近 {git_info['last_commit_days']} 天有提交")
            elif git_info["is_git"] and git_info["last_commit_days"] < 9999:
                reasons.insert(0, f"上次提交 {git_info['last_commit_days']} 天前")

            folder_name = os.path.basename(repo_path.rstrip(os.sep))
            is_stale_or_backup = bool(
                BACKUP_PAT.search(folder_name)
                or (git_info["is_git"] and git_info["last_commit_days"] > 90)
            )
            if is_stale_or_backup:
                reasons.append("疑似历史归档或备份")

            matched = _match_template(folder_name, git_info["remote_url"], template_projects)
            group_name = matched["name"] if matched else folder_name
            policy = _default_policy_for_type(repo_type, markers["has_lfs"])
            repo_entries.append({
                "group_name": group_name,
                "jira": (matched or {}).get("jira", ""),
                "aliases": list((matched or {}).get("aliases") or [folder_name.lower()]),
                "repo": {
                    "id": _repo_id(repo_path),
                    "label": folder_name,
                    "path": repo_path,
                    "type": repo_type,
                    "base_branch": git_info["branch"],
                    "has_lfs": markers["has_lfs"],
                    "lfs_mode": policy["lfs_mode"],
                    "checks": policy["checks"],
                    "allow_auto_merge": policy["allow_auto_merge"],
                    "last_commit_days": git_info["last_commit_days"],
                    "last_commit_ts": git_info["last_commit_ts"],
                    "recent_commits": git_info["recent_commits"],
                    "remote_url": git_info["remote_url"],
                    "ext_counts": ext_counts,
                    "reasons": reasons,
                    "is_stale_or_backup": is_stale_or_backup,
                    "already_added": norm in existing_norm,
                },
            })

    groups_map = {}
    for item in repo_entries:
        gname = item["group_name"]
        if gname not in groups_map:
            groups_map[gname] = {
                "name": gname,
                "jira": item["jira"],
                "aliases": item["aliases"],
                "repos": [],
                "best_days": 9999,
                "has_stale_only": True,
            }
        g = groups_map[gname]
        r = item["repo"]
        g["repos"].append(r)
        g["best_days"] = min(g["best_days"], r["last_commit_days"])
        if not r["is_stale_or_backup"]:
            g["has_stale_only"] = False

    groups = list(groups_map.values())
    for g in groups:
        g["repos"].sort(key=lambda r: (r["is_stale_or_backup"], r["last_commit_days"], r["label"].lower()))
    groups.sort(key=lambda g: (g["has_stale_only"], g["best_days"], g["name"].lower()))
    return groups


def _discovery_model():
    try:
        import agent
        return agent.model_for("discovery")
    except Exception:
        return "sonnet"


def classify_with_ai(
    candidates: list[dict],
    template_projects: list[dict] | None = None,
    claude_bin: str | None = None,
    timeout: int = 60,
) -> dict:
    """可选使用只读 claude -p 对扫描结果做聚合与工作画像推断，失败时无损回退。"""
    fallback_profile = _infer_work_profile(candidates)
    exe = claude_bin or platform_compat.find_executable("claude")
    if not exe or not candidates:
        return {"groups": candidates, "inferred_profile": fallback_profile, "used_ai": False}

    slim = []
    for g in candidates:
        for r in g.get("repos") or []:
            slim.append({
                "path": r.get("path"),
                "label": r.get("label"),
                "guessed_group": g.get("name"),
                "guessed_type": r.get("type"),
                "has_lfs": r.get("has_lfs"),
                "last_commit_days": r.get("last_commit_days"),
                "ext_counts": r.get("ext_counts"),
                "recent_commits": (r.get("recent_commits") or [])[:3],
            })
    prompt = (
        "你是项目归类助手。仅根据以下只读元数据（不要调用任何工具），输出严格 JSON 对象：\n"
        '{"inferred_profile":"偏代码开发|偏美术资源|偏关卡/场景|偏配置表|综合","repos":[{"path":"...","group":"项目名","type":"code|art|level|config","reason":"简短中文依据"}]}\n'
        f"团队已知项目名：{[p.get('name') for p in (template_projects or [])]}\n"
        f"待归类仓库：{json.dumps(slim, ensure_ascii=False)}"
    )
    try:
        p = platform_compat.run_utf8([exe, "-p", prompt, "--model", _discovery_model(), "--output-format", "text"], timeout=timeout)
        raw = (p.stdout or "").strip()
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            return {"groups": candidates, "inferred_profile": fallback_profile, "used_ai": False}
        parsed = json.loads(m.group(0))
        if not isinstance(parsed, dict) or not isinstance(parsed.get("repos"), list):
            return {"groups": candidates, "inferred_profile": fallback_profile, "used_ai": False}
        ai_by_path = {
            platform_compat.normalize_path(x.get("path", "")): x
            for x in parsed["repos"]
            if isinstance(x, dict) and x.get("path")
        }
        regrouped = {}
        for g in candidates:
            for r in g.get("repos") or []:
                norm = platform_compat.normalize_path(r.get("path", ""))
                ai = ai_by_path.get(norm)
                new_group = str((ai or {}).get("group") or g.get("name") or r.get("label"))
                new_type = str((ai or {}).get("type") or r.get("type") or "code")
                if new_type not in ("code", "art", "level", "config"):
                    new_type = r.get("type") or "code"
                nr = dict(r)
                nr["type"] = new_type
                if ai and ai.get("reason"):
                    nr["reasons"] = [str(ai["reason"])] + list(r.get("reasons") or [])
                if new_group not in regrouped:
                    regrouped[new_group] = {
                        "name": new_group,
                        "jira": g.get("jira", ""),
                        "aliases": list(g.get("aliases") or [new_group.lower()]),
                        "repos": [],
                        "best_days": 9999,
                        "has_stale_only": True,
                    }
                regrouped[new_group]["repos"].append(nr)
                regrouped[new_group]["best_days"] = min(regrouped[new_group]["best_days"], nr.get("last_commit_days", 9999))
                if not nr.get("is_stale_or_backup"):
                    regrouped[new_group]["has_stale_only"] = False
        groups = sorted(regrouped.values(), key=lambda g: (g["has_stale_only"], g["best_days"], g["name"].lower()))
        inferred = str(parsed.get("inferred_profile") or fallback_profile)
        return {"groups": groups, "inferred_profile": inferred, "used_ai": True}
    except Exception:
        return {"groups": candidates, "inferred_profile": fallback_profile, "used_ai": False}


def merge_discovered_projects(
    existing: list[dict],
    selected_groups: list[dict],
    ignored_paths: list[str] | None = None,
) -> list[dict]:
    """增量合并用户勾选导入的项目，保留已有手动修改并跳过已忽略路径。"""
    ignored_norm = {platform_compat.normalize_path(p) for p in (ignored_paths or []) if p}
    by_name = {}
    out = []
    for proj in existing or []:
        copy = dict(proj)
        copy["repos"] = [dict(r) for r in (proj.get("repos") or [])]
        by_name[copy["name"].lower()] = copy
        out.append(copy)

    for group in selected_groups or []:
        gname = str(group.get("name") or "").strip()
        if not gname:
            continue
        key = gname.lower()
        target = by_name.get(key)
        if not target:
            target = {
                "name": gname,
                "jira": str(group.get("jira") or ""),
                "aliases": list(group.get("aliases") or [gname.lower()]),
                "enabled": True,
                "repos": [],
            }
            by_name[key] = target
            out.append(target)

        known_paths = {platform_compat.normalize_path(r.get("path", "")) for r in target["repos"]}
        for raw_r in group.get("repos") or []:
            rpath = str(raw_r.get("path") or "").strip()
            norm = platform_compat.normalize_path(rpath)
            if not rpath or norm in ignored_norm or norm in known_paths:
                continue
            known_paths.add(norm)
            rtype = str(raw_r.get("type") or "code")
            if rtype not in ("code", "art", "level", "config"):
                rtype = "code"
            policy = _default_policy_for_type(rtype, bool(raw_r.get("has_lfs")))
            target["repos"].append({
                "id": str(raw_r.get("id") or _repo_id(rpath)),
                "label": str(raw_r.get("label") or os.path.basename(rpath.rstrip("/\\"))),
                "path": rpath,
                "type": rtype,
                "base_branch": str(raw_r.get("base_branch") or ""),
                "lfs_mode": str(raw_r.get("lfs_mode") or policy["lfs_mode"]),
                "checks": list(raw_r.get("checks") if raw_r.get("checks") is not None else policy["checks"]),
                "allow_auto_merge": bool(raw_r.get("allow_auto_merge") if raw_r.get("allow_auto_merge") is not None else policy["allow_auto_merge"]),
            })
    return out


def _repo_hints(repo_path: str) -> dict:
    """读取帮助判断归属的只读线索：Unity 产品名、包名、README 开头。"""
    hints = {}
    ps = os.path.join(repo_path, "ProjectSettings", "ProjectSettings.asset")
    try:
        with open(ps, encoding="utf-8", errors="ignore") as f:
            txt = f.read(60000)
        for key in ("productName", "companyName", "applicationIdentifier"):
            m = re.search(rf"^\s*{key}:\s*(.+)$", txt, re.M)
            if m:
                hints[key] = m.group(1).strip()[:80]
        m = re.search(r"applicationIdentifier:\s*\n((?:\s+\S.*\n)+)", txt)
        if m and "applicationIdentifier" not in hints:
            hints["applicationIdentifier"] = " ".join(m.group(1).split())[:120]
    except Exception:
        pass
    for name in ("README.md", "readme.md", "README.txt"):
        fp = os.path.join(repo_path, name)
        if os.path.isfile(fp):
            try:
                with open(fp, encoding="utf-8", errors="ignore") as f:
                    hints["readme_head"] = f.read(300).strip().replace("\n", " ")
            except Exception:
                pass
            break
    return hints


def _ai_assign(projects_slim: list[dict], repos_slim: list[dict], claude_bin: str | None, timeout: int = 150) -> dict | None:
    """让 claude -p 判断每个仓库属于哪个已配置项目。返回 {norm_path: {project, confidence, reason}}，失败返回 None。"""
    exe = claude_bin or platform_compat.find_executable("claude")
    if not exe or not repos_slim:
        return None
    prompt = (
        "你是游戏项目仓库归属判定助手。下面是已配置的项目（含别名、Jira Key、已关联仓库）和本机扫描到的候选仓库只读元数据（不要调用任何工具）。\n"
        "请判断每个候选仓库属于哪个已配置项目。判断依据：目录名、remote 地址、Unity 产品名/包名、README、最近提交信息、已关联仓库的命名规律（例如同项目的代码仓与美术仓）。\n"
        "规则：只能从已配置项目里选；拿不准就填 null，宁缺毋滥；不同项目名相近时（如 MergeX1 与 MergeX11）要看清完整名称；备份/临时/无关仓库填 null。\n"
        '输出严格 JSON：{"repos":[{"path":"...","project":"项目名或null","confidence":"high|medium|low","reason":"一句中文依据"}]}\n'
        f"已配置项目：{json.dumps(projects_slim, ensure_ascii=False)}\n"
        f"候选仓库：{json.dumps(repos_slim, ensure_ascii=False)}"
    )
    try:
        p = platform_compat.run_utf8([exe, "-p", prompt, "--model", _discovery_model(), "--output-format", "text"], timeout=timeout)
        m = re.search(r"\{[\s\S]*\}", (p.stdout or "").strip())
        if not m:
            return None
        parsed = json.loads(m.group(0))
        out = {}
        for x in parsed.get("repos") or []:
            if isinstance(x, dict) and x.get("path"):
                out[platform_compat.normalize_path(str(x["path"]))] = x
        return out or None
    except Exception:
        return None


def autolink_projects(
    projects: list[dict],
    roots: list[str],
    template_projects: list[dict] | None = None,
    ignored_paths: list[str] | None = None,
    max_depth: int = 3,
    use_ai: bool = True,
    claude_bin: str | None = None,
) -> dict:
    """智能关联：用 AI（失败回退名称规则）把本机仓库归到已配置项目上。

    只读扫描；只关联「已配置的项目」，不新建项目；跳过已关联、已忽略、疑似备份的目录；
    AI 判为 low/null 的不关联。返回 {"projects", "linked": [{project,path,type,reason}], "unmatched", "used_ai"}。
    """
    configured = {str(p.get("name") or "").lower(): p for p in projects or []}
    tpl_alias = {str(t.get("name") or "").lower(): list(t.get("aliases") or []) for t in template_projects or []}
    pool = []
    for p in projects or []:
        key = str(p.get("name") or "").lower()
        aliases = list(dict.fromkeys(list(p.get("aliases") or []) + tpl_alias.get(key, [])))
        pool.append({"name": p.get("name"), "jira": p.get("jira") or "", "aliases": aliases})
    existing_paths = [r.get("path") for p in projects or [] for r in (p.get("repos") or []) if isinstance(r, dict) and r.get("path")]
    groups = scan_projects(
        roots,
        template_projects=pool,
        ignored_paths=ignored_paths,
        existing_paths=existing_paths,
        max_depth=max_depth,
    )
    cands = []  # (规则猜测的项目名, repo)
    for g in groups:
        for r in g["repos"]:
            if r["is_stale_or_backup"] or r["already_added"]:
                continue
            cands.append((g["name"] if g["name"].lower() in configured else "", r))

    ai = None
    if use_ai and cands:
        projects_slim = [{
            "name": p.get("name"), "jira": p.get("jira") or "",
            "aliases": next((x["aliases"] for x in pool if x["name"] == p.get("name")), []),
            "linked_repos": [os.path.basename(str(r.get("path") or "").rstrip("/\\")) for r in (p.get("repos") or []) if isinstance(r, dict)],
        } for p in projects or []]
        repos_slim = [{
            "path": r["path"], "folder": r["label"], "rule_guess": guess or None,
            "remote_url": r.get("remote_url"), "branch": r.get("base_branch"),
            "type": r.get("type"), "recent_commits": (r.get("recent_commits") or [])[:3],
            "hints": _repo_hints(r["path"]),
        } for guess, r in cands[:80]]
        ai = _ai_assign(projects_slim, repos_slim, claude_bin)

    by_project, linked, unmatched = {}, [], []
    for guess, r in cands:
        proj, reason = "", ""
        if ai is not None:
            a = ai.get(platform_compat.normalize_path(r["path"]))
            name = str((a or {}).get("project") or "").strip()
            if a and name.lower() in configured and str(a.get("confidence") or "").lower() != "low":
                proj = configured[name.lower()]["name"]
                reason = str(a.get("reason") or "AI 判定")
        elif guess:
            proj, reason = configured[guess.lower()]["name"], "名称规则匹配"
        if not proj:
            unmatched.append(r["path"])
            continue
        by_project.setdefault(proj, []).append(r)
        linked.append({"project": proj, "path": r["path"], "type": r["type"], "reason": reason})
    selected = [{"name": n, "repos": rs} for n, rs in by_project.items()]
    merged = merge_discovered_projects(projects, selected, ignored_paths) if selected else projects
    return {"projects": merged, "linked": linked, "unmatched": unmatched, "used_ai": ai is not None}
