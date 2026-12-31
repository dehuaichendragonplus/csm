"""核安装包：在算力机上下载、拆包、比对，只打印一段短结论。由 `triage.py pkg` 把任务和这份源码一起从 ssh 标准输入送过去跑。

包内容都当不可信数据：只用 zipfile 读，不解包执行。下载链接里的码会变，只从标准输入进来，不写盘、不打印、不出现在命令行里。
JOB：{"sources": [链接或算力机上的文件路径], "version", "code", "package", "target", "since", "keep"}
"""
import glob
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.utils import parsedate_to_datetime

HUB = "/Applications/Unity/Hub/Editor/*/PlaybackEngines/AndroidPlayer"
IRON = (b"Lcom/ironsource/", b"Lcom/applovin/mediation/adapters/IronSource")
IRON_NAME = re.compile(r"ironsource|levelplay|supersonic", re.I)
RES = re.compile(r"\.(?:bundle|tar|rawfile)$")
RES_VERSION = re.compile(r"(?:^|/)(?:[^/]*\.version|[^/]*catalog[^/]*\.hash)$", re.I)


def shown(src):
    """只留文件名：查询串里是下载码。"""
    return os.path.basename(src.split("?")[0]) or "包"


def newest(pattern):
    """同类工具取版本最高的那个；按数字比，不按字母比。"""
    return max(glob.glob(pattern), key=lambda p: [int(x) for x in re.findall(r"\d+", p)], default="")


def fetch(url, path):
    """下载到新目录，返回 (错误, 服务器上的更新时间)。"""
    if not re.match(r"https://[^\s\"\\]+$", url):
        return "只收 https 下载链接或算力机上已有的文件路径", None
    head = path + ".head"
    conf = f'url = "{url}"\noutput = "{path}"\ndump-header = "{head}"\n'
    ps = subprocess.run(["curl", "-q", "-sSf", "--noproxy", "*", "-m", "900", "-K", "-"], input=conf, capture_output=True, text=True)
    if ps.returncode:
        return "下载失败：" + re.sub(r"https?://\S+", "<链接>", ps.stderr.strip())[-160:], None
    with open(head, encoding="latin-1") as f:
        m = re.findall(r"^last-modified:\s*(.+?)\s*$", f.read(), re.I | re.M)
    try:
        return "", parsedate_to_datetime(m[-1]).astimezone().replace(tzinfo=None) if m else None
    except (TypeError, ValueError):
        return "", None


def aligns(b):
    """64 位 ELF 各加载段的对齐；不是 64 位 ELF 返回 None。"""
    if b[:4] != b"\x7fELF" or b[4:5] != b"\x02":
        return None
    off = struct.unpack_from("<Q", b, 32)[0]
    size, n = struct.unpack_from("<HH", b, 54)
    return [struct.unpack_from("<Q", b, off + i * size + 48)[0] for i in range(n) if struct.unpack_from("<I", b, off + i * size)[0] == 1]


def iron_classes(b):
    """dex 里真正带着的 ironSource 类有几个。只数字符串会误报：别家 SDK（如 InMobi）会提到它的类名，但没有带代码。"""
    if b[:4] != b"dex\n" or not any(w in b for w in IRON):
        return 0
    strings, types, n, classes = struct.unpack_from("<I", b, 0x3C)[0], struct.unpack_from("<I", b, 0x44)[0], *struct.unpack_from("<II", b, 0x60)
    count = 0
    for i in range(n):
        kind = struct.unpack_from("<I", b, classes + i * 32)[0]
        at = struct.unpack_from("<I", b, strings + struct.unpack_from("<I", b, types + kind * 4)[0] * 4)[0]
        while b[at] & 0x80:  # 跳过变长的长度字段
            at += 1
        count += b.startswith(IRON, at + 1)
    return count


def attrs(text):
    """清单里要看的属性。bundletool 给的是 XML，aapt2 给的是树，两种写法都认。"""
    out = {}
    for k in ("package", "versionCode", "versionName", "debuggable", "targetSdkVersion", "minSdkVersion", "appCategory", "isGame"):
        m = re.search(rf'\b{k}="([^"]*)"', text) or re.search(rf'\b{k}(?:\(0x[0-9a-f]+\))?=(?:"([^"]*)"|(\S+))', text)
        out[k] = next((x for x in m.groups() if x is not None), "") if m else ""
    return out


def yes(v):
    return v.lower() in ("true", "0xffffffff", "-1", "1")


def android(path, z, names):
    home = newest(HUB)
    aab = path.endswith(".aab")
    if aab:
        cmd = [home + "/OpenJDK/bin/java", "-jar", newest(home + "/Tools/bundletool*.jar"), "dump", "manifest", "--bundle", path]
    else:
        cmd = [newest(home + "/SDK/build-tools/*/aapt2"), "dump", "xmltree", "--file", "AndroidManifest.xml", path]
    ps = subprocess.run(cmd, capture_output=True, text=True, timeout=300) if home else None
    mf = ps.stdout if ps else ""
    a = attrs(mf)
    r = {"package": a["package"], "version": a["versionName"], "code": a["versionCode"], "bad": [], "look": []}
    if not a["package"]:
        r["bad"].append("清单读不出来：" + ((ps.stderr.strip()[-120:] if ps else "") or "算力机上找不到 Unity 自带的安卓工具"))
    debug = yes(a["debuggable"])
    game = a["appCategory"] in ("game", "0", "0x0", "0x00000000") or yes(a["isGame"])
    r["facts"] = [f"target {a['targetSdkVersion'] or '?'}", f"min {a['minSdkVersion'] or '?'}", "可调试" if debug else "不可调试", "类别=游戏" if game else "没标游戏类别"]
    r["target"] = a["targetSdkVersion"]
    if debug and "release" in shown(path).lower():
        r["bad"].append("Release 包是可调试的")
    if a["package"] and not game:
        r["look"].append("清单没标游戏类别")
    iron = sum(iron_classes(z.read(n)) for n in names if n.endswith(".dex"))
    hit = len(IRON_NAME.findall(mf))
    r["iron"] = f"{iron} 个类，清单里 {hit} 处" if iron or hit else ""
    low, n64 = [], 0
    for n in names:
        if "arm64" in n and n.endswith(".so"):
            got = aligns(z.read(n))
            n64 += got is not None
            if got and min(got) < 16384:
                low.append(os.path.basename(n))
    if low:
        r["bad"].append(f"不满足 16 KB 页对齐的库 {len(low)} 个：{'、'.join(low[:4])}")
    r["facts"].append(f"16 KB 对齐：{n64} 个库{'都达标' if n64 and not low else '有不达标的' if low else '，没有 64 位库'}")
    if not n64:
        r["look"].append("没有 64 位库")
    if aab:
        ps = subprocess.run([home + "/OpenJDK/bin/keytool", "-J-Duser.language=en", "-printcert", "-jarfile", path], capture_output=True, text=True, timeout=300) if home else None
        cert = ps.stdout if ps else ""
        m = re.search(r"Owner:\s*(.+)", cert)
    else:
        jar = newest(home + "/SDK/build-tools/*/lib/apksigner.jar") if home else ""
        ps = subprocess.run([home + "/OpenJDK/bin/java", "-jar", jar, "verify", "--print-certs", path], capture_output=True, text=True, timeout=300) if jar else None
        cert = ps.stdout if ps else ""
        m = re.search(r"certificate DN:\s*(.+)", cert)
    if not m:
        r["bad"].append("没有签名，或签名读不出来")
    else:
        r["facts"].append("签名 " + (re.search(r"CN=([^,]+)", m[1]) or [None, m[1]])[1].strip()[:40])
        if "Android Debug" in m[1] and "release" in shown(path).lower():
            r["bad"].append("Release 包用的是调试签名")
    return r


def ios(path, z, names):
    app = next((n for n in names if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)), "")
    r = {"package": "", "version": "", "code": "", "bad": [], "look": [], "facts": [], "iron": ""}
    if not app:
        return {**r, "bad": ["包里没有 Info.plist"]}
    p = plistlib.loads(z.read(app))
    r.update(package=p.get("CFBundleIdentifier", ""), version=p.get("CFBundleShortVersionString", ""), code=str(p.get("CFBundleVersion", "")))
    r["facts"].append(f"最低 iOS {p.get('MinimumOSVersion', '?')}")
    prov = app.replace("Info.plist", "embedded.mobileprovision")
    raw = re.search(rb"<\?xml.*?</plist>", z.read(prov), re.S) if prov in names else None
    if raw:
        q = plistlib.loads(raw[0])
        dev = bool((q.get("Entitlements") or {}).get("get-task-allow"))
        n = len(q.get("ProvisionedDevices") or [])
        kind = "企业" if q.get("ProvisionsAllDevices") else f"开发，{n} 台设备" if dev else f"Ad Hoc，{n} 台设备" if n else "App Store"
        r["facts"].append(f"签名 {kind}（{q.get('Name', '')}）")
        if dev and "release" in shown(path).lower():
            r["bad"].append("Release 包用的是开发签名")
        if q.get("ExpirationDate") and q["ExpirationDate"] < datetime.utcnow():
            r["bad"].append("描述文件已过期")
    else:
        r["bad"].append("读不到签名描述文件")
    hit = sum(bool(IRON_NAME.search(n)) for n in names)
    r["iron"] = f"文件 {hit} 个" if hit else ""
    return r


def check(src, job, base):
    name = shown(src)
    out = {"name": name, "bad": [], "look": [], "facts": []}
    made = ""
    try:
        path, at = src, None
        if "://" in src:
            made = tempfile.mkdtemp(dir=base)
            path = os.path.join(made, re.sub(r"[^\w.\-]", "_", name))
            err, at = fetch(src, path)
            if err:
                return {**out, "bad": [err]}
        elif not os.path.isfile(path):
            return {**out, "bad": ["算力机上没有这个文件"]}
        size = os.path.getsize(path)
        if not zipfile.is_zipfile(path):
            return {**out, "bad": [f"不是安装包（{size} 字节），下载码可能过期了"]}
        with zipfile.ZipFile(path) as z:
            broken = z.testzip()
            names = z.namelist()
            out.update((ios if path.endswith(".ipa") else android)(path, z, names))
            if broken:
                out["bad"].append("压缩包有损坏的文件：" + broken[-80:])
            res = [n for n in names if RES.search(n)]
            vers = []
            for n in names:
                if RES_VERSION.search(n) and "META-INF" not in n and len(vers) < 3:
                    small = z.getinfo(n).file_size <= 64
                    word = re.sub(r"[^\w.\-]", "", z.read(n).decode("ascii", "ignore")) if small else ""
                    vers.append(os.path.basename(n) + (f"={word}" if word else ""))
            out["facts"].append(f"包内资源 {len(res)} 个" + (f"（{'、'.join(vers)}）" if vers else ""))
        out["size"] = f"{size / 1048576:.0f}MB"
        iron = out.pop("iron")
        if iron:
            out["bad"].append(f"还带着 ironSource（{iron}）")
        else:
            out["facts"].append("没有 ironSource")
        if not res:
            out["look"].append("包里没找到资源包")
        for key, label in (("version", "版本号"), ("code", "code"), ("package", "包名")):
            if job.get(key) and out.get(key) != job[key]:
                out["bad"].append(f"{label}是 {out.get(key) or '空'}，应为 {job[key]}")
        if job.get("target") and out.get("target", job["target"]) != job["target"]:
            out["bad"].append(f"target 是 {out['target']}，应为 {job['target']}")
        if at:
            out["at"] = at.strftime("%m-%d %H:%M")
            if job.get("since") and at.strftime("%Y-%m-%d %H:%M:%S") < job["since"]:
                out["bad"].append(f"包是 {out['at']} 的，比这次构建早：多半只打了热更、没出新包，或拿错了包")
        elif job.get("since"):
            out["look"].append("服务器没给更新时间，没法确认是这次构建出的")
        return out
    except Exception as ex:
        out["bad"].append(f"核到一半出错：{type(ex).__name__} {str(ex)[:120]}")
        return out
    finally:
        if made and not job.get("keep"):
            shutil.rmtree(made, ignore_errors=True)


def report(rows):
    """结论在最前面，每个包两行以内。"""
    bad = [x for x in rows if x["bad"]]
    look = [x for x in rows if x["look"] and not x["bad"]]
    same = {(x.get("version"), x.get("code")) for x in rows if x.get("version")}
    head = f"结论：{len(rows)} 个包，" + (f"{len(bad)} 个有问题：{'、'.join(x['name'] for x in bad)}" if bad else "没发现问题") + (f"；{len(look)} 个有要看一眼的" if look else "")
    lines = [head] + (["注意：几个包的版本号或 code 不一致"] if len(same) > 1 else [])
    for x in rows:
        lines.append(f"{'✗' if x['bad'] else '?' if x['look'] else '✓'} {x['name']} {x.get('package', '')} {x.get('version', '')}（{x.get('code', '')}） {x.get('size', '')} {x.get('at', '')}".rstrip())
        lines += [f"  有问题：{b}" for b in x["bad"]] + [f"  看一眼：{b}" for b in x["look"]]
        if x["facts"]:
            lines.append("  " + "；".join(x["facts"]))
    return "\n".join(lines + ["没核的：装机能不能玩、广告和付款、检出的提交对不对（看构建日志）"])


def main(job):
    base = os.path.expanduser("~/pkgcheck")
    os.makedirs(base, exist_ok=True)
    with ThreadPoolExecutor(4) as ex:
        rows = list(ex.map(lambda s: check(s, job, base), job["sources"]))
    print(report(rows))
    return 1 if any(x["bad"] for x in rows) or len({(x.get("version"), x.get("code")) for x in rows}) > 1 else 0


if __name__ == "__main__":
    sys.exit(main(globals()["JOB"]))
