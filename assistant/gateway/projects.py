"""项目注册表：把「项目名 / 别名 / Jira Key / 关键词」映射到本机工作目录。

严格只读数据文件、不 import 任何 CSM / dashboard 模块：
- `project_sources` 里的目录或 JSON 文件（默认指向钉钉助手数据目录），自动识别：
  - `projects.json`：{"projects": [{"name", "jira", "aliases", "repos": [{"path", "claude_cwd"}]}]}
    或通用列表格式 [{"name", "path", "aliases", "keywords", "description"}]
  - `module_index.json`：{"repos": {path: {"project", "terms": {词: {作者: 次数}}}}}，用作项目关键词画像
- `projects_extra`：网关配置里手工补充的项目
- 自动扫描：已登记项目所在的父目录（如 /Volumes/Work）下其余 git 仓库，作为轻量项目
文件缺失或格式不对时静默跳过，网关仍可独立运行。
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import shlex
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

_RELOAD_TTL_SEC = 60.0
_MAX_KEYWORDS = 80
_DESC_MAX = 240


@dataclasses.dataclass
class Project:
    name: str
    path: str
    aliases: list[str] = dataclasses.field(default_factory=list)
    jira: str = ""
    keywords: dict[str, float] = dataclasses.field(default_factory=dict)
    description: str = ""
    source: str = ""  # registry | extra | scan

    def brief(self) -> dict[str, Any]:
        return {"name": self.name, "path": self.path, "aliases": list(self.aliases), "jira": self.jira, "source": self.source}


def _read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _norm_path(p: str) -> str:
    p = os.path.expanduser(str(p or "").strip())
    return os.path.normpath(os.path.abspath(p)) if p else ""


def _path_key(p: str) -> str:
    """路径比较键：Windows 盘符/目录大小写不敏感，统一 normcase；macOS/Linux 原样。"""
    return os.path.normcase(p) if p else ""


# CSM 仓库自身：README 只讲表格同步，路由器不知道钉钉小助手 / 网关 / 控制台这些功能也在这里
_CSM_SELF_DESC = (
    "CSM 桌面 App（Electron）本身：表格同步、钉钉小助手、智能会话（原名 AI 网关 / AI 会话，会话控制台，钉钉消息分诊到项目）、"
    "日程、日报、智能收藏、资源审核、自主任务、侧边栏与界面、打包 / Build / 重启 App"
)


def _is_csm_repo(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "assistant", "gateway", "service.py")) and os.path.isfile(
        os.path.join(path, "electron", "assistant-host.js")
    )


def _readme_brief(path: str) -> str:
    for fn in ("CLAUDE.md", "AGENTS.md", "README.md"):
        fp = os.path.join(path, fn)
        if not os.path.isfile(fp):
            continue
        try:
            with open(fp, encoding="utf-8", errors="ignore") as f:
                raw = f.read(4000)
        except Exception:
            continue
        lines = []
        for ln in raw.splitlines():
            s = ln.strip().lstrip("#>-* ").strip()
            if not s or s.startswith(("```", "<!--", "|", "![", "[!")):
                continue
            lines.append(s)
            if sum(len(x) for x in lines) > _DESC_MAX:
                break
        if lines:
            return " ".join(lines)[:_DESC_MAX]
    return ""


def _is_git_repo(path: str) -> bool:
    return os.path.exists(os.path.join(path, ".git"))


def _origin_url(path: str) -> str:
    """仓库 origin 地址（直接读 .git/config，不起子进程）；读不到返回空。"""
    try:
        with open(os.path.join(path, ".git", "config"), encoding="utf-8", errors="ignore") as f:
            m = re.search(r'\[remote "origin"\][^\[]*?\n\s*url\s*=\s*(\S+)', f.read())
    except OSError:
        return ""
    return re.sub(r"\.git$", "", m.group(1)).lower() if m else ""


def infer_jira_prefix(name: str, log_text: str) -> str:
    """没登记 Jira 前缀时，从提交记录里认：末尾数字与项目名一致、字母是项目名的缩写，且出现至少 3 次（SmashBlast1 → SMB1）。"""
    tail = re.search(r"\d+$", name)
    if not tail:
        return ""
    letters = re.sub(r"[^a-z]", "", name.lower())
    count: dict[str, int] = {}
    for m in re.finditer(r"(?<![A-Za-z0-9])([A-Z]{2,8})(\d+)-\d{1,6}(?![A-Za-z0-9])", log_text or ""):
        abbr = m.group(1).lower()
        it = iter(letters)
        if m.group(2) == tail.group(0) and abbr[0] == letters[:1] and all(c in it for c in abbr):
            count[m.group(1) + m.group(2)] = count.get(m.group(1) + m.group(2), 0) + 1
    best = max(count, key=lambda k: count[k], default="")
    return best if best and count[best] >= 3 else ""


_PREFIX_FILE = "jira_prefix.json"
_PREFIX_EMPTY_TTL = 7 * 86400  # 没认出前缀的一周后再查一次；认出来的不会变，一直用


def _git_log_text(path: str, hosts: list | None = None) -> str | None:
    """最近的提交标题；查不成返回 None（和「没有提交」分开，免得把超时当成没有前缀）。

    仓库在别的机器上、本机只挂了共享盘时到那台机器上查：经共享盘每个仓库要好几秒，十几个加起来会把监听堵住。
    """
    cmd = ["git", "-C", path, "log", "-400", "--format=%s"]
    for h in hosts or []:
        if isinstance(h, dict) and h.get("path") and h.get("ssh"):
            base = os.path.normpath(h["path"])
            if os.path.normpath(path).startswith(base + os.sep):
                remote = (h.get("remote_path") or base).rstrip("/") + os.path.normpath(path)[len(base):].replace(os.sep, "/")
                cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", h["ssh"],
                       f"git -C {shlex.quote(remote)} log -400 --format=%s"]
                break
    try:
        r = subprocess.run(
            cmd,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _jira_prefixes(todo: list[tuple[str, str]], cache_file: str, hosts: list | None = None) -> dict[str, str]:
    """[(项目名, 路径)] → {路径: 前缀}。查过的存盘，下次启动不再查；这次没查成的不存。"""
    cache = _read_json(cache_file) if cache_file else None
    cache = cache if isinstance(cache, dict) else {}
    now, out, miss = time.time(), {}, []
    for name, path in todo:
        c = cache.get(path)
        if isinstance(c, dict) and c.get("name") == name and (c.get("jira") or now - float(c.get("at") or 0) < _PREFIX_EMPTY_TTL):
            out[path] = str(c.get("jira") or "")
        else:
            miss.append((name, path))
    if not miss:
        return out
    with ThreadPoolExecutor(max_workers=6) as ex:
        logs = list(ex.map(lambda x: _git_log_text(x[1], hosts), miss))
    for (name, path), text in zip(miss, logs):
        if text is not None:
            out[path] = infer_jira_prefix(name, text)
            cache[path] = {"name": name, "jira": out[path], "at": int(now)}
    if cache_file:
        try:
            tmp = f"{cache_file}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False, indent=1)
            os.replace(tmp, cache_file)
        except OSError:
            pass
    return out


class ProjectRegistry:
    def __init__(
        self,
        sources: list[str] | None = None,
        extra: list[dict[str, Any]] | None = None,
        *,
        scan_siblings: bool = True,
    ):
        self._lock = threading.RLock()
        self._sources = [s for s in (sources or []) if str(s or "").strip()]
        self._extra = list(extra or [])
        self._scan_siblings = scan_siblings
        self._projects: list[Project] = []
        self._loaded_at = 0.0
        self._sig: tuple = ()

    # ---------- 配置 ----------
    def configure(self, sources: list[str] | None, extra: list[dict[str, Any]] | None, scan_siblings: bool = True) -> None:
        with self._lock:
            new_sources = [s for s in (sources or []) if str(s or "").strip()]
            new_extra = list(extra or [])
            if new_sources != self._sources or new_extra != self._extra or scan_siblings != self._scan_siblings:
                self._sources, self._extra, self._scan_siblings = new_sources, new_extra, scan_siblings
                self._loaded_at = 0.0
                self._sig = ()

    # ---------- 读取 ----------
    def _source_files(self) -> tuple[list[str], list[str]]:
        proj_files: list[str] = []
        index_files: list[str] = []
        for src in self._sources:
            p = _norm_path(src)
            if os.path.isdir(p):
                for fn, bucket in (("projects.json", proj_files), ("module_index.json", index_files)):
                    fp = os.path.join(p, fn)
                    if os.path.isfile(fp):
                        bucket.append(fp)
            elif os.path.isfile(p):
                (index_files if os.path.basename(p) == "module_index.json" else proj_files).append(p)
        return proj_files, index_files

    def _signature(self, files: list[str]) -> tuple:
        sig = []
        for fp in files:
            try:
                sig.append((fp, os.path.getmtime(fp)))
            except OSError:
                sig.append((fp, 0))
        return tuple(sig) + (json.dumps(self._extra, sort_keys=True, ensure_ascii=False),)

    def projects(self) -> list[Project]:
        with self._lock:
            now = time.time()
            if self._loaded_at and now - self._loaded_at < _RELOAD_TTL_SEC:
                return list(self._projects)
            proj_files, index_files = self._source_files()
            sig = self._signature(proj_files + index_files)
            if sig != self._sig or not self._loaded_at:
                self._projects = self._load(proj_files, index_files)
                self._sig = sig
            self._loaded_at = now
            return list(self._projects)

    def reload(self) -> list[Project]:
        with self._lock:
            self._loaded_at = 0.0
            self._sig = ()
        return self.projects()

    def _load(self, proj_files: list[str], index_files: list[str]) -> list[Project]:
        by_path: dict[str, Project] = {}

        def add(p: Project) -> None:
            if not p.path or not os.path.isdir(p.path):
                return
            cur = by_path.get(_path_key(p.path))
            if cur is None:
                by_path[_path_key(p.path)] = p
                return
            for a in p.aliases:
                if a not in cur.aliases:
                    cur.aliases.append(a)
            cur.jira = cur.jira or p.jira
            cur.description = cur.description or p.description

        unresolved: list[Project] = []
        for fp in proj_files:
            for p in self._parse_projects_file(_read_json(fp), unresolved):
                p.source = "registry"
                add(p)
        for item in self._extra:
            p = self._parse_generic(item)
            if p:
                p.source = "extra"
                add(p)
        if self._scan_siblings:
            parents = {os.path.dirname(p.path) for p in by_path.values()}
            origins = {u for p in by_path.values() if (u := _origin_url(p.path))}
            for parent in sorted(parents):
                try:
                    names = sorted(os.listdir(parent))
                except OSError:
                    continue
                for n in names:
                    if n.startswith((".", "_")):
                        continue
                    full = os.path.join(parent, n)
                    if _path_key(full) in by_path or not os.path.isdir(full) or not _is_git_repo(full):
                        continue
                    if _origin_url(full) in origins:
                        continue  # 已登记项目的临时克隆（复现 / 对比用），不是另一个项目
                    add(Project(name=n, path=full, source="scan"))
        # 登记路径在本机不存在的项目：按名字合并到扫描到的同名仓库（保留别名 / Jira Key）
        for u in unresolved:
            key = normalize_text(u.name)
            for p in by_path.values():
                if p.source == "scan" and normalize_text(p.name) == key:
                    p.source = "registry"
                    p.aliases = list(dict.fromkeys(p.aliases + u.aliases))
                    p.jira = p.jira or u.jira
                    p.description = p.description or u.description
                    p.keywords = {**u.keywords, **p.keywords}
                    break

        projects = list(by_path.values())
        self._attach_keywords(projects, index_files)
        taken = {p.jira for p in projects if p.jira}
        todo = [(p.name, p.path) for p in projects if not p.jira and re.search(r"\d$", p.name)]
        hosts = [h for d in map(_read_json, proj_files) if isinstance(d, dict) for h in d.get("repo_hosts") or []]
        cache_file = os.path.join(os.path.dirname(proj_files[0]), _PREFIX_FILE) if proj_files else ""
        found = _jira_prefixes(todo, cache_file, hosts)
        for p in projects:
            if not p.jira:
                got = found.get(p.path, "")
                if got and got not in taken:
                    p.jira = got
                    taken.add(got)
        for p in projects:
            if not p.description:
                p.description = _readme_brief(p.path)
            if _is_csm_repo(p.path) and _CSM_SELF_DESC not in p.description:
                p.description = f"{_CSM_SELF_DESC}；{p.description}"[:_DESC_MAX]
        return projects

    @staticmethod
    def _parse_generic(item: Any) -> Project | None:
        if not isinstance(item, dict):
            return None
        path = _norm_path(item.get("path") or item.get("dir") or "")
        name = str(item.get("name") or os.path.basename(path) or "").strip()
        if not path or not name:
            return None
        kws = item.get("keywords") or {}
        if isinstance(kws, list):
            kws = {str(k): 1.0 for k in kws}
        return Project(
            name=name,
            path=path,
            aliases=[str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()],
            jira=str(item.get("jira") or "").strip().upper(),
            keywords={str(k): float(v) for k, v in dict(kws).items()},
            description=str(item.get("description") or "")[:_DESC_MAX],
        )

    def _parse_projects_file(self, data: Any, unresolved: list[Project] | None = None) -> list[Project]:
        items: list[Any] = []
        if isinstance(data, dict):
            items = list(data.get("projects") or [])
        elif isinstance(data, list):
            items = data
        out: list[Project] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            repos = it.get("repos")
            if isinstance(repos, list) and repos:
                # 钉钉助手格式：取第一个存在的代码仓（优先 claude_cwd）
                chosen = ""
                for r in repos:
                    if not isinstance(r, dict):
                        continue
                    for cand in (r.get("claude_cwd"), r.get("path")):
                        cp = _norm_path(cand or "")
                        if cp and os.path.isdir(cp):
                            chosen = cp
                            break
                    if chosen:
                        break
                if not chosen:
                    if unresolved is not None:
                        u = self._parse_generic({**it, "path": "/nonexistent/" + str(it.get("name") or "x")})
                        if u:
                            unresolved.append(u)
                    continue
                p = self._parse_generic({**it, "path": chosen})
            else:
                p = self._parse_generic(it)
            if p:
                out.append(p)
        return out

    @staticmethod
    def _attach_keywords(projects: list[Project], index_files: list[str]) -> None:
        """从 module_index.json 的提交词频生成关键词画像（TF-IDF 粗加权，去掉各项目都有的通用词）。"""
        raw: dict[str, dict[str, float]] = {}
        for fp in index_files:
            data = _read_json(fp)
            repos = (data or {}).get("repos") if isinstance(data, dict) else None
            if not isinstance(repos, dict):
                continue
            for rpath, info in repos.items():
                if not isinstance(info, dict):
                    continue
                terms = info.get("terms") or {}
                tf: dict[str, float] = {}
                for term, by_author in terms.items():
                    t = str(term).strip()
                    if len(t) < 2:
                        continue
                    cnt = sum(float(v or 0) for v in by_author.values()) if isinstance(by_author, dict) else float(by_author or 0)
                    if cnt > 0:
                        tf[t] = tf.get(t, 0.0) + cnt
                raw[_path_key(_norm_path(rpath))] = tf
        if not raw:
            return
        n_docs = len(raw)
        df: dict[str, int] = {}
        for tf in raw.values():
            for t in tf:
                df[t] = df.get(t, 0) + 1
        for p in projects:
            tf = raw.get(_path_key(p.path))
            if not tf:
                continue
            scored: dict[str, float] = {}
            for t, c in tf.items():
                d = df.get(t, 1)
                if n_docs >= 3 and d / n_docs > 0.5:
                    continue  # 半数以上项目都有的通用词（如「优化」「修复」）不具区分度
                scored[t] = math.log1p(c) * math.log((n_docs + 1) / d)
            top = sorted(scored.items(), key=lambda kv: kv[1], reverse=True)[:_MAX_KEYWORDS]
            merged = dict(top)
            merged.update(p.keywords)
            p.keywords = merged

    # ---------- 查询 ----------
    def find_by_path(self, path: str) -> Project | None:
        np_ = _path_key(_norm_path(path))
        if not np_:
            return None
        best: Project | None = None
        for p in self.projects():
            pk = _path_key(p.path)
            if np_ == pk or np_.startswith(pk.rstrip(os.sep) + os.sep):
                if best is None or len(p.path) > len(best.path):
                    best = p
        return best

    def find_by_name(self, name: str) -> Project | None:
        key = normalize_text(name)
        if not key:
            return None
        for p in self.projects():
            if key == normalize_text(p.name) or key in {normalize_text(a) for a in p.aliases}:
                return p
        return None


# ---------- 文本归一化（供注册表与分配器共用） ----------
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_NUM_RE = re.compile(r"[零一二两三四五六七八九十]+")
# 语音转写里常见的字母谐音（只收录不易误伤普通中文的写法）
_LETTER_HOMOPHONES = [
    ("艾克斯", "x"), ("埃克斯", "x"), ("爱克斯", "x"),
    ("艾姆", "m"), ("爱姆", "m"),
    ("提姆", "tm"),
    ("西", "c"),  # 仅在与数字/字母相邻时替换，见 normalize_text
]


def _cn_num_to_int(s: str) -> str:
    if not s:
        return s
    if "十" not in s:
        return "".join(str(_CN_DIGITS.get(ch, ch)) for ch in s)
    head, _, tail = s.partition("十")
    tens = _CN_DIGITS.get(head, 1) if head else 1
    ones = _CN_DIGITS.get(tail, 0) if tail else 0
    if len(head) > 1 or len(tail) > 1:
        return s
    return str(tens * 10 + ones)


def normalize_text(text: str, keep_spaces: bool = False) -> str:
    """小写、全角转半角、中文数字转阿拉伯数字、去分隔符，便于别名匹配（如「merge x 十一」→ mergex11）。

    keep_spaces=True 时把分隔符折叠成单个空格（用于带词边界的匹配）。"""
    s = str(text or "")
    s = "".join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in s)
    s = s.lower()
    for src, dst in _LETTER_HOMOPHONES[:-1]:
        s = s.replace(src, dst)
    s = re.sub(r"(?<=[a-z0-9])叉|叉(?=[0-9一二三四五六七八九十])", "x", s)
    s = re.sub(r"(?<=[a-z])西|西(?=[0-9])", "c", s)
    s = _CN_NUM_RE.sub(lambda m: _cn_num_to_int(m.group(0)) if _adjacent_ascii(s, m) else m.group(0), s)
    s = re.sub(r"[\s_\-·./\\]+", " " if keep_spaces else "", s)
    return s.strip()


def _adjacent_ascii(s: str, m: re.Match) -> bool:
    """中文数字只在紧贴字母时转换（「x十一」→x11），避免把「一下」「十分」之类普通中文改掉。"""
    before = s[m.start() - 1] if m.start() > 0 else ""
    if before == " " and m.start() > 1:
        before = s[m.start() - 2]
    return bool(before) and before.isascii() and before.isalnum()


def derive_short_aliases(projects: list[Project]) -> dict[str, list[str]]:
    """为每个项目派生「简称」（如 MergeX11 → x11、MergeCooking3 → cooking3），只保留全局唯一的。"""
    cand: dict[str, list[str]] = {}
    for p in projects:
        parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+", p.name)
        shorts: set[str] = set()
        if len(parts) >= 2:
            tail = "".join(parts[1:]).lower()
            shorts.add(tail)
            last_word_num = "".join(parts[-2:]).lower() if parts[-1].isdigit() else ""
            if last_word_num:
                shorts.add(last_word_num)
            initials = "".join(x[0] for x in parts if not x.isdigit()).lower() + ("".join(x for x in parts if x.isdigit()))
            shorts.add(initials)
        # 只保留「字母+数字」的简称（x11 / cooking3），纯英文单词（match / manager）太容易误伤
        cand[p.path] = [s for s in shorts if len(s) >= 3 and re.search(r"[a-z]", s) and re.search(r"\d", s)]
    owners: dict[str, set[str]] = {}
    for path, shorts in cand.items():
        for s in shorts:
            owners.setdefault(s, set()).add(path)
    # 与任意项目的正式名/别名冲突的简称也去掉
    taken = {normalize_text(p.name) for p in projects} | {normalize_text(a) for p in projects for a in p.aliases}
    out: dict[str, list[str]] = {}
    for path, shorts in cand.items():
        out[path] = [s for s in shorts if len(owners.get(s, ())) == 1 and s not in taken]
    return out
