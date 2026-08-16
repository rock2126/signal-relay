"""Bifu合约执行器 - 使用Playwright浏览器自动化"""

import asyncio
from typing import Optional, TYPE_CHECKING

from loguru import logger

from .base import BaseExecutor, OrderResult, PositionInfo, BalanceInfo, ExchangeType, ExecutorRegistry
from .browser import BrowserAutomation
from ..analyzer.base import TradingSignal, SignalType

if TYPE_CHECKING:
    from ..config.settings import Settings


@ExecutorRegistry.register(ExchangeType.BIFU)
class BifuExecutor(BaseExecutor):
    """Bifu合约执行器

    使用Playwright浏览器自动化执行交易
    """

    @classmethod
    def from_settings(cls, settings: "Settings") -> Optional["BaseExecutor"]:
        cfg = settings.executor
        if not cfg.bifu.enabled:
            return None
        browser = BrowserAutomation(
            user_data_dir=cfg.user_data_dir,
            headless=cfg.headless,
            timeout=cfg.timeout,
        )
        return cls(
            browser=browser,
            base_url=cfg.bifu.base_url,
            default_symbol=cfg.bifu.default_symbol,
            leverage=cfg.bifu.leverage,
            default_amount=cfg.bifu.default_amount,
        )

    SYMBOL_MAP = {
        "XAU": "XAU-USDT",
        "GOLD": "XAU-USDT",
        "BTC": "BTC-USDT",
        "ETH": "ETH-USDT",
    }

    def __init__(
        self,
        browser: BrowserAutomation,
        base_url: str = "https://bifu.co",
        default_symbol: str = "XAU-USDT",
        leverage: int = 1,
        default_amount: float = 1.0,
    ):
        self.browser = browser
        self._base_url = base_url.rstrip("/")
        self._futures_url = f"{self._base_url}/futures"
        self.default_symbol = default_symbol
        self.leverage = leverage
        self.default_amount = default_amount
        self._connected = False
        logger.info(f"Bifu base URL: {self._base_url}")

    @property
    def exchange_type(self) -> ExchangeType:
        return ExchangeType.BIFU

    @property
    def exchange_name(self) -> str:
        return "Bifu"

    async def connect(self) -> bool:
        """连接（检查登录状态）"""
        logger.info("Checking Bifu login status...")

        try:
            await self.browser.navigate(self._base_url)
            await asyncio.sleep(2)

            page = await self.browser.get_page()

            # 检查登录指示器
            login_indicators = ['.user-account', '.balance-display', '.account-info']
            for selector in login_indicators:
                try:
                    element = await page.query_selector(selector)
                    if element and await element.is_visible():
                        self._connected = True
                        logger.info("Bifu login confirmed")
                        return True
                except Exception:
                    continue

            logger.warning("Bifu requires login")
            return False

        except Exception as e:
            logger.error(f"Connect failed: {e}")
            return False

    async def disconnect(self) -> None:
        self._connected = False

    async def is_connected(self) -> bool:
        return self._connected

    async def execute_signal(self, signal: TradingSignal) -> OrderResult:
        """执行交易信号"""
        if not self._connected:
            if not await self.connect():
                return OrderResult(success=False, error="Not logged in to Bifu")

        logger.info(f"Executing: {signal.signal_type.value}")

        try:
            # 导航到交易页面
            await self.browser.navigate(f"{self._futures_url}/{self.default_symbol}")
            await asyncio.sleep(2)

            page = await self.browser.get_page()

            if signal.is_open_signal:
                return await self._execute_open(signal, page)
            elif signal.is_close_signal:
                return await self._execute_close(signal, page)
            elif signal.signal_type in (SignalType.SET_STOP_LOSS, SignalType.SET_TAKE_PROFIT):
                # Bifu does not support modifying stop loss / take profit via browser automation
                return OrderResult(
                    success=False,
                    error=f"Bifu does not support {signal.signal_type.value} (set manually on the website)",
                )
            else:
                return OrderResult(success=False, error="Unknown signal type")

        except Exception as e:
            error_str = str(e)
            # Detect session expiry and attempt re-login
            if "session" in error_str.lower() or "expired" in error_str.lower() or "logged out" in error_str.lower():
                logger.warning("Bifu session may have expired, attempting re-connect...")
                self._connected = False
                if await self.connect():
                    # Retry once
                    return await self.execute_signal(signal)
            return OrderResult(success=False, error=error_str)

    async def _execute_open(self, signal: TradingSignal, page) -> OrderResult:
        """开仓"""
        direction = "buy" if signal.signal_type == SignalType.OPEN_LONG else "sell"

        try:
            # 选择方向
            for selector in [f'[data-direction="{direction}"]', f'.btn-{direction}', f'#btn-{direction}']:
                try:
                    element = await page.query_selector(selector)
                    if element:
                        await element.click()
                        break
                except Exception:
                    continue

            await asyncio.sleep(0.5)

            # 输入数量
            amount = signal.amount if signal.amount else self.default_amount
            for selector in ['input[name="amount"]', 'input[name="size"]', '.trade-amount input']:
                try:
                    element = await page.query_selector(selector)
                    if element:
                        await element.fill(str(amount))
                        break
                except Exception:
                    continue

            await asyncio.sleep(0.5)

            # 下单
            for selector in ['button[type="submit"]', '.btn-submit', '.btn-trade']:
                try:
                    element = await page.query_selector(selector)
                    if element:
                        await element.click()
                        break
                except Exception:
                    continue

            await asyncio.sleep(2)

            return await self._check_result(page)

        except Exception as e:
            return OrderResult(success=False, error=str(e))

    async def _execute_close(self, signal: TradingSignal, page) -> OrderResult:
        """平仓"""
        try:
            for selector in ['.btn-close-position', '.btn-close-all', '[data-action="close"]']:
                try:
                    element = await page.query_selector(selector)
                    if element:
                        await element.click()
                        break
                except Exception:
                    continue

            await asyncio.sleep(0.5)

            # 确认
            for selector in ['.modal-confirm', '.btn-confirm-close']:
                try:
                    element = await page.query_selector(selector)
                    if element and await element.is_visible():
                        await element.click()
                        break
                except Exception:
                    continue

            await asyncio.sleep(2)

            return await self._check_result(page)

        except Exception as e:
            return OrderResult(success=False, error=str(e))

    async def _check_result(self, page) -> OrderResult:
        """检查结果"""
        for selector in ['.success-toast', '.order-success', '.toast-success']:
            try:
                element = await page.query_selector(selector)
                if element and await element.is_visible():
                    text = await element.text_content() or ""
                    return OrderResult(success=True, message=text)
            except Exception:
                continue

        for selector in ['.error-toast', '.order-error', '.toast-error']:
            try:
                element = await page.query_selector(selector)
                if element and await element.is_visible():
                    text = await element.text_content() or ""
                    return OrderResult(success=False, error=text)
            except Exception:
                continue

        try:
            await self.browser.screenshot("./logs/bifu_unknown.png")
        except Exception:
            pass

        return OrderResult(success=False, error="Could not confirm result")

    async def get_positions(self) -> list[PositionInfo]:
        """获取持仓（暂不实现）"""
        return []

    async def get_balance(self) -> list[BalanceInfo]:
        """获取余额（暂不实现）"""
        return []

    async def close_all_positions(self) -> list[OrderResult]:
        """平掉所有仓位"""
        signal = TradingSignal(signal_type=SignalType.CLOSE_ALL)
        result = await self.execute_signal(signal)
        return [result]