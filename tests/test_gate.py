"""单元测试 — GateEngine 风控门控"""

import pytest
from unittest.mock import AsyncMock, MagicMock

from src.agent.gate import GateEngine
from src.agent.session import SessionRegistry, SessionState, TradeSession
from src.analyzer.base import TradingSignal, SignalType
from src.executor.base import OrderResult
from src.collector.base import Message, MessageSourceType
from src.executor.mt5 import MT5Executor
from src.agent.mt5_like import MT5LikeExecutor
from datetime import datetime


# ------------------------------------------------------------------
# Shared fixtures
# ------------------------------------------------------------------

@pytest.fixture
def mock_settings():
    s = MagicMock()
    s.trading.require_sl_tp_on_open = False
    s.trading.conflict_policy = "skip"
    s.trading.entry_range_tolerance = 0.0
    s.trading.pending_ttl_seconds = 300
    s.executor.mt5.symbol = "XAUUSD"
    return s


@pytest.fixture
def registry():
    return SessionRegistry(default_ttl_seconds=300)


@pytest.fixture
def mock_notifier():
    n = MagicMock()
    n.send_naked_guard_alert = AsyncMock()
    n.send_conflict_alert = AsyncMock()
    n.send_trade_notification = AsyncMock()
    return n


@pytest.fixture
def engine(mock_settings, registry, mock_notifier):
    return GateEngine(mock_settings, registry, mock_notifier)


def _make_signal(stype=SignalType.OPEN_LONG, sl=4490.0, tp=4530.0, lo=4500.0, hi=4510.0):
    signal = TradingSignal(signal_type=stype)
    signal.entry_price = 4505.0
    signal.stop_loss = sl
    signal.take_profit = tp
    signal.entry_low = lo
    signal.entry_high = hi
    signal.amount = 0.02
    return signal


def _make_msg(msg_id="m1", content="buy now"):
    return Message(
        message_id=msg_id, content=content,
        source_type=MessageSourceType.TELEGRAM,
        sender_name="test", sender_id="user-1",
        chat_id="123", timestamp=datetime.now(),
    )


class _MockMT5LikeExecutor:
    """满足 MT5LikeExecutor Protocol 的 mock 实现（结构类型匹配）"""
    def __init__(self):
        self.symbol = "XAUUSD"
        self.default_amount = 0.02
        self.get_positions = AsyncMock(return_value=[])
        self.get_tick = AsyncMock(return_value={"ask": 4505.0, "bid": 4504.0})
        self.place_pending_order = AsyncMock()
        self.cancel_pending_order = AsyncMock()
        self.modify_position_by_ticket = AsyncMock()
        self._close_positions = AsyncMock()
        self.get_closed_deals = AsyncMock(return_value=[])
        self.get_account_equity = AsyncMock(return_value=10000.0)
        self._mt5 = MagicMock()


def _make_mt5_executor():
    return _MockMT5LikeExecutor()


# ------------------------------------------------------------------
# gate_open_signal
# ------------------------------------------------------------------

class TestGateOpenSignal:
    """gate_open_signal 门控逻辑"""

    @pytest.mark.asyncio
    async def test_sl_missing_rejects_when_required(self, engine, mock_settings):
        mock_settings.trading.require_sl_tp_on_open = True
        signal = _make_signal(sl=None, tp=4530.0)
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal,
            msg=_make_msg(), executor=MagicMock(),
        )
        assert result == "skipped"
        engine._notifier.send_naked_guard_alert.assert_called_once()

    @pytest.mark.asyncio
    async def test_tp_missing_rejects_when_required(self, engine, mock_settings):
        mock_settings.trading.require_sl_tp_on_open = True
        signal = _make_signal(sl=4490.0, tp=None)
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal,
            msg=_make_msg(), executor=MagicMock(),
        )
        assert result == "skipped"

    @pytest.mark.asyncio
    async def test_both_sl_tp_present_proceeds_guard(self, engine, mock_settings):
        mock_settings.trading.require_sl_tp_on_open = True
        signal = _make_signal(sl=4490.0, tp=4530.0)
        ex = _make_mt5_executor()
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal,
            msg=_make_msg(), executor=ex,
        )
        assert result in ("proceed", "pending")

    @pytest.mark.asyncio
    async def test_conflict_policy_skip_same_direction(self, engine, mock_settings):
        mock_settings.trading.conflict_policy = "skip"
        ex = _make_mt5_executor()
        ex.get_positions.return_value = [
            MagicMock(direction="long", symbol="XAUUSD"),
        ]
        signal = _make_signal()
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(), executor=ex,
        )
        assert result == "skipped"

    @pytest.mark.asyncio
    async def test_conflict_policy_skip_opposite_direction(self, engine, mock_settings):
        mock_settings.trading.conflict_policy = "skip"
        ex = _make_mt5_executor()
        ex.get_positions.return_value = [
            MagicMock(direction="short", symbol="XAUUSD"),
        ]
        signal = _make_signal()
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(), executor=ex,
        )
        assert result == "skipped"

    @pytest.mark.asyncio
    async def test_conflict_policy_allow_hedge_proceeds(self, engine, mock_settings):
        mock_settings.trading.conflict_policy = "allow_hedge"
        ex = _make_mt5_executor()
        ex.get_positions.return_value = [
            MagicMock(direction="short", symbol="XAUUSD"),
        ]
        signal = _make_signal()
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(), executor=ex,
        )
        assert result == "proceed"

    @pytest.mark.asyncio
    async def test_conflict_policy_reverse_same_dir_skips(self, engine, mock_settings):
        mock_settings.trading.conflict_policy = "reverse"
        ex = _make_mt5_executor()
        ex.get_positions.return_value = [
            MagicMock(direction="long", symbol="XAUUSD"),
        ]
        signal = _make_signal()
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(), executor=ex,
        )
        assert result == "skipped"

    @pytest.mark.asyncio
    async def test_price_in_range_proceed(self, engine, mock_settings):
        ex = _make_mt5_executor()
        ex.get_tick.return_value = {"ask": 4505.0, "bid": 4504.0}
        signal = _make_signal(lo=4500.0, hi=4510.0)
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(), executor=ex,
        )
        assert result == "proceed"

    @pytest.mark.asyncio
    async def test_price_below_range_pending(self, engine, mock_settings):
        ex = _make_mt5_executor()
        ex.get_tick.return_value = {"ask": 4400.0, "bid": 4399.0}
        ex.place_pending_order.return_value = OrderResult(success=True, order_id="p1", message="OK")
        signal = _make_signal(lo=4500.0, hi=4510.0)
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(), executor=ex,
        )
        assert result == "pending"

    @pytest.mark.asyncio
    async def test_no_tick_skips_since_cannot_place_pending(self, engine, mock_settings):
        ex = _make_mt5_executor()
        ex.get_tick.return_value = None  # both gate_open and place_pending get None
        signal = _make_signal(lo=4500.0, hi=4510.0)
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(), executor=ex,
        )
        assert result == "skipped"

    @pytest.mark.asyncio
    async def test_get_positions_failure_does_not_block(self, engine, mock_settings):
        ex = _make_mt5_executor()
        ex.get_positions.side_effect = ConnectionError("disconnected")
        signal = _make_signal()
        result = await engine.gate_open_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(), executor=ex,
        )
        assert result in ("proceed", "pending")


# ------------------------------------------------------------------
# handle_cancel_signal
# ------------------------------------------------------------------

class TestHandleCancelSignal:
    """handle_cancel_signal 撤单信号"""

    @pytest.mark.asyncio
    async def test_no_active_session_notifies_failure(self, engine, registry):
        ex = _make_mt5_executor()
        signal = TradingSignal(signal_type=SignalType.CANCEL)
        await engine.handle_cancel_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(),
            executor=ex, is_test_mode=False,
        )
        engine._notifier.send_trade_notification.assert_called_once()
        assert engine._notifier.send_trade_notification.call_args[1]["success"] is False

    @pytest.mark.asyncio
    async def test_pending_session_cancels_order(self, engine, registry):
        session = registry.create(
            session_id="m1", symbol="XAUUSD", direction="long",
            entry_low=4500.0, entry_high=4510.0,
            stop_loss=4490.0, take_profit=4530.0,
            volume=0.02, raw_message="buy",
        )
        registry.update_pending(session.session_id, "order-123", 4505.0)

        ex = _make_mt5_executor()
        ex.cancel_pending_order.return_value = OrderResult(success=True, order_id="order-123", message="OK")
        signal = TradingSignal(signal_type=SignalType.CANCEL)
        signal.message_id = "m1"

        await engine.handle_cancel_signal(
            trace_prefix="[t] ", signal=signal, msg=_make_msg("m1"),
            executor=ex, is_test_mode=False,
        )

        ex.cancel_pending_order.assert_called_once_with("order-123")
        assert session.state == SessionState.CANCELLED


# ------------------------------------------------------------------
# route_modification_via_session
# ------------------------------------------------------------------

class TestRouteModificationViaSession:
    """route_modification_via_session 修改信号路由"""

    @pytest.mark.asyncio
    async def test_no_active_session_returns_false(self, engine, registry):
        ex = _make_mt5_executor()
        signal = TradingSignal(signal_type=SignalType.SET_STOP_LOSS)
        signal.stop_loss = 4675.0
        result = await engine.route_modification_via_session(
            trace_prefix="[t] ", signal=signal, msg=_make_msg(),
            executor=ex,
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_filled_session_modifies_position(self, engine, registry):
        session = registry.create(
            session_id="m2", symbol="XAUUSD", direction="long",
            entry_low=4500.0, entry_high=4510.0,
            stop_loss=4490.0, take_profit=4530.0,
            volume=0.02, raw_message="buy", ttl_seconds=0,
        )
        session.state = SessionState.FILLED
        session.position_ticket = "ticket-xyz"

        ex = _make_mt5_executor()
        ex.modify_position_by_ticket.return_value = OrderResult(success=True, order_id="ticket-xyz", message="OK")

        signal = TradingSignal(signal_type=SignalType.SET_STOP_LOSS)
        signal.stop_loss = 4675.0
        signal.message_id = "m2"

        result = await engine.route_modification_via_session(
            trace_prefix="[t] ", signal=signal, msg=_make_msg("m2"),
            executor=ex,
        )
        assert result is True
        ex.modify_position_by_ticket.assert_called_once()
