"""macOS MT5 执行器 — 通过 siliconmetatrader5 Docker 桥接。

siliconmetatrader5 在 Docker 中运行 Wine + MT5，通过 RPC 与 Python 通信。
API 与原生 MetaTrader5 包 100% 兼容。
"""

from typing import Optional, TYPE_CHECKING

from loguru import logger

from ._base_mt5 import BaseMT5Executor
from .base import BaseExecutor

if TYPE_CHECKING:
    from ..config.settings import Settings


def _import_silicon_mt5():
    """延迟导入 siliconmetatrader5，避免未安装时启动失败。"""
    from siliconmetatrader5 import MetaTrader5
    return MetaTrader5


class SiliconMT5Executor(BaseMT5Executor):
    """macOS MT5 执行器

    通过 siliconmetatrader5 (Docker + Wine + MT5) 桥接实现跨平台。
    用户需先安装 Docker + Colima，并启动 siliconmetatrader5 桥接服务。
    """

    @classmethod
    def from_settings(cls, settings: "Settings") -> Optional["BaseExecutor"]:
        cfg = settings.executor.mt5
        if not cfg.enabled or not cfg.docker_bridge:
            return None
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
        return "MetaTrader 5 (macOS/Docker Bridge)"

    def _get_mt5_module(self):
        return _import_silicon_mt5()

    async def connect(self) -> bool:
        """通过 siliconmetatrader5 连接 MT5。"""
        try:
            mt5 = _import_silicon_mt5()
        except ImportError:
            logger.error(
                "siliconmetatrader5 not installed. "
                "Install with: pip install siliconmetatrader5"
            )
            return False

        try:
            if not mt5.initialize():
                logger.error(f"MT5 initialize failed: {mt5.last_error()}")
                return False

            try:
                if not mt5.login(self.login, self.password, self.server):
                    logger.error(f"MT5 login failed: {mt5.last_error()}")
                    return False

                self._mt5 = mt5
                self._connected = True
                logger.info(f"MT5 connected via Docker bridge: {self.server}")

                # 可选：启动 siliconmetatrader5 内置 watchdog（v1.2.3+），30s 探测一次 RPC 健康
                try:
                    if hasattr(mt5, 'start_watchdog'):
                        mt5.start_watchdog(probe_interval=30)
                        logger.info("MT5 watchdog started (probe_interval=30s)")
                except Exception:
                    logger.debug("MT5 watchdog not available or failed to start, skipping")

                return True
            except Exception:
                mt5.shutdown()
                raise

        except Exception as e:
            logger.error(f"MT5 Docker bridge connect failed: {e}")
            return False

    async def disconnect(self) -> None:
        """断开连接"""
        if self._mt5:
            self._mt5.shutdown()
            self._connected = False
            logger.info("MT5 Docker bridge disconnected")
