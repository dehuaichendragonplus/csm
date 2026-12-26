"""独立命令行入口：python3 -m gateway --data <dir> [--init]"""
from __future__ import annotations

import argparse
import signal
import sys
import time

from . import compat
from . import config as cfg_mod
from .service import GatewayService


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="独立运行的钉钉 ↔ Claude Agent 双向网关")
    parser.add_argument("--data", default="", help="数据目录（默认读取 DINGTALK_GATEWAY_DATA 或 ~/.dingtalk-claude-gateway）")
    parser.add_argument("--init", action="store_true", help="初始化默认 config.json 后退出")
    parser.add_argument("--test-send", action="store_true", help="发送一条测试消息验证出站通道")
    args = parser.parse_args(argv)

    data_dir = args.data.strip() or compat.default_gateway_data_dir()
    cfg_file = cfg_mod.config_path(data_dir)

    if args.init:
        cfg = cfg_mod.save_config(data_dir, cfg_mod.load_config(data_dir))
        print(f"已初始化配置文件：{cfg_file}")
        print("请填写 group_id 与 webhook_url（或将 sender_mode 设为 dws_user）后重新启动。")
        return 0 if cfg else 1

    svc = GatewayService(data_dir)
    if args.test_send:
        res = svc.send_test()
        print("测试消息发送成功" if res.ok else f"测试消息发送失败：{res.error}")
        return 0 if res.ok else 1

    ok, msg = svc.start()
    if not ok:
        print(f"启动失败：{msg}", file=sys.stderr)
        return 1
    print(f"[gateway] 已启动，数据目录：{data_dir}", flush=True)

    stopping = False

    def _on_sig(signum, frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            print("[gateway] 正在停止…", flush=True)
            svc.stop()

    signal.signal(signal.SIGTERM, _on_sig)
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, _on_sig)

    while not stopping and svc.is_running():
        time.sleep(1.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
