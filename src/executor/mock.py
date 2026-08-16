"""Mock交易执行器 - 模拟交易，不真实下单"""

import asyncio
from datetime import datetime
from typing import Optional, TYPE_CHECKING
from loguru import logger

from .base import BaseExecutor, OrderResult, PositionInfo, BalanceInfo, ExchangeType, ExecutorRegistry
from ..analyzer.base import TradingSignal, SignalType

if TYPE_CHECKING:
    from ..config.settings import Settings


@ExecutorRegistry.register(ExchangeType.MOCK)
class MockExecutor(BaseExecutor):
    """Mock执行器

    模拟交易，不真实下单，用于测试
    """

    @classmethod
    def from_settings(cls, settings: "Settings") -> "MockExecutor":
        cfg = settings.executor.mt5
        return cls(
            symbol=cfg.symbol if cfg.enabled else "XAUUSD",
            default_amount=cfg.default_amount,
        )

    def __init__(
        self,
        symbol: str = "XAUUSD",
        default_amount: float = 0.02,
    ):
        self.symbol = symbol
        self.default_amount = default_amount
        self._connected = True

        # 模拟持仓
        self._positions: list[dict] = []
        self._order_counter = 100000

    @property
    def exchange_type(self) -> ExchangeType:
        return ExchangeType.MOCK

    @property
    def exchange_name(self) -> str:
        return "Mock (测试模式)"

    async def connect(self) -> bool:
        logger.info("Mock executor connected (no real connection)")
        return True

    async def disconnect(self) -> None:
        self._connected = False
        logger.info("Mock executor disconnected")

    async def is_connected(self) -> bool:
        return self._connected

    async def execute_signal(self, signal: TradingSignal) -> OrderResult:
        """模拟执行交易信号"""
        if not self._connected:
            return OrderResult(success=False, error="Not connected")

        # 模拟延迟
        await asyncio.sleep(0.1)

        # 生成模拟订单号
        self._order_counter += 1
        order_id = f"MOCK{self._order_counter}"

        volume = signal.amount if signal.amount else self.default_amount

        if signal.signal_type == SignalType.OPEN_LONG:
            # 模拟开多
            position = {
                "ticket": self._order_counter,
                "symbol": self.symbol,
                "type": "long",
                "volume": volume,
                "entry_price": signal.entry_price or 4500.0,
                "sl": signal.stop_loss or 0,
                "tp": signal.take_profit or 0,
                "open_time": datetime.now(),
            }
            self._positions.append(position)
            logger.info(f"[MOCK] Open LONG @ {position['entry_price']}, volume={volume}")
            return OrderResult(
                success=True,
                order_id=order_id,
                message=f"[测试] 模拟开多 @ {position['entry_price']}",
            )

        elif signal.signal_type == SignalType.OPEN_SHORT:
            # 模拟开空
            position = {
                "ticket": self._order_counter,
                "symbol": self.symbol,
                "type": "short",
                "volume": volume,
                "entry_price": signal.entry_price or 4500.0,
                "sl": signal.stop_loss or 0,
                "tp": signal.take_profit or 0,
                "open_time": datetime.now(),
            }
            self._positions.append(position)
            logger.info(f"[MOCK] Open SHORT @ {position['entry_price']}, volume={volume}")
            return OrderResult(
                success=True,
                order_id=order_id,
                message=f"[测试] 模拟开空 @ {position['entry_price']}",
            )

        elif signal.signal_type in (SignalType.CLOSE_LONG, SignalType.CLOSE_SHORT, SignalType.CLOSE_ALL):
            # 模拟平仓
            return await self._close_positions(signal)

        elif signal.signal_type == SignalType.SET_STOP_LOSS:
            # 模拟设置止损
            for pos in self._positions:
                pos["sl"] = signal.stop_loss or 0
            logger.info(f"[MOCK] Set SL to {signal.stop_loss}")
            return OrderResult(
                success=True,
                message=f"[测试] 模拟设置止损 @ {signal.stop_loss}",
            )

        elif signal.signal_type == SignalType.SET_TAKE_PROFIT:
            # 模拟设置止盈
            for pos in self._positions:
                pos["tp"] = signal.take_profit or 0
            logger.info(f"[MOCK] Set TP to {signal.take_profit}")
            return OrderResult(
                success=True,
                message=f"[测试] 模拟设置止盈 @ {signal.take_profit}",
            )

        else:
            return OrderResult(success=False, error="Unknown signal type")

    async def _close_positions(self, signal: TradingSignal) -> OrderResult:
        """模拟平仓"""
        if not self._positions:
            return OrderResult(success=False, error="No positions to close")

        closed_count = 0
        closed_details: list[dict] = []
        positions_to_remove = []

        for pos in self._positions:
            # 根据信号类型过滤
            if signal.signal_type == SignalType.CLOSE_LONG and pos["type"] != "long":
                continue
            if signal.signal_type == SignalType.CLOSE_SHORT and pos["type"] != "short":
                continue

            # 收集平仓详情（与 MT5 同构）
            closed_details.append({
                "ticket": str(pos["ticket"]),
                "symbol": pos["symbol"],
                "direction": pos["type"],
                "volume": pos["volume"],
                "open_price": pos["entry_price"],
                "close_price": pos["entry_price"],  # Mock 用入场价作平仓价
                "profit": 0.0,  # Mock 无真实盈亏计算
            })

            positions_to_remove.append(pos)
            closed_count += 1
            logger.info(f"[MOCK] Closed position {pos['ticket']}")

        # 移除已平仓的持仓
        for pos in positions_to_remove:
            self._positions.remove(pos)

        if closed_count > 0:
            return OrderResult(
                success=True,
                message=f"[测试] 模拟平仓 {closed_count} 笔",
                closed_positions=closed_details,
            )
        else:
            return OrderResult(success=False, error="No positions matched")

    async def get_positions(self) -> list[PositionInfo]:
        """获取模拟持仓"""
        return [
            PositionInfo(
                symbol=pos["symbol"],
                direction=pos["type"],
                size=pos["volume"],
                entry_price=pos["entry_price"],
                current_price=pos["entry_price"],  # 模拟当前价格等于入场价
                unrealized_pnl=0,
            )
            for pos in self._positions
        ]

    async def get_balance(self) -> list[BalanceInfo]:
        """获取模拟余额"""
        return [
            BalanceInfo(
                currency="USD",
                available=10000.0,
                margin=0,
            )
        ]

    async def get_account_equity(self) -> float:
        """获取模拟账户净值（简化返回固定可用余额）"""
        if not self._connected:
            return 0.0
        balance = await self.get_balance()
        return balance[0].available if balance else 0.0

    async def close_all_positions(self) -> list[OrderResult]:
        """平掉所有模拟仓位"""
        signal = TradingSignal(signal_type=SignalType.CLOSE_ALL)
        result = await self._close_positions(signal)
        return [result]