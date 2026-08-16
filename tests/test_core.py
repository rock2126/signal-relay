"""单元测试 — RelayAgent 错误处理"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.agent.core import RelayAgent


class TestAgentErrorHandling:
    """RelayAgent 错误处理测试"""

    @pytest.fixture
    def mock_settings(self):
        """最小 settings 配置，MagicMock 允许任意属性访问"""
        settings = MagicMock()
        settings.trading.trading_hours = []
        settings.trading.window_duration = 0
        settings.trading.strict_time_window = False
        settings.trading.max_amount_per_trade = 10.0
        settings.trading.max_trades_per_day = 100
        settings.trading.pending_ttl_seconds = 300
        settings.trading.initial_balance = 10000.0
        settings.executor.mt5.enabled = True
        settings.executor.mt5.symbol = "XAUUSD"
        settings.executor.mt5.default_amount = 0.02
        settings.executor.bifu.default_symbol = "XAUUSD"
        settings.message_sources.telegram.enabled = False
        settings.message_sources.telegram.test_chat_id = None
        settings.message_sources.telegram.trading_mode = "test"
        settings.message_sources.lark.enabled = False
        settings.message_sources.lark.trading_mode = "test"
        settings.message_sources.lark.app_id = ""
        settings.message_sources.lark.app_secret = ""
        settings.message_sources.lark.chat_id = ""
        settings.notification.enabled = False
        settings.notification.lark_webhook_url = ""
        settings.notification.lark_app_id = ""
        settings.notification.lark_app_secret = ""
        settings.notification.lark_chat_id = ""
        settings.agent.experimental_pipeline = False
        settings.learning.enabled = False
        settings.context.strategy = "recent"
        settings.context.max_entries = 5
        settings.skills.enabled = False
        return settings

    @pytest.mark.asyncio
    async def test_get_account_equity_failure_falls_back_to_initial_balance(self, mock_settings):
        """H2: get_account_equity 异常应 fallback 到 INITIAL_BALANCE，不阻断 SSE 交易推送"""
        with patch.object(RelayAgent, '_init_components'), \
             patch.object(RelayAgent, '_init_pipeline'):
            agent = RelayAgent(mock_settings)

        mock_executor = MagicMock()
        mock_executor.default_amount = 0.02
        mock_executor.get_account_equity = AsyncMock(
            side_effect=RuntimeError("Account info unavailable")
        )
        mock_executor._sse_push = MagicMock()
        agent.executor = mock_executor  # _step_notify_result checks self.executor

        agent._session_ops.register_session_after_open = AsyncMock()
        agent._session_ops.close_sessions_for_signal = MagicMock()

        from src.analyzer.base import TradingSignal, SignalType
        from src.collector.base import Message, MessageSourceType
        from src.executor.base import OrderResult
        from datetime import datetime

        signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        signal.entry_price = 4500.0
        signal.stop_loss = 4490.0
        signal.take_profit = 4530.0
        signal.amount = 0.02

        msg = Message(
            message_id="msg-1",
            content="test open",
            source_type=MessageSourceType.TELEGRAM,
            sender_name="test",
            sender_id="user-1",
            chat_id="123",
            timestamp=datetime.now(),
        )

        result = OrderResult(success=True, order_id="ticket-1", message="OK")

        await agent._step_notify_result(
            result=result,
            signal=signal,
            msg=msg,
            executor=mock_executor,
            is_test_mode=False,
            trace_prefix="[test] ",
        )

        mock_executor._sse_push.assert_called_once()
        event_type, data = mock_executor._sse_push.call_args[0]
        assert event_type == "trade"
        assert data["success"] is True
