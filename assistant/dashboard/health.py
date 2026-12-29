"""基础设施健康哨兵与日志/缓存自动清理。

巡检项：
  - dws 登录态与 refresh token 剩余有效期（≤5 天预警）
  - Jira API Token 有效性
  - claude CLI 可用性
  - monitor_dws 进程存活 & 钉钉卡片回调长连接状态
  - 仓库根目录可读性（独立超时线程，防止 macOS TCC 权限弹窗卡死主服务）
  - build_logs / compile_cache / autorun_diffs / media_cache / .claude-auto 磁盘占用与安全清理
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime

import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
if os.path.dirname(HERE) not in sys.path:
    sys.path.insert(0, os.path.dirname(HERE))
import monitor_dws  # noqa: E402

DATA_DIR = platform_compat.default_data_dir()
BUILD_LOGS = os.path.join(DATA_DIR, "build_logs")
COMPILE_CACHE = os.path.join(DATA_DIR, "compile_cache")
DIFF_DIR = os.path.join(DATA_DIR, "autorun_diffs")
MEDIA_CACHE = os.path.join(DATA_DIR, "media_cache")
WT_ROOT = os.environ.get("CSM_WORKTREE_ROOT") or os.path.join(DATA_DIR, "worktrees")

RETENTION_RULES = {
    "build_logs": {"path": BUILD_LOGS, "max_days": 14, "max_mb": 200},
    "media_cache": {"path": MEDIA_CACHE, "max_days": 7, "max_mb": 150},
    "autorun_diffs": {"path": DIFF_DIR, "max_days": 30, "max_mb": 50},
    "compile_cache": {"path": COMPILE_CACHE, "max_days": 30, "max_mb": 500},
}

_lock = threading.Lock()
_state = {"checks": [], "disk": {}, "overall": "ok", "checked_at": "", "last_alert_key": ""}


def _dir_size(path):
    if not os.path.exists(path):
        return 0, 0
    total, count = 0, 0
    for dp, _, fns in os.walk(path):
        for fn in fns:
            fp = os.path.join(dp, fn)
            try:
                if os.path.isfile(fp) and not os.path.islink(fp):
                    total += os.path.getsize(fp)
                    count += 1
            except Exception:
                pass
    return total, count


def disk_usage():
    out = {}
    for name, cfg in RETENTION_RULES.items():
        b, c = _dir_size(cfg["path"])
        out[name] = {"bytes": b, "mb": round(b / (1024 * 1024), 1), "files": c, "max_mb": cfg["max_mb"], "max_days": cfg["max_days"]}
    wb, wc = _dir_size(WT_ROOT)
    out["worktrees"] = {"bytes": wb, "mb": round(wb / (1024 * 1024), 1), "files": wc, "max_mb": 0, "max_days": 0}
    return out


def cleanup_caches(dry_run=False):
    """按保留天数 + 容量上限安全清理缓存目录（绝不碰 .claude-auto 活跃 worktree）。"""
    now_ts = time.time()
    removed_files = 0
    freed_bytes = 0
    details = []
    for name, cfg in RETENTION_RULES.items():
        base = cfg["path"]
        if not os.path.isdir(base):
            continue
        items = []
        for dp, _, fns in os.walk(base):
            for fn in fns:
                fp = os.path.join(dp, fn)
                if not os.path.isfile(fp) or os.path.islink(fp):
                    continue
                try:
                    st = os.stat(fp)
                    items.append((st.st_mtime, st.st_size, fp))
                except Exception:
                    pass
        items.sort(key=lambda x: x[0])  # oldest first
        max_age = cfg["max_days"] * 86400
        max_bytes = cfg["max_mb"] * 1024 * 1024
        cur_bytes = sum(x[1] for x in items)
        dir_removed, dir_freed = 0, 0
        for mtime, size, fp in items:
            expired = (now_ts - mtime) > max_age
            over_cap = cur_bytes > max_bytes
            if expired or over_cap:
                if not dry_run:
                    try:
                        os.remove(fp)
                    except Exception:
                        continue
                cur_bytes -= size
                dir_removed += 1
                dir_freed += size
        if dir_removed:
            details.append(f"{name}: {dir_removed} 文件 / {round(dir_freed / (1024 * 1024), 1)} MB")
            removed_files += dir_removed
            freed_bytes += dir_freed
    return {"dry_run": dry_run, "removed_files": removed_files,
            "freed_mb": round(freed_bytes / (1024 * 1024), 1), "details": details, "disk": disk_usage()}


def _check_dws_auth():
    try:
        p = platform_compat.run_dws(["auth", "status"], timeout=12)
        out = (p.stdout or "") + (p.stderr or "")
        if p.returncode != 0:
            return {"key": "dws_auth", "name": "钉钉 dws 登录态", "level": "error", "detail": out.strip()[:120] or "未登录或已失效"}
        # 尝试解析过期时间
        m = re.search(r"(?:refresh[^\n]*?)(20\d\d-\d\d-\d\d[T\s]\d\d:\d\d:\d\d)", out, re.I)
        if m:
            exp_s = m.group(1).replace("T", " ")
            try:
                exp_dt = datetime.strptime(exp_s, "%Y-%m-%d %H:%M:%S")
                days = (exp_dt - datetime.now()).days
                if days <= 0:
                    return {"key": "dws_auth", "name": "钉钉 dws 登录态", "level": "error", "detail": f"refresh 已过期（{exp_s}），请运行 dws auth login"}
                if days <= 5:
                    return {"key": "dws_auth", "name": "钉钉 dws 登录态", "level": "warn", "detail": f"剩余 {days} 天过期（{exp_s[:10]}），建议提前重新登录"}
                return {"key": "dws_auth", "name": "钉钉 dws 登录态", "level": "ok", "detail": f"正常（refresh 剩余约 {days} 天）"}
            except Exception:
                pass
        if "authenticated" in out.lower() or "ok" in out.lower() or "已登录" in out or "user_name" in out.lower():
            return {"key": "dws_auth", "name": "钉钉 dws 登录态", "level": "ok", "detail": "已登录"}
        return {"key": "dws_auth", "name": "钉钉 dws 登录态", "level": "ok", "detail": out.strip().splitlines()[0][:80] if out.strip() else "可用"}
    except subprocess.TimeoutExpired:
        return {"key": "dws_auth", "name": "钉钉 dws 登录态", "level": "warn", "detail": "检查超时"}
    except Exception as ex:
        return {"key": "dws_auth", "name": "钉钉 dws 登录态", "level": "error", "detail": str(ex)[:120]}


def _check_jira(jira_base, token):
    if not token:
        return {"key": "jira", "name": "Jira API Token", "level": "warn", "detail": "未配置 JIRA_API_TOKEN"}
    try:
        req = urllib.request.Request(f"{jira_base.rstrip('/')}/rest/api/2/myself",
                                     headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            js = json.loads(resp.read().decode("utf-8"))
        return {"key": "jira", "name": "Jira API Token", "level": "ok", "detail": f"正常（{js.get('displayName') or js.get('name') or 'OK'}）"}
    except Exception as ex:
        return {"key": "jira", "name": "Jira API Token", "level": "error", "detail": f"连接失败：{str(ex)[:100]}"}


def _check_claude_cli():
    path = shutil.which("claude")
    if not path:
        return {"key": "claude", "name": "Claude CLI", "level": "error", "detail": "未找到 claude 命令"}
    try:
        p = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=6)
        ver = (p.stdout or p.stderr).strip().splitlines()[0][:60] if (p.stdout or p.stderr) else "已安装"
        if p.returncode == 0:
            return {"key": "claude", "name": "Claude CLI", "level": "ok", "detail": ver}
        return {"key": "claude", "name": "Claude CLI", "level": "warn", "detail": ver}
    except Exception as ex:
        return {"key": "claude", "name": "Claude CLI", "level": "warn", "detail": str(ex)[:80]}


def _check_repo_root(path, timeout=3.0):
    res = {"ok": False, "err": "超时（可能被 macOS 文件权限拦截）"}
    def probe():
        try:
            if not os.path.isdir(path):
                res.update(ok=False, err="目录不存在")
                return
            os.listdir(path)
            res.update(ok=True, err="")
        except Exception as ex:
            res.update(ok=False, err=str(ex)[:100])
    th = threading.Thread(target=probe, daemon=True)
    th.start()
    th.join(timeout=timeout)
    return res["ok"], res["err"]


def run_checks(monitor_alive_fn, card_state, jira_base, jira_token_fn, repo_roots, notify_fn=None):
    checks = []
    # 1. monitor_dws
    alive = monitor_alive_fn() if monitor_alive_fn else False
    lost = monitor_dws.read_state(DATA_DIR).get("missing") if alive else None
    checks.append({"key": "monitor", "name": "消息监控进程", "level": "ok" if alive and not lost else "error",
                   "detail": "未运行，钉钉实时消息已暂停采集" if not alive else
                   f"订阅丢失（{monitor_dws.names(lost)}），正在自动重建" if lost else "运行中"})
    # 2. cardapprove listener
    cs = (card_state or {}).get("listener") or "未启动"
    clv = "ok" if any(k in cs for k in ("监听中", "已连接", "运行", "已就绪", "就绪")) else ("warn" if "重连" in cs or "启动" in cs else "error")
    checks.append({"key": "card_ws", "name": "钉钉卡片回调长连接", "level": clv, "detail": cs})
    # 3. dws auth
    checks.append(_check_dws_auth())
    # 4. Jira
    checks.append(_check_jira(jira_base, jira_token_fn() if jira_token_fn else ""))
    # 5. Claude CLI
    checks.append(_check_claude_cli())
    # 6. Repo roots（防 TCC 卡死）
    bad_roots = []
    for r in (repo_roots or []):
        ok, err = _check_repo_root(r)
        if not ok:
            bad_roots.append(f"{r}: {err}")
    checks.append({
        "key": "repo_roots", "name": "代码仓目录访问",
        "level": "warn" if bad_roots else "ok",
        "detail": "；".join(bad_roots) if bad_roots else f"{len(repo_roots or [])} 个根目录可读",
    })
    # 7. Disk usage
    du = disk_usage()
    over = [k for k, v in du.items() if v["max_mb"] and v["mb"] > v["max_mb"]]
    total_mb = round(sum(v["mb"] for v in du.values()), 1)
    checks.append({
        "key": "disk", "name": "缓存与日志占用",
        "level": "warn" if over else "ok",
        "detail": f"共 {total_mb} MB" + (f"（超出上限：{', '.join(over)}）" if over else ""),
    })

    overall = "error" if any(c["level"] == "error" for c in checks) else ("warn" if any(c["level"] == "warn" for c in checks) else "ok")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    alert_key = "|".join(f"{c['key']}:{c['level']}" for c in checks if c["level"] != "ok")

    with _lock:
        prev_key = _state["last_alert_key"]
        _state["checks"] = checks
        _state["disk"] = du
        _state["overall"] = overall
        _state["checked_at"] = now_str
        _state["last_alert_key"] = alert_key

    if notify_fn and alert_key and alert_key != prev_key:
        bad = [f"{c['name']}（{c['detail'][:36]}）" for c in checks if c["level"] == "error"]
        if bad:
            try:
                notify_fn("系统健康告警", f"{len(bad)} 项异常", "；".join(bad)[:140],
                          f"Antigravity 请确认：钉钉助手有 {len(bad)} 项健康检查异常")
            except Exception:
                pass
    return payload()


def payload():
    with _lock:
        return {
            "overall": _state["overall"],
            "checks": list(_state["checks"]),
            "disk": dict(_state["disk"]),
            "checked_at": _state["checked_at"],
        }


def loop(monitor_alive_fn, card_state, jira_base, jira_token_fn, repo_roots, notify_fn, interval=300):
    time.sleep(8)
    # 启动时顺手清理一次过期缓存（仅超期/超限文件）
    try:
        cleanup_caches(dry_run=False)
    except Exception:
        pass
    while True:
        try:
            run_checks(monitor_alive_fn, card_state, jira_base, jira_token_fn, repo_roots, notify_fn)
        except Exception as ex:
            print(f"[health] {ex}", flush=True)
        time.sleep(interval)
