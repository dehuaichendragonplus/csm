"""一件事只由一方做：网关和监控会话（triage.py）共用同一份任务登记 triage_tasks.json。

- 监控会话派出的任务：status open / queued / closed。
- 网关自己在做的：同样的行，多 owner="gateway"、iid（网关实例）、cwd；做完、失败、被停都关掉。
- 网关让给监控会话的消息：status handoff，watch 输出后变成 handed；迟迟没人领就由网关收回。

「看有没有人在做」和「占位」必须在同一把文件锁里完成。网关崩溃时来不及关占位，所以占位有没有效不看进程号，
看实例锁：锁由进程一直拿着，不管怎么退出系统都会放开。监控会话在不在听也是同样的判断，再加一个心跳防卡死。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, Iterator

from . import compat

LIVE = ("open", "queued")
GATEWAY = "gateway"
LOCK_WAIT_SEC = 10
STUCK_SEC = 300  # 监听进程还在但这么久没转一圈：当它不在听
GAP_SEC = 90  # 监听会定时重挂，刚断开的这一会儿仍算在听；真断了，没领走的消息会被网关收回
HANDOFF_SEC = 120  # 转交后这么久没被领走、监听又不在：网关收回自己做
KEEP_SEC = 7 * 86400

PROGRESS_RE = re.compile(r"^\s*(?:@\S+\s+)?(?:\[[^\]\n]{1,20}\]\s*)?📌\s*\*{0,2}(?!\s*(?:已固定|当前固定|当前未固定))\S")
APPROVAL_ID_RE = re.compile(r"(?<![0-9a-z-])ap-[0-9a-f]{6}(?![0-9a-z])", re.I)


def is_progress(text: str) -> bool:
    """监控会话用 progress.py 推到网关群的进度（📌 **标题**），不是网关自己的回复。"""
    return bool(PROGRESS_RE.match(text or ""))


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


READONLY = "readonly"  # 只查不改的任务，和谁都不冲突


def conflicts(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """同一个项目的修改任务要排队，免得抢 Unity 编辑器；有一个只查不改就不冲突。"""
    return a["project"] == b["project"] and READONLY not in (a.get("place"), b.get("place"))


class Tasks:
    def __init__(self, path: str):
        self.path = path
        self.dir = os.path.dirname(os.path.abspath(path))
        self._watch: Any = None

    # ---------- 读写 ----------
    def all(self) -> list[dict[str, Any]]:
        rows = compat.read_json(self.path, [])
        return rows if isinstance(rows, list) else []

    def open(self, project: str = "") -> list[dict[str, Any]]:
        return [x for x in self.all() if self._live(x) and (not project or x.get("project") == project)]

    def _live(self, x: dict[str, Any]) -> bool:
        return x.get("status") in LIVE and (x.get("owner") != GATEWAY or self.instance_alive(x.get("iid") or ""))

    @contextmanager
    def _mutex(self) -> Iterator[None]:
        os.makedirs(self.dir, exist_ok=True)
        end = time.monotonic() + LOCK_WAIT_SEC
        while (lock := compat.try_lock(self.path + ".lock")) is None:
            if time.monotonic() > end:
                raise TimeoutError("任务登记一直被占用，稍后再试")
            time.sleep(0.02)
        try:
            yield
        finally:
            lock.close()

    @contextmanager
    def locked(self) -> Iterator[list[dict[str, Any]]]:
        """拿着文件锁读改写，正常结束才落盘。不能嵌套。"""
        with self._mutex():
            rows = self.all()
            before = json.dumps(rows, ensure_ascii=False)
            for x in rows:
                if x.get("status") in LIVE and not self._live(x):
                    x.update(status="closed", closed=_now(), result="crashed")
            yield rows
            rows[:] = [x for x in rows if not x.get("ts") or x.get("status") in LIVE or time.time() - x["ts"] < KEEP_SEC]
            if json.dumps(rows, ensure_ascii=False) != before:
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(rows, f, ensure_ascii=False, indent=1)
                os.replace(tmp, self.path)

    # ---------- 监控会话登记任务 ----------
    def add(self, refs: list[str], project: str, session: str = "", title: str = "", place: str = "") -> dict[str, Any]:
        """登记任务。同一个项目的修改同时只做一个（共用 Unity 编辑器）：已有在做的就排队，轮到时用同一个 ref 再登记一次。
        place：只查不改写 READONLY，不用排队；要改东西的不写。
        同一个会话再登记别的来源 = 并进它正在做的任务，排着队的也能这样并过去。网关已经在做的来源返回 taken，不登记。"""
        with self.locked() as rows:
            live = [x for x in rows if x.get("status") in LIVE]
            theirs = next((x for x in live if x.get("owner") == GATEWAY and set(refs) & set(x["refs"])), None)
            if theirs:
                return {**theirs, "status": "taken"}
            ours = [x for x in live if x.get("owner") != GATEWAY]
            row = next((x for x in ours if set(refs) & set(x["refs"])), None) or next((x for x in ours if session and x.get("session") == session), None)
            host = next((x for x in ours if session and x.get("session") == session and x["status"] == "open" and x["project"] == project), None)
            if host is not None and row is not host and row is not None and row["status"] == "queued":  # 排队的并给在做的会话
                rows.remove(row)
                refs = list(dict.fromkeys(row["refs"] + refs))
                host.setdefault("merged", []).append({"refs": refs, "title": title or row["title"]})
                row = host
            if row is None:
                row = {"refs": [], "project": project, "session": "", "title": title, "status": "queued", "at": _now()}
                rows.append(row)
            if place and row["status"] == "queued":  # 开工后不能改
                row["place"] = place
            row["refs"] = list(dict.fromkeys(row["refs"] + refs))
            row["done"] = [x for x in row.get("done", []) if x not in refs]  # 做完的又登记一次 = 返工
            if row["status"] == "queued" and not any(x["status"] == "open" and conflicts(x, row) for x in live):
                row["status"] = "open"
            if row["status"] == "open" and session:
                row["session"] = session
            return row

    def ready(self, project: str) -> list[dict[str, Any]]:
        """排着队、已经轮到的任务；修改任务只给最早的一个。"""
        out: list[dict[str, Any]] = []
        rows = self.open(project)
        for x in rows:
            if x["status"] == "queued" and not any(conflicts(x, y) for y in out + [y for y in rows if y["status"] == "open"]):
                out.append(x)
        return out

    def close(self, ref: str) -> list[dict[str, Any]]:
        """一个任务常并了好几张单：关一个来源只算它做完，全部做完才关任务。给会话 ID 是关它原来那件；
        后来并进去的要按来源逐件关，免得没做完的跟着一起消失。返回真正关掉的任务。网关的占位只有网关自己能关。"""
        with self.locked() as rows:
            hit = [x for x in rows if x.get("status") in LIVE and x.get("owner") != GATEWAY and (ref in x["refs"] or ref == x.get("session"))]
            for x in hit:
                later = {r for m in x.get("merged", []) for r in m["refs"]}
                x["done"] = list(dict.fromkeys(x.get("done", []) + ([ref] if ref in x["refs"] else [r for r in x["refs"] if r not in later])))
            hit = [x for x in hit if not set(x["refs"]) - set(x["done"])]
            for x in hit:
                x.update(status="closed", closed=_now())
            return hit

    # ---------- 监控会话在不在听 ----------
    def beat(self) -> None:
        """watch 每转一圈调一次。"""
        if self._watch is None:
            self._watch = compat.try_lock(os.path.join(self.dir, "triage_watch.lock"))
        compat.atomic_write_json(os.path.join(self.dir, "triage_watch.json"), {"at": time.time(), "pid": os.getpid()})

    def listening(self) -> bool:
        st = compat.read_json(os.path.join(self.dir, "triage_watch.json"), {})
        age = time.time() - float((st or {}).get("at") or 0)
        return age < GAP_SEC or (age < STUCK_SEC and self._held(os.path.join(self.dir, "triage_watch.lock")))

    @staticmethod
    def _held(path: str) -> bool:
        if not os.path.exists(path):
            return False
        f = compat.try_lock(path)
        if f is None:
            return True
        f.close()
        return False

    def collect(self, emit: Callable[[str, dict[str, Any], dict[str, Any] | None], None], gateway_off: bool = False) -> None:
        """watch 领走转交过来的消息；网关做完、而监控会话有同项目任务在排队时也说一声；网关被关掉时没做完的也归监控会话。
        输出成功才算领走。"""
        with self.locked() as rows:
            for i, x in enumerate(list(rows)):
                if x.get("status") == "handoff":
                    emit("handoff", x, None)
                    x["status"] = "handed"
                elif x.get("owner") == GATEWAY and x.get("status") == "closed" and not x.get("told"):
                    same = [y for y in rows if y.get("project") == x["project"] and y.get("status") in LIVE and y.get("place") != READONLY]
                    nxt = same[0] if x["project"] and same and all(y["status"] == "queued" for y in same) else None
                    again = not x["refs"] or any(x["refs"][0] in y["refs"] for y in rows[i + 1:])  # 已经续接上，或被别人接走
                    if x.get("result") in ("shutdown", "crashed") and not again and time.time() - x["ts"] < 6 * 3600:
                        if not gateway_off:
                            continue  # 多半是在重启，起来后会自己续接
                        emit("stopped", x, nxt)
                        rows.append(self._taken(x["refs"], x["title"], x["project"]))
                    elif nxt:
                        emit("done", x, nxt)
                    x["told"] = True

    @staticmethod
    def _taken(refs: list[str], title: str, project: str = "") -> dict[str, Any]:
        return {"refs": refs, "project": project, "session": "", "title": title, "status": "handed", "at": _now(), "ts": time.time(), "whole": True}

    def take_over(self, mid: str, text: str) -> bool:
        """网关关着，这条整条归监控会话。记下来，网关以后再打开、补读到它时不会又做一遍。网关已经登记过的返回 False。"""
        with self.locked() as rows:
            if any(mid in x["refs"] and (x.get("owner") == GATEWAY or x.get("status") in ("handoff", "handed")) for x in rows):
                return False
            rows.append(self._taken([mid], " ".join(text.split())[:80]))
            return True

    def taken_over(self, mid: str) -> bool:
        return bool(mid) and any(x.get("whole") and mid in x["refs"] for x in self.all())

    # ---------- 贴「OK」 ----------
    def _acks(self, change: Callable[[list[str]], bool]) -> bool:
        path = os.path.join(self.dir, "acks.json")
        with self._mutex():
            ids = compat.read_json(path, [])
            ids = ids if isinstance(ids, list) else []
            if not change(ids):
                return False
            compat.atomic_write_json(path, ids[-2000:])
            return True

    def ack(self, mid: str, react: Callable[[], tuple[bool, str]], *, retry_after: float = 2, attempts: int = 2) -> str:
        """在消息上贴表情，网关、需求研判、watch 共用，一条只贴一次。每次重试的间隔是上次的 3 倍。返回失败原因，成功或已贴过为空串。"""
        try:
            if not self._acks(lambda ids: mid not in ids and not ids.append(mid)):
                return ""
        except (OSError, TimeoutError):
            pass  # 记不下来也照常贴，最多重复一次
        err = ""
        for attempt in range(attempts):
            if attempt:
                time.sleep(retry_after * 3 ** (attempt - 1))
            try:
                ok, err = react()
            except Exception as ex:
                ok, err = False, str(ex)
            if ok:
                return ""
        try:
            self._acks(lambda ids: mid in ids and not ids.remove(mid))
        except (OSError, TimeoutError):
            pass
        return err or "贴表情失败"

    def records(self, mid: str) -> list[dict[str, Any]]:
        """网关对这条消息的处理结论（在做、做完了、转交了），新的在前；一条说了几个项目就有几行。"""
        return [x for x in reversed(self.all()) if mid in x.get("refs", []) and (x.get("owner") == GATEWAY or x.get("status") in ("handoff", "handed"))]

    # ---------- 网关占位 ----------
    def _instance_path(self, iid: str) -> str:
        return os.path.join(self.dir, "claims", f"{iid}.lock")

    def join(self) -> tuple[str, Any]:
        """登记一个网关实例，返回 (实例号, 要一直拿着的锁)。"""
        iid = secrets.token_hex(4)
        os.makedirs(os.path.join(self.dir, "claims"), exist_ok=True)
        return iid, compat.try_lock(self._instance_path(iid))

    def instance_alive(self, iid: str) -> bool:
        path = self._instance_path(iid)
        if self._held(path):
            return True
        try:
            os.remove(path)
        except OSError:
            pass
        return False

    def gateway_alive(self) -> bool:
        """有没有会登记占位的网关在运行（旧版网关不登记）。"""
        try:
            names = os.listdir(os.path.join(self.dir, "claims"))
        except OSError:
            return False
        return any(self.instance_alive(n[:-5]) for n in names if n.endswith(".lock"))

    def claim(self, iid: str, project: str, cwd: str, refs: list[str], text: str, *, force: bool = False, **extra: Any) -> str:
        """网关要开工前调用，判断和占位在同一把锁里。返回：
        mine 占到了；monitor 转给监控会话；again 已经转过；other 另一个网关实例在做这条。
        force：用户在控制台指定了会话、或后台任务自动继续，不让出，只登记。"""
        with self.locked() as rows:
            live = [x for x in rows if x.get("status") in LIVE]
            if refs and any(x.get("whole") and refs[0] in x["refs"] for x in rows):
                return "again"
            if any(x.get("owner") == GATEWAY and x.get("iid") != iid and refs and refs[0] in x["refs"] for x in live):
                return "other"
            row = next((x for x in live if x.get("owner") == GATEWAY and x.get("iid") == iid and x.get("cwd") == cwd), None)
            if row is None and not force and project and self.listening() and any(x.get("owner") != GATEWAY and x.get("project") == project for x in live):
                return self._handoff(rows, project, cwd, refs, text, extra)
            if row is None:
                row = {"refs": [], "project": project, "session": "", "title": " ".join(text.split())[:80], "status": "open", "at": _now(),
                       "ts": time.time(), "text": text[:6000], "owner": GATEWAY, "iid": iid, "cwd": cwd}
                rows.append(row)
            row["refs"] = list(dict.fromkeys(row["refs"] + refs))
            return "mine"

    def release(self, iid: str, cwd: str, result: str) -> None:
        with self.locked() as rows:
            for x in rows:
                if x.get("status") in LIVE and x.get("owner") == GATEWAY and x.get("iid") == iid and x.get("cwd") == cwd:
                    x.update(status="closed", closed=_now(), result=result)

    @staticmethod
    def _handoff(rows: list[dict[str, Any]], project: str, cwd: str, refs: list[str], text: str, extra: dict[str, Any]) -> str:
        if any(x.get("status") in ("handoff", "handed") and refs and refs[0] in x["refs"] and x.get("project") == project for x in rows):
            return "again"
        rows.append({"refs": refs, "project": project, "session": "", "title": " ".join(text.split())[:80], "status": "handoff", "at": _now(),
                     "ts": time.time(), "cwd": cwd, "text": text[:6000], **extra})
        return "monitor"

    def handoff(self, project: str, refs: list[str], text: str, **extra: Any) -> str:
        """不看项目忙不忙，直接归监控会话（引用它推的进度来回复）。它不在听时返回空串。"""
        with self.locked() as rows:
            return self._handoff(rows, project, "", refs, text, extra) if self.listening() else ""

    def take_back(self) -> list[dict[str, Any]]:
        """转交后没人领、监控会话也不在听了：收回来由网关做。"""
        late = lambda x: x.get("status") == "handoff" and time.time() - (x.get("ts") or 0) > HANDOFF_SEC  # noqa: E731
        if not any(late(x) for x in self.all()) or self.listening():
            return []
        out = []
        with self.locked() as rows:
            for x in rows:
                if late(x):
                    x.update(status="closed", closed=_now(), result="taken_back")
                    out.append(dict(x))
        return out


class ClaimsMixin:
    """网关这一侧。占位跟着「这个目录还有没有活」走：正在启动、会话在途、有排队，三样都没有就关掉。"""

    def _claims_init(self) -> None:
        # 只有放在助手数据目录下的 gateway/ 才和 triage.py 共用；单独运行时自己记自己的
        home = os.path.dirname(self.data_dir) if os.path.basename(self.data_dir) == "gateway" else self.data_dir
        self.tasks = Tasks(os.path.join(home, "triage_tasks.json"))
        self._claim_lock = threading.RLock()  # 先拿它再拿 _live_lock，不能反过来
        self._claimed: set[str] = set()
        self._starting: Counter[str] = Counter()
        self._claim_result: dict[str, str] = {}
        self._iid, self._iid_lock = "", None

    def _claims_join(self) -> None:
        with self._claim_lock:
            if self._iid_lock is None:
                self._iid, self._iid_lock = self.tasks.join()

    def _claim_begin(self, project: Any, cwd: str, msg: Any, text: str, *, refs: list[str] | None = None,
                     meta: dict[str, Any] | None = None, cfg: dict[str, Any] | None = None, force: bool = False) -> bool:
        """占到返回 True，之后必须配一次 _claim_end。让给别人返回 False。登记出问题时照常做：宁可登记缺一条，不能没人接。"""
        refs = refs if refs is not None else self._claim_refs(msg)
        name = project.name if project else ""
        with self._claim_lock:
            try:
                self._claims_join()
                got = self.tasks.claim(self._iid, name, cwd, refs, text, force=force, meta=meta or {}, quote=(msg.quoted_text or "")[:1500])
            except Exception as ex:
                self.store.append_history("claim_error", error=str(ex)[:200])
                got = "mine"
            if got == "mine":
                self._claimed.add(cwd)
                self._starting[cwd] += 1
                return True
        self.store.append_history("claim_yield", project=name, to=got, preview=text[:60])
        if got == "monitor":
            self.push("已转给正在做的会话", f"↪️ 【{name}】已有任务在做，已转给正在做的会话，不另开。", reply_to=self._reply_to_of(msg, cfg or self.get_config()))
        return False

    @staticmethod
    def _claim_refs(msg: Any, *more: Any) -> list[str]:
        ids = [str(x) for x in (msg.message_id, *more) if x]
        return list(dict.fromkeys(x for x in ids if not x.startswith("sys-")))

    def _claim_end(self, cwd: str) -> None:
        with self._claim_lock:
            self._starting[cwd] = max(0, self._starting[cwd] - 1)
            self._claim_settle(cwd)

    def _claim_settle(self, cwd: str) -> None:
        with self._claim_lock:
            if cwd not in self._claimed or self._starting[cwd] or self._queues.get(cwd):
                return
            with self._live_lock:
                slot = self._slots.get(cwd)
                if slot is not None and slot.in_flight > 0:
                    return
            try:
                self.tasks.release(self._iid, cwd, "shutdown" if self._stopping else self._claim_result.get(cwd) or "failed")
            except Exception as ex:  # 留在 _claimed 里，后台循环会再试
                self.store.append_history("claim_error", error=str(ex)[:200])
                return
            self._claimed.discard(cwd)
            self._claim_result.pop(cwd, None)

    def _claims_tick(self) -> None:
        for cwd in list(self._claimed):
            self._claim_settle(cwd)
        for x in self.tasks.take_back():
            self._take_back(x)

    def _take_back(self, x: dict[str, Any]) -> None:
        cfg, msg = self.get_config(), self._group_msg((x.get("refs") or [""])[0])
        msg.quoted_text = x.get("quote") or ""
        self.push("改由网关处理", f"↩️ 监控会话没在监听，这条改由网关处理：\n> {x.get('title')}")
        if not x.get("cwd") and cfg.get("smart_routing", True) and self.registry.projects():
            self._enqueue_route(("msg", x["text"], msg, cfg, None))
            return
        self._launch_turn({"cwd": x.get("cwd") or "", "project": self.registry.find_by_path(x["cwd"]) if x.get("cwd") else None,
                           "note": "监控会话没接，网关收回", "text": x["text"], "meta": {**(x.get("meta") or {}), "refs": x.get("refs") or []}}, msg, cfg, x["text"])

    def _claims_shutdown(self) -> None:
        """网关停下：没做完的下次启动会续接并重新占位，这期间不占着。"""
        with self._claim_lock:
            for cwd in list(self._claimed):
                try:
                    self.tasks.release(self._iid, cwd, "shutdown")
                except Exception as ex:
                    self.store.append_history("claim_error", error=str(ex)[:200])
            self._claimed.clear()
            if self._iid_lock is not None:
                self._iid_lock.close()
                self.tasks.instance_alive(self._iid)  # 顺手删掉锁文件
                self._iid, self._iid_lock = "", None

    def _handle_progress_quote(self, text: str, msg: Any, cfg: dict[str, Any]) -> bool:
        """引用监控会话推的进度来回复：归监控会话。它不在听就照常分诊。"""
        if not is_progress(msg.quoted_text) or APPROVAL_ID_RE.search(text or ""):
            return False
        hits = {h[0].name for h in self.assigner.rule_hits(text)} or {h[0].name for h in self.assigner.rule_hits(msg.quoted_text)}
        try:
            got = self.tasks.handoff(hits.pop() if len(hits) == 1 else "", self._claim_refs(msg), text, quote=msg.quoted_text[:1500])
        except Exception as ex:
            self.store.append_history("claim_error", error=str(ex)[:200])
            return False
        if got == "monitor":
            self.push("已转给监控会话", "↪️ 这条在回复进度，已转给监控会话。", reply_to=self._reply_to_of(msg, cfg))
        return bool(got)
