"""Jenkins 访问 + 构建失败日志的根因摘录与分类（给 autorun 构建自愈用）

凭证：复用本机 Jenkins MCP 的配置（~/.claude.json → mcpServers.jenkins.env），不另存 token。
日志动辄十几万行，真正的根因常被噪声淹没（Licensing / usbmuxd 的 Error 都是常态），
所以先按规则摘出：失败阶段、根因附近的行、编译错误、异常，再交给分类规则 / Claude。
"""
import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = platform_compat.default_data_dir()
LOG_DIR = os.path.join(DATA_DIR, "build_logs")

import time

_cfg = None
_perm_cache = None
_perm_cache_at = 0.0
PERM_TTL_SEC = 60.0


def reset_cache():
    global _cfg, _perm_cache, _perm_cache_at
    _cfg = None
    _perm_cache = None
    _perm_cache_at = 0.0


def cfg():
    global _cfg
    if _cfg is None:
        env_url = (os.environ.get("JENKINS_URL") or os.environ.get("MCP_JENKINS_URL") or "").strip().rstrip("/")
        env_user = (os.environ.get("JENKINS_USER") or os.environ.get("MCP_JENKINS_USER") or "").strip()
        env_tok = (os.environ.get("JENKINS_TOKEN") or os.environ.get("MCP_JENKINS_API_TOKEN") or "").strip()
        if env_url and env_user and env_tok:
            _cfg = {
                "url": env_url,
                "auth": "Basic " + base64.b64encode(f"{env_user}:{env_tok}".encode()).decode(),
                "source": "env",
            }
            return _cfg
        try:
            with open(os.path.expanduser("~/.claude.json"), encoding="utf-8") as f:
                env = json.load(f)["mcpServers"]["jenkins"]["env"]
            _cfg = {
                "url": env["MCP_JENKINS_URL"].rstrip("/"),
                "auth": "Basic " + base64.b64encode(
                    f'{env["MCP_JENKINS_USER"]}:{env["MCP_JENKINS_API_TOKEN"]}'.encode()
                ).decode(),
                "source": "mcp",
            }
        except Exception as ex:
            raise RuntimeError(f"未配置 Jenkins 凭证：{type(ex).__name__}")
    return _cfg


def probe_permissions(force: bool = False, timeout: int = 5) -> dict:
    """探测本机是否有可用的 Jenkins 凭证与只读/触发权限，无权限时自动降级为 readonly（60s TTL 缓存）。"""
    global _perm_cache, _perm_cache_at
    if _perm_cache is not None and not force and (time.time() - _perm_cache_at) < PERM_TTL_SEC:
        return dict(_perm_cache)
    try:
        c = cfg()
    except Exception:
        _perm_cache = {
            "mode": "readonly",
            "can_read_logs": False,
            "can_trigger": False,
            "url": "",
            "reason": "未配置 Jenkins 凭证（仅展示钉钉群内只读构建信息）",
        }
        _perm_cache_at = time.time()
        return dict(_perm_cache)

    try:
        me = call(f"{c['url']}/me/api/json", timeout=timeout)
        can_read = bool(me and (me.get("id") or me.get("fullName")))
        _perm_cache = {
            "mode": "full" if can_read else "readonly",
            "can_read_logs": can_read,
            "can_trigger": can_read,
            "url": c["url"],
            "reason": "已验证 Jenkins 访问权限" if can_read else "Jenkins 返回空身份，降级为只读模式",
        }
    except Exception as ex:
        _perm_cache = {
            "mode": "readonly",
            "can_read_logs": False,
            "can_trigger": False,
            "url": c.get("url", ""),
            "reason": f"无法访问 Jenkins（{type(ex).__name__}），仅展示钉钉群内只读构建信息",
        }
    _perm_cache_at = time.time()
    return dict(_perm_cache)


def _origin(parts):
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, (parts.hostname or "").lower(), port


def is_own_url(url):
    """url 是否指向配置里的那台 Jenkins（协议 / 主机 / 端口一致，路径在它之下，不夹带账号）。
    构建记录里的链接是从群消息里抠出来的，谁都能发；带凭证的请求只能发给自己配置的 Jenkins。"""
    try:
        u, base = urllib.parse.urlsplit(str(url or "")), urllib.parse.urlsplit(cfg()["url"])
        if u.scheme not in ("http", "https") or u.username or u.password or _origin(u) != _origin(base):
            return False
        bp = base.path.rstrip("/")
        return u.path == bp or u.path.startswith(bp + "/")
    except Exception:
        return False


class _OwnRedirects(urllib.request.HTTPRedirectHandler):
    """urllib 跟随重定向时会把 Authorization 头原样带过去：只允许跳到自己的 Jenkins"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_own_url(newurl):
            raise urllib.error.HTTPError(newurl, code, "拒绝带凭证跳转到非本机配置的地址", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_OwnRedirects)


def call(url, method="GET", data=None, timeout=90, raw=False):
    auth = cfg()["auth"]
    if not is_own_url(url):
        raise RuntimeError("拒绝把 Jenkins 凭证发往非本机配置的地址：" + str(url)[:120])
    req = urllib.request.Request(url, method=method, data=data, headers={"Authorization": auth})
    with _opener.open(req, timeout=timeout) as r:
        b = r.read()
        return b if raw else (json.loads(b) if b else {})


def job_url(b):
    """构建记录里的 url 是任务地址（来自群消息，不可信）：只有指向配置里的 Jenkins 才采用，否则按 folder/job 拼"""
    u = (b.get("url") or "").rstrip("/")
    if u and is_own_url(u):
        return u
    path = b.get("path") or f'{b["folder"]}/{b["job"]}'      # 任务可能在子文件夹里
    return cfg()["url"] + "".join(f"/job/{urllib.parse.quote(p)}" for p in path.split("/"))


def build_info(jurl, number):
    tree = ("result,building,timestamp,url,actions[parameters[name,value],lastBuiltRevision[SHA1,branch[name]],"
            "remoteUrls]")
    j = call(f"{jurl}/{number}/api/json?tree={urllib.parse.quote(tree, safe='[],')}")
    params = {p["name"]: p.get("value") for a in j.get("actions") or [] if a and "parameters" in a
              for p in a["parameters"]}
    rev = next((a["lastBuiltRevision"] for a in j.get("actions") or [] if a and "lastBuiltRevision" in a), {})
    br = ((rev.get("branch") or [{}])[0].get("name") or "")
    br = re.sub(r"^(refs/remotes/)?origin/", "", br) or params.get("GIT_BRANCH") or ""
    return {"result": j.get("result"), "building": j.get("building"), "params": params,
            "sha": rev.get("SHA1") or "", "branch": br, "url": j.get("url")}


def success_around(jurl, number):
    """失败前最后一次成功构建（commit 区间的起点）和失败之后是否已经有成功构建（可能已被修好/重试成功）"""
    tree = "builds[number,result,actions[lastBuiltRevision[SHA1]]]{0,60}"
    try:
        builds = call(f"{jurl}/api/json?tree={urllib.parse.quote(tree, safe='[],{}')}").get("builds") or []
    except Exception:
        return {"ok_sha": "", "ok_number": None, "later_success": None}
    n = int(number)
    sha = lambda b: next((a["lastBuiltRevision"]["SHA1"] for a in b.get("actions") or []
                          if a and "lastBuiltRevision" in a), "")
    before = next((b for b in builds if b["number"] < n and b.get("result") == "SUCCESS"), None)
    later = [b["number"] for b in builds if b["number"] > n and b.get("result") == "SUCCESS"]
    return {"ok_sha": sha(before) if before else "", "ok_number": before["number"] if before else None,
            "later_success": min(later) if later else None}


def fetch_log(jurl, number, name):
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, f"{name}_{number}.log")
    if not os.path.exists(path):
        t = call(f"{jurl}/{number}/consoleText", raw=True, timeout=300).decode("utf-8", "replace")
        with open(path, "w", encoding="utf-8") as f:
            f.write(t)
    with open(path, encoding="utf-8") as f:
        return f.read(), path


def trigger(jurl, params):
    """用同样的参数重新触发构建（布尔值转成 true/false）"""
    if params:
        body = urllib.parse.urlencode({k: (str(v).lower() if isinstance(v, bool) else ("" if v is None else v))
                                       for k, v in params.items()}).encode()
        call(f"{jurl}/buildWithParameters", "POST", body, raw=True)
    else:
        call(f"{jurl}/build", "POST", b"", raw=True)
    return True


# ---------- 根因摘录与分类 ----------

TS = re.compile(r"^\[\d{4}-\d\d-\d\dT[\d:.]+Z\]\s?")
NOISE = re.compile(r"Licensing::|usbmuxd|NSEventModifierFlagFunction|may have been prematurely finalized|"
                   r"debugger-agent|Completed [\d.]+ \w+/[\d.]+ \w+ \(|^warning:|: warning:|ILPP|Package Manager\]|"
                   r"AcceleratorClient|Microsoft.Hosting.Lifetime|^\s*at [\w.$<>]+\(|^\s*at .*\.java:\d+\)|^(\[[^\]]+\]\s?)?upload: |"
                   r"^\[Pipeline\]|^\+ (echo|'\[')", re.I)
ROOT_PAT = [
    ("code", re.compile(r"error CS\d{4}")),
    ("code", re.compile(r"Scripts have compiler errors")),
    ("code", re.compile(r"executeMethod (class|method) .* could not be found")),
    ("code", re.compile(r"BuildMethodException|BuildFailedException|Build Finished, Result: Failure|Error building Player")),
    ("code", re.compile(r"\*\* (ARCHIVE|BUILD) FAILED \*\*|xcodebuild: error|clang: error|ld: |error: .*\.(m|mm|h|swift|cpp):")),
    ("code", re.compile(r"FAILURE: Build failed with an exception|What went wrong|Execution failed for task")),
    ("code", re.compile(r"(NullReference|Argument|InvalidOperation|KeyNotFound|IndexOutOfRange)Exception")),
    ("env", re.compile(r"seems to be removed or offline|ChannelClosedException|Backing channel .* is disconnected|"
                       r"Agent went offline|No space left on device|Cannot allocate memory")),
    ("env", re.compile(r"Could not resolve host|Connection (timed out|reset|refused)|Read timed out|"
                       r"upload failed|s3 sync 失败|An error occurred \(\w+\) when calling|SSL|503 Service|502 Bad Gateway", re.I)),
    ("env", re.compile(r"Unity.*(license|activation).*(fail|invalid)|No valid Unity Editor license", re.I)),
    ("env", re.compile(r"fatal: (unable to access|could not read|the remote end hung up)|index\.lock|"
                       r"Failed to connect to .* port")),
]


def stages(lines):
    out = []
    for i, l in enumerate(lines):
        m = re.match(r"\[Pipeline\] \{ \((.+)\)", l)
        if m:
            out.append((m.group(1), i))
    return out


def failing_stage(lines):
    for l in reversed(lines[-600:]):            # 并行分支失败时流水线会打印 Failed in branch xxx
        m = re.search(r"Failed in branch (.+)$", l)
        if m:
            name = m.group(1).strip()
            st = [s for s in stages(lines) if s[0] == name]
            if st:
                start = st[-1][1]
                nxt = [s[1] for s in stages(lines) if s[1] > start]
                return name, start, (nxt[0] if nxt else len(lines))
            return name, max(0, len(lines) - 400), len(lines)
    st = [s for s in stages(lines) if not s[0].startswith("Declarative")]
    skipped = {m.group(1) for l in lines[-400:] for m in [re.search(r'Stage "(.+)" skipped due to earlier failure', l)] if m}
    real = [s for s in st if s[0] not in skipped]
    if not real:
        return "", 0, len(lines)
    name, start = real[-1]
    nxt = [s[1] for s in st if s[1] > start]
    return name, start, (nxt[0] if nxt else len(lines))


def excerpt(text, max_chars=14000):
    lines = text.splitlines()
    stage, s0, s1 = failing_stage(lines)
    hits, cats = [], []
    for i, l in enumerate(lines):
        for cat, pat in ROOT_PAT:
            if pat.search(l) and not NOISE.search(l):
                hits.append(i)
                cats.append(cat)
                break
    keep = set()
    for i in hits[-40:]:                         # 根因附近上下文
        keep.update(range(max(0, i - 6), min(len(lines), i + 4)))
    tail = [i for i in range(s0, s1) if not NOISE.search(lines[i]) and not lines[i].startswith("[Pipeline]")]
    keep.update(tail[-60:])                      # 失败阶段最后的输出
    keep.update(range(max(0, len(lines) - 8), len(lines)))
    out, prev, seen = [], -2, set()
    for i in sorted(keep):
        l = TS.sub("", lines[i])[:400]
        if NOISE.search(l) or not l.strip():
            continue
        key = re.sub(r"\d+", "#", l)
        if key in seen:
            continue
        seen.add(key)
        if i != prev + 1:
            out.append(f"…（第 {i + 1} 行）")
        out.append(l)
        prev = i
    body = "\n".join(out)
    if len(body) > max_chars:
        body = body[:max_chars // 3] + "\n……（省略）……\n" + body[-max_chars * 2 // 3:]
    root = ""
    for i in reversed(hits):           # 最后一个根因行，作为一句话原因
        l = TS.sub("", lines[i]).strip()
        if not NOISE.search(l):
            root = l[:300]
            break
    return {"stage": stage, "excerpt": body, "lines": len(lines), "categories": cats, "root": root}


def classify(ex):
    """规则初判：env（环境/网络/机器，重试即可）/ code（代码或工程问题，需要改）/ unknown"""
    cats = ex["categories"]
    stage = ex["stage"] or ""
    if "env" in cats[-6:] and not any(c == "code" for c in cats[-3:]):
        return "env"
    if re.search(r"上传|upload", stage, re.I) and "code" not in cats:
        return "env"
    if "code" in cats:
        return "code"
    return "unknown"


CAT_NAMES = {"env": "环境/网络/机器问题", "code": "代码或工程问题", "unknown": "原因不明"}
