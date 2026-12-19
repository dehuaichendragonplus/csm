"""多模态图片与文件附件解析与按需缓存下载。

从钉钉消息文本中提取 [图片消息](mediaId=...) 与 [文件] xxx fileId: yyy，
按需通过 `dws` 下载到 dashboard/media_cache/，供控制台内联预览及 Claude 自主执行读取。
"""
import hashlib
import mimetypes
import os
import re
import subprocess
import threading
import time

import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(platform_compat.default_data_dir(), "media_cache")
MAX_FILE_BYTES = 10 * 1024 * 1024

MEDIA_RE = re.compile(r"\[([^\]]+)\]\(mediaId=([^)\s]+)\)")
FILE_RE = re.compile(r"\[文件\]\s*([^\n]+?)\s+fileId:\s*([A-Za-z0-9_\-]+)")

_lock = threading.Lock()
_failed = {}  # key -> timestamp (avoid hammering failed downloads)
FAIL_COOLDOWN = 600


def ensure_dir():
    os.makedirs(CACHE_DIR, exist_ok=True)


def extract_media(text):
    """从消息正文中提取附件引用列表。"""
    out = []
    if not text:
        return out
    seen = set()
    for m in MEDIA_RE.finditer(text):
        label, mid = m.group(1).strip(), m.group(2).strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        kind = "image" if ("图片" in label or "image" in label.lower()) else "media"
        out.append({"kind": kind, "label": label, "id": mid, "source": "mediaId"})
    for m in FILE_RE.finditer(text):
        name, fid = m.group(1).strip(), m.group(2).strip()
        if not fid or fid in seen:
            continue
        seen.add(fid)
        out.append({"kind": "file", "label": name[:80], "id": fid, "source": "fileId"})
    return out


def _cache_key(source, item_id):
    return hashlib.sha1(f"{source}:{item_id}".encode("utf-8")).hexdigest()[:20]


def _find_cached(key):
    if not os.path.isdir(CACHE_DIR):
        return None
    for fn in os.listdir(CACHE_DIR):
        if fn.startswith(key + ".") and not fn.endswith(".tmp"):
            fp = os.path.join(CACHE_DIR, fn)
            if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                return fp
    return None


def cached_path(source, item_id):
    return _find_cached(_cache_key(source, item_id))


def _detect_ext(fp, fallback=".bin"):
    try:
        with open(fp, "rb") as f:
            head = f.read(16)
    except Exception:
        return fallback
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith(b"%PDF"):
        return ".pdf"
    return fallback


def download_item(item, timeout=45):
    """按需下载单个图片/文件到缓存目录。返回 (ok, path_or_err)。"""
    ensure_dir()
    source = item.get("source") or "mediaId"
    item_id = (item.get("id") or "").strip()
    if not item_id:
        return False, "缺少附件 ID"
    key = _cache_key(source, item_id)
    hit = _find_cached(key)
    if hit:
        return True, hit

    with _lock:
        last_fail = _failed.get(key, 0)
        if last_fail and time.time() - last_fail < FAIL_COOLDOWN:
            return False, "最近下载失败，稍后重试"

    tmp_path = os.path.join(CACHE_DIR, f"{key}.tmp")
    if source == "fileId":
        ext = os.path.splitext(item.get("label") or "")[1].lower()
        if not re.match(r"^\.[a-z0-9]{1,8}$", ext):
            ext = ".bin"
        cmd = ["dws", "drive", "download", item_id, "-o", tmp_path]
    else:
        ext = ".png"
        cmd = ["dws", "chat", "message", "download-media", item_id, "-o", tmp_path]

    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0 or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
            # 某些版本 dws 使用 --media-id / --output 参数，做一次兼容尝试
            if source == "mediaId":
                p = subprocess.run(["dws", "chat", "message", "download-media", "--media-id", item_id, "--output", tmp_path],
                                   capture_output=True, text=True, timeout=timeout)
            elif source == "fileId":
                p = subprocess.run(["dws", "drive", "download", "--file-id", item_id, "--output", tmp_path],
                                   capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0 or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            with _lock:
                _failed[key] = time.time()
            return False, ((p.stderr or p.stdout or "下载失败").strip()[:160])
        if os.path.getsize(tmp_path) > MAX_FILE_BYTES:
            os.remove(tmp_path)
            with _lock:
                _failed[key] = time.time()
            return False, "文件超过 10 MB 上限"
        real_ext = _detect_ext(tmp_path, ext)
        final_path = os.path.join(CACHE_DIR, f"{key}{real_ext}")
        os.replace(tmp_path, final_path)
        return True, final_path
    except subprocess.TimeoutExpired:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        with _lock:
            _failed[key] = time.time()
        return False, "下载超时"
    except Exception as ex:
        with _lock:
            _failed[key] = time.time()
        return False, str(ex)[:160]


def download_for_messages(msgs, max_items=4):
    """为一批消息下载最多 max_items 个附件，返回本地路径列表（供 AI 自主任务读取）。"""
    paths = []
    seen = set()
    for m in (msgs or []):
        for it in extract_media(m.get("content") or ""):
            if it["id"] in seen:
                continue
            seen.add(it["id"])
            if len(paths) >= max_items:
                return paths
            ok, res = download_item(it)
            if ok:
                paths.append({"label": it["label"], "kind": it["kind"], "path": res})
    return paths


def guess_mime(fp):
    mt, _ = mimetypes.guess_type(fp)
    return mt or "application/octet-stream"


def cache_stats():
    if not os.path.isdir(CACHE_DIR):
        return {"files": 0, "bytes": 0}
    total, count = 0, 0
    for fn in os.listdir(CACHE_DIR):
        fp = os.path.join(CACHE_DIR, fn)
        if os.path.isfile(fp):
            count += 1
            total += os.path.getsize(fp)
    return {"files": count, "bytes": total}
