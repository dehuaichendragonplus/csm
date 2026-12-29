"""可插拔收发传输层（InboundTransport / OutboundTransport）。

默认实现（零开放平台审批）：
- DwsGroupPollInbound：专用群增量轮询（绕开 dws event +listen-im 的 self-loop 过滤）
- WebhookOutbound：群自定义机器人 Webhook（支持 HMAC-SHA256 加签、关键词补齐、分片与限流）
- DwsUserOutbound：降级为当前登录用户身份发送（通过 sent_ids 与正文指纹防自回环）

预留：
- StreamBotTransport：未来升级企业内部应用 STREAM 机器人时直接替换，无需改核心层。
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Protocol

from . import compat, formatter


DEFAULT_WEBHOOK_ENDPOINT = "https://oapi.dingtalk.com/robot/send"


@dataclasses.dataclass
class GatewayMessage:
    message_id: str
    conversation_id: str
    sender_id: str = ""
    sender_name: str = ""
    text: str = ""
    create_ts: float = 0.0
    create_time: str = ""
    quoted_message_id: str = ""
    quoted_text: str = ""
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class OutboundResult:
    ok: bool
    sent_count: int = 0
    message_ids: list[str] = dataclasses.field(default_factory=list)
    error: str = ""


class InboundTransport(Protocol):
    def fetch(self) -> tuple[bool, list[GatewayMessage], str]:
        """返回 (ok, messages_sorted_asc, error)。"""
        ...


class OutboundTransport(Protocol):
    def send(self, title: str, markdown: str, *, reply_to: str = "") -> OutboundResult:
        ...


_NET_ERR_RE = re.compile(
    r"\bEOF\b|timed? ?out|deadline exceeded|connection (?:reset|refused|closed)|no such host|network is unreachable|TLS handshake|ENOTFOUND|ECONN", re.I
)


def brief_error(raw: str) -> str:
    """dws 失败时吐的是整段 JSON：换成一句人能看懂的话给界面显示。"""
    s = str(raw or "").strip()
    i = s.find("{")
    if i < 0:
        return s
    try:
        d, _end = json.JSONDecoder().raw_decode(s[i:])
    except ValueError:
        return s
    e = d.get("error") if isinstance(d, dict) else None
    if isinstance(e, str):
        return e.strip() or s
    if not isinstance(e, dict):
        return s
    why = next((str(e[k]).strip() for k in ("message", "cause", "reason", "hint") if e.get(k)), "")
    if _NET_ERR_RE.search(f"{why} {e.get('cause') or ''}"):
        return "连接钉钉失败（网络波动）"
    return why or s


def parse_timestamp(value: Any) -> tuple[float, str]:
    if value is None or value == "":
        return 0.0, ""
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return ts, datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ts, ""
    s = str(value).strip()
    if re.fullmatch(r"\d{10,16}", s):
        return parse_timestamp(int(s))
    norm = s.replace("Z", "+00:00")
    for fn in (
        lambda x: datetime.fromisoformat(x),
        lambda x: datetime.strptime(x, "%Y-%m-%d %H:%M:%S"),
        lambda x: datetime.strptime(x, "%Y-%m-%d %H:%M"),
        lambda x: datetime.strptime(x, "%Y-%m-%d"),
    ):
        try:
            dt = fn(norm)
            return dt.timestamp(), dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return 0.0, s


def build_signed_webhook_url(
    raw_url_or_token: str,
    secret: str = "",
    *,
    timestamp_ms: int | None = None,
) -> str:
    """支持完整 Webhook URL 或纯 access_token；有 secret 时附加 timestamp 与 HMAC-SHA256 sign。"""
    raw = (raw_url_or_token or "").strip()
    if not raw:
        raise ValueError("未配置 Webhook URL / Token")
    if re.match(r"^https?://", raw, re.I):
        url = raw
    else:
        url = f"{DEFAULT_WEBHOOK_ENDPOINT}?access_token={urllib.parse.quote(raw)}"
    sec = (secret or "").strip()
    if not sec:
        return url
    ts_ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    string_to_sign = f"{ts_ms}\n{sec}".encode("utf-8")
    digest = hmac.new(sec.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest).decode("ascii"))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={ts_ms}&sign={sign}"


def extract_text(msg: dict[str, Any]) -> str:
    for k in ("text", "content", "body", "markdown"):
        val = msg.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            inner = val.get("text") or val.get("content")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
    return ""


def parse_dws_messages(payload: dict[str, Any], default_group_id: str = "") -> list[GatewayMessage]:
    """解析 `dws chat +chat-messages -f json` 的多种兼容结构，按时间升序返回。"""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    raw_list = (data or {}).get("messages") or payload.get("messages") or []
    out: list[GatewayMessage] = []
    for m in raw_list:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("messageId") or m.get("openMessageId") or m.get("id") or "").strip()
        if not mid:
            continue
        cid = str(m.get("conversationId") or m.get("openConversationId") or default_group_id or "").strip()
        sender_id = str(
            m.get("senderOpenDingTalkId")
            or m.get("senderId")
            or m.get("senderUserId")
            or ""
        ).strip()
        sender_name = str(m.get("sender") or m.get("senderName") or m.get("senderNick") or "").strip()
        text = extract_text(m)
        ts, tstr = parse_timestamp(m.get("createTime") or m.get("eventTime") or m.get("timestamp"))
        quoted = m.get("quotedMessage") or m.get("referenceMessage") or m.get("replyTo") or {}
        q_mid = ""
        q_text = ""
        if isinstance(quoted, dict):
            q_mid = str(quoted.get("messageId") or quoted.get("openMessageId") or quoted.get("id") or "").strip()
            q_text = extract_text(quoted)
        out.append(
            GatewayMessage(
                message_id=mid,
                conversation_id=cid,
                sender_id=sender_id,
                sender_name=sender_name,
                text=text,
                create_ts=ts,
                create_time=tstr,
                quoted_message_id=q_mid,
                quoted_text=q_text,
                raw=m,
            )
        )
    out.sort(key=lambda item: (item.create_ts, item.message_id))
    return out


def fetch_dws_owner(dws_bin: str = "") -> dict[str, Any]:
    exe = compat.find_executable(dws_bin or "dws")
    if not exe:
        return {}
    try:
        p = compat.run_utf8([exe, "auth", "status", "-f", "json"], timeout=30)
        d = json.loads(p.stdout or "{}")
    except Exception:
        return {}
    if not isinstance(d, dict) or not d.get("authenticated"):
        return {}
    owner = {
        "user_id": str(d.get("user_id") or "").strip(),
        "user_name": str(d.get("user_name") or "").strip(),
        "open_dingtalk_id": "",
        "corp_id": str(d.get("corp_id") or "").strip(),
        "corp_name": str(d.get("corp_name") or "").strip(),
    }
    # 补充稳定 openDingTalkId，与 `dws chat +chat-messages` 的 senderId 精确对齐
    try:
        p2 = compat.run_utf8([exe, "contact", "user", "get-self", "-f", "json"], timeout=30)
        js2 = json.loads(p2.stdout or "{}")
        emp = ((js2.get("result") or [{}])[0] or {}).get("orgEmployeeModel") or {}
        if emp.get("openDingTalkId"):
            owner["open_dingtalk_id"] = str(emp["openDingTalkId"]).strip()
    except Exception:
        pass
    return owner


def list_dws_groups(dws_bin: str = "") -> tuple[bool, list[dict[str, str]], str]:
    exe = compat.find_executable(dws_bin or "dws")
    if not exe:
        return False, [], "未检测到 dws CLI"
    try:
        p = compat.run_utf8(
            [exe, "chat", "+chat-list", "--types", "group", "--page-all", "--page-size", "100", "--page-limit", "20", "-f", "json"],
            timeout=90,
        )
        js = json.loads(p.stdout or "{}")
    except Exception as ex:
        return False, [], f"获取群列表失败：{str(ex)[:200]}"
    if js.get("error"):
        err = js["error"]
        return False, [], str(err.get("message") if isinstance(err, dict) else err)[:200]
    chats = js.get("chats") or (js.get("data") or {}).get("chats") or []
    groups = []
    for c in chats:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("openConversationId") or c.get("conversationId") or "").strip()
        if not cid:
            continue
        groups.append({"id": cid, "name": str(c.get("name") or cid).strip()})
    groups.sort(key=lambda g: g["name"])
    return True, groups, ""


class DwsGroupPollInbound:
    """专用群增量轮询入站适配器（绕开 listen-im 的 self-loop 过滤）。"""

    def __init__(self, group_id: str, *, limit: int = 30, dws_bin: str = ""):
        self.group_id = (group_id or "").strip()
        self.limit = max(5, min(100, int(limit)))
        self.dws_bin = dws_bin

    def fetch(self) -> tuple[bool, list[GatewayMessage], str]:
        if not self.group_id:
            return False, [], "未绑定目标群 ID"
        exe = compat.find_executable(self.dws_bin or "dws")
        if not exe:
            return False, [], "未检测到 dws CLI"
        try:
            p = compat.run_utf8(
                [
                    exe,
                    "chat",
                    "+chat-messages",
                    "--group",
                    self.group_id,
                    "--limit",
                    str(self.limit),
                    "--no-reactions",
                    "-f",
                    "json",
                ],
                timeout=45,
            )
            js = json.loads(p.stdout or "{}")
        except Exception as ex:
            return False, [], f"轮询群消息异常：{str(ex)[:240]}"
        if p.returncode != 0 or js.get("error"):
            err = js.get("error") or p.stderr or "dws 调用失败"
            msg = json.dumps({"error": err}, ensure_ascii=False) if isinstance(err, dict) else str(err)
            return False, [], brief_error(msg)[:300]
        return True, parse_dws_messages(js, default_group_id=self.group_id), ""

    def add_reaction(self, message_id: str, emoji: str) -> tuple[bool, str]:
        """在群消息上贴一个表情回应（以当前 dws 登录用户的身份）。"""
        exe = compat.find_executable(self.dws_bin or "dws")
        if not exe:
            return False, "未检测到 dws CLI"
        try:
            p = compat.run_utf8(
                [
                    exe,
                    "chat",
                    "message",
                    "add-emoji",
                    "--conversation-id",
                    self.group_id,
                    "--message-id",
                    message_id,
                    "--emoji",
                    emoji,
                    "-y",
                    "-f",
                    "json",
                ],
                timeout=30,
            )
            js = json.loads(p.stdout or "{}")
        except Exception as ex:
            return False, f"贴表情异常：{str(ex)[:200]}"
        if p.returncode != 0 or js.get("error") or js.get("success") is not True:
            err = js.get("error") or js.get("errorMsg") or p.stderr or "dws 贴表情失败"
            msg = json.dumps({"error": err}, ensure_ascii=False) if isinstance(err, dict) else str(err)
            return False, brief_error(msg)[:240]
        return True, ""


class WebhookOutbound:
    """钉钉群自定义 Webhook 机器人出站适配器。"""

    def __init__(
        self,
        webhook_url: str,
        *,
        secret: str = "",
        keyword: str = "",
        at_user_ids: list[str] | None = None,
        max_bytes: int = 18000,
        rate_limit_per_min: int = 18,
        timeout: int = 15,
        limiter: formatter.RateLimiter | None = None,
        http_post=None,
    ):
        self.webhook_url = (webhook_url or "").strip()
        self.secret = (secret or "").strip()
        self.keyword = (keyword or "").strip()
        self.at_user_ids = [str(u).strip() for u in (at_user_ids or []) if str(u).strip()]
        self.max_bytes = max_bytes
        self.timeout = timeout
        self.limiter = limiter or formatter.RateLimiter(rate_limit_per_min)
        self._http_post = http_post or self._default_post

    def _default_post(self, url: str, body_bytes: bytes) -> tuple[int, str]:
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as ex:
            return ex.code, ex.read().decode("utf-8", errors="replace")

    def send(self, title: str, markdown: str, *, reply_to: str = "", mention: bool = False) -> OutboundResult:
        if not self.webhook_url:
            return OutboundResult(ok=False, error="未配置 Webhook URL / Token")
        mobile_md = formatter.tables_to_lists(markdown)
        chunks = formatter.split_markdown(mobile_md, max_bytes=self.max_bytes, keyword=self.keyword)
        if not chunks:
            return OutboundResult(ok=False, error="消息内容为空")
        safe_title = formatter.ensure_keyword((title or "Claude").strip()[:60], self.keyword)
        sent = 0
        for idx, chunk in enumerate(chunks):
            self.limiter.acquire()
            try:
                url = build_signed_webhook_url(self.webhook_url, self.secret)
            except Exception as ex:
                return OutboundResult(ok=False, sent_count=sent, error=f"Webhook 地址/加签异常：{ex}")
            body_text = chunk
            payload: dict[str, Any] = {
                "msgtype": "markdown",
                "markdown": {"title": safe_title, "text": body_text},
            }
            # 钉钉自定义机器人 Markdown @ 提醒需同时传 at.atUserIds 且正文含 @userId
            if mention and idx == 0 and self.at_user_ids:
                mentions = " ".join(f"@{u}" for u in self.at_user_ids if f"@{u}" not in body_text)
                if mentions:
                    payload["markdown"]["text"] = f"{mentions}\n\n{body_text}"
                payload["at"] = {"atUserIds": list(self.at_user_ids), "isAtAll": False}
            try:
                code, resp_text = self._http_post(url, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                js = json.loads(resp_text or "{}")
            except Exception as ex:
                return OutboundResult(ok=False, sent_count=sent, error=f"Webhook 请求失败：{str(ex)[:200]}")
            if code != 200 or js.get("errcode", -1) != 0:
                errmsg = str(js.get("errmsg") or resp_text or f"HTTP {code}")[:240]
                return OutboundResult(
                    ok=False,
                    sent_count=sent,
                    error=f"Webhook 发送失败(errcode={js.get('errcode', code)}): {errmsg}",
                )
            sent += 1
        return OutboundResult(ok=True, sent_count=sent)


class DwsUserOutbound:
    """降级出站：使用当前登录用户身份通过 dws 发到专用群。"""

    def __init__(
        self,
        group_id: str,
        *,
        dws_bin: str = "",
        max_bytes: int = 18000,
        rate_limit_per_min: int = 18,
        limiter: formatter.RateLimiter | None = None,
    ):
        self.group_id = (group_id or "").strip()
        self.dws_bin = dws_bin
        self.max_bytes = max_bytes
        self.limiter = limiter or formatter.RateLimiter(rate_limit_per_min)

    def send(self, title: str, markdown: str, *, reply_to: str = "") -> OutboundResult:
        if not self.group_id:
            return OutboundResult(ok=False, error="未绑定目标群 ID")
        exe = compat.find_executable(self.dws_bin or "dws")
        if not exe:
            return OutboundResult(ok=False, error="未检测到 dws CLI")
        mobile_md = formatter.tables_to_lists(markdown)
        chunks = formatter.split_markdown(mobile_md, max_bytes=self.max_bytes)
        if not chunks:
            return OutboundResult(ok=False, error="消息内容为空")
        sent = 0
        mids: list[str] = []
        for idx, chunk in enumerate(chunks):
            self.limiter.acquire()
            idem = hashlib.sha1(f"{self.group_id}:{time.time()}:{idx}:{chunk[:80]}".encode("utf-8")).hexdigest()[:24]
            if reply_to and idx == 0:
                args = [
                    exe,
                    "chat",
                    "+messages-reply",
                    "--message-id",
                    reply_to,
                    "--content",
                    chunk,
                    "--idempotency-key",
                    idem,
                    "--yes",
                    "-f",
                    "json",
                ]
            else:
                args = [
                    exe,
                    "chat",
                    "+messages-send",
                    "--as",
                    "user",
                    "--group",
                    self.group_id,
                    "--title",
                    (title or "Claude").strip()[:60],
                    "--markdown",
                    chunk,
                    "--idempotency-key",
                    idem,
                    "-f",
                    "json",
                ]
            try:
                p = compat.run_utf8(args, timeout=60)
                js = json.loads(p.stdout or "{}")
            except Exception as ex:
                return OutboundResult(ok=False, sent_count=sent, message_ids=mids, error=f"dws 发送异常：{str(ex)[:200]}")
            if p.returncode != 0 or js.get("error"):
                err = js.get("error") or p.stderr or "dws 发送失败"
                msg = json.dumps({"error": err}, ensure_ascii=False) if isinstance(err, dict) else str(err)
                return OutboundResult(ok=False, sent_count=sent, message_ids=mids, error=brief_error(msg)[:240])
            data = js.get("data") if isinstance(js.get("data"), dict) else js
            mid = str(data.get("messageId") or data.get("openMessageId") or "").strip()
            if mid:
                mids.append(mid)
            sent += 1
        return OutboundResult(ok=True, sent_count=sent, message_ids=mids)


class StreamBotTransport:
    """预留接口：企业内部应用机器人 Stream 长连接模式。

    后续取得企业开放平台内部应用凭证后，在此实现 Stream 客户端并接入 GatewayService，
    core / router / executor / store 无需修改。
    """

    def __init__(self, client_id: str = "", client_secret: str = ""):
        self.client_id = client_id
        self.client_secret = client_secret

    def fetch(self) -> tuple[bool, list[GatewayMessage], str]:
        raise NotImplementedError("StreamBotTransport 为预留扩展接口，当前请使用 DwsGroupPollInbound + WebhookOutbound")

    def send(self, title: str, markdown: str, *, reply_to: str = "") -> OutboundResult:
        raise NotImplementedError("StreamBotTransport 为预留扩展接口，当前请使用 WebhookOutbound 或 DwsUserOutbound")
