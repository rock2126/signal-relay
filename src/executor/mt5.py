"""MT5交易执行器 — Windows 原生 MetaTrader5"""

import asyncio
import time
from typing import Optional, TYPE_CHECKING

from loguru import logger

from ._base_mt5 import BaseMT5Executor
from .base import BaseExecutor

if TYPE_CHECKING:
    from ..config.settings import Settings


class MT5Executor(BaseMT5Executor):
    """MetaTrader 5 执行器（Windows 原生 API）

    使用 MT5 Python API 进行交易。
    需要安装: pip install MetaTrader5
    """

    @classmethod
    def from_settings(cls, settings: "Settings") -> Optional["BaseExecutor"]:
        cfg = settings.executor.mt5
        if not cfg.enabled:
            return None
        if cfg.gui_mode:
            return None  # GUI mode uses MT5GUIExecutor, handled by Agent
        if cfg.docker_bridge:
            return None  # Docker bridge uses SiliconMT5Executor
        return cls(
            login=cfg.login,
            password=cfg.password,
            server=cfg.server,
            symbol=cfg.symbol,
            default_amount=cfg.default_amount,
            magic=cfg.magic,
        )

    @property
    def exchange_name(self) -> str:
        return "MetaTrader 5"

    def _get_mt5_module(self):
        import MetaTrader5 as mt5
        return mt5

    async def connect(self) -> bool:
        """连接MT5"""
        try:
            import MetaTrader5 as mt5

            if not mt5.initialize():
                logger.error(f"MT5 initialize failed: {mt5.last_error()}")
                return False

            try:
                if not mt5.login(self.login, self.password, self.server):
                    logger.error(f"MT5 login failed: {mt5.last_error()}")
                    return False

                self._mt5 = mt5
                self._connected = True
                logger.info(f"MT5 connected: {self.server}")
                return True
            except Exception:
                mt5.shutdown()
                raise

        except ImportError:
            logger.error("MetaTrader5 package not installed")
            return False
        except Exception as e:
            logger.error(f"MT5 connect failed: {e}")
            return False

    async def disconnect(self) -> None:
        """断开连接"""
        self._running = False
        if hasattr(self, "_hb_task") and self._hb_task:
            self._hb_task.cancel()
        if self._mt5:
            self._mt5.shutdown()
            self._connected = False
            logger.info("MT5 disconnected")

    async def _heartbeat_loop(self, interval: float = 5.0) -> None:
        """Periodically push dashboard heartbeat via SSE."""
        while getattr(self, "_running", True) and self._connected:
            try:
                hb = self._heartbeat_data()
                if hb:
                    self._sse_push("heartbeat", hb)
            except Exception:
                pass
            await asyncio.sleep(interval)

    def start_heartbeat(self) -> None:
        """Start the heartbeat push task (called by agent after connect)."""
        self._running = True
        self._hb_task = asyncio.ensure_future(self._heartbeat_loop())

    def _heartbeat_data(self) -> Optional[dict]:
        """Build dashboard heartbeat from live MT5 account/position data."""
        if not hasattr(self, "_mt5") or not self._mt5:
            return None
        try:
            mt5 = self._mt5
            info = mt5.account_info()
            if not info:
                return None
            pos_list = []
            positions = mt5.positions_get(symbol=self.symbol)
            if positions:
                for p in positions:
                    pos_list.append({
                        "ticket": p.ticket, "symbol": p.symbol,
                        "type": "buy" if p.type == 0 else "sell",
                        "volume": round(p.volume, 2),
                        "price_open": round(p.price_open, 2),
                        "price_current": round(p.price_current, 2),
                        "sl": round(p.sl, 2) if p.sl else 0,
                        "tp": round(p.tp, 2) if p.tp else 0,
                        "profit": round(p.profit, 2), "magic": p.magic,
                    })
            return {
                "ts": int(time.time()),
                "account": {
                    "login": info.login, "server": self.server,
                    "currency": info.currency,
                    "balance": round(info.balance, 2),
                    "equity": round(info.equity, 2),
                    "margin": round(info.margin, 2) if info.margin else 0,
                    "free_margin": round(info.margin_free, 2) if info.margin_free else 0,
                },
                "positions": pos_list, "tick": {},
            }
        except Exception as e:
            logger.warning(f"MT5 heartbeat data error: {e}")
            return None
