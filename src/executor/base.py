"""交易执行器基类 - 支持多交易所"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from ..analyzer.base import TradingSignal

if TYPE_CHECKING:
    from ..config.settings import Settings


class ExchangeType(Enum):
    """交易所类型"""
    BIFU = "bifu"
    MT5 = "mt5"
    MOCK = "mock"  # 模拟交易
    BINANCE = "binance"
    OKX = "okx"


@dataclass
class OrderResult:
    """订单结果"""
    success: bool
    order_id: Optional[str] = None
    message: str = ""
    error: Optional[str] = None
    is_pending: bool = False  # 挂单（未成交），caller 需注册 PENDING session
    # 开仓成交价（execute_signal 成功后从 positions_get 回填）
    fill_price: Optional[float] = None
    # 平仓时收集的持仓详情（开仓时为空列表）
    # 每个 dict: {ticket, symbol, direction, volume, open_price, close_price, profit}
    closed_positions: list[dict] = field(default_factory=list)


@dataclass
class PositionInfo:
    """持仓信息"""
    symbol: str
    direction: str  # long / short
    size: float
    entry_price: float
    current_price: float
    unrealized_pnl: float
    ticket: str = ""


@dataclass
class BalanceInfo:
    """余额信息"""
    currency: str
    available: float
    margin: float


class BaseExecutor(ABC):
    """交易执行器基类

    所有交易所执行器都需要实现这个接口
    """

    @classmethod
    def from_settings(cls, settings: "Settings") -> Optional["BaseExecutor"]:
        """从完整 Settings 构建执行器实例

        子类应覆盖此方法以从 settings.executor.<exchange> 中提取配置。
        """
        return None

    @property
    @abstractmethod
    def exchange_type(self) -> ExchangeType:
        """返回交易所类型"""
        pass

    @property
    @abstractmethod
    def exchange_name(self) -> str:
        """返回交易所名称"""
        pass

    @abstractmethod
    async def connect(self) -> bool:
        """连接交易所

        Returns:
            是否连接成功
        """
        pass

    @abstractmethod
    async def disconnect(self) -> None:
        """断开连接"""
        pass

    @abstractmethod
    async def is_connected(self) -> bool:
        """检查是否已连接"""
        pass

    @abstractmethod
    async def execute_signal(self, signal: TradingSignal) -> OrderResult:
        """执行交易信号

        Args:
            signal: 交易信号

        Returns:
            订单结果
        """
        pass

    @abstractmethod
    async def get_positions(self) -> list[PositionInfo]:
        """获取当前持仓"""
        pass

    @abstractmethod
    async def get_balance(self) -> list[BalanceInfo]:
        """获取账户余额"""
        pass

    @abstractmethod
    async def close_all_positions(self) -> list[OrderResult]:
        """平掉所有仓位"""
        pass

    # ── SSE dashboard support ─────────────────────────────────
    def sse_subscribe(self) -> "asyncio.Queue":
        import asyncio
        if not hasattr(self, "_sse_queues"):
            self._sse_queues: list = []
        if not hasattr(self, "_history_loaded"):
            self._load_history()
            self._history_loaded = True
        q = asyncio.Queue(maxsize=100)
        self._sse_queues.append(q)
        return q

    def sse_unsubscribe(self, q: "asyncio.Queue") -> None:
        if hasattr(self, "_sse_queues"):
            try:
                self._sse_queues.remove(q)
            except ValueError:
                pass

    _SSE_HISTORY_LIMITS = {"signal": 300, "trade": 100}

    def _sse_push(self, event: str, data: dict) -> None:
        # Maintain in-memory history for SSE replay on reconnect (all executors)
        if event in self._SSE_HISTORY_LIMITS:
            hist_attr = f"_{event}_history"
            if not hasattr(self, hist_attr):
                setattr(self, hist_attr, [])
            hist: list = getattr(self, hist_attr)
            hist.append(data)
            limit = self._SSE_HISTORY_LIMITS[event]
            if len(hist) > limit:
                del hist[:-limit]
            # File persistence: append to JSONL file so history survives restart
            self._persist_event(event, data)

        if not hasattr(self, "_sse_queues"):
            return
        dead = []
        for q in self._sse_queues:
            try:
                q.put_nowait({"event": event, "data": data})
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            try:
                self._sse_queues.remove(q)
            except ValueError:
                pass

    def _persist_event(self, evt_type: str, data: dict) -> None:
        """Append a signal/trade event to persistent history file. Override for custom path."""
        try:
            _history_file = Path.home() / ".relay" / "relay_history.jsonl"
            _history_file.parent.mkdir(parents=True, exist_ok=True)
            import json
            with open(_history_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": evt_type, "data": data}) + "\n")
        except Exception:
            pass

    def _load_history(self) -> None:
        """Restore signal/trade history from persistent file into memory buffers."""
        try:
            import json
            _history_file = Path.home() / ".relay" / "relay_history.jsonl"
            if not _history_file.exists():
                return
            lines = _history_file.read_text(encoding="utf-8").splitlines()
            if len(lines) > 1000:
                _history_file.write_text("\n".join(lines[-300:]) + "\n", encoding="utf-8")
                lines = lines[-300:]
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                evt = json.loads(line)
                evt_type = evt.get("type")
                if evt_type in self._SSE_HISTORY_LIMITS:
                    hist_attr = f"_{evt_type}_history"
                    if not hasattr(self, hist_attr):
                        setattr(self, hist_attr, [])
                    getattr(self, hist_attr).append(evt["data"])
        except Exception:
            pass


class ExecutorRegistry:
    """执行器注册表"""

    _executors: dict[ExchangeType, type] = {}

    @classmethod
    def register(cls, exchange_type: ExchangeType):
        def decorator(executor_class: type):
            cls._executors[exchange_type] = executor_class
            return executor_class
        return decorator

    @classmethod
    def get_executor_class(cls, exchange_type: ExchangeType) -> Optional[type]:
        return cls._executors.get(exchange_type)

    @classmethod
    def list_exchanges(cls) -> list[ExchangeType]:
        return list(cls._executors.keys())