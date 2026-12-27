"""独立图片附件解析与按需下载缓存（纯标准库，不依赖 assistant/dashboard）。"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from typing import Any

from . import compat


MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_FILE_BYTES = 10 * 1024 * 1024
FAIL_COOLDOWN_SEC = 300
_MEDIA_MD_RE = re.compile(r"\[([^\]]+)\]\(mediaId=([^)\s]+)\)")
_FILE_MD_RE = re.compile(r"\[文件\]\s*([^\n]+?)\s+fileId:\s*([A-Za-z0-9_\-]+)")
_SAFE_NAME_RE = re.compile(r"^[a-f0-9]{20}\.(png|jpg|gif|webp)$")
_SAFE_FILE_RE = re.compile(r"^[a-f0-9]{20}\.[a-z0-9]{1,8}$")
_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

_lock = threading.Lock()
_failed: dict[str, float] = {}


def cache_dir(data_dir: str) -> str:
    return os.path.join(os.path.abspath(data_dir), "media_cache")


def cache_key(media_id: str) -> str:
    return hashlib.sha1(f"mediaId:{media_id}".encode("utf-8")).hexdigest()[:20]


_LOCAL_HINT_RE = re.compile(r"\n*\[已(?:下载|上传)(?:图片|群文件)到本地[^\]\n]*\]((?:\n- [^\n]+)*)")
_IMAGE_TYPES = {k: v for k, v in _IMAGE_MIMES.items() if k in (".png", ".jpg", ".jpeg", ".gif", ".webp")}  # 模型能直接看的格式
_MAX_IMAGE_BYTES = 3_500_000


def split_local_images(text: str) -> tuple[str, list[str]]:
    """拆出「已下载图片到本地」提示：返回 (只剩用户内容的文字, 本地图片路径)。"""
    paths: list[str] = []

    def _take(m: re.Match) -> str:
        for ln in m.group(1).splitlines():
            p = ln[2:].strip()
            if os.path.splitext(p)[1].lower() in _IMAGE_TYPES and os.path.isfile(p) and os.path.getsize(p) <= _MAX_IMAGE_BYTES:
                paths.append(p)
        return ""

    return strip_media_hints(_LOCAL_HINT_RE.sub(_take, str(text or ""))).strip(), paths


def image_blocks(paths: list[str], *, limit: int = 3) -> list[dict[str, Any]]:
    """把本地图片转成模型能直接看的内容块；读不到 / 太大的跳过。"""
    out: list[dict[str, Any]] = []
    for p in paths:
        ctype = _IMAGE_TYPES.get(os.path.splitext(p)[1].lower())
        try:
            if not ctype or os.path.getsize(p) > _MAX_IMAGE_BYTES:
                continue
            with open(p, "rb") as f:
                data = base64.b64encode(f.read()).decode("ascii")
        except OSError:
            continue
        out.append({"type": "image", "source": {"type": "base64", "media_type": ctype, "data": data}})
        if len(out) >= limit:
            break
    return out


def strip_media_hints(text: str) -> str:
    """将 `[图片消息](mediaId=...)` 转为可读占位 `[图片]`（避免截断长 mediaId 污染标题/摘要）。"""
    return _MEDIA_MD_RE.sub(lambda m: "[图片]" if ("图片" in m.group(1) or "image" in m.group(1).lower()) else f"[{m.group(1)}]", str(text or ""))


def extract_images(text: str = "", raw_msg: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """提取消息中的图片 mediaId 列表（兼容正文 Markdown 与 dws resourceRefs 结构）。"""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    raw = raw_msg if isinstance(raw_msg, dict) else {}

    for ref in raw.get("resourceRefs") or []:
        if not isinstance(ref, dict):
            continue
        rid = str(ref.get("resourceId") or "").strip()
        rtype = str(ref.get("resourceIdType") or ref.get("type") or "").strip()
        ctype = str(ref.get("contentType") or "").lower()
        mtype = str(raw.get("messageType") or "").lower()
        if not rid or rid in seen or rtype != "mediaId":
            continue
        if mtype == "image" or ctype == "image":
            seen.add(rid)
            out.append({"media_id": rid, "label": "图片"})
            # 优先使用第一张原图 ref，避免同一条图片消息重复下载缩略图
            break

    for m in _MEDIA_MD_RE.finditer(text or ""):
        label = m.group(1).strip()
        rid = m.group(2).strip()
        if not rid or rid in seen:
            continue
        if "图片" in label or "image" in label.lower():
            seen.add(rid)
            out.append({"media_id": rid, "label": label})
    return out


def _detect_ext(path: str, fallback: str = ".png") -> str:
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return fallback
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return fallback


def find_cached(data_dir: str, media_id: str) -> str | None:
    cdir = cache_dir(data_dir)
    if not os.path.isdir(cdir):
        return None
    key = cache_key(media_id)
    for fn in os.listdir(cdir):
        if fn.startswith(key + ".") and not fn.endswith(".tmp") and _SAFE_NAME_RE.match(fn):
            fp = os.path.join(cdir, fn)
            if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                return fp
    return None


def resolve_cached_file(data_dir: str, filename: str) -> tuple[str | None, str]:
    """安全解析缓存图片文件名，拒绝任何路径穿越或非图片扩展名。"""
    name = os.path.basename((filename or "").strip())
    if not _SAFE_NAME_RE.match(name):
        return None, ""
    fp = os.path.join(cache_dir(data_dir), name)
    if not os.path.isfile(fp):
        return None, ""
    ext = os.path.splitext(name)[1].lower()
    return fp, _IMAGE_MIMES.get(ext, "application/octet-stream")


def download_image(
    data_dir: str,
    *,
    media_id: str,
    message_id: str,
    conversation_id: str = "",
    dws_bin: str = "",
    timeout: int = 45,
) -> tuple[bool, str]:
    """通过 `dws chat +messages-resource-download` 下载图片到 <data_dir>/media_cache。"""
    mid = (media_id or "").strip()
    msg_id = (message_id or "").strip()
    if not mid or not msg_id:
        return False, "缺少 media_id 或 message_id"
    hit = find_cached(data_dir, mid)
    if hit:
        return True, hit

    key = cache_key(mid)
    with _lock:
        last_fail = _failed.get(key, 0.0)
        if last_fail and time.time() - last_fail < FAIL_COOLDOWN_SEC:
            return False, "最近下载失败，稍后重试"

    exe = compat.find_executable(dws_bin or "dws")
    if not exe:
        return False, "未检测到 dws CLI"

    cdir = cache_dir(data_dir)
    os.makedirs(cdir, exist_ok=True)
    sub_name = f"{key}.dl"
    sub_path = os.path.join(cdir, sub_name)
    if os.path.isdir(sub_path):
        shutil.rmtree(sub_path, ignore_errors=True)
    elif os.path.exists(sub_path):
        try:
            os.remove(sub_path)
        except OSError:
            pass

    cmd = [
        exe,
        "chat",
        "+messages-resource-download",
        "--resource-id",
        mid,
        "--message-id",
        msg_id,
        "--output",
        sub_name,
        "-f",
        "json",
    ]
    if conversation_id:
        cmd += ["--open-conversation-id", conversation_id]

    try:
        p = compat.run_utf8(cmd, timeout=timeout, cwd=cdir)
    except (OSError, subprocess.TimeoutExpired) as ex:
        shutil.rmtree(sub_path, ignore_errors=True)
        with _lock:
            _failed[key] = time.time()
        return False, str(ex)[:160]

    files: list[str] = []
    if os.path.isdir(sub_path):
        files = [
            os.path.join(sub_path, f)
            for f in os.listdir(sub_path)
            if os.path.isfile(os.path.join(sub_path, f)) and os.path.getsize(os.path.join(sub_path, f)) > 0
        ]
    elif os.path.isfile(sub_path) and os.path.getsize(sub_path) > 0:
        files = [sub_path]

    if p.returncode != 0 or not files:
        shutil.rmtree(sub_path, ignore_errors=True)
        with _lock:
            _failed[key] = time.time()
        err = (p.stderr or p.stdout or "下载失败").strip()
        return False, err[:160]

    src = files[0]
    if os.path.getsize(src) > MAX_IMAGE_BYTES:
        shutil.rmtree(sub_path, ignore_errors=True)
        with _lock:
            _failed[key] = time.time()
        return False, "图片超过 10 MB 上限"

    ext = _detect_ext(src, ".png")
    if ext not in _IMAGE_MIMES:
        ext = ".png"
    final_path = os.path.join(cdir, f"{key}{ext}")
    os.replace(src, final_path)
    if os.path.isdir(sub_path):
        shutil.rmtree(sub_path, ignore_errors=True)
    return True, final_path


def save_uploaded_image(data_dir: str, *, data_base64: str, filename: str = "") -> tuple[bool, str, str]:
    """保存桌面端粘贴/拖拽上传的 base64 图片到 media_cache。返回 (ok, saved_name, err)。"""
    raw_b64 = (data_base64 or "").strip()
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1].strip()
    if not raw_b64:
        return False, "", "图片数据为空"
    try:
        blob = base64.b64decode(raw_b64, validate=False)
    except Exception:
        return False, "", "图片 base64 解析失败"
    if not blob:
        return False, "", "图片内容为空"
    if len(blob) > MAX_IMAGE_BYTES:
        return False, "", "图片超过 10 MB 上限"
    head = blob[:16]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = ".png"
    elif head.startswith(b"\xff\xd8\xff"):
        ext = ".jpg"
    elif head[:6] in (b"GIF87a", b"GIF89a"):
        ext = ".gif"
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        ext = ".webp"
    else:
        return False, "", "仅支持 PNG / JPG / GIF / WEBP 图片"
    cdir = cache_dir(data_dir)
    os.makedirs(cdir, exist_ok=True)
    key = hashlib.sha1(blob).hexdigest()[:20]
    name = f"{key}{ext}"
    fp = os.path.join(cdir, name)
    if not os.path.isfile(fp):
        tmp = f"{fp}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, fp)
    return True, name, ""


def extract_files(text: str = "", raw_msg: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """提取钉钉消息中的文件附件（兼容 `[文件] xxx fileId: yyy` 与 `resourceRefs[]`）。"""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    raw = raw_msg if isinstance(raw_msg, dict) else {}

    for m in _FILE_MD_RE.finditer(text or ""):
        name = m.group(1).strip()[:80]
        fid = m.group(2).strip()
        if fid and fid not in seen:
            seen.add(fid)
            out.append({"source": "fileId", "id": fid, "label": name or "附件"})

    mtype = str(raw.get("messageType") or "").lower()
    for ref in raw.get("resourceRefs") or []:
        if not isinstance(ref, dict):
            continue
        rid = str(ref.get("resourceId") or "").strip()
        rtype = str(ref.get("resourceIdType") or ref.get("type") or "").strip()
        if not rid or rid in seen:
            continue
        if rtype == "fileId" or mtype == "file":
            seen.add(rid)
            out.append({
                "source": rtype or "fileId",
                "id": rid,
                "label": str(ref.get("name") or raw.get("fileName") or "附件")[:80],
            })
    return out


def download_file(
    data_dir: str,
    *,
    item_id: str,
    source: str = "fileId",
    label: str = "附件",
    message_id: str = "",
    conversation_id: str = "",
    dws_bin: str = "",
    timeout: int = 60,
) -> tuple[bool, str]:
    """下载钉钉群文件到 <data_dir>/media_cache（供 Claude 直接读取分析）。"""
    rid = (item_id or "").strip()
    if not rid:
        return False, "缺少文件 ID"
    cdir = cache_dir(data_dir)
    os.makedirs(cdir, exist_ok=True)
    key = hashlib.sha1(f"{source}:{rid}".encode("utf-8")).hexdigest()[:20]
    for fn in os.listdir(cdir):
        if fn.startswith(key + ".") and not fn.endswith(".tmp") and _SAFE_FILE_RE.match(fn):
            fp = os.path.join(cdir, fn)
            if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                return True, fp

    exe = compat.find_executable(dws_bin or "dws")
    if not exe:
        return False, "未检测到 dws CLI"

    ext = os.path.splitext(label or "")[1].lower()
    if not re.match(r"^\.[a-z0-9]{1,8}$", ext):
        ext = ".bin"
    sub_name = f"{key}.dl"
    sub_path = os.path.join(cdir, sub_name)
    if os.path.isdir(sub_path):
        shutil.rmtree(sub_path, ignore_errors=True)

    if source == "fileId":
        cmd = [exe, "drive", "download", rid, "-o", sub_name]
    else:
        cmd = [
            exe, "chat", "+messages-resource-download",
            "--resource-id", rid, "--message-id", message_id,
            "--output", sub_name, "-f", "json",
        ]
        if conversation_id:
            cmd += ["--open-conversation-id", conversation_id]

    try:
        p = compat.run_utf8(cmd, timeout=timeout, cwd=cdir)
    except (OSError, subprocess.TimeoutExpired) as ex:
        shutil.rmtree(sub_path, ignore_errors=True)
        return False, str(ex)[:160]

    files: list[str] = []
    if os.path.isdir(sub_path):
        files = [os.path.join(sub_path, f) for f in os.listdir(sub_path) if os.path.isfile(os.path.join(sub_path, f))]
    elif os.path.isfile(sub_path):
        files = [sub_path]
    files = [f for f in files if os.path.getsize(f) > 0]
    if p.returncode != 0 or not files:
        shutil.rmtree(sub_path, ignore_errors=True)
        return False, ((p.stderr or p.stdout or "文件下载失败").strip()[:160])
    src = files[0]
    if os.path.getsize(src) > MAX_FILE_BYTES:
        shutil.rmtree(sub_path, ignore_errors=True)
        return False, "文件超过 10 MB 上限"
    src_ext = os.path.splitext(src)[1].lower()
    final_ext = src_ext if re.match(r"^\.[a-z0-9]{1,8}$", src_ext) else ext
    final_path = os.path.join(cdir, f"{key}{final_ext}")
    os.replace(src, final_path)
    if os.path.isdir(sub_path):
        shutil.rmtree(sub_path, ignore_errors=True)
    return True, final_path


def extract_voice(text: str = "", raw_msg: dict[str, Any] | None = None) -> dict[str, str] | None:
    """识别钉钉语音消息，优先提取平台自带转写文本，其次返回可下载音频 resourceId。"""
    raw = raw_msg if isinstance(raw_msg, dict) else {}
    mtype = str(raw.get("messageType") or "").lower()
    is_voice = mtype in ("audio", "voice") or (text or "").strip().startswith(("[语音]", "[语音消息]"))
    if not is_voice:
        return None
    transcript = ""
    for k in ("recognition", "asrText", "transcript", "voiceText"):
        v = str(raw.get(k) or "").strip()
        if v:
            transcript = v
            break
    if not transcript and text:
        cleaned = _MEDIA_MD_RE.sub("", text.strip())
        cleaned = re.sub(r"^\[语音(?:消息)?\]\s*", "", cleaned.strip()).strip()
        if cleaned and cleaned not in ("[语音]", "[语音消息]"):
            transcript = cleaned
    rid = ""
    for ref in raw.get("resourceRefs") or []:
        if isinstance(ref, dict) and ref.get("resourceId"):
            rid = str(ref["resourceId"]).strip()
            break
    if not rid:
        m = _MEDIA_MD_RE.search(text or "")
        if m:
            rid = m.group(2).strip()
    return {"transcript": transcript, "media_id": rid}


def transcribe_voice(
    data_dir: str,
    *,
    media_id: str,
    message_id: str,
    conversation_id: str = "",
    asr_cmd: str = "",
    dws_bin: str = "",
) -> tuple[bool, str]:
    """尝试下载语音并调用本地 ASR（自定义 asr_cmd 或已安装的 whisper）。"""
    dl_ok, audio_path = download_file(
        data_dir,
        item_id=media_id,
        source="mediaId",
        label="voice.amr",
        message_id=message_id,
        conversation_id=conversation_id,
        dws_bin=dws_bin,
    )
    if not dl_ok:
        return False, f"语音下载失败：{audio_path}"

    custom = (asr_cmd or "").strip()
    if custom:
        cmd_str = custom.replace("{audio}", shlex.quote(audio_path))
        try:
            p = subprocess.run(cmd_str, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
            out = (p.stdout or "").strip()
            if p.returncode == 0 and out:
                return True, out
            return False, (p.stderr or out or "自定义 ASR 执行失败")[:160]
        except Exception as ex:
            return False, str(ex)[:160]

    whisper_bin = compat.find_executable("whisper")
    if whisper_bin:
        out_dir = os.path.join(cache_dir(data_dir), "asr_out")
        os.makedirs(out_dir, exist_ok=True)
        try:
            p = compat.run_utf8([whisper_bin, audio_path, "--language", "zh", "--output_format", "txt", "--output_dir", out_dir], timeout=120)
            txt_path = os.path.join(out_dir, os.path.splitext(os.path.basename(audio_path))[0] + ".txt")
            if p.returncode == 0 and os.path.isfile(txt_path):
                with open(txt_path, encoding="utf-8", errors="replace") as f:
                    txt = f.read().strip()
                if txt:
                    return True, txt
        except Exception as ex:
            return False, f"whisper 转写失败：{str(ex)[:120]}"
    return False, "本机未检测到 whisper 且钉钉未返回语音转写文本；安装 whisper 或在高级设置填写 asr_cmd 后即可自动转文字。"
