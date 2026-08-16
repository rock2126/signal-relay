"""单元测试 — HTTP client factory 单例缓存"""

import pytest

from src.utils.http_client import get_http_client, close_http_client, close_all_http_clients


class TestHttpClient:
    """HTTP client 工厂"""

    @pytest.mark.asyncio
    async def test_same_name_returns_cached_client(self):
        c1 = get_http_client("test-same")
        c2 = get_http_client("test-same")
        assert c1 is c2
        await close_http_client("test-same")

    @pytest.mark.asyncio
    async def test_different_names_are_isolated(self):
        c1 = get_http_client("test-a")
        c2 = get_http_client("test-b")
        assert c1 is not c2
        await close_http_client("test-a")
        await close_http_client("test-b")

    @pytest.mark.asyncio
    async def test_close_removes_and_closes(self):
        c = get_http_client("test-close")
        assert not c.is_closed
        await close_http_client("test-close")
        assert c.is_closed

    @pytest.mark.asyncio
    async def test_recreate_after_close(self):
        c1 = get_http_client("test-recreate")
        await close_http_client("test-recreate")
        c2 = get_http_client("test-recreate")
        assert c1 is not c2
        assert not c2.is_closed
        await close_http_client("test-recreate")

    @pytest.mark.asyncio
    async def test_recreate_when_implicitly_closed(self):
        c1 = get_http_client("test-implicit")
        await c1.aclose()
        c2 = get_http_client("test-implicit")
        assert c1 is not c2
        assert not c2.is_closed
        await close_http_client("test-implicit")

    @pytest.mark.asyncio
    async def test_close_all_clears_everything(self):
        c1 = get_http_client("test-all-1")
        c2 = get_http_client("test-all-2")
        await close_all_http_clients()
        assert c1.is_closed
        assert c2.is_closed
