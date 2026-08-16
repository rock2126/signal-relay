"""MT5 GUI 自动化执行器 - 使用 PyAutoGUI 控制 MT5 Mac 客户端"""

import asyncio
import subprocess
from typing import Optional

from loguru import logger

from .base import BaseExecutor, OrderResult, PositionInfo, BalanceInfo, ExchangeType
from ..analyzer.base import TradingSignal, SignalType


class MT5GUIExecutor(BaseExecutor):
    """MT5 GUI 自动化执行器

    使用 PyAutoGUI 控制 MT5 Mac 客户端。
    注意：需要 MT5 客户端保持打开且可见。

    此执行器不实现 MT5LikeExecutor 协议：不支持挂单、改单、
    实时报价查询、历史成交查询等高级能力。仅提供基本的下单和平仓功能，
    不建议用于生产环境的真实资金交易。
    """

    def __init__(
        self,
        symbol: str = "XAUUSD",
        default_amount: float = 0.02,
        mt5_app_name: str = "MetaTrader 5",
    ):
        self.symbol = symbol
        self.default_amount = default_amount
        self.mt5_app_name = mt5_app_name
        self._connected = False
        self._pyautogui = None
        self._applescript = None

    @property
    def exchange_type(self) -> ExchangeType:
        return ExchangeType.MT5

    @property
    def exchange_name(self) -> str:
        return "MetaTrader 5 (GUI)"

    async def connect(self) -> bool:
        """检查 MT5 是否运行，如果未运行则尝试启动"""
        try:
            import pyautogui
            self._pyautogui = pyautogui
            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = 0.5

            # 检查 MT5 是否运行
            result = subprocess.run(
                ["osascript", "-e", 'tell application "System Events" to get name of every process'],
                capture_output=True,
                text=True,
            )

            mt5_running = "MetaTrader" in result.stdout

            if mt5_running:
                # 激活 MT5 窗口
                self._activate_mt5()
                await asyncio.sleep(1)
                self._connected = True
                logger.info("MT5 client detected and activated (GUI mode)")
                return True
            else:
                # 尝试启动 MT5
                logger.info("MT5 not running, attempting to start...")
                try:
                    subprocess.run(
                        ["open", "-a", "MetaTrader 5"],
                        check=True,
                    )
                    await asyncio.sleep(3)  # 等待启动
                    self._activate_mt5()
                    self._connected = True
                    logger.info("MT5 client started and activated")
                    return True
                except Exception as e:
                    logger.error(f"Failed to start MT5: {e}")
                    logger.warning("Please start MT5 manually and try again")
                    return False

        except ImportError:
            logger.error("pyautogui not installed, run: pip install pyautogui")
            return False
        except Exception as e:
            logger.error(f"Connect failed: {e}")
            return False

    async def disconnect(self) -> None:
        self._connected = False
        logger.info("MT5 GUI executor disconnected")

    async def is_connected(self) -> bool:
        return self._connected

    def _activate_mt5(self) -> bool:
        """激活 MT5 窗口，将其带到最前面"""
        try:
            # 方法1: 使用 AppleScript 激活并显示窗口
            script = '''
            tell application "MetaTrader 5"
                activate
                reopen
            end tell
            '''
            subprocess.run(["osascript", "-e", script], check=True)
            logger.info("MT5 window activated via AppleScript")
            return True
        except Exception as e:
            # 方法2: 尝试其他可能的名称
            try:
                script2 = '''
                tell application "System Events"
                    set frontmost of process "MetaTrader 5" to true
                end tell
                '''
                subprocess.run(["osascript", "-e", script2], check=True)
                logger.info("MT5 window activated via System Events")
                return True
            except Exception as e2:
                logger.error(f"Failed to activate MT5: {e}, {e2}")
                return False

    def _get_mt5_window_pos(self) -> Optional[tuple]:
        """获取 MT5 窗口位置"""
        try:
            script = '''
            tell application "System Events"
                tell process "MetaTrader 5"
                    get position of window 1
                end tell
            end tell
            '''
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
            )
            # 解析结果
            if result.returncode == 0:
                # 返回格式: x, y
                parts = result.stdout.strip().split(", ")
                if len(parts) == 2:
                    return (int(parts[0]), int(parts[1]))
        except Exception as e:
            logger.debug(f"Could not get window position: {e}")
        return None

    def _type_text(self, text: str) -> None:
        """输入文本"""
        self._pyautogui.write(str(text), interval=0.05)

    def _press_key(self, key: str) -> None:
        """按键"""
        self._pyautogui.press(key)

    def _click(self, x: int, y: int) -> None:
        """点击坐标"""
        self._pyautogui.click(x, y)

    async def execute_signal(self, signal: TradingSignal) -> OrderResult:
        """执行交易信号"""
        if not self._connected:
            return OrderResult(success=False, error="MT5 not connected")

        try:
            # 确保激活 MT5 窗口
            self._activate_mt5()
            await asyncio.sleep(0.5)

            if signal.signal_type == SignalType.OPEN_LONG:
                return await self._place_order("buy", signal)
            elif signal.signal_type == SignalType.OPEN_SHORT:
                return await self._place_order("sell", signal)
            elif signal.signal_type in (SignalType.CLOSE_LONG, SignalType.CLOSE_SHORT, SignalType.CLOSE_ALL):
                return await self._close_positions(signal)
            else:
                return OrderResult(success=False, error="Unknown signal type")

        except Exception as e:
            logger.error(f"Execute signal failed: {e}")
            return OrderResult(success=False, error=str(e))

    async def _place_order(self, direction: str, signal: TradingSignal) -> OrderResult:
        """下单

        MT5 Mac 快捷键:
        - F9: 打开新订单窗口
        - Tab: 切换字段
        - Enter: 确认
        """
        pyautogui = self._pyautogui

        # 1. 打开新订单窗口 (F9)
        logger.info("Opening new order window...")
        pyautogui.press("f9")
        await asyncio.sleep(1)

        # 2. 输入品种 (可能需要点击品种字段)
        # Tab 导航到品种字段
        for _ in range(2):
            pyautogui.press("tab")
        await asyncio.sleep(0.3)

        # 清除并输入品种
        pyautogui.hotkey("command", "a")
        await asyncio.sleep(0.1)
        self._type_text(self.symbol)
        await asyncio.sleep(0.3)

        # 3. Tab 到数量字段
        pyautogui.press("tab")
        await asyncio.sleep(0.2)

        # 清除并输入数量
        volume = signal.amount if signal.amount else self.default_amount
        pyautogui.hotkey("command", "a")
        await asyncio.sleep(0.1)
        self._type_text(str(volume))
        await asyncio.sleep(0.3)

        # 4. Tab 到价格字段（如果有）
        pyautogui.press("tab")
        await asyncio.sleep(0.2)

        # 输入价格（如果有信号价格）
        if signal.entry_price:
            pyautogui.hotkey("command", "a")
            await asyncio.sleep(0.1)
            self._type_text(str(signal.entry_price))
            await asyncio.sleep(0.3)

        # 5. 选择方向并下单
        if direction == "buy":
            # Tab 到买入按钮
            for _ in range(3):
                pyautogui.press("tab")
            await asyncio.sleep(0.3)
            pyautogui.press("enter")
            logger.info(f"Buy order placed: {self.symbol} {volume}")
        else:
            # Tab 到卖出按钮
            for _ in range(4):
                pyautogui.press("tab")
            await asyncio.sleep(0.3)
            pyautogui.press("enter")
            logger.info(f"Sell order placed: {self.symbol} {volume}")

        await asyncio.sleep(1)

        # 关闭订单窗口
        pyautogui.press("escape")

        return OrderResult(success=True, message=f"Order placed: {direction} {volume} {self.symbol}")

    async def _close_positions(self, signal: TradingSignal) -> OrderResult:
        """平仓

        MT5 Mac:
        - Ctrl+T: 打开工具箱
        - 或者直接在终端窗口操作
        """
        pyautogui = self._pyautogui

        logger.info("Closing positions...")

        # 方法1: 使用 Ctrl+T 打开工具箱，然后导航到持仓
        # 方法2: 使用鼠标点击

        # 简化版：按 Ctrl+T 打开工具箱
        pyautogui.hotkey("control", "t")
        await asyncio.sleep(0.5)

        # Tab 到持仓标签
        for _ in range(5):
            pyautogui.press("tab")
        await asyncio.sleep(0.3)

        # 选择第一个持仓
        pyautogui.press("enter")
        await asyncio.sleep(0.3)

        # 右键菜单 - 平仓
        pyautogui.hotkey("shift", "f10")  # 右键菜单
        await asyncio.sleep(0.3)

        # 选择平仓选项
        pyautogui.press("down")
        pyautogui.press("enter")

        logger.info("Close position command sent")
        await asyncio.sleep(1)

        return OrderResult(success=True, message="Close position command executed")

    async def get_positions(self) -> list[PositionInfo]:
        """获取持仓（GUI 模式暂不支持）"""
        return []

    async def get_balance(self) -> list[BalanceInfo]:
        """获取余额（GUI 模式暂不支持）"""
        return []

    async def close_all_positions(self) -> list[OrderResult]:
        """平掉所有仓位"""
        signal = TradingSignal(signal_type=SignalType.CLOSE_ALL)
        result = await self.execute_signal(signal)
        return [result]