"""规则信号解析器 - 使用正则表达式"""

import re
from datetime import datetime
from typing import Optional

from loguru import logger

from .base import BaseSignalParser, TradingSignal, SignalType, ParseStrategy, ParserRegistry


@ParserRegistry.register(ParseStrategy.RULE)
class RuleSignalParser(BaseSignalParser):
    """规则信号解析器

    使用预定义的正则表达式匹配信号
    """

    # 开多规则
    DEFAULT_OPEN_LONG_RULES = [
        r"现在多.*?(\d+\.?\d*)",      # 现在多 4500 / 现在多黄金 4500
        r"做多.*?(\d+\.?\d*)",        # 做多 4500 / 做多黄金 4500
        r"开多.*?(\d+\.?\d*)",        # 开多 4500 / 开多黄金 4500
        r"买入.*?(\d+\.?\d*)?",       # 买入 / 买入 4500 / 买入黄金 4500
        r"long.*?(\d+\.?\d*)?",       # long / long 4500 / long gold 4500
    ]

    # 开空规则
    DEFAULT_OPEN_SHORT_RULES = [
        r"现在空.*?(\d+\.?\d*)",      # 现在空 4500 / 现在空黄金 4500
        r"做空.*?(\d+\.?\d*)",        # 做空 4500 / 做空黄金 4500
        r"开空.*?(\d+\.?\d*)",        # 开空 4500 / 开空黄金 4500
        r"卖出.*?(\d+\.?\d*)?",       # 卖出 / 卖出 4500 / 卖出黄金 4500
        r"short.*?(\d+\.?\d*)?",      # short / short 4500 / short gold 4500
    ]

    # 平仓规则（带价格范围）
    DEFAULT_CLOSE_RULES = [
        r"现在关仓\s*(\d+\.?\d*)\s*[-~]\s*(\d+\.?\d*)",  # 现在关仓 4500-4505
        r"关仓\s*(\d+\.?\d*)\s*[-~]\s*(\d+\.?\d*)",      # 关仓 4500-4505
        r"平仓\s*(\d+\.?\d*)\s*[-~]\s*(\d+\.?\d*)",      # 平仓 4500-4505
    ]

    # 全平规则（无价格）
    DEFAULT_CLOSE_ALL_RULES = [
        r"现在关仓",          # 现在关仓
        r"关仓",              # 关仓
        r"平仓",              # 平仓
        r"结束",              # 结束
        r"全部平仓",          # 全部平仓
        r"一键平仓",          # 一键平仓
        r"清仓",              # 清仓
        r"close\s*all",       # close all
    ]

    # 止损规则
    DEFAULT_STOP_LOSS_RULES = [
        r"止损\s*(\d+\.?\d*)",                           # 止损 4652
        r"止损价\s*(\d+\.?\d*)",                         # 止损价 4652
        r"止损调到\s*(\d+\.?\d*)",                       # 止损调到 4795
        r"止损改为\s*(\d+\.?\d*)",                       # 止损改为 4795
        r"止损改到\s*(\d+\.?\d*)",                       # 止损改到 4675
        r"[放设设置]\s*一个?\s*(\d+\.?\d*)\s*的止损",   # 放一个4796的止损、设一个4796的止损
        r"把止损[调改]到\s*(\d+\.?\d*)",                 # 把止损调到 4795
        r"sl\s*(\d+\.?\d*)",                             # sl 4652
    ]

    # 止盈规则
    DEFAULT_TAKE_PROFIT_RULES = [
        r"止盈\s*(\d+\.?\d*)",                           # 止盈 4652
        r"止盈价\s*(\d+\.?\d*)",                         # 止盈价 4652
        r"止盈调到\s*(\d+\.?\d*)",                       # 止盈调到 4795
        r"止盈改为\s*(\d+\.?\d*)",                       # 止盈改为 4795
        r"[放设设置]\s*一个?\s*(\d+\.?\d*)\s*的止盈",   # 放一个4796的止盈、设一个4796的止盈
        r"把止盈[调改]到\s*(\d+\.?\d*)",                 # 把止盈调到 4795
        r"tp\s*(\d+\.?\d*)",                             # tp 4652
    ]

    def __init__(
        self,
        open_long_rules: Optional[list[str]] = None,
        open_short_rules: Optional[list[str]] = None,
        close_rules: Optional[list[str]] = None,
        close_all_rules: Optional[list[str]] = None,
        stop_loss_rules: Optional[list[str]] = None,
        take_profit_rules: Optional[list[str]] = None,
    ):
        self.open_long_rules = open_long_rules or self.DEFAULT_OPEN_LONG_RULES
        self.open_short_rules = open_short_rules or self.DEFAULT_OPEN_SHORT_RULES
        self.close_rules = close_rules or self.DEFAULT_CLOSE_RULES
        self.close_all_rules = close_all_rules or self.DEFAULT_CLOSE_ALL_RULES
        self.stop_loss_rules = stop_loss_rules or self.DEFAULT_STOP_LOSS_RULES
        self.take_profit_rules = take_profit_rules or self.DEFAULT_TAKE_PROFIT_RULES

        # 编译正则
        self._open_long_patterns = [re.compile(p, re.IGNORECASE) for p in self.open_long_rules]
        self._open_short_patterns = [re.compile(p, re.IGNORECASE) for p in self.open_short_rules]
        self._close_patterns = [re.compile(p, re.IGNORECASE) for p in self.close_rules]
        self._close_all_patterns = [re.compile(p, re.IGNORECASE) for p in self.close_all_rules]
        self._stop_loss_patterns = [re.compile(p, re.IGNORECASE) for p in self.stop_loss_rules]
        self._take_profit_patterns = [re.compile(p, re.IGNORECASE) for p in self.take_profit_rules]

    @property
    def strategy(self) -> ParseStrategy:
        return ParseStrategy.RULE

    async def parse(
        self,
        message: str,
        timestamp: Optional[datetime] = None,
        **kwargs,
    ) -> TradingSignal:
        """使用规则解析消息"""
        message = message.strip()

        # 0. 检查取消（需要在"关仓"规则之前，避免误归到 close_all）
        from .signal_parser import is_cancel_message

        if is_cancel_message(message):
            logger.info("Rule matched: CANCEL")
            return TradingSignal(
                signal_type=SignalType.CANCEL,
                raw_message=message,
                timestamp=timestamp,
                confidence=0.9,
                reason="Rule matched: cancel keyword",
            )

        # 1. 检查止损
        for pattern in self._stop_loss_patterns:
            match = pattern.search(message)
            if match:
                price = float(match.group(1))
                logger.info(f"Rule matched: SET_STOP_LOSS @ {price}")
                return TradingSignal(
                    signal_type=SignalType.SET_STOP_LOSS,
                    stop_loss=price,
                    raw_message=message,
                    timestamp=timestamp,
                    confidence=1.0,
                    reason="Rule matched: set stop loss",
                )

        # 2. 检查止盈
        for pattern in self._take_profit_patterns:
            match = pattern.search(message)
            if match:
                price = float(match.group(1))
                logger.info(f"Rule matched: SET_TAKE_PROFIT @ {price}")
                return TradingSignal(
                    signal_type=SignalType.SET_TAKE_PROFIT,
                    take_profit=price,
                    raw_message=message,
                    timestamp=timestamp,
                    confidence=1.0,
                    reason="Rule matched: set take profit",
                )

        # 3. 检查开多
        for pattern in self._open_long_patterns:
            match = pattern.search(message)
            if match:
                price = float(match.group(1)) if match.groups() and match.group(1) else None
                logger.info(f"Rule matched: OPEN_LONG @ {price}")
                return TradingSignal(
                    signal_type=SignalType.OPEN_LONG,
                    entry_price=price,
                    raw_message=message,
                    timestamp=timestamp,
                    confidence=1.0,
                    reason="Rule matched: open long",
                )

        # 4. 检查开空
        for pattern in self._open_short_patterns:
            match = pattern.search(message)
            if match:
                price = float(match.group(1)) if match.groups() and match.group(1) else None
                logger.info(f"Rule matched: OPEN_SHORT @ {price}")
                return TradingSignal(
                    signal_type=SignalType.OPEN_SHORT,
                    entry_price=price,
                    raw_message=message,
                    timestamp=timestamp,
                    confidence=1.0,
                    reason="Rule matched: open short",
                )

        # 5. 检查平仓（带价格范围）- 需要在全平之前检查
        for pattern in self._close_patterns:
            match = pattern.search(message)
            if match:
                entry = float(match.group(1))
                current = float(match.group(2))
                # Use CLOSE_ALL instead of inferring direction from price,
                # since price-based heuristics are unreliable
                logger.info(f"Rule matched: CLOSE @ {entry}-{current}")
                return TradingSignal(
                    signal_type=SignalType.CLOSE_ALL,
                    entry_price=entry,
                    target_price=current,
                    raw_message=message,
                    timestamp=timestamp,
                    confidence=0.9,
                    reason=f"Rule matched: close position (direction unknown)",
                )

        # 6. 检查全平（无价格）
        for pattern in self._close_all_patterns:
            if pattern.search(message):
                logger.info("Rule matched: CLOSE_ALL")
                return TradingSignal(
                    signal_type=SignalType.CLOSE_ALL,
                    raw_message=message,
                    timestamp=timestamp,
                    confidence=1.0,
                    reason="Rule matched: close all",
                )

        # 未匹配
        return TradingSignal(
            signal_type=SignalType.NONE,
            raw_message=message,
            timestamp=timestamp,
            reason="No rule matched",
        )