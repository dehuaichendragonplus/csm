"""资源到达自动接力：美术 / 关卡在群里说「推到美术库了」「传了一波资源」之后

所有项目的美术库都是主仓库里的 Res 子模块（FlyDragonGO/<项目>_Res）。资源到达 = Res 的某个远端分支有了新提交，
程序要做的是：确认资源真的到了 → 把主仓库的 Res 指针更新过去 → 检查程序侧要不要跟着改 → 推送 → 出测试包 → 回群。

这里只做确定性的检查（不调 AI）：
  - 指针是否指向没推送的 Res 提交（12-18「只传了一个指针上来」就是这种）
  - 新增资源缺 .meta / 孤立 .meta（Unity 会重新生成 GUID，引用全断）
  - 配置表源（Configs/Input）改了但没导出，或导出了没同步到游戏读取的 Assets/Config
  - 超大文件、删除的资源数量
"""
import os
import re
import subprocess
from datetime import datetime, timedelta

STRONG_RE = re.compile(r"推到美术库|推到(了)?(res|Res|美术)|美术库.{0,6}(推|传|提交|更新|好了)|传了.{0,6}资源|资源.{0,6}(传|推|提交|上传|更新)(了|好|上去|完)|"
                       r"资源好了|图(已)?(换|传|提)(好|了)|切图.{0,6}(好|传|提)")
WEAK_RE = re.compile(r"^(@\S+\s*)*(已|都)?(上传|提交|推送|推)(了|好了|完了|上去了)\s*$")


def is_arrival(e, me):
    """资源到达消息：强信号（提到美术库/资源）只要不是 @别人；弱信号（光一句「上传了」）必须 @我"""
    txt = (e.get("content") or "").split("[引用]")[0].strip()
    if (e.get("sender") or "") == me or not txt or len(txt) > 200:
        return False
    at_other = "@" in txt and not e.get("mentioned")
    if STRONG_RE.search(txt):
        return not at_other
    return bool(WEAK_RE.search(txt)) and bool(e.get("mentioned"))


def git(args, cwd, timeout=300):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    return p.returncode == 0, (p.stdout + p.stderr).strip()


_res_cache = {}
LAST_ERR = {}


def res_dir(repo):
    """主仓库里的 Res 子模块目录。全部走 git 判断：后台由启动器拉起时，Python 读 ~/Documents 可能被系统隐私权限拦住，git 不受影响"""
    if repo in _res_cache:
        return _res_cache[repo]
    d = os.path.join(repo, "Res")
    ok, out = git(["config", "-f", ".gitmodules", "--get-regexp", r"submodule\..*\.path"], repo, 30)
    has = ok and any(l.split()[-1] == "Res" for l in out.splitlines())
    ok2, out2 = git(["rev-parse", "--git-dir"], d, 30) if has else (False, "")
    _res_cache[repo] = d if ok2 else None
    if not ok2:
        LAST_ERR[repo] = (out if not has else out2)[-300:]
        _res_cache.pop(repo, None)
    return _res_cache[repo]


def fetch(repo):
    rd = res_dir(repo)
    ok1, o1 = git(["fetch", "-q", "origin"], repo, 600)
    ok2, o2 = git(["fetch", "-q", "origin"], rd, 900) if rd else (False, "没有 Res 子模块")
    return ok1 and ok2, (o1 + "\n" + o2).strip()


def recent_res_branches(repo, since, until=None):
    """Res 远端各分支在 since 之后的最新提交：[(branch, 时间, 作者, sha)]，新的在前"""
    rd = res_dir(repo)
    ok, out = git(["for-each-ref", "--sort=-committerdate", "--format=%(refname)|%(committerdate:iso8601)|%(authorname)|%(objectname)",
                   "refs/remotes/origin"], rd)
    res = []
    for line in out.splitlines() if ok else []:
        ref, when, who, sha = line.split("|")
        br = ref[len("refs/remotes/origin/"):]
        if br == "HEAD" or when[:19] < since:
            continue
        if until:      # 分支最新提交晚于 until 时，看它在窗口内有没有提交
            ok2, n = git(["rev-list", "--count", f"--since={since}", f"--until={until}", f"origin/{br}"], rd)
            if not (ok2 and n.strip() not in ("", "0")):
                continue
        res.append((br, when[:19], who, sha))
    return res


def pick_branch(repo, msg_time, hint=""):
    """目标分支：讨论里提到的 > 消息前 6 小时到消息后 1 小时内、最后一次提交离消息最近的分支（主仓库要有同名分支）"""
    fmt = "%Y-%m-%d %H:%M:%S"
    t = datetime.strptime(msg_time[:19], fmt)
    since, until = (t - timedelta(hours=6)).strftime(fmt), (t + timedelta(hours=1)).strftime(fmt)
    rd = res_dir(repo)
    main_ok = lambda b: git(["rev-parse", "--verify", "-q", f"origin/{b}"], repo)[0]
    if hint and main_ok(hint) and git(["rev-parse", "--verify", "-q", f"origin/{hint}"], rd)[0]:
        return hint
    best = ("", "")
    for br, *_ in recent_res_branches(repo, since):
        ok, last = git(["log", "-1", f"--since={since}", f"--until={until}", "--format=%ci", f"origin/{br}"], rd)
        if ok and last and last[:19] > best[1] and main_ok(br):
            best = (br, last[:19])
    return best[0]


def branch_hint(repo, text):
    """在讨论原文里找美术库真实存在的分支名（如「ios_check分支」）"""
    ok, out = git(["for-each-ref", "--format=%(refname)", "refs/remotes/origin"], res_dir(repo))
    names = sorted({r[len("refs/remotes/origin/"):] for r in out.splitlines() if not r.endswith("/HEAD")}, key=len, reverse=True)
    hits = [(text.rfind(b), b) for b in names if len(b) > 3 and b not in ("main", "master") and b in text]
    return max(hits)[1] if hits else ""


def last_res_commit_time(repo, branch):
    ok, out = git(["log", "-1", "--format=%ci", f"origin/{branch}"], res_dir(repo))
    return out[:19] if ok else ""


def precheck(repo, branch, from_ptr=None):
    rd = res_dir(repo)
    rep = {"branch": branch, "issues": [], "warnings": [], "blocker": False}
    ok, ptr = (True, from_ptr) if from_ptr else git(["rev-parse", f"origin/{branch}:Res"], repo)
    ok2, head = git(["rev-parse", f"origin/{branch}"], rd)
    if not ok2:
        rep.update(blocker=True)
        rep["issues"].append(f"美术库 Res 没有远端分支 {branch}")
        return rep
    rep.update(pointer=ptr if ok else "", res_head=head)
    if ok and not git(["cat-file", "-e", ptr + "^{commit}"], rd)[0]:
        rep["blocker"] = True
        rep["issues"].append(f"主仓库 {branch} 的 Res 指针 {ptr[:9]} 在美术库远端找不到：有人只推了主仓库的指针，没把 Res 的提交推上去")
        return rep
    if ok and not git(["merge-base", "--is-ancestor", ptr, head], rd)[0]:
        rep["warnings"].append(f"主仓库指针 {ptr[:9]} 不在 Res 的 {branch} 历史上（可能指向了别的分支），会直接切到 {branch} 最新")
    base = ptr if ok else ""
    ok, log = git(["log", "--format=%h %ad %an %s", "--date=format:%m-%d %H:%M", f"{base}..{head}" if base else head, "-60"], rd)
    rep["commits"] = log if ok else ""
    rep["n_commits"] = len([l for l in rep["commits"].splitlines() if l.strip()])
    ok, subj = git(["log", "--format=%s", "--no-merges", f"{base}..{head}" if base else head, "-5"], rd)
    rep["subjects"] = [x for x in subj.splitlines() if x.strip()] if ok else []
    if rep["n_commits"] == 0:
        rep["synced"] = True
        return rep
    ok, ns = git(["-c", "diff.renameLimit=100000", "diff", "--name-status", "--no-renames", base, head], rd, 600)
    changes = [l.split("\t", 1) for l in ns.splitlines() if "\t" in l] if ok else []
    ok, tree = git(["ls-tree", "-r", "-l", head], rd, 600)
    sizes = {}
    for l in tree.splitlines() if ok else []:
        meta, path = l.split("\t", 1)
        sz = meta.split()[-1]
        sizes[path] = int(sz) if sz.isdigit() else 0
    files = set(sizes)
    dirs = {os.path.dirname(f) for f in files}
    dirs |= {d for f in list(dirs) for d in _parents(f)}
    added = [p for s, p in changes if s.startswith("A")]
    deleted = [p for s, p in changes if s.startswith("D")]
    modified = [p for s, p in changes if s.startswith("M")]
    rep["stats"] = {"added": len(added), "deleted": len(deleted), "modified": len(modified)}
    rep["top_dirs"] = _top_dirs(added + modified + deleted)
    # .meta 检查（只看 Unity Assets 下）
    no_meta = [p for p in added if "/Assets/" in p and not p.endswith(".meta") and p + ".meta" not in files
               and not os.path.basename(p).startswith(".") and "~" not in p]
    orphan = [p for p in added if p.endswith(".meta") and "/Assets/" in p and p[:-5] not in files and p[:-5] not in dirs]
    if no_meta:
        rep["blocker"] = True
        rep["issues"].append(f"{len(no_meta)} 个新增资源没有 .meta（Unity 会重新生成 GUID，引用会断），例如：" + "；".join(no_meta[:5]))
    if orphan:
        rep["warnings"].append(f"{len(orphan)} 个 .meta 找不到对应资源，例如：" + "；".join(orphan[:5]))
    changed = added + modified + deleted
    cin = [p for p in changed if "Configs/Input" in p]
    cout = [p for p in changed if "Configs/Output" in p]
    cgame = [p for p in changed if re.search(r"/Assets/Config/", p)]
    if cin and not cout:
        rep["warnings"].append(f"配置表源（Configs/Input）改了 {len(cin)} 个文件，但 Configs/Output 没有变化：可能没导出")
    if cout and not cgame and any("Assets/Config/" in f for f in files):
        rep["warnings"].append("Configs/Output 有变化，但游戏读取的 Assets/Config 没跟着变：可能没同步（12-18 出现过）")
    big = [f"{p}（{sizes[p] // 1048576} MB）" for p in added + modified if sizes.get(p, 0) > 30 * 1024 * 1024][:6]
    if big:
        rep["warnings"].append("超大文件：" + "；".join(big))
    if len(deleted) > 200:
        rep["warnings"].append(f"删除了 {len(deleted)} 个文件，确认是有意的")
    rep["sample_added"] = added[:30]
    rep["sample_deleted"] = deleted[:20]
    return rep


def _parents(d):
    out = []
    while d and d not in out:
        out.append(d)
        d = os.path.dirname(d)
    return out


def _top_dirs(paths, depth=6, n=10):
    cnt = {}
    for p in paths:
        k = "/".join(os.path.dirname(p).split("/")[:depth]) or "（根目录）"
        cnt[k] = cnt.get(k, 0) + 1
    return sorted(cnt.items(), key=lambda x: -x[1])[:n]


def report_text(rep):
    lines = [f"分支 {rep['branch']}：主仓库 Res 指针 {rep.get('pointer', '')[:9]} → 美术库最新 {rep.get('res_head', '')[:9]}，"
             f"{rep.get('n_commits', 0)} 个新提交"]
    if rep.get("stats"):
        s = rep["stats"]
        lines.append(f"改动：新增 {s['added']}，修改 {s['modified']}，删除 {s['deleted']}")
        lines.append("主要目录：" + "；".join(f"{d}（{c}）" for d, c in rep.get("top_dirs") or []))
    for i in rep["issues"]:
        lines.append("❌ " + i)
    for w in rep["warnings"]:
        lines.append("⚠ " + w)
    if rep.get("commits"):
        lines.append("美术库新提交：\n" + rep["commits"])
    return "\n".join(lines)


def debug_jobs(jenkins, folder, branch):
    """项目的 Debug 测试包任务：GIT_BRANCH 默认值或任务名后缀等于目标分支的优先，否则用带 GIT_BRANCH 参数的通用 Debug 任务"""
    base = jenkins.cfg()["url"]
    j = jenkins.call(f"{base}/job/{folder}/api/json?tree=jobs[name,url,property[parameterDefinitions[name,defaultParameterValue[value]]]]")
    exact, generic = [], []
    for x in j.get("jobs") or []:
        name = x["name"]
        if not re.search(r"debug", name, re.I) or re.search(r"release|_AI$|dll|upload", name, re.I):
            continue
        defs = {p["name"]: (p.get("defaultParameterValue") or {}).get("value")
                for pr in x.get("property") or [] for p in pr.get("parameterDefinitions") or []}
        item = {"job": name, "job_url": x["url"].rstrip("/"), "params": defs}
        if defs.get("GIT_BRANCH") == branch or name.endswith("_" + branch):
            exact.append(item)
        elif "GIT_BRANCH" in defs and name.endswith("_Debug"):
            generic.append({**item, "params": {**defs, "GIT_BRANCH": branch}})
    return exact or generic
