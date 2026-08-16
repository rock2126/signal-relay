"""信号解析器基类 - 支持多种解析策略"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional

from ..collector.base import Message


class SignalType(Enum):
    """信号类型"""
    OPEN_LONG = "open_long"         # 开多
    OPEN_SHORT = "open_short"       # 开空
    CLOSE_LONG = "close_long"       # 平多
    CLOSE_SHORT = "close_short"     # 平空
    CLOSE_ALL = "close_all"         # 全平
    SET_STOP_LOSS = "set_stop_loss" # 设置止损
    SET_TAKE_PROFIT = "set_take_profit"  # 设置止盈
    CANCEL = "cancel"               # 取消（撤未触发的 pending / 关联最近 session）
    NONE = "none"


class ParseStrategy(Enum):
    """解析策略"""
    RULE = "rule"      # 规则/正则
    LLM = "llm"        # LLM 意图分析 + 规则提取参数


@dataclass
class TradingSignal:
    """交易信号"""
    signal_type: SignalType
    entry_price: Optional[float] = None
    target_price: Optional[float] = None
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None  # 止盈价
    amount: Optional[float] = None
    raw_message: str = ""
    timestamp: Optional[datetime] = None
    confidence: float = 1.0
    reason: str = ""
    # 入场价区间（开仓信号可用，hi >= lo）；仅给出单价时两者相等或 None
    entry_low: Optional[float] = None
    entry_high: Optional[float] = None
    # 止盈/止损原始区间（extract 出区间时保留，最终 take_profit/stop_loss 用区间中点）
    tp_low: Optional[float] = None
    tp_high: Optional[float] = None
    sl_low: Optional[float] = None
    sl_high: Optional[float] = None
    # 关联上游消息，用于 TradeSession 绑定与编辑/取消定位
    message_id: str = ""
    reply_to_message_id: str = ""
    # 编辑事件标记
    is_edit: bool = False
    # 修改类消息中的显式方向提示（regex 提取「多单/空单」等），供 Session.resolve direction_hint
    direction_hint: str = ""
    # 信号标签（如「额外信号」「包赔信号」），供 Session.resolve 按关键词匹配
    tag_hint: str = ""
    # 减仓比例（0.0-1.0），0=全平，0.5=减50%
    close_ratio: float = 0.0
    # 目标持仓 ticket（session 绑定后填入，用于部分平仓）
    target_ticket: str = ""

    @property
    def is_open_signal(self) -> bool:
        return self.signal_type in (SignalType.OPEN_LONG, SignalType.OPEN_SHORT)

    @property
    def is_close_signal(self) -> bool:
        return self.signal_type in (SignalType.CLOSE_LONG, SignalType.CLOSE_SHORT, SignalType.CLOSE_ALL)

    @property
    def is_valid(self) -> bool:
        return self.signal_type != SignalType.NONE

    @property
    def is_modification_signal(self) -> bool:
        """是否为修改信号（止损/止盈）"""
        return self.signal_type in (SignalType.SET_STOP_LOSS, SignalType.SET_TAKE_PROFIT)

    @property
    def is_cancel_signal(self) -> bool:
        return self.signal_type == SignalType.CANCEL

    @property
    def has_entry_range(self) -> bool:
        """是否提供了入场区间（lo 严格小于 hi）"""
        return (
            self.entry_low is not None
            and self.entry_high is not None
            and self.entry_high > self.entry_low
        )

    @property
    def direction(self) -> str:
        if self.signal_type in (SignalType.OPEN_LONG, SignalType.CLOSE_LONG):
            return "long"
        elif self.signal_type in (SignalType.OPEN_SHORT, SignalType.CLOSE_SHORT):
            return "short"
        return ""


class BaseSignalParser(ABC):
    """信号解析器基类"""

    @classmethod
    def from_config(cls, config: dict) -> "BaseSignalParser":
        """从配置字典构建解析器实例"""
        return cls(**config)

    @property
    @abstractmethod
    def strategy(self) -> ParseStrategy:
        """返回解析策略"""
        pass

    @abstractmethod
    async def parse(self, message: str, timestamp: Optional[datetime] = None, **kwargs) -> TradingSignal:
        """解析消息

        Args:
            message: 原始消息文本
            timestamp: 消息时间

        Returns:
            TradingSignal对象
        """
        pass


class ParserRegistry:
    """解析器注册表"""

    _parsers: dict[ParseStrategy, type] = {}

    @classmethod
    def register(cls, strategy: ParseStrategy):
        def decorator(parser_class: type):
            cls._parsers[strategy] = parser_class
            return parser_class
        return decorator

    @classmethod
    def get_parser_class(cls, strategy: ParseStrategy) -> Optional[type]:
        return cls._parsers.get(strategy)

    @classmethod
    def list_strategies(cls) -> list[ParseStrategy]:
        return list(cls._parsers.keys())