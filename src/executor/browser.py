"""Playwright浏览器自动化封装"""

import asyncio
from pathlib import Path
from typing import Optional, Any

from playwright.async_api import async_playwright, Browser, BrowserContext, Page
from loguru import logger


class BrowserAutomation:
    """浏览器自动化封装"""

    def __init__(
        self,
        user_data_dir: str = "./browser_state",
        headless: bool = False,
        timeout: int = 30000,
    ):
        self.user_data_dir = Path(user_data_dir)
        self.headless = headless
        self.timeout = timeout

        self._playwright = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None

        self.user_data_dir.mkdir(parents=True, exist_ok=True)

    async def start(self) -> None:
        """启动浏览器"""
        logger.info(f"Starting browser (headless={self.headless})...")

        self._playwright = await async_playwright().start()

        self._context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.user_data_dir),
            headless=self.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
            ],
            viewport={"width": 1280, "height": 800},
        )

        pages = self._context.pages
        self._page = pages[0] if pages else await self._context.new_page()
        self._page.set_default_timeout(self.timeout)

        logger.info("Browser started")

    async def stop(self) -> None:
        """停止浏览器"""
        if self._context:
            await self._context.close()
        if self._playwright:
            await self._playwright.stop()
        logger.info("Browser stopped")

    async def get_page(self) -> Page:
        """获取页面"""
        if not self._page:
            await self.start()
        return self._page

    async def navigate(self, url: str) -> None:
        """导航"""
        page = await self.get_page()
        logger.debug(f"Navigating to: {url}")
        await page.goto(url, wait_until="networkidle")

    async def screenshot(self, path: str) -> None:
        """截图"""
        page = await self.get_page()
        await page.screenshot(path=path)
        logger.debug(f"Screenshot saved: {path}")