"""通用多仓库策略与安全守卫（纯标准库）。

按仓库内容特征（code / art / level / config）自动决定：
- LFS 策略（skip / on_demand / full）
- 适用的自动校验项（compile_cs / unity_meta / json_valid）
- 自动合并守卫（art/level 仓库或含二进制改动时强制 L2 人工确认）
- 变更摘要（区分文本文件与二进制文件及前后大小）
- 需求到目标仓库的推荐路由
"""
import hashlib
import json
import os
import re

import platform_compat

REPO_TYPES = ("code", "art", "level", "config")

BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".tga", ".bmp", ".gif", ".webp", ".psd", ".psb",
    ".fbx", ".obj", ".blend", ".max", ".ma", ".mb", ".dae",
    ".mp3", ".wav", ".ogg", ".flac", ".m4a", ".mp4", ".mov", ".avi",
    ".ttf", ".otf", ".woff", ".woff2", ".exr", ".hdr", ".dds", ".ktx",
    ".dll", ".so", ".dylib", ".aar", ".framework", ".zip", ".rar", ".7z",
    ".xlsx", ".xls", ".pdf", ".bytes", ".bundle", ".ab", ".skel",
}

EDITOR_ASSET_EXTS = {".unity", ".prefab", ".asset", ".mat", ".anim", ".controller", ".umap", ".uasset"}

TYPE_DEFAULTS = {
    "code": {"lfs_mode": "skip", "checks": ["compile_cs"], "allow_auto_merge": True},
    "art": {"lfs_mode": "on_demand", "checks": ["unity_meta"], "allow_auto_merge": False},
    "level": {"lfs_mode": "on_demand", "checks": ["unity_meta", "json_valid"], "allow_auto_merge": False},
    "config": {"lfs_mode": "skip", "checks": ["json_valid"], "allow_auto_merge": True},
}

ROUTE_RULES = [
    ("level", re.compile(r"关卡|场景|prefab|stage|level|map|地图|布置", re.I)),
    ("art", re.compile(r"美术|图标|icon|动画|spine|ui图|贴图|模型|特效|音效|音频|sprite|fbx|psd", re.I)),
    ("config", re.compile(r"改表|配表|配置表|xlsx|csv|excel|掉落表|奖励表|礼包表|多语言表", re.I)),
    ("code", re.compile(r"报错|崩溃|闪退|exception|nullreference|编译|bug|接口|逻辑|代码|脚本", re.I)),
]


def _repo_id(path: str) -> str:
    h = hashlib.sha1(platform_compat.normalize_path(path).encode("utf-8")).hexdigest()[:8]
    return f"repo_{h}"


def _checks_stale(rtype: str, checks: list, checks_type) -> bool:
    """checks 是否是另一种仓库类型留下的。面板改仓库类型时会把旧字段原样带回，
    art → code 之后 checks 还是 ["unity_meta"]，编译检查就被静默关掉了。
    - 有 checks_type：和当前类型不一致就是过期的；一致则原样保留（允许手工定制）
    - 没有 checks_type（旧数据）：恰好等于另一种类型的默认值、又不是本类型默认值，判为遗留"""
    if checks_type:
        return str(checks_type).lower() != rtype
    cur = sorted(str(c) for c in checks if c)
    if cur == sorted(TYPE_DEFAULTS[rtype]["checks"]):
        return False
    return any(cur == sorted(d["checks"]) for k, d in TYPE_DEFAULTS.items() if k != rtype)


def normalize_repo(raw, default_type: str = "code") -> dict:
    if isinstance(raw, str):
        path = raw.strip()
        raw_dict = {"path": path, "type": default_type}
    elif isinstance(raw, dict):
        raw_dict = dict(raw)
        path = str(raw_dict.get("path") or "").strip()
    else:
        raw_dict = {"path": "", "type": default_type}
        path = ""

    rtype = str(raw_dict.get("type") or default_type).lower()
    if rtype not in REPO_TYPES:
        rtype = "code"
    defaults = TYPE_DEFAULTS[rtype]
    lfs_mode = str(raw_dict.get("lfs_mode") or defaults["lfs_mode"]).lower()
    if lfs_mode not in ("skip", "on_demand", "full"):
        lfs_mode = defaults["lfs_mode"]
    checks = raw_dict.get("checks")
    if not isinstance(checks, list) or _checks_stale(rtype, checks, raw_dict.get("checks_type")):
        checks = list(defaults["checks"])
    allow_auto_merge = bool(
        raw_dict["allow_auto_merge"] if "allow_auto_merge" in raw_dict else defaults["allow_auto_merge"]
    )
    return {
        "id": str(raw_dict.get("id") or _repo_id(path)),
        "label": str(raw_dict.get("label") or os.path.basename(path.rstrip("/\\")) or path),
        "path": path,
        "type": rtype,
        "base_branch": str(raw_dict.get("base_branch") or ""),
        "lfs_mode": lfs_mode,
        "checks": [str(c) for c in checks if c],
        "checks_type": rtype,          # 这份 checks 是按哪种仓库类型定的；类型变了就重置（见 _checks_stale）
        "allow_auto_merge": allow_auto_merge,
        # 自主任务 claude -p 的启动目录（留空 = 主仓库 path）。用于加载挂在另一份工程目录下的项目 MCP
        "claude_cwd": str(raw_dict.get("claude_cwd") or "").strip(),
    }


def is_binary_path(rel_path: str) -> bool:
    ext = os.path.splitext(rel_path or "")[1].lower()
    return ext in BINARY_EXTS


def is_editor_asset_path(rel_path: str) -> bool:
    ext = os.path.splitext(rel_path or "")[1].lower()
    return ext in EDITOR_ASSET_EXTS


def effective_lfs_env(repo: dict) -> dict:
    norm = normalize_repo(repo)
    if norm["lfs_mode"] == "skip":
        return {"GIT_LFS_SKIP_SMUDGE": "1"}
    return {}


def should_run_compile_check(repo: dict, global_enabled: bool) -> bool:
    if not global_enabled:
        return False
    norm = normalize_repo(repo)
    return norm["type"] == "code" and "compile_cs" in norm["checks"]


def can_auto_merge(repo: dict, changed_files: list[str], global_level: str) -> tuple[bool, str]:
    if global_level != "L1":
        return False, "当前合并授权级别非 L1"
    norm = normalize_repo(repo)
    if not norm["allow_auto_merge"]:
        return False, "该仓库已设置为禁止自动合并，需人工确认"
    if norm["type"] in ("art", "level"):
        risky = [f for f in (changed_files or []) if is_binary_path(f) or is_editor_asset_path(f)]
        if risky:
            return False, f"检测到 {len(risky)} 个二进制/场景资产改动，已降级为人工确认合并"
    return True, ""


def _check_unity_meta(worktree: str, changed_files: list[str]) -> dict:
    missing = []
    for rel in changed_files or []:
        norm_rel = rel.replace("\\", "/")
        if not norm_rel.startswith("Assets/") or norm_rel.endswith(".meta"):
            continue
        full = os.path.join(worktree, norm_rel)
        if os.path.exists(full) and not os.path.exists(full + ".meta"):
            missing.append(norm_rel)
    if missing:
        return {
            "check": "unity_meta",
            "ok": False,
            "detail": f"缺少 .meta 文件：{', '.join(missing[:10])}",
        }
    return {"check": "unity_meta", "ok": True, "detail": "Unity .meta 配对正常"}


def _check_json_valid(worktree: str, changed_files: list[str]) -> dict:
    bad = []
    for rel in changed_files or []:
        if os.path.splitext(rel)[1].lower() != ".json":
            continue
        full = os.path.join(worktree, rel)
        if not os.path.isfile(full):
            continue
        try:
            with open(full, encoding="utf-8") as f:
                json.load(f)
        except Exception as ex:
            bad.append(f"{rel} ({type(ex).__name__})")
    if bad:
        return {
            "check": "json_valid",
            "ok": False,
            "detail": f"JSON 格式错误：{', '.join(bad[:10])}",
        }
    return {"check": "json_valid", "ok": True, "detail": "JSON 格式校验通过"}


def run_repo_checks(repo: dict, worktree: str, changed_files: list[str]) -> list[dict]:
    norm = normalize_repo(repo)
    results = []
    for chk in norm["checks"]:
        if chk == "unity_meta":
            results.append(_check_unity_meta(worktree, changed_files))
        elif chk == "json_valid":
            results.append(_check_json_valid(worktree, changed_files))
    return results


def _git_blob_size(worktree: str, ref: str, rel_path: str) -> int:
    git_bin = platform_compat.find_executable("git")
    if not git_bin or not ref:
        return 0
    try:
        p = platform_compat.run_utf8([git_bin, "-C", worktree, "cat-file", "-s", f"{ref}:{rel_path}"], timeout=5)
        if p.returncode == 0 and (p.stdout or "").strip().isdigit():
            return int(p.stdout.strip())
    except Exception:
        pass
    return 0


def summarize_changes(worktree: str, base_sha: str, changed_files: list[str]) -> dict:
    text_files = []
    binary_files = []
    editor_files = []
    for rel in changed_files or []:
        full = os.path.join(worktree, rel)
        after_bytes = os.path.getsize(full) if os.path.isfile(full) else 0
        before_bytes = _git_blob_size(worktree, base_sha, rel)
        item = {
            "path": rel,
            "before_bytes": before_bytes,
            "after_bytes": after_bytes,
        }
        if is_binary_path(rel):
            binary_files.append(item)
        elif is_editor_asset_path(rel):
            editor_files.append(item)
        else:
            text_files.append(item)
    return {
        "text_files": text_files,
        "binary_files": binary_files,
        "editor_files": editor_files,
        "total_files": len(text_files) + len(binary_files) + len(editor_files),
        "requires_manual_merge": bool(binary_files or editor_files),
    }


def route_repo_for_request(repos: list[dict], text: str) -> dict | None:
    if not repos:
        return None
    norm_repos = [normalize_repo(r) for r in repos if r]
    if not norm_repos:
        return None
    body = str(text or "")
    for target_type, pat in ROUTE_RULES:
        if pat.search(body):
            for r in norm_repos:
                if r["type"] == target_type:
                    return r
    return norm_repos[0]
