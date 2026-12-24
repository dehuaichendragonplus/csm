"""个人身份自动汇聚与本人归属判定（纯标准库）。

自动读取三源身份：
1. 钉钉 dws auth status（user_name / user_id / corp_id / corp_name）
2. Git config（global 优先，为空时回退已选项目仓库本地配置）
3. Jira GET /rest/api/2/myself（name / displayName / emailAddress）
注意：token 绝不写入 profile.json 或日志。
"""
import json
import os
import urllib.error
import urllib.request

import jobtitle
import platform_compat


def _empty_profile() -> dict:
    return {
        "user_name": "",
        "user_id": "",
        "corp_id": "",
        "corp_name": "",
        "title": "",
        "dept_name": "",
        "git_name": "",
        "git_email": "",
        "jira_username": "",
        "jira_display_name": "",
        "jira_email": "",
        "aliases": [],
        "inferred_profile": "",
        "dws_authenticated": False,
        "dws_refresh_expires_at": "",
    }


def load_profile(path: str) -> dict:
    base = _empty_profile()
    if not path or not os.path.isfile(path):
        return base
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            base.update(raw)
            if not isinstance(base.get("aliases"), list):
                base["aliases"] = []
    except Exception:
        pass
    return base


def save_profile(path: str, profile: dict) -> dict:
    data = _empty_profile()
    if isinstance(profile, dict):
        for k in data:
            if k in profile:
                data[k] = profile[k]
    if not isinstance(data.get("aliases"), list):
        data["aliases"] = []
    data["aliases"] = [str(a).strip() for a in data["aliases"] if str(a).strip()]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return data


def parse_dws_auth_status(raw_output: str) -> dict:
    empty = {
        "authenticated": False,
        "token_valid": False,
        "refresh_token_valid": False,
        "refresh_expires_at": "",
        "user_name": "",
        "user_id": "",
        "corp_id": "",
        "corp_name": "",
    }
    text = (raw_output or "").strip()
    if not text:
        return empty
    start = text.find("{")
    if start < 0:
        return empty
    try:
        js = json.loads(text[start:])
    except Exception:
        return empty
    if not isinstance(js, dict):
        return empty
    return {
        "authenticated": bool(js.get("authenticated")),
        "token_valid": bool(js.get("token_valid")),
        "refresh_token_valid": bool(js.get("refresh_token_valid")),
        "refresh_expires_at": str(js.get("refresh_expires_at") or ""),
        "user_name": str(js.get("user_name") or ""),
        "user_id": str(js.get("user_id") or ""),
        "corp_id": str(js.get("corp_id") or ""),
        "corp_name": str(js.get("corp_name") or ""),
    }


def detect_dws_identity(dws_bin: str | None = None) -> dict:
    exe = dws_bin or platform_compat.find_executable("dws")
    if not exe:
        return parse_dws_auth_status("")
    try:
        p = platform_compat.run_utf8([exe, "auth", "status"], timeout=10)
        return parse_dws_auth_status(p.stdout or "")
    except Exception as ex:
        return {**parse_dws_auth_status(""), "error": f"执行 dws auth status 失败：{ex}"[:200]}


def _git_config_get(git_bin: str, args: list[str], cwd: str | None = None) -> str:
    try:
        p = platform_compat.run_utf8([git_bin] + args, cwd=cwd, timeout=5)
        if p.returncode == 0:
            return (p.stdout or "").strip()
    except Exception:
        pass
    return ""


def detect_git_identity(repo_dirs: list[str] | None = None) -> dict:
    git_bin = platform_compat.find_executable("git")
    if not git_bin:
        return {"git_name": "", "git_email": ""}
    name = _git_config_get(git_bin, ["config", "--global", "user.name"])
    email = _git_config_get(git_bin, ["config", "--global", "user.email"])
    if (not name or not email) and repo_dirs:
        for repo in repo_dirs:
            if not repo or not os.path.isdir(repo):
                continue
            if not name:
                name = _git_config_get(git_bin, ["config", "user.name"], cwd=repo)
            if not email:
                email = _git_config_get(git_bin, ["config", "user.email"], cwd=repo)
            if name and email:
                break
    return {"git_name": name, "git_email": email}


def detect_jira_identity(jira_base: str, token: str, timeout: int = 10) -> dict:
    base = (jira_base or "").strip().rstrip("/")
    tok = (token or "").strip()
    if not base or not tok:
        return {"ok": False, "name": "", "display_name": "", "email": "", "error": "缺少 Jira 地址或 Token"}
    req = urllib.request.Request(
        f"{base}/rest/api/2/myself",
        headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            js = json.load(r)
        return {
            "ok": True,
            "name": str(js.get("name") or ""),
            "display_name": str(js.get("displayName") or ""),
            "email": str(js.get("emailAddress") or ""),
            "error": "",
        }
    except urllib.error.HTTPError as ex:
        return {"ok": False, "name": "", "display_name": "", "email": "", "error": f"Jira 校验失败（HTTP {ex.code}）"}
    except Exception as ex:
        return {"ok": False, "name": "", "display_name": "", "email": "", "error": f"连接 Jira 失败：{type(ex).__name__}"}


def refresh_job(path: str) -> dict:
    """从钉钉通讯录更新本人职位与部门；查询失败时保留原值"""
    job = jobtitle.detect_self()
    current = load_profile(path)
    return save_profile(path, {**current, **job}) if job else current


def refresh_profile(
    path: str,
    jira_base: str = "",
    jira_token: str = "",
    repo_dirs: list[str] | None = None,
) -> dict:
    current = load_profile(path)
    dws = detect_dws_identity()
    git = detect_git_identity(repo_dirs)
    if not dws.get("error"):      # dws 没跑起来 / 超时不等于未登录，保留上次状态
        current["dws_authenticated"] = bool(dws.get("authenticated"))
        current["dws_refresh_expires_at"] = dws.get("refresh_expires_at") or ""
    if dws.get("user_name"):
        current["user_name"] = dws["user_name"]
    if dws.get("user_id"):
        current["user_id"] = dws["user_id"]
    if dws.get("corp_id"):
        current["corp_id"] = dws["corp_id"]
    if dws.get("corp_name"):
        current["corp_name"] = dws["corp_name"]
    if current["dws_authenticated"]:
        current.update(jobtitle.detect_self() or {})
    if git.get("git_name"):
        current["git_name"] = git["git_name"]
    if git.get("git_email"):
        current["git_email"] = git["git_email"]
    if jira_base and jira_token:
        jira = detect_jira_identity(jira_base, jira_token)
        if jira.get("ok"):
            current["jira_username"] = jira["name"]
            current["jira_display_name"] = jira["display_name"]
            current["jira_email"] = jira["email"]
    # dws_error 只随本次结果返回给界面，不落盘
    return {**save_profile(path, current), "dws_error": dws.get("error") or ""}


def my_names(profile: dict) -> list[str]:
    if not isinstance(profile, dict):
        return []
    seen = set()
    out = []
    candidates = [
        profile.get("user_name"),
        profile.get("jira_display_name"),
        profile.get("jira_username"),
        profile.get("git_name"),
    ] + list(profile.get("aliases") or [])
    for c in candidates:
        s = str(c or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def is_me_author(author_text: str, profile: dict) -> bool:
    text = str(author_text or "").strip().lower()
    if not text or not isinstance(profile, dict):
        return False
    tokens = [n.lower() for n in my_names(profile)]
    for email_key in ("git_email", "jira_email"):
        em = str(profile.get(email_key) or "").strip().lower()
        if em:
            tokens.append(em)
    return any(tok and tok in text for tok in tokens)
