"""消息收集器基类 - 支持多种消息源"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from enum import Enum


class MessageSourceType(Enum):
    """消息源类型"""
    TELEGRAM = "telegram"
    LARK = "lark"
    DISCORD = "discord"
    WECHAT = "wechat"


@dataclass
class Message:
    """统一消息结构"""
    message_id: str
    source_type: MessageSourceType
    chat_id: str
    sender_id: str
    sender_name: str
    content: str
    timestamp: datetime
    source_name: str = ""  # 群/频道名称，用于看板区分多个同类型源
    collector_name: str = ""  # matches collector.name from config, for _step_select_executor lookup
    # 可选：用于 TradeSession 绑定 / 编辑事件
    reply_to_message_id: str = ""
    is_edit: bool = False

    def __repr__(self) -> str:
        return f"Message({self.source_type.value}, {self.sender_name}: {self.content[:30]}...)"


class BaseCollector(ABC):
    """消息收集器基类

    所有消息源都需要实现这个接口
    """

    # Stats for Gateway dashboard, updated by agent poll loop
    _last_message_at: Optional[str] = None  # ISO format timestamp
    _messages_today: int = 0
    _messages_date: str = ""  # YYYY-MM-DD for day-reset

    @classmethod
    def from_config(cls, config: dict) -> "BaseCollector":
        """从配置字典构建收集器实例"""
        return cls(**config)

    @property
    @abstractmethod
    def source_type(self) -> MessageSourceType:
        """返回消息源类型"""
        pass

    @property
    @abstractmethod
    def source_name(self) -> str:
        """返回消息源名称（用于日志）"""
        pass

    @abstractmethod
    async def start(self) -> None:
        """启动收集器"""
        pass

    @abstractmethod
    async def stop(self) -> None:
        """停止收集器"""
        pass

    @abstractmethod
    async def poll_messages(self) -> list[Message]:
        """轮询获取新消息

        Returns:
            Message列表，如果没有新消息返回空列表
        """
        pass

    @abstractmethod
    def is_running(self) -> bool:
        """检查收集器是否在运行"""
        pass


class CollectorRegistry:
    """收集器注册表

    用于管理和查找收集器
    """

    _collectors: dict[MessageSourceType, type] = {}

    @classmethod
    def register(cls, source_type: MessageSourceType):
        """注册收集器类"""
        def decorator(collector_class: type):
            cls._collectors[source_type] = collector_class
            return collector_class
        return decorator

    @classmethod
    def get_collector_class(cls, source_type: MessageSourceType) -> Optional[type]:
        """获取收集器类"""
        return cls._collectors.get(source_type)

    @classmethod
    def list_sources(cls) -> list[MessageSourceType]:
        """列出所有已注册的消息源"""
        return list(cls._collectors.keys())