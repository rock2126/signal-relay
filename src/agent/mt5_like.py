"""MT5-like 执行器能力协议

MT5Executor 和 SiliconMT5Executor 都通过此协议暴露 MT5 特有能力
（挂单、改单、SL/TP 监控、会话路由等）。
避免全链路堆 isinstance(executor, MT5Executor) 判断。
"""

from typing import Optional, Protocol, runtime_checkable

from ..analyzer.base import TradingSignal, SignalType
from ..executor.base import OrderResult


@runtime_checkable
class MT5LikeExecutor(Protocol):
    """声明一个执行器具备 MT5 特有能力。

    核心能力：挂单 + 撤单、实时报价、持仓查询、修改仓位、内部平仓、
    历史成交查询、账户净值查询。

    注：_close_positions 带下划线但仍纳入 Protocol，因为 GateEngine
    的 reverse 冲突策略直接调用该方法。
    """

    symbol: str
    default_amount: float

    async def get_positions(self) -> list: ...

    async def get_tick(self, symbol: str) -> Optional[dict]: ...

    async def place_pending_order(
        self,
        *,
        signal_type: SignalType,
        price: float,
        volume: float,
        sl: float = 0.0,
        tp: float = 0.0,
        ttl_seconds: int = 1800,
    ) -> OrderResult: ...

    async def cancel_pending_order(self, order_id: str) -> OrderResult: ...

    async def modify_position_by_ticket(
        self, ticket: str, *, sl: float = 0.0, tp: float = 0.0,
    ) -> OrderResult: ...

    async def _close_positions(self, signal: TradingSignal) -> OrderResult: ...

    async def get_closed_deals(self, from_time: int, to_time: int) -> Optional[list[dict]]: ...

    async def get_account_equity(self) -> float: ...

