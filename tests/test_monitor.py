"""单元测试 — AgentMonitor 错误处理"""

import pytest
from unittest.mock import AsyncMock, MagicMock

from src.agent.monitor import AgentMonitor
from src.agent.state import AgentState
from src.agent.session import SessionRegistry, SessionState, TradeSession
from src.executor.mt5 import MT5Executor


class TestMonitorErrorHandling:
    """AgentMonitor 错误处理测试"""

    @pytest.fixture
    def mock_executor(self):
        executor = MagicMock(spec=MT5Executor)
        executor.get_positions = AsyncMock()
        executor.get_pending_order = AsyncMock()
        executor.cancel_pending_order = AsyncMock()
        executor.is_connected = AsyncMock(return_value=True)
        return executor

    @pytest.fixture
    def state(self):
        return AgentState()

    @pytest.fixture
    def registry(self):
        return SessionRegistry(default_ttl_seconds=300)

    @pytest.fixture
    def mock_notifier(self):
        notifier = MagicMock()
        notifier.send_pending_filled_notification = AsyncMock()
        return notifier

    @pytest.fixture
    def monitor(self, mock_executor, state, registry, mock_notifier):
        return AgentMonitor(mock_executor, state, registry, mock_notifier)

    @pytest.mark.asyncio
    async def test_get_positions_failure_skips_sync(self, monitor, mock_executor, registry):
        """H1: get_positions 失败时不应将 pending session 标记为 EXPIRED"""
        session = TradeSession(
            session_id="test-session-1",
            symbol="XAUUSD",
            direction="long",
            entry_low=4500.0,
            entry_high=4510.0,
            stop_loss=4490.0,
            take_profit=4530.0,
            volume=0.02,
            raw_message="test",
        )
        session.pending_order_id = "order-123"
        session.state = SessionState.PENDING
        registry._sessions[session.session_id] = session

        mock_executor.get_positions.side_effect = ConnectionError("MT5 disconnected")
        mock_executor.get_pending_order.return_value = None

        await monitor.sync_pending_sessions()

        assert session.state == SessionState.PENDING, (
            f"Expected PENDING but got {session.state}: "
            "get_positions failure should NOT corrupt session state"
        )
