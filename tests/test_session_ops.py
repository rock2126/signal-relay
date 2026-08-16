"""单元测试 — SessionOps 生命周期操作"""

import pytest
from unittest.mock import AsyncMock, MagicMock

from src.agent.session_ops import SessionOps
from src.agent.session import SessionRegistry, SessionState, TradeSession
from src.analyzer.base import TradingSignal, SignalType
from src.executor.base import OrderResult
from src.collector.base import Message, MessageSourceType
from datetime import datetime


@pytest.fixture
def registry():
    return SessionRegistry(default_ttl_seconds=300)


@pytest.fixture
def mock_notifier():
    notifier = MagicMock()
    notifier.send_trade_notification = AsyncMock()
    notifier.send_risky_alert = AsyncMock()
    return notifier


@pytest.fixture
def ops(registry, mock_notifier):
    return SessionOps(session_registry=registry, notifier=mock_notifier)


class TestRegisterSessionAfterOpen:
    """register_session_after_open"""

    @pytest.mark.asyncio
    async def test_skips_when_not_open_signal(self, ops, registry):
        signal = TradingSignal(signal_type=SignalType.CLOSE_LONG)
        result = OrderResult(success=True, order_id="ticket-1", message="OK")
        msg = _make_msg("msg-1")
        await ops.register_session_after_open(
            trace_prefix="[t] ", signal=signal, msg=msg,
            result=result, symbol="XAUUSD", is_test_mode=False,
        )
        assert len(registry._sessions) == 0

    @pytest.mark.asyncio
    async def test_skips_when_test_mode(self, ops, registry):
        signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        result = OrderResult(success=True, order_id="ticket-1", message="OK")
        msg = _make_msg("msg-1")
        await ops.register_session_after_open(
            trace_prefix="[t] ", signal=signal, msg=msg,
            result=result, symbol="XAUUSD", is_test_mode=True,
        )
        assert len(registry._sessions) == 0

    @pytest.mark.asyncio
    async def test_skips_when_no_order_id(self, ops, registry):
        signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        result = OrderResult(success=True, order_id="", message="OK")
        msg = _make_msg("msg-1")
        await ops.register_session_after_open(
            trace_prefix="[t] ", signal=signal, msg=msg,
            result=result, symbol="XAUUSD", is_test_mode=False,
        )
        assert len(registry._sessions) == 0

    @pytest.mark.asyncio
    async def test_registers_session_and_updates_filled(self, ops, registry, mock_notifier):
        signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        signal.entry_price = 4500.0
        signal.stop_loss = 4490.0
        signal.take_profit = 4530.0
        signal.amount = 0.02
        result = OrderResult(success=True, order_id="ticket-1", message="OK")
        msg = _make_msg("msg-1")

        await ops.register_session_after_open(
            trace_prefix="[t] ", signal=signal, msg=msg,
            result=result, symbol="XAUUSD", is_test_mode=False,
        )

        assert len(registry._sessions) == 1
        session = list(registry._sessions.values())[0]
        assert session.direction == "long"
        assert session.symbol == "XAUUSD"
        assert session.volume == 0.02
        assert session.state == SessionState.FILLED

    @pytest.mark.asyncio
    async def test_marks_risky_when_naked_in_message(self, ops, registry, mock_notifier):
        signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        signal.entry_price = 4500.0
        signal.stop_loss = 4490.0
        signal.take_profit = 4530.0
        signal.amount = 0.02
        result = OrderResult(success=True, order_id="ticket-1", message="naked position, SL/TP failed")
        msg = _make_msg("msg-2")

        await ops.register_session_after_open(
            trace_prefix="[t] ", signal=signal, msg=msg,
            result=result, symbol="XAUUSD", is_test_mode=False,
        )

        session = list(registry._sessions.values())[0]
        assert session.state == SessionState.RISKY
        mock_notifier.send_risky_alert.assert_called_once()

    @pytest.mark.asyncio
    async def test_exception_does_not_raise(self, ops, registry):
        signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        signal.entry_price = 4500.0
        result = OrderResult(success=True, order_id="ticket-1", message="OK")
        msg = _make_msg("msg-3")
        registry.create = MagicMock(side_effect=RuntimeError("boom"))
        # Should not raise
        await ops.register_session_after_open(
            trace_prefix="[t] ", signal=signal, msg=msg,
            result=result, symbol="XAUUSD", is_test_mode=False,
        )


class TestCloseSessionsForSignal:
    """close_sessions_for_signal"""

    def test_skips_when_not_close_signal(self, ops, registry):
        signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        session = _make_session("s1", registry)
        session.state = SessionState.FILLED

        ops.close_sessions_for_signal(signal, [{"ticket": "t1"}])
        assert session.state == SessionState.FILLED

    def test_skips_when_no_closed_positions(self, ops, registry):
        signal = TradingSignal(signal_type=SignalType.CLOSE_LONG)
        session = _make_session("s1", registry)
        session.state = SessionState.FILLED
        ops.close_sessions_for_signal(signal, [])
        assert session.state == SessionState.FILLED

    def test_marks_matching_session_closed(self, ops, registry):
        signal = TradingSignal(signal_type=SignalType.CLOSE_LONG)
        session = _make_session("s1", registry)
        session.state = SessionState.FILLED
        session.position_ticket = "ticket-xyz"

        ops.close_sessions_for_signal(signal, [{"ticket": "ticket-xyz"}])
        assert session.state == SessionState.CLOSED

    def test_does_not_mark_unrelated_session(self, ops, registry):
        signal = TradingSignal(signal_type=SignalType.CLOSE_LONG)
        s1 = _make_session("s1", registry)
        s2 = _make_session("s2", registry)
        s1.state = SessionState.FILLED
        s2.state = SessionState.FILLED
        s1.position_ticket = "t1"
        s2.position_ticket = "t2"

        ops.close_sessions_for_signal(signal, [{"ticket": "t1"}])
        assert s1.state == SessionState.CLOSED
        assert s2.state == SessionState.FILLED


def _make_msg(msg_id: str) -> Message:
    return Message(
        message_id=msg_id,
        content="test content",
        source_type=MessageSourceType.TELEGRAM,
        sender_name="test",
        sender_id="user-1",
        chat_id="123",
        timestamp=datetime.now(),
    )


def _make_session(session_id: str, registry: SessionRegistry) -> TradeSession:
    return registry.create(
        session_id=session_id,
        symbol="XAUUSD",
        direction="long",
        entry_low=4500.0,
        entry_high=4510.0,
        stop_loss=4490.0,
        take_profit=4530.0,
        volume=0.02,
        raw_message="test",
        ttl_seconds=0,
    )
