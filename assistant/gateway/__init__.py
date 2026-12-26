"""独立解耦的钉钉 Claude Agent 双向网关（纯 Python 标准库）。

不依赖 CSM、Electron、Node 或 assistant/dashboard 任何模块；
既可被宿主挂载，也可整目录拷出通过 `python3 -m gateway --data <dir>` 独立运行。
"""
from .config import DEFAULT_CONFIG, load_config, merge_config_patch, public_config, save_config
from .service import GatewayService
from .store import GatewayStore
from .transport import (
    DwsGroupPollInbound,
    DwsUserOutbound,
    GatewayMessage,
    InboundTransport,
    OutboundResult,
    OutboundTransport,
    StreamBotTransport,
    WebhookOutbound,
)

__all__ = [
    "DEFAULT_CONFIG",
    "GatewayMessage",
    "GatewayService",
    "GatewayStore",
    "InboundTransport",
    "OutboundResult",
    "OutboundTransport",
    "DwsGroupPollInbound",
    "WebhookOutbound",
    "DwsUserOutbound",
    "StreamBotTransport",
    "load_config",
    "save_config",
    "merge_config_patch",
    "public_config",
]
