"""构建与出包：各项目商店里线上包的版本号

只读两家商店的公开页面，不需要账号：App Store 用 lookup 接口，Google Play 读商品详情页。
商店只公开版本号；build code 由 buildver 按版本脚本的提交历史推断。商店自己有延迟，灰度发布时看到的也可能还是旧版本。
查询在后台线程做，界面只读缓存；查询失败时保留上次结果，确认找不到应用才记为未上架。
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import feeds
import platform_compat

CACHE_FILE = os.path.join(platform_compat.default_data_dir(), "store_versions.json")
TTL_SEC = 1800
RETRY_SEC = 300
COUNTRIES = ("us", "ca", "ph")      # 有的包先在小范围国家上线，美国区没有时再看这几个
UA = "Mozilla/5.0"
PLAY_VERSION_RE = re.compile(r'\[\[\["(\d+(?:\.\d+)+)"\]\]')
PLAY_DATE_RE = re.compile(r"Updated on</div><div[^>]*>([^<]+)<")

lock = threading.Lock()
_cache = None
_next_try = {}
_busy = set()


def _http(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def _day(s, fmt):
    try:
        return time.strftime("%Y-%m-%d", time.strptime(s.strip(), fmt))
    except ValueError:
        return ""


def app_store(bundle, country):
    """→ 版本信息；这个国家没上架返回 None；网络或格式问题抛异常"""
    res = json.loads(_http(f"https://itunes.apple.com/lookup?bundleId={urllib.parse.quote(bundle)}&country={country}"))["results"]
    if not res:
        return None
    a = res[0]
    return {"version": a["version"], "date": _day(a.get("currentVersionReleaseDate") or "", "%Y-%m-%dT%H:%M:%SZ"),
            "url": a.get("trackViewUrl") or ""}


def google_play(bundle, country):
    url = f"https://play.google.com/store/apps/details?id={urllib.parse.quote(bundle)}"
    try:
        page = _http(f"{url}&hl=en&gl={country.upper()}")
    except urllib.error.HTTPError as ex:
        if ex.code == 404:
            return None
        raise
    m = PLAY_VERSION_RE.search(page)
    if not m:
        raise ValueError("商品页里没找到版本号")      # 页面改版或版本随设备而异：不能当成未上架
    d = PLAY_DATE_RE.search(page)
    return {"version": m.group(1), "date": _day(d.group(1), "%b %d, %Y") if d else "", "url": url}


def lookup(fetch, bundle):
    for c in COUNTRIES:
        got = fetch(bundle, c)
        if got:
            return {**got, "country": c.upper()}
    return {"missing": True}


def _load():
    global _cache
    if _cache is None:
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                _cache = json.load(f)
        except (OSError, ValueError):
            _cache = {}
    return _cache


def refresh(project, bundle):
    ok = True
    for plat, fetch in (("Android", google_play), ("iOS", app_store)):
        try:
            got = lookup(fetch, bundle)
        except Exception:
            ok = False
            continue
        with lock:
            _load().setdefault(project, {})[plat] = {**got, "checked": time.strftime("%Y-%m-%d %H:%M:%S")}
    with lock:
        _next_try[project] = time.time() + (TTL_SEC if ok else RETRY_SEC)
        _busy.discard(project)
        tmp = CACHE_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_load(), f, ensure_ascii=False)
            os.replace(tmp, CACHE_FILE)
        except OSError:
            pass


def of_project(project):
    """[{platform, version, date, url, country, checked} 或 {platform, missing, checked}]；到期的顺便排进后台刷新"""
    bundle = next((b for b, p in feeds.BUNDLE_ID_TO_PROJECT.items() if p == project), "")
    if not bundle:
        return []
    with lock:
        if project not in _busy and time.time() >= _next_try.get(project, 0):
            _busy.add(project)
            threading.Thread(target=refresh, args=(project, bundle), daemon=True).start()
        have = _load().get(project) or {}
        return [{"platform": p, **have[p]} for p in feeds.PLATFORMS if p in have]
