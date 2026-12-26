"""GM 正式服 MCP（gm-prod）独立 OAuth 2.0 PKCE + Streamable HTTP 客户端。

仅连接 GM 正式服（https://gm-mcp.dragonplus.top/mcp），不读取也不共享 Claude Code 凭证。
只依赖 Python 3 标准库。

安全铁律：
  - 凭证保存在 DATA_DIR/gm_prod_auth.json，权限 0600，绝不回传前端或写入日志。
  - apply_resource_publish_change 失败/超时/非 2xx 时绝不自动重试，避免正式服重复触发。
"""
import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

import platform_compat

DEFAULT_MCP_URL = "https://gm-mcp.dragonplus.top/mcp"
DEFAULT_ISSUER = "https://redshift-sso.dragonplus.top/realms/gm-mcp"
DEFAULT_SCOPE = "gm-mcp-prod"
OAUTH_STATE_TTL = 600
TOKEN_SKEW_SEC = 60
MCP_PROTOCOL_VERSION = "2025-03-26"
VALID_ACTIONS = ("approve", "reject", "rollback", "delete")
VALID_PLATFORMS = ("iphone", "android", "ios")

AUTH_FILE = os.path.join(platform_compat.default_data_dir(), "gm_prod_auth.json")

_lock = threading.RLock()
_auth_cache = None
_pending_oauth = {}   # state -> {code_verifier, redirect_uri, client_id, created_at, expires_at}
_meta_cache = {}      # issuer -> (fetched_at, dict)
_session = {"id": "", "initialized": False}
_rpc_seq = 0
_needs_reauth = False
_last_error = ""


class GmMcpError(RuntimeError):
    """GM 正式服 MCP 调用错误。"""

    def __init__(self, message, code="", status=None, raw=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.raw = raw


class GmAuthError(GmMcpError):
    """需要重新授权 GM 正式服。"""

    def __init__(self, message="尚未授权 GM 正式服或登录已过期，请先完成 SSO 授权"):
        super().__init__(message, code="auth_required", status=401)


def mcp_url():
    return (os.environ.get("GM_PROD_MCP_URL") or DEFAULT_MCP_URL).strip()


def oauth_issuer():
    return (os.environ.get("GM_PROD_OAUTH_ISSUER") or DEFAULT_ISSUER).strip().rstrip("/")


def oauth_scope():
    return (os.environ.get("GM_PROD_SCOPE") or DEFAULT_SCOPE).strip()


def _now():
    return time.time()


def _iso_now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _http_request(method, url, headers=None, body=None, timeout=30):
    """可被测试替换的底层 HTTP 传输层。返回 (status_code, resp_headers_lower, body_bytes)。"""
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as ex:
        raw = b""
        try:
            raw = ex.read() or b""
        except Exception:
            pass
        return int(ex.code), {k.lower(): v for k, v in (ex.headers or {}).items()}, raw


def _write_auth_file(data):
    parent = os.path.dirname(AUTH_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{AUTH_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, AUTH_FILE)
    try:
        os.chmod(AUTH_FILE, 0o600)
    except OSError:
        pass


def _load_auth():
    global _auth_cache
    with _lock:
        if _auth_cache is not None:
            return dict(_auth_cache)
        try:
            with open(AUTH_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            _auth_cache = raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            _auth_cache = {}
        return dict(_auth_cache)


def _save_auth(data):
    global _auth_cache, _needs_reauth, _last_error
    with _lock:
        clean = dict(data or {})
        clean["updated_at"] = _iso_now()
        _write_auth_file(clean)
        _auth_cache = clean
        if clean.get("access_token"):
            _needs_reauth = False
            _last_error = ""


def clear_auth():
    """清除本地 GM 正式服授权与会话（不调用远端）。"""
    global _auth_cache, _needs_reauth, _last_error
    with _lock:
        _auth_cache = {}
        _pending_oauth.clear()
        _session["id"] = ""
        _session["initialized"] = False
        _needs_reauth = False
        _last_error = ""
        try:
            os.unlink(AUTH_FILE)
        except OSError:
            pass


def reset_runtime_cache():
    """仅测试用：重置内存缓存。"""
    global _auth_cache, _needs_reauth, _last_error, _rpc_seq
    with _lock:
        _auth_cache = None
        _pending_oauth.clear()
        _meta_cache.clear()
        _session["id"] = ""
        _session["initialized"] = False
        _rpc_seq = 0
        _needs_reauth = False
        _last_error = ""


def auth_status():
    """只返回安全的授权状态摘要，绝不包含任何 token 或 secret。"""
    a = _load_auth()
    now = _now()
    has_tok = bool(a.get("access_token"))
    has_ref = bool(a.get("refresh_token"))
    exp = float(a.get("expires_at") or 0)
    expired = bool(has_tok and exp and exp <= now)
    auth_ok = bool(has_tok and not _needs_reauth and (not expired or has_ref))
    return {
        "env": "prod",
        "env_label": "GM 正式服",
        "mcp_url": mcp_url(),
        "auth_ok": auth_ok,
        "has_token": has_tok,
        "has_refresh": has_ref,
        "needs_reauth": bool(_needs_reauth or (has_tok and expired and not has_ref)),
        "expires_at": int(exp) if exp else 0,
        "scope": a.get("scope") or oauth_scope(),
        "updated_at": a.get("updated_at") or "",
        "last_error": _last_error,
    }


def _make_pkce():
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _discover_oauth():
    issuer = oauth_issuer()
    now = _now()
    with _lock:
        hit = _meta_cache.get(issuer)
        if hit and now - hit[0] < 3600:
            return dict(hit[1])
    last_err = ""
    for suffix in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
        st, _, raw = _http_request("GET", issuer + suffix, {"Accept": "application/json"}, timeout=15)
        if 200 <= st < 300:
            try:
                meta = json.loads(raw.decode("utf-8"))
                if isinstance(meta, dict) and meta.get("authorization_endpoint") and meta.get("token_endpoint"):
                    with _lock:
                        _meta_cache[issuer] = (now, meta)
                    return dict(meta)
            except Exception as ex:
                last_err = str(ex)
        else:
            last_err = f"HTTP {st}"
    raise GmMcpError(f"无法读取 GM SSO 授权元数据：{last_err or '未知错误'}", code="oauth_discovery_failed")


def _register_client(meta, redirect_uri):
    reg_url = meta.get("registration_endpoint") or (oauth_issuer() + "/clients-registrations/openid-connect")
    payload = {
        "client_name": "CSM GM Resource Review",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    st, _, raw = _http_request(
        "POST",
        reg_url,
        {"Content-Type": "application/json", "Accept": "application/json"},
        json.dumps(payload),
        timeout=15,
    )
    if not (200 <= st < 300):
        detail = raw.decode("utf-8", "replace")[:300]
        raise GmMcpError(f"GM SSO 动态客户端注册失败（HTTP {st}）：{detail}", code="dcr_failed", status=st)
    try:
        js = json.loads(raw.decode("utf-8"))
    except ValueError as ex:
        raise GmMcpError(f"GM SSO 动态客户端注册响应解析失败：{ex}", code="dcr_failed")
    cid = str(js.get("client_id") or "").strip()
    if not cid:
        raise GmMcpError("GM SSO 动态客户端注册未返回 client_id", code="dcr_failed")
    return {
        "client_id": cid,
        "client_secret": str(js.get("client_secret") or "").strip(),
        "redirect_uri": redirect_uri,
    }


def _prune_pending_oauth():
    now = _now()
    expired = [k for k, v in _pending_oauth.items() if v.get("expires_at", 0) <= now]
    for k in expired:
        _pending_oauth.pop(k, None)


def start_oauth(redirect_uri):
    """发起 OAuth 2.0 PKCE 登录，返回 {ok, auth_url, expires_in}。"""
    redirect_uri = str(redirect_uri or "").strip()
    parsed = urllib.parse.urlparse(redirect_uri)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost"):
        raise GmMcpError("OAuth 回调地址必须是本机 http://127.0.0.1 或 http://localhost", code="invalid_redirect_uri")
    meta = _discover_oauth()
    auth = _load_auth()
    client_id = auth.get("client_id") if auth.get("redirect_uri") == redirect_uri else ""
    client_secret = auth.get("client_secret") if auth.get("redirect_uri") == redirect_uri else ""
    if not client_id:
        reg = _register_client(meta, redirect_uri)
        client_id = reg["client_id"]
        client_secret = reg.get("client_secret") or ""
        auth.update({
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
        })
        _save_auth(auth)

    verifier, challenge = _make_pkce()
    state = secrets.token_urlsafe(24)
    now = _now()
    with _lock:
        _prune_pending_oauth()
        _pending_oauth[state] = {
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
            "created_at": now,
            "expires_at": now + OAUTH_STATE_TTL,
        }

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": oauth_scope(),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    sep = "&" if "?" in meta["authorization_endpoint"] else "?"
    auth_url = f"{meta['authorization_endpoint']}{sep}{urllib.parse.urlencode(params)}"
    return {"ok": True, "auth_url": auth_url, "expires_in": OAUTH_STATE_TTL}


def finish_oauth(code, state):
    """处理 SSO 回调并交换 token。state 一次性校验防 CSRF。"""
    code = str(code or "").strip()
    state = str(state or "").strip()
    if not code or not state:
        raise GmMcpError("回调缺少 code 或 state 参数", code="invalid_callback")
    with _lock:
        _prune_pending_oauth()
        pending = _pending_oauth.pop(state, None)
    if not pending:
        raise GmMcpError("登录会话已过期或无效，请重新发起授权", code="invalid_state")

    meta = _discover_oauth()
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": pending["redirect_uri"],
        "client_id": pending["client_id"],
        "code_verifier": pending["code_verifier"],
    }
    if pending.get("client_secret"):
        form["client_secret"] = pending["client_secret"]
    st, _, raw = _http_request(
        "POST",
        meta["token_endpoint"],
        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        urllib.parse.urlencode(form),
        timeout=20,
    )
    if not (200 <= st < 300):
        detail = raw.decode("utf-8", "replace")[:300]
        raise GmMcpError(f"换取 GM 登录令牌失败（HTTP {st}）：{detail}", code="token_exchange_failed", status=st)
    try:
        tok = json.loads(raw.decode("utf-8"))
    except ValueError as ex:
        raise GmMcpError(f"令牌响应解析失败：{ex}", code="token_exchange_failed")
    access_token = str(tok.get("access_token") or "").strip()
    if not access_token:
        raise GmMcpError("令牌响应中缺少 access_token", code="token_exchange_failed")
    expires_in = float(tok.get("expires_in") or 3600)
    saved = _load_auth()
    saved.update({
        "client_id": pending["client_id"],
        "client_secret": pending.get("client_secret") or saved.get("client_secret") or "",
        "redirect_uri": pending["redirect_uri"],
        "access_token": access_token,
        "refresh_token": str(tok.get("refresh_token") or "").strip(),
        "token_type": str(tok.get("token_type") or "Bearer").strip(),
        "scope": str(tok.get("scope") or oauth_scope()).strip(),
        "expires_at": int(_now() + expires_in),
    })
    _save_auth(saved)
    with _lock:
        _session["id"] = ""
        _session["initialized"] = False
    return auth_status()


def _refresh_token_locked():
    """在持有 _lock 时刷新 token。失败则标记 _needs_reauth 并抛出 GmAuthError。"""
    global _needs_reauth, _last_error
    auth = _load_auth()
    rt = str(auth.get("refresh_token") or "").strip()
    cid = str(auth.get("client_id") or "").strip()
    if not rt or not cid:
        _needs_reauth = True
        _last_error = "登录已过期，请重新授权 GM 正式服"
        raise GmAuthError(_last_error)
    meta = _discover_oauth()
    form = {
        "grant_type": "refresh_token",
        "refresh_token": rt,
        "client_id": cid,
    }
    if auth.get("client_secret"):
        form["client_secret"] = auth["client_secret"]
    st, _, raw = _http_request(
        "POST",
        meta["token_endpoint"],
        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        urllib.parse.urlencode(form),
        timeout=20,
    )
    if not (200 <= st < 300):
        _needs_reauth = True
        _last_error = f"GM 授权续期失败（HTTP {st}），请重新授权"
        raise GmAuthError(_last_error)
    try:
        tok = json.loads(raw.decode("utf-8"))
    except ValueError:
        _needs_reauth = True
        _last_error = "GM 授权续期响应解析失败，请重新授权"
        raise GmAuthError(_last_error)
    access_token = str(tok.get("access_token") or "").strip()
    if not access_token:
        _needs_reauth = True
        _last_error = "GM 授权续期缺少 access_token，请重新授权"
        raise GmAuthError(_last_error)
    expires_in = float(tok.get("expires_in") or 3600)
    auth["access_token"] = access_token
    if tok.get("refresh_token"):
        auth["refresh_token"] = str(tok["refresh_token"]).strip()
    if tok.get("scope"):
        auth["scope"] = str(tok["scope"]).strip()
    auth["expires_at"] = int(_now() + expires_in)
    _save_auth(auth)
    return access_token


def _get_access_token(force_refresh=False):
    with _lock:
        auth = _load_auth()
        tok = str(auth.get("access_token") or "").strip()
        if not tok:
            raise GmAuthError()
        exp = float(auth.get("expires_at") or 0)
        if force_refresh or (exp and exp - _now() < TOKEN_SKEW_SEC):
            return _refresh_token_locked()
        return tok


def _next_rpc_id():
    global _rpc_seq
    with _lock:
        _rpc_seq += 1
        return _rpc_seq


def _parse_mcp_body(content_type, raw_bytes, req_id=None):
    text = (raw_bytes or b"").decode("utf-8", "replace").strip()
    if not text:
        return None
    ctype = (content_type or "").lower()
    if "text/event-stream" in ctype or text.startswith("event:") or text.startswith("data:"):
        last_obj = None
        data_lines = []
        for line in text.splitlines() + [""]:
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif not line.strip() and data_lines:
                chunk = "\n".join(data_lines).strip()
                data_lines = []
                if not chunk or chunk == "[DONE]":
                    continue
                try:
                    obj = json.loads(chunk)
                except ValueError:
                    continue
                last_obj = obj
                if req_id is not None and isinstance(obj, dict) and obj.get("id") == req_id:
                    return obj
        if last_obj is not None:
            return last_obj
        raise GmMcpError("MCP SSE 响应中没有可解析的 JSON-RPC 消息", code="bad_response")
    try:
        return json.loads(text)
    except ValueError as ex:
        raise GmMcpError(f"MCP 响应 JSON 解析失败：{ex}（片段：{text[:200]}）", code="bad_response")


def _mcp_post(payload, token, timeout=45):
    hdrs = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }
    with _lock:
        if _session.get("id"):
            hdrs["Mcp-Session-Id"] = _session["id"]
    st, rh, raw = _http_request("POST", mcp_url(), hdrs, json.dumps(payload), timeout=timeout)
    sid = rh.get("mcp-session-id")
    if sid:
        with _lock:
            _session["id"] = sid
    return st, rh, raw


def _ensure_session(token, force=False):
    with _lock:
        if not force and _session.get("initialized") and _session.get("id"):
            return
        _session["id"] = ""
        _session["initialized"] = False
    init_id = _next_rpc_id()
    st, rh, raw = _mcp_post({
        "jsonrpc": "2.0",
        "id": init_id,
        "method": "initialize",
        "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "csm-gm-review", "version": "1.0.0"},
        },
    }, token, timeout=25)
    if st == 401:
        raise GmAuthError("GM 正式服拒绝令牌（401），需要重新授权")
    if not (200 <= st < 300):
        raise GmMcpError(f"GM MCP 初始化失败（HTTP {st}）：{raw.decode('utf-8', 'replace')[:300]}", code="init_failed", status=st)
    msg = _parse_mcp_body(rh.get("content-type"), raw, init_id)
    if isinstance(msg, dict) and msg.get("error"):
        raise GmMcpError(f"GM MCP 初始化报错：{msg['error']}", code="init_failed", raw=msg["error"])
    # notifications/initialized（失败不阻断，但尽量发送）
    try:
        _mcp_post({"jsonrpc": "2.0", "method": "notifications/initialized"}, token, timeout=10)
    except Exception:
        pass
    with _lock:
        _session["initialized"] = True


def _extract_tool_result(rpc_msg):
    if not isinstance(rpc_msg, dict):
        raise GmMcpError("MCP 返回格式异常", code="bad_response", raw=rpc_msg)
    if rpc_msg.get("error"):
        err = rpc_msg["error"]
        text = err.get("message") if isinstance(err, dict) else str(err)
        raise GmMcpError(f"GM 正式服返回错误：{text}", code="rpc_error", raw=err)
    res = rpc_msg.get("result")
    if not isinstance(res, dict):
        return res
    is_err = bool(res.get("isError"))
    if "structuredContent" in res and res["structuredContent"] is not None and not is_err:
        return res["structuredContent"]
    texts = []
    for item in res.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            texts.append(str(item.get("text") or ""))
    joined = "\n".join(texts).strip()
    if is_err:
        raise GmMcpError(joined or "GM 正式服工具执行失败", code="tool_error", raw=res)
    if not joined:
        return res
    try:
        return json.loads(joined)
    except ValueError:
        return {"text": joined, "raw": res}


def call_tool(name, arguments=None, *, timeout=45, allow_retry=True):
    """调用 gm-prod MCP 工具。

    注意：写入工具（apply_resource_publish_change）必须传 allow_retry=False，
    防止超时/错误时重复执行。
    """
    global _last_error
    args = dict(arguments or {})
    token = _get_access_token(force_refresh=False)
    refreshed = False
    reinitialized = False

    while True:
        _ensure_session(token, force=False)
        req_id = _next_rpc_id()
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
        try:
            st, rh, raw = _mcp_post(payload, token, timeout=timeout)
        except Exception as ex:
            _last_error = f"{name} 请求异常：{ex}"
            raise GmMcpError(_last_error, code="network_error")

        if st == 401:
            if allow_retry and not refreshed:
                refreshed = True
                token = _get_access_token(force_refresh=True)
                continue
            _last_error = "GM 正式服令牌已失效（401），请重新授权"
            raise GmAuthError(_last_error)

        if st in (400, 404) and allow_retry and not reinitialized:
            reinitialized = True
            _ensure_session(token, force=True)
            continue

        if not (200 <= st < 300):
            detail = raw.decode("utf-8", "replace")[:400]
            _last_error = f"GM 正式服请求失败（HTTP {st}）：{detail}"
            raise GmMcpError(_last_error, code="http_error", status=st)

        msg = _parse_mcp_body(rh.get("content-type"), raw, req_id)
        out = _extract_tool_result(msg)
        _last_error = ""
        return out


# ---------- 6 个动态资源发布类型化封装 ----------

def list_my_apps():
    return call_tool("list_my_apps", {})


def list_resource_publishes(app, platform=None, status=None, code_num=None,
                            applicant=None, approver=None, page=1, limit=20):
    app = str(app or "").strip()
    if not app:
        raise ValueError("app 不能为空")
    args = {
        "app": app,
        "page": max(1, int(page or 1)),
        "limit": max(1, min(50, int(limit or 20))),
    }
    if platform:
        p = str(platform).strip().lower()
        if p not in VALID_PLATFORMS:
            raise ValueError(f"不支持的平台：{platform}")
        args["platform"] = p
    if status is not None and str(status) != "":
        args["status"] = int(status)
    if code_num is not None and str(code_num) != "":
        args["code_num"] = int(code_num)
    if applicant:
        args["applicant"] = str(applicant).strip()
    if approver:
        args["approver"] = str(approver).strip()
    return call_tool("list_resource_publishes", args)


def get_resource_publish(app, pub_id):
    app = str(app or "").strip()
    pub_id = str(pub_id or "").strip()
    if not app or not pub_id:
        raise ValueError("app 和 id 不能为空")
    return call_tool("get_resource_publish", {"app": app, "id": pub_id})


def check_resource_publish_progress(app, pub_id):
    app = str(app or "").strip()
    pub_id = str(pub_id or "").strip()
    if not app or not pub_id:
        raise ValueError("app 和 id 不能为空")
    return call_tool("check_resource_publish_progress", {"app": app, "id": pub_id})


def preview_resource_publish_action(app, pub_id, action, remark=""):
    app = str(app or "").strip()
    pub_id = str(pub_id or "").strip()
    action = str(action or "").strip().lower()
    if not app or not pub_id:
        raise ValueError("app 和 id 不能为空")
    if action not in VALID_ACTIONS:
        raise ValueError(f"不支持的操作：{action}")
    args = {"app": app, "id": pub_id, "action": action}
    if action in ("approve", "reject"):
        note = str(remark or "").strip()
        if len(note) > 200:
            raise ValueError("审批备注不能超过 200 字")
        if note:
            args["remark"] = note
    return call_tool("preview_resource_publish_action", args, allow_retry=False)


def apply_resource_publish_change(plan_id):
    """执行已预览计划。严格禁止任何自动重试。"""
    plan_id = str(plan_id or "").strip()
    if not plan_id:
        raise ValueError("plan_id 不能为空")
    return call_tool("apply_resource_publish_change", {"plan_id": plan_id}, timeout=60, allow_retry=False)
