"""消息收集模块"""

from .base import BaseCollector, Message, MessageSourceType, CollectorRegistry
from .telegram import TelegramCollector, TelegramWebhookCollector
from .lark import LarkCollector, LarkWebhookHandler

__all__ = [
    # 基类
    "BaseCollector",
    "Message",
    "MessageSourceType",
    "CollectorRegistry",
    # Telegram
    "TelegramCollector",
    "TelegramWebhookCollector",
    # Lark/飞书
    "LarkCollector",
    "LarkWebhookHandler",
]