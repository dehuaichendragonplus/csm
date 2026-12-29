"""dashboard 到独立 gateway 包的薄挂载适配器。

依赖方向严格单向：dashboard -> gateway；gateway 不反向依赖任何 CSM 或 dashboard 模块。
"""
from __future__ import annotations

import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ASSISTANT_ROOT = os.path.dirname(HERE)
if ASSISTANT_ROOT not in sys.path:
    sys.path.insert(0, ASSISTANT_ROOT)

from gateway import GatewayService  # noqa: E402
from gateway import media as gw_media  # noqa: E402
from gateway.transport import list_dws_groups  # noqa: E402
import platform_compat  # noqa: E402

_lock = threading.Lock()
_svc: GatewayService | None = None


def data_dir() -> str:
    env_dir = (os.environ.get("DINGTALK_GATEWAY_DATA") or "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    return os.path.join(platform_compat.default_data_dir(), "gateway")


def get_service() -> GatewayService:
    global _svc
    with _lock:
        if _svc is None:
            _svc = GatewayService(data_dir())
        return _svc


def start_if_enabled() -> None:
    svc = get_service()
    cfg = svc.get_config()
    if cfg.get("enabled") and cfg.get("group_id"):
        if cfg.get("sender_mode") == "dws_user" or cfg.get("webhook_url"):
            svc.start()


def bot_identity() -> tuple[str, str]:
    """(网关群的会话 id, 机器人名字)：需求研判靠它认出网关自己的播报"""
    cfg = get_service().get_config()
    return str(cfg.get("group_id") or ""), str(cfg.get("bot_name") or "")


def ack_message(e: dict) -> None:
    """其他群里派给我的需求：在原消息上贴「OK」"""
    get_service().ack_other_group(str(e.get("conversation_id") or ""), str(e.get("message_id") or ""))


def summary() -> dict:
    svc = get_service()
    cfg = svc.get_config()
    running = svc.is_running()
    jobs = svc.job_list()
    return {
        "running": running,
        "enabled": bool(cfg.get("enabled")),
        "group_name": cfg.get("group_name") or cfg.get("group_id") or "",
        "sender_mode": cfg.get("sender_mode") or "webhook",
        "running_tasks": sum(1 for j in jobs if j["status"] in ("running", "approval")),
        "jobs": jobs,
        "job_history": svc.job_history(),
    }


def status() -> dict:
    return get_service().status()


def save_config(patch: dict) -> dict:
    svc = get_service()
    pub = svc.update_config(patch, preserve_secrets=True)
    return {"ok": True, "config": pub, "running": svc.is_running()}


def toggle(enable: bool) -> dict:
    svc = get_service()
    if enable:
        svc.update_config({"enabled": True})
        ok, msg = svc.start()
        if not ok:
            svc.update_config({"enabled": False})
    else:
        svc.update_config({"enabled": False})
        ok, msg = svc.stop()
    return {"ok": ok, "msg": msg, "running": svc.is_running(), "status": svc.status()}


def groups() -> dict:
    svc = get_service()
    ok, items, err = list_dws_groups(svc.get_config().get("dws_bin", ""))
    return {"ok": ok, "groups": items, "msg": err}


def test_webhook() -> dict:
    res = get_service().send_test()
    return {"ok": res.ok, "sent_count": res.sent_count, "msg": res.error or "已发送测试消息到目标群"}


def send_message(title: str, markdown: str) -> dict:
    res = get_service().push(title or "Claude 通知", markdown or "")
    return {"ok": res.ok, "sent_count": res.sent_count, "msg": res.error or "已发送"}


def reset_session() -> dict:
    get_service().reset_session()
    return {"ok": True, "msg": "已清空当前默认对话会话"}


def stop_task(task_id: str) -> dict:
    ok = get_service().cancel_active(task_id)
    return {"ok": ok, "msg": "已发送中止信号" if ok else "未找到运行中的任务"}


def messages(limit: int = 120, cwd: str | None = None) -> dict:
    svc = get_service()
    return {
        "ok": True,
        "running": svc.is_running(),
        "listen_error": svc.status().get("listen_error") or "",
        "active_turn": svc.get_active_turn(),
        "active_turns": svc.active_turns(),
        "overview": svc.sessions_overview(),
        "pinned_project": svc.store.get_pinned(),
        "usage": svc.store.usage_summary(),
        "messages": svc.store.list_messages(limit, cwd=cwd or None, norm=svc.scope_cwd),
        "tasks": svc.store.list_tasks(20),
        "active_session": svc.store.get_active_session(),
        "approvals": svc.approvals_open(),
        "route_today": svc.route_stats(1).get("today") or {},
    }


def stats() -> dict:
    return {"ok": True, **get_service().route_stats(7)}


def decide_approval(rid: str, allow: bool) -> dict:
    return get_service().decide_approval(rid, allow)


def demand(text: str, source_mid: str) -> dict:
    return get_service().dispatch_demand(text, source_mid)


def set_close_loop(cb) -> None:
    """宿主（server.py）注入需求闭环回复通道：cb(来源消息 id, 回复内容) -> (ok, status, detail)。"""
    get_service().close_loop_cb = cb


def session_action(action: str, key: str) -> dict:
    return get_service().session_action(action, key)


def chat(
    text: str,
    sync_to_group: bool = True,
    quoted_tag: str = "",
    image_files: list | None = None,
    target_cwd: str = "",
) -> dict:
    return get_service().send_from_ui(
        text, sync_to_group=sync_to_group, quoted_tag=quoted_tag, image_files=image_files, target_cwd=target_cwd
    )


def upload_image(data_base64: str, filename: str = "") -> dict:
    svc = get_service()
    ok, name, err = gw_media.save_uploaded_image(svc.data_dir, data_base64=data_base64, filename=filename)
    if not ok:
        return {"ok": False, "msg": err}
    return {"ok": True, "file": name, "url": f"/api/gateway/media?file={name}"}


def job_detail(jid: str) -> dict:
    j = get_service().job_detail(jid)
    return {"ok": True, "job": j} if j else {"ok": False, "msg": "这条任务已不在记录里"}


def clear_messages() -> dict:
    get_service().store.clear_messages()
    get_service().clear_job_history()
    return {"ok": True, "msg": "已清空本地聊天记录"}


def get_media_file(filename: str = "", media_id: str = "", message_id: str = "", conversation_id: str = "") -> tuple[str | None, str, str]:
    """返回 (local_path, content_type, error)。支持已缓存文件名或按 media_id+message_id 实时补下。"""
    svc = get_service()
    if filename:
        fp, ctype = gw_media.resolve_cached_file(svc.data_dir, filename)
        if fp:
            return fp, ctype, ""
        return None, "", "图片不存在"
    if media_id:
        cached = gw_media.find_cached(svc.data_dir, media_id)
        if cached:
            fp, ctype = gw_media.resolve_cached_file(svc.data_dir, os.path.basename(cached))
            if fp:
                return fp, ctype, ""
        if message_id:
            ok, path_or_err = gw_media.download_image(
                svc.data_dir,
                media_id=media_id,
                message_id=message_id,
                conversation_id=conversation_id,
                dws_bin=svc.get_config().get("dws_bin", ""),
            )
            if ok:
                fp, ctype = gw_media.resolve_cached_file(svc.data_dir, os.path.basename(path_or_err))
                if fp:
                    return fp, ctype, ""
            return None, "", path_or_err
    return None, "", "缺少图片参数"
