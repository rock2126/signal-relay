"""单元测试 — AgentNotifier 通知方法"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.agent.notifications import AgentNotifier
from src.agent.session import TradeSession
from src.collector.base import MessageSourceType


@pytest.fixture
def mock_settings():
    settings = MagicMock()
    settings.trading.initial_balance = 10000.0
    settings.executor.mt5.symbol = "XAUUSD"
    settings.message_sources.lark.app_id = "test_app_id"
    settings.message_sources.lark.app_secret = "test_secret"
    return settings


@pytest.fixture
def mock_collectors():
    c = MagicMock()
    c.source_type = MessageSourceType.TELEGRAM
    return [c]


@pytest.fixture
def mock_parser():
    p = MagicMock()
    p.strategy.value = "recent"
    return p


@pytest.fixture
def notifier(mock_settings, mock_collectors, mock_parser):
    return AgentNotifier(mock_settings, mock_collectors, mock_parser)


class TestSendTradeNotification:
    """send_trade_notification — 两个分支：Lark 群聊 vs 全局通知"""

    @pytest.mark.asyncio
    async def test_without_target_chat_id_calls_notify_trade(self, notifier):
        with patch("src.notify.notify_trade") as mock_notify:
            mock_notify.return_value = True
            await notifier.send_trade_notification(
                signal_type="open_long",
                symbol="XAUUSD",
                amount=0.02,
                price=4500.0,
                success=True,
                source="telegram",
                is_test_mode=False,
                raw_message="buy now",
            )
            mock_notify.assert_called_once()
            call_kwargs = mock_notify.call_args[1]
            assert call_kwargs["signal_type"] == "open_long"
            assert call_kwargs["success"] is True
            assert call_kwargs["initial_balance"] == 10000.0

    @pytest.mark.asyncio
    async def test_with_target_chat_id_uses_lark_notifier(self, notifier):
        with patch("src.notify.LarkNotifier") as MockLark:
            mock_lark = MockLark.return_value
            mock_lark.format_trade_message.return_value = "formatted content"
            mock_lark.send_message = AsyncMock()

            await notifier.send_trade_notification(
                signal_type="open_long",
                symbol="XAUUSD",
                amount=0.02,
                price=4500.0,
                success=True,
                target_chat_id="oc_test123",
                raw_message="lark signal",
            )

            MockLark.assert_called_once()
            mock_lark.format_trade_message.assert_called_once()
            mock_lark.send_message.assert_called_once()


class TestSendCloseEventNotification:
    """send_close_event_notification"""

    @pytest.mark.asyncio
    async def test_format_with_sl_reason(self, notifier):
        deal = {
            "ticket": 12345,
            "reason": "止损",
            "direction": "long",
            "profit": 150.0,
            "symbol": "XAUUSD",
            "volume": 0.02,
            "price": 4490.0,
            "time": 1700000000.0,
        }
        with patch("src.notify.lark_notify.get_notifier") as mock_get:
            mock_notify = MagicMock()
            mock_notify.send_message = AsyncMock()
            mock_get.return_value = mock_notify

            await notifier.send_close_event_notification(deal)

            mock_notify.send_message.assert_called_once()
            content = mock_notify.send_message.call_args[0][0]
            assert "止损触发" in content

    @pytest.mark.asyncio
    async def test_format_with_tp_reason(self, notifier):
        deal = {
            "ticket": 12346,
            "reason": "止盈",
            "direction": "short",
            "profit": -50.0,
            "symbol": "XAUUSD",
            "volume": 0.02,
            "price": 4530.0,
            "time": None,
        }
        with patch("src.notify.lark_notify.get_notifier") as mock_get:
            mock_notify = MagicMock()
            mock_notify.send_message = AsyncMock()
            mock_get.return_value = mock_notify

            await notifier.send_close_event_notification(deal)

            content = mock_notify.send_message.call_args[0][0]
            assert "止盈触发" in content
            assert "📉" in content


class TestSendPendingFilledNotification:
    """send_pending_filled_notification"""

    @pytest.mark.asyncio
    async def test_formats_content(self, notifier):
        session = TradeSession(
            session_id="s1",
            symbol="XAUUSD",
            direction="long",
            entry_low=4500.0,
            entry_high=4510.0,
            stop_loss=4490.0,
            take_profit=4530.0,
            volume=0.02,
            raw_message="buy",
        )
        with patch("src.notify.lark_notify.get_notifier") as mock_get:
            mock_notify = MagicMock()
            mock_notify.send_message = AsyncMock()
            mock_get.return_value = mock_notify

            await notifier.send_pending_filled_notification(session, 4500.0, 0.02)

            mock_notify.send_message.assert_called_once()
            content = mock_notify.send_message.call_args[0][0]
            assert "挂单成交" in content
            assert "XAUUSD" in content
            assert "4500.0" in content
