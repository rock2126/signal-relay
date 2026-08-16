"""交易执行模块"""

from .base import (
    BaseExecutor,
    OrderResult,
    PositionInfo,
    BalanceInfo,
    ExchangeType,
    ExecutorRegistry,
)
from .browser import BrowserAutomation
from .bifu import BifuExecutor
from .mt5 import MT5Executor
from .silicon_mt5 import SiliconMT5Executor
from .mt5_ea import MT5EAExecutor
from .mock import MockExecutor

__all__ = [
    # 基类
    "BaseExecutor",
    "OrderResult",
    "PositionInfo",
    "BalanceInfo",
    "ExchangeType",
    "ExecutorRegistry",
    # 浏览器
    "BrowserAutomation",
    # 执行器
    "BifuExecutor",
    "MT5Executor",
    "SiliconMT5Executor",
    "MT5EAExecutor",
    "MockExecutor",
]