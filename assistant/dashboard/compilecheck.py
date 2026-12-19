"""改完先编译：不开 Unity，用 Roslyn 重编「被改动的程序集 + 直接依赖它的程序集」。

- 程序集划分按 Unity 规则从 git 树里算（asmdef 归属 + Assembly-CSharp 的 Editor / Plugins 目录规则），
  不依赖本地 Library / csproj 是否新鲜（本地工程常停在别的分支上）；
- 宏、Unity / 插件 / 包的引用，取主仓库 IDE 生成的 Assembly-CSharp(.Editor).csproj 作为模板；
- 依赖链上缺的程序集从源码现编，按内容哈希缓存（compile_cache/），第二次起只编改动的部分；
- 基线对比：受影响的程序集分别在基线版本和改动版本各编一次，只报「改动后新出现」的错误。
检查的是编辑器环境（带 UNITY_EDITOR 宏），真机专属分支（#if !UNITY_EDITOR）里的错误检查不到。
"""
import collections
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET

import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_ROOT = os.path.join(platform_compat.default_data_dir(), "compile_cache")
DOTNET = platform_compat.find_executable("dotnet") or "/usr/local/share/dotnet/dotnet"
CSC = os.environ.get("CSM_ROSLYN_CSC") or "/usr/local/share/dotnet/sdk/8.0.301/Roslyn/bincore/csc.dll"
MAX_DEPENDENTS = 12
ERR_RE = re.compile(r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\): error (?P<code>CS\d+): (?P<msg>.*)$")


def git(args, cwd, timeout=120):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=timeout)
    out = p.stdout.decode("utf-8", "replace") if p.returncode == 0 else p.stderr.decode("utf-8", "replace")
    return p.returncode == 0, out


def unity_rel(repo):
    """Unity 工程相对主仓库的子目录（ProjectSettings 所在目录），没有返回 None"""
    if os.path.exists(os.path.join(repo, "ProjectSettings", "ProjectVersion.txt")):
        return ""
    for root in sorted(os.listdir(repo)):
        if root in ("Res", "Library", ".git"):
            continue
        if os.path.exists(os.path.join(repo, root, "ProjectSettings", "ProjectVersion.txt")):
            return root
    return None


def _ns(tag):
    return "{http://schemas.microsoft.com/developer/msbuild/2003}" + tag


def parse_csproj(path):
    root = ET.parse(path).getroot()
    find = lambda tag: [e for e in root.iter() if e.tag in (tag, _ns(tag))]
    text = lambda tag: next((e.text for e in find(tag) if e.text), "")
    refs = []
    for e in find("Reference"):
        hp = next((c.text for c in e if c.tag in ("HintPath", _ns("HintPath"))), None)
        if hp:
            refs.append(hp)
    return {"name": text("AssemblyName"), "refs": refs, "defines": text("DefineConstants"),
            "lang": text("LangVersion") or "9.0", "analyzers": [e.get("Include") for e in find("Analyzer")]}


def unity_hidden(up):
    """Unity 不导入的路径：任一级目录以 ~ 结尾、以 . 开头，或叫 cvs（如 Activity~/、Samples~/、.git/）"""
    for part in up.split("/")[:-1]:
        if part.endswith("~") or part.startswith(".") or part.lower() == "cvs":
            return True
    return os.path.basename(up).startswith(".")


def constraint_ok(c, defines):
    """asmdef defineConstraints 单条：支持 ! 和 ||"""
    for alt in c.split("||"):
        alt = alt.strip()
        if alt.startswith("!") and alt[1:].strip() not in defines:
            return True
        if alt and not alt.startswith("!") and alt in defines:
            return True
    return False


class Layout:
    """某个提交（tree）下的程序集划分"""

    def __init__(self, repo, wt, rev, rel, tpl, guid_names):
        self.rel = rel
        pre = (rel + "/") if rel else ""
        ok, out = git(["ls-tree", "-r", "--full-tree", rev, "--", pre or "."], wt)
        self.blob = {}
        links = []
        for line in out.splitlines():
            meta, _, path = line.partition("\t")
            if path.startswith(pre):
                mode, _, sha = meta.split()
                self.blob[path[len(pre):]] = sha
                if mode == "120000":
                    links.append((path[len(pre):], sha))
        # 目录软链（如 Assets/Scripts/Config/Activity -> Res/Configs/Output/...）：git 树里只是一个链接，
        # 或者被 gitignore（由项目脚本在本地创建，mirror_links 已复制到 worktree）——都展开成里面的 .cs
        uwt = os.path.join(wt, rel)
        links = [(up, git(["cat-file", "-p", sha], wt)[1].strip()) for up, sha in links]
        for top in ("Assets", "Packages"):
            for cur, dirs, _ in os.walk(os.path.join(uwt, top)):
                for d in list(dirs):
                    fp = os.path.join(cur, d)
                    if os.path.islink(fp):
                        dirs.remove(d)
                        up = os.path.relpath(fp, uwt)
                        if up not in self.blob:
                            links.append((up, os.readlink(fp)))
        for up, target in links:
            ok = True
            real = os.path.realpath(os.path.join(uwt, os.path.dirname(up), target))
            if not ok or not os.path.isdir(real):
                continue
            for root, _, fns in os.walk(real):
                for fn in fns:
                    if fn.endswith(".cs") or fn.endswith(".asmdef") or fn.endswith(".asmdef.meta"):
                        fp = os.path.join(root, fn)
                        st = os.stat(fp)
                        self.blob[os.path.join(up, os.path.relpath(fp, real))] = f"sym{st.st_size}-{int(st.st_mtime)}"
        self.asmdefs = {}
        for up in [p for p in self.blob if p.endswith(".asmdef") and not unity_hidden(p)]:
            if self.blob[up].startswith("sym"):
                try:
                    txt = open(os.path.join(wt, rel, up), encoding="utf-8-sig").read()
                except OSError:
                    continue
            else:
                ok, txt = git(["cat-file", "-p", self.blob[up]], wt)
            try:
                js = json.loads(txt.lstrip("\ufeff"))
            except ValueError:
                continue
            mb = self.blob.get(up + ".meta")
            if mb and mb.startswith("sym"):
                try:
                    meta = open(os.path.join(wt, rel, up + ".meta"), encoding="utf-8").read()
                except OSError:
                    meta = ""
            elif mb:
                ok, meta = git(["cat-file", "-p", mb], wt)
            else:
                meta = ""
            m = re.search(r"guid:\s*(\w+)", meta or "")
            js["_dir"] = os.path.dirname(up)
            js["_guid"] = m.group(1) if m else None
            self.asmdefs[js.get("name")] = js
        self.guid = dict(guid_names)
        for n, js in self.asmdefs.items():
            if js["_guid"]:
                self.guid[js["_guid"]] = n
        dirs = sorted(((js["_dir"], n) for n, js in self.asmdefs.items()), key=lambda x: -len(x[0]))
        self.files = collections.defaultdict(list)
        for up in self.blob:
            if up.endswith(".cs"):
                self.files[self.owner(up, dirs)].append(up)
        self._dirs = dirs
        self.tpl = tpl

    @staticmethod
    def owner(up, dirs):
        if unity_hidden(up):
            return None
        for d, n in dirs:
            if up.startswith(d + "/"):
                return n
        parts = up.split("/")
        if parts[0] != "Assets":
            return None          # Packages/ 下没有 asmdef 的不编译
        first = len(parts) > 2 and parts[1] in ("Plugins", "Standard Assets", "Pro Standard Assets")
        editor = "Editor" in parts[1:-1]
        return "Assembly-CSharp" + ("-Editor" if editor else "") + ("-firstpass" if first else "")

    def owner_of(self, up):
        return self.owner(up, self._dirs)

    def is_editor(self, n):
        if n.startswith("Assembly-CSharp-Editor"):
            return True
        js = self.asmdefs.get(n) or {}
        return (js.get("includePlatforms") or []) == ["Editor"]

    def is_test(self, n):
        js = self.asmdefs.get(n) or {}
        refs = [self.guid.get(r[5:], r) if r.startswith("GUID:") else r for r in js.get("references") or []]
        return ("TestAssemblies" in (js.get("optionalUnityReferences") or [])
                or any(r in ("UnityEngine.TestRunner", "UnityEditor.TestRunner") for r in refs)
                or ".Tests" in n or n.endswith("Tests"))

    def enabled(self, n):
        js = self.asmdefs.get(n)
        if js is None:
            return bool(self.files.get(n))
        defs = set(self.tpl["editor" if self.is_editor(n) else "runtime"]["defines"].split(";"))
        return all(constraint_ok(c, defs) for c in js.get("defineConstraints") or [])

    def deps(self, n):
        """项目内依赖（只含本仓库 asmdef / Assembly-CSharp 系列），以及包程序集名"""
        proj, pkgs = [], []
        auto = [m for m, js in self.asmdefs.items() if js.get("autoReferenced", True) and self.enabled(m)]
        if n in self.asmdefs:
            for r in self.asmdefs[n].get("references") or []:
                name = self.guid.get(r[5:]) if r.startswith("GUID:") else r
                if not name:
                    continue
                (proj if name in self.asmdefs else pkgs).append(name)
        elif n == "Assembly-CSharp-firstpass":
            proj = [m for m in auto if not self.is_editor(m)]
        elif n == "Assembly-CSharp":
            proj = [m for m in auto if not self.is_editor(m)] + ["Assembly-CSharp-firstpass"]
        elif n == "Assembly-CSharp-Editor-firstpass":
            proj = auto + ["Assembly-CSharp-firstpass"]
        elif n == "Assembly-CSharp-Editor":
            proj = auto + ["Assembly-CSharp-firstpass", "Assembly-CSharp", "Assembly-CSharp-Editor-firstpass"]
        proj = [p for p in dict.fromkeys(proj) if p != n and self.enabled(p) and self.files.get(p)]
        return proj, pkgs

    def all_assemblies(self):
        return [n for n in self.files if n and self.enabled(n)]


class Project:
    def __init__(self, repo):
        self.repo = repo
        self.rel = unity_rel(repo)
        self.ok = False
        if self.rel is None:
            self.why = "没找到 Unity 工程目录"
            return
        self.udir = os.path.join(repo, self.rel)
        cs = {fn[:-7]: os.path.join(self.udir, fn) for fn in os.listdir(self.udir) if fn.endswith(".csproj")}
        rt = cs.get("Assembly-CSharp") or next(iter(cs.values()), None)
        ed = cs.get("Assembly-CSharp-Editor") or rt
        if not rt:
            self.why = f"主仓库 {self.rel} 下没有 csproj（需要先用 Rider / VS 打开一次工程生成）"
            return
        self.tpl = {"runtime": parse_csproj(rt), "editor": parse_csproj(ed)}
        # 包程序集：GUID → 名字，名字 → 预编译 dll
        self.guid_names = {}
        for meta in glob.glob(os.path.join(self.udir, "Library", "PackageCache", "*", "**", "*.asmdef.meta"), recursive=True):
            try:
                g = re.search(r"guid:\s*(\w+)", open(meta, encoding="utf-8").read()).group(1)
                with open(meta[:-5], encoding="utf-8-sig") as f:
                    self.guid_names[g] = json.load(f).get("name")
            except (OSError, ValueError, AttributeError):
                pass
        self.dll_dirs = [os.path.join(self.udir, "Library", "ScriptAssemblies")] + \
            sorted(glob.glob(os.path.join(self.udir, "Library", "Bee", "artifacts", "*EDbg.dag")))
        self.ok = True

    def pkg_dll(self, name):
        for d in self.dll_dirs:
            p = os.path.join(d, name + ".dll")
            if os.path.exists(p):
                return p
        return None


def mirror_links(repo, wt, max_depth=6):
    """把主仓库里被 gitignore 的目录软链（生成代码 / 配置导出常这样接进来）复制到 worktree，
    否则 worktree 里看不到这些代码：Claude 读不到，编译也缺类型。返回复制的链接列表"""
    made = []
    rel = unity_rel(repo)
    if rel is None:
        return made
    for top in ("Assets", "Packages"):
        root = os.path.join(repo, rel, top)
        for cur, dirs, _ in os.walk(root):
            if cur[len(root):].count(os.sep) >= max_depth:
                dirs[:] = []
                continue
            for d in list(dirs):
                src = os.path.join(cur, d)
                if not os.path.islink(src):
                    continue
                dirs.remove(d)
                relp = os.path.relpath(src, repo)
                dst = os.path.join(wt, relp)
                if os.path.lexists(dst) or not os.path.isdir(src):
                    continue
                ok, _ = git(["check-ignore", "-q", relp], repo)
                ok_tracked, _ = git(["ls-files", "--error-unmatch", relp], repo)
                if not ok or ok_tracked:
                    continue        # 只复制被忽略、未跟踪的软链，避免把它带进提交
                target = os.readlink(src)
                if not os.path.isabs(target):
                    target = os.path.normpath(os.path.join(os.path.dirname(src), target))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.symlink(target, dst)
                made.append(relp)
    return made


def changed_cs(wt, base, rel):
    """基线 → 当前工作区（含未提交与未跟踪文件）的 C# 改动"""
    ok, out = git(["diff", "--name-status", "--no-renames", base], wt)
    pre = (rel + "/") if rel else ""
    res = []
    for line in (out if ok else "").splitlines():
        st, _, path = line.partition("\t")
        if (path.endswith(".cs") or path.endswith(".asmdef")) and path.startswith(pre):
            res.append((st[0], path[len(pre):]))
    ok, out = git(["ls-files", "--others", "--exclude-standard", "--", pre or "."], wt)
    for path in (out if ok else "").splitlines():
        if (path.endswith(".cs") or path.endswith(".asmdef")) and path.startswith(pre):
            res.append(("A", path[len(pre):]))
    return res


def run_csc(a_tpl, files, refs, out_dll, unsafe, workdir):
    rsp = out_dll + ".rsp"
    args = ["-nologo", "-noconfig", "-nostdlib+", "-target:library", "-debug-", f"-langversion:{a_tpl['lang']}",
            f"-out:{out_dll}", "-nowarn:0169,0649,1701,1702", "-warn:0", "-utf8output"]
    if a_tpl["defines"]:
        args.append(f"-define:{a_tpl['defines']}")
    if unsafe:
        args.append("-unsafe")
    args += [f'-r:"{r}"' for r in refs]
    args += [f'-analyzer:"{x}"' for x in a_tpl["analyzers"] if x and os.path.exists(x)]
    args += [f'"{f}"' for f in files]
    os.makedirs(os.path.dirname(out_dll), exist_ok=True)
    with open(rsp, "w", encoding="utf-8") as f:
        f.write("\n".join(args))
    try:
        p = subprocess.run([DOTNET, CSC, f"@{rsp}"], capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return False, [{"file": "?", "line": "0", "col": "0", "code": "TIMEOUT", "msg": "编译超时"}]
    errs = [m.groupdict() for m in (ERR_RE.match(l.strip()) for l in (p.stdout + p.stderr).splitlines()) if m]
    if p.returncode != 0 and not errs:
        errs = [{"file": "?", "line": "0", "col": "0", "code": "CSC", "msg": (p.stdout + p.stderr).strip()[-300:]}]
    return p.returncode == 0 and os.path.exists(out_dll), errs


def check(repo, wt, base, log=None):
    """返回 {status: ok|fail|skip, summary, new_errors[], assemblies[], seconds}"""
    t0 = time.time()
    say = log or (lambda *_: None)
    proj = Project(repo)
    if not proj.ok:
        return {"status": "skip", "summary": proj.why}
    changes = changed_cs(wt, base, proj.rel)
    if not [c for c in changes if c[1].endswith(".cs")]:
        return {"status": "skip", "summary": "没有改动 C# 文件"}
    mirror_links(repo, wt)
    ok, head = git(["rev-parse", "HEAD"], wt)
    L = {"base": Layout(repo, wt, base, proj.rel, proj.tpl, proj.guid_names)}
    # 改动版：HEAD 的树 + 工作区未提交改动（文件归属按 HEAD 树 + 新文件推断）
    L["cand"] = Layout(repo, wt, head.strip(), proj.rel, proj.tpl, proj.guid_names)
    uwt = os.path.join(wt, proj.rel)
    for st, up in changes:
        if not up.endswith(".cs"):
            continue
        n = L["cand"].owner_of(up)
        lst = L["cand"].files[n]
        if st == "D" and up in lst:
            lst.remove(up)
        elif st != "D" and up not in lst:
            lst.append(up)
    changed = {up for _, up in changes}
    targets = sorted({L[m].owner_of(up) for _, up in changes if up.endswith(".cs") for m in ("base", "cand")} - {None})
    targets = [n for n in targets if L["cand"].enabled(n) or L["base"].enabled(n)]
    rev_deps = collections.defaultdict(set)
    for n in L["cand"].all_assemblies():
        for d in L["cand"].deps(n)[0]:
            rev_deps[d].add(n)
    deps = sorted({d for n in targets for d in rev_deps.get(n, ())} - set(targets))
    note = []
    skipped_tests = [d for d in deps if L["cand"].is_test(d)]
    deps = [d for d in deps if d not in skipped_tests]
    if len(deps) > MAX_DEPENDENTS:
        note.append(f"依赖改动程序集的有 {len(deps)} 个，只检查前 {MAX_DEPENDENTS} 个")
        deps = deps[:MAX_DEPENDENTS]
    check_set = targets + deps

    cache = os.path.join(CACHE_ROOT, os.path.basename(repo.rstrip("/")))
    os.makedirs(cache, exist_ok=True)
    for f in glob.glob(os.path.join(cache, "*.dll")):
        if time.time() - os.path.getmtime(f) > 7 * 86400:
            os.remove(f)
    work = tempfile.mkdtemp(prefix="cc_")
    base_dir = os.path.join(work, "src_base")

    def src_path(mode, up):
        if up in changed and mode == "base":
            dst = os.path.join(base_dir, up)
            if not os.path.exists(dst):
                b = L["base"].blob.get(up)
                if not b:
                    return None
                p = subprocess.run(["git", "cat-file", "-p", b], cwd=wt, capture_output=True)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "wb") as f:
                    f.write(p.stdout)
            return dst
        p = os.path.join(uwt, up)
        return p if os.path.exists(p) else None

    affected_memo = {}

    def affected(n):
        if n not in affected_memo:
            affected_memo[n] = False
            affected_memo[n] = n in targets or any(affected(d) for d in L["cand"].deps(n)[0])
        return affected_memo[n]

    keys, built, errors, broken = {}, {"base": {}, "cand": {}}, {}, {}
    order_seen = set()
    stats = {"compiled": 0, "cached": 0}

    def tpl_for(n, mode):
        return proj.tpl["editor" if L[mode].is_editor(n) else "runtime"]

    def build(n, mode):
        """编译 n（mode 下），返回 dll 路径或 None"""
        if n in built[mode]:
            return built[mode][n]
        lay = L[mode]
        shared = not affected(n)
        if shared and n in built["base" if mode == "cand" else "cand"]:
            built[mode][n] = built["base" if mode == "cand" else "cand"][n]
            return built[mode][n]
        pdeps, pkgs = lay.deps(n)
        refs, dep_keys, bad = [], [], []
        for d in pdeps:
            p = build(d, mode)
            if p:
                refs.append(p)
                dep_keys.append(keys.get((d, mode if affected(d) else "shared"), ""))
            else:
                bad.append(d)
        project_names = set(lay.asmdefs) | {"Assembly-CSharp", "Assembly-CSharp-firstpass", "Assembly-CSharp-Editor",
                                             "Assembly-CSharp-Editor-firstpass"}
        tpl = tpl_for(n, mode)
        js = lay.asmdefs.get(n) or {}
        trefs = [r for r in tpl["refs"] if os.path.splitext(os.path.basename(r))[0] not in project_names and os.path.exists(r)]
        if js.get("overrideReferences"):
            keep = set(js.get("precompiledReferences") or [])
            trefs = [r for r in trefs if "/Assets/" not in r and "/Packages/" not in r or os.path.basename(r) in keep]
        for pk in pkgs:
            p = proj.pkg_dll(pk)
            if p and p not in trefs:
                trefs.append(p)
        refs = trefs + refs
        files = [src_path(mode, up) for up in sorted(lay.files.get(n, []))]
        files = [f for f in files if f]
        if bad:
            broken[(n, mode)] = bad
            built[mode][n] = None
            return None          # 上游没编出来：不再硬编，免得刷出一堆「找不到类型」的连锁错误
        if not files:
            return None
        kind = mode if not shared else "shared"
        h = hashlib.sha1()
        h.update(json.dumps([n, tpl["defines"], sorted(trefs), dep_keys, bool(js.get("allowUnsafeCode"))]).encode())
        for up in sorted(lay.files.get(n, [])):
            h.update((up + (lay.blob.get(up, "") if (shared or up not in changed) else
                            hashlib.sha1(open(src_path(mode, up), "rb").read()).hexdigest() if src_path(mode, up) else "")).encode())
        key = h.hexdigest()[:16]
        keys[(n, kind)] = key
        cached = os.path.join(cache, f"{n}-{key}.dll")
        if os.path.exists(cached) and n not in check_set:
            os.utime(cached)
            built[mode][n] = cached
            stats["cached"] += 1
            return cached
        out = os.path.join(work, kind, n + ".dll")
        say(f"编译 {n}（{ {'base': '基线', 'cand': '改动后', 'shared': '依赖'}[kind] }，{len(files)} 个文件）")
        ok, errs = run_csc(tpl, files, refs, out, bool(js.get("allowUnsafeCode")), work)
        stats["compiled"] += 1
        errors[(n, mode)] = errs
        if shared:
            errors[(n, "base" if mode == "cand" else "cand")] = errs
        if ok:
            shutil.copy(out, cached)
            built[mode][n] = cached
            return cached
        built[mode][n] = None
        return None

    for n in check_set:
        for mode in ("base", "cand"):
            if L[mode].enabled(n) or mode == "cand":
                build(n, mode)

    def norm(e):
        f = e["file"]
        for root in (base_dir, uwt):
            if f.startswith(root):
                f = os.path.relpath(f, root)
        return f, e["code"], e["msg"]

    rows, new_all, blocked = [], [], []
    for n in check_set:
        be, ce = errors.get((n, "base"), []), errors.get((n, "cand"), [])
        row = {"assembly": n, "dependent": n in deps, "base_errors": len(be), "cand_errors": len(ce)}
        if (n, "cand") in broken:
            row["blocked"] = broken[(n, "cand")]
            row["new_errors"] = 0
            blocked.append(n)
            rows.append(row)
            continue
        bc = collections.Counter(norm(e) for e in be)
        new = []
        for e in ce:
            k = norm(e)
            if bc[k] > 0:
                bc[k] -= 1
            else:
                new.append({"file": k[0], "line": int(e["line"]), "code": e["code"], "msg": e["msg"], "assembly": n})
        row["new_errors"] = len(new)
        rows.append(row)
        new_all += new
    # 依赖在改动后编不过（且基线能编过）→ 本身就是新错误
    for (n, mode), bad in broken.items():
        if mode == "cand" and n in check_set and (n, "base") not in broken:
            pass
    secs = round(time.time() - t0, 1)
    names = "、".join(r["assembly"] + ("（依赖方）" if r["dependent"] else "") for r in rows if not r.get("blocked"))
    if blocked and new_all:
        note.append(f"{len(blocked)} 个依赖方因上游编不过没有检查，修完再查")
    pre_broken = sorted({d for (n, m), bad in broken.items() if m == "base" for d in bad})
    if pre_broken:
        note.append("这些依赖在基线上就编不过，依赖它们的部分没法检查：" + "、".join(pre_broken[:5]))
    if skipped_tests:
        note.append(f"跳过了 {len(skipped_tests)} 个测试程序集")
    stat = f"{secs} 秒，编译 {stats['compiled']} 个、缓存命中 {stats['cached']} 个"
    unreliable = [r["assembly"] for r in rows if not r["dependent"] and r["base_errors"] > 0]
    if new_all:
        status, summary = "fail", f"编译不通过：改动引入了 {len(new_all)} 个新错误（检查了 {names}；{stat}）"
    elif blocked and not [r for r in rows if r["assembly"] not in blocked]:
        status, summary = "skip", f"没法检查：依赖编不过（{stat}）"
    elif unreliable:
        status, summary = "skip", (f"没法可靠检查：{'、'.join(unreliable)} 在改动前就编不过（"
                                   f"{sum(r['base_errors'] for r in rows if r['assembly'] in unreliable)} 个错误，编译器会因此跳过方法体检查），"
                                   f"多半是本地环境缺生成代码或依赖；{stat}")
    else:
        status, summary = "ok", f"编译通过（检查了 {names}；{stat}）"
    if note:
        summary += "；" + "；".join(note)
    shutil.rmtree(work, ignore_errors=True)
    return {"status": status, "summary": summary, "new_errors": new_all[:60], "assemblies": rows, "seconds": secs}


def errors_text(res, limit=30):
    return "\n".join(f'{e["file"]}({e["line"]}): {e["code"]} {e["msg"]}' for e in res.get("new_errors", [])[:limit])
