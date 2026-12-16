"""消息渠道包：Telegram / 未来渠道（Slack、Discord、webhook、邮件…）。

对外入口：
- build_channels(container, config_dir) -> ChannelManager：按配置装配全部已启用渠道。
- TelegramControl：WebUI 配置/生命周期控制面（telegram-webui-channel change），
  生产路径经 control.start()/stop() 装配与停止（main.py）；
  build_channels 保留为兼容入口（测试/脚本用，store 层不参与）。
"""

from __future__ import annotations

import logging

from backend.app.channel.base import Channel, ChannelManager, InteractiveChannel
from backend.app.channel.control import TelegramControl, TelegramControlError
from backend.app.service import ServiceContainer

logger = logging.getLogger(__name__)

__all__ = [
    "Channel",
    "ChannelManager",
    "InteractiveChannel",
    "TelegramControl",
    "TelegramControlError",
    "build_channels",
]


def build_channels(container: ServiceContainer, config_dir: str | None = None) -> ChannelManager:
    """按配置装配渠道管理器。未配置任何渠道时 manager 无渠道（start 为无操作）。

    启用条件：token 存在即可（chat_ids 为空时渠道以发现模式运行——轮询
    pending chat 但不执行任何命令，支撑 WebUI 的 chat_id 自动发现流程）。
    WebUI 热配置请改用 TelegramControl（控制面重启保留事件扇出）。
    """
    manager = ChannelManager(container.hub)

    # Telegram：token 齐备即启用（三层解析：env > secrets store > 旧文件）
    from backend.app.channel.telegram import resolve_telegram_config

    token, chat_ids, source = resolve_telegram_config(config_dir)
    if token:
        from backend.app.channel.telegram import TelegramChannel

        manager.register(TelegramChannel(container, token, chat_ids, config_source=source))
    else:
        logger.info("telegram channel disabled (token 未配置)")

    # 未来渠道在此按同样模式注册：
    # if slack_token := os.environ.get("SLACK_BOT_TOKEN"):
    #     manager.register(SlackChannel(container, slack_token, ...))

    return manager
