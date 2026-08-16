"""Tests for SiliconMT5Executor (macOS Docker bridge mode)."""

from unittest.mock import MagicMock, patch

import pytest

from src.executor.silicon_mt5 import SiliconMT5Executor
from src.executor.base import ExchangeType


class TestSiliconMT5ExecutorInit:
    def test_init_stores_config(self):
        """Constructor stores all config values."""
        executor = SiliconMT5Executor(
            login=12345,
            password="test_pass",
            server="Broker-Demo",
            symbol="XAUUSD",
            default_amount=0.02,
        )
        assert executor.login == 12345
        assert executor.password == "test_pass"
        assert executor.server == "Broker-Demo"
        assert executor.symbol == "XAUUSD"
        assert executor.default_amount == 0.02
        assert executor._connected is False
        assert executor._mt5 is None

    def test_exchange_type(self):
        """Returns MT5 exchange type."""
        executor = SiliconMT5Executor(12345, "pass", "server")
        assert executor.exchange_type == ExchangeType.MT5

    def test_exchange_name(self):
        """Returns descriptive name."""
        executor = SiliconMT5Executor(12345, "pass", "server")
        assert "Silicon" in executor.exchange_name or "macOS" in executor.exchange_name

    def test_from_settings_disabled_returns_none(self):
        """from_settings returns None when docker_bridge is False."""
        settings = MagicMock()
        settings.executor.mt5.enabled = True
        settings.executor.mt5.docker_bridge = False
        assert SiliconMT5Executor.from_settings(settings) is None

    def test_from_settings_enabled_returns_instance(self):
        """from_settings returns instance when docker_bridge is True."""
        settings = MagicMock()
        settings.executor.mt5.enabled = True
        settings.executor.mt5.docker_bridge = True
        settings.executor.mt5.login = 12345
        settings.executor.mt5.password = "pass"
        settings.executor.mt5.server = "server"
        settings.executor.mt5.symbol = "XAUUSD"
        settings.executor.mt5.default_amount = 0.02
        result = SiliconMT5Executor.from_settings(settings)
        assert isinstance(result, SiliconMT5Executor)

    def test_get_mt5_module(self):
        """_get_mt5_module delegates to _import_silicon_mt5."""
        mock_mod = MagicMock()
        with patch("src.executor.silicon_mt5._import_silicon_mt5", return_value=mock_mod):
            executor = SiliconMT5Executor(12345, "pass", "server")
            mod = executor._get_mt5_module()
            assert mod is mock_mod


class TestSiliconMT5ExecutorConnect:
    @pytest.mark.asyncio
    async def test_connect_success(self):
        """Connect initializes MT5 via siliconmetatrader5."""
        mock_mt5 = MagicMock()
        mock_mt5.initialize.return_value = True
        mock_mt5.login.return_value = True

        with patch("src.executor.silicon_mt5._import_silicon_mt5", return_value=mock_mt5):
            executor = SiliconMT5Executor(12345, "pass", "server")
            result = await executor.connect()
            assert result is True
            assert executor._connected is True
            mock_mt5.initialize.assert_called_once()
            mock_mt5.login.assert_called_once_with(12345, "pass", "server")

    @pytest.mark.asyncio
    async def test_connect_import_error(self):
        """Connect fails gracefully when siliconmetatrader5 not installed."""
        with patch("src.executor.silicon_mt5._import_silicon_mt5", side_effect=ImportError):
            executor = SiliconMT5Executor(12345, "pass", "server")
            result = await executor.connect()
            assert result is False

    @pytest.mark.asyncio
    async def test_connect_initialize_fail(self):
        """Connect returns False when MT5 initialize fails."""
        mock_mt5 = MagicMock()
        mock_mt5.initialize.return_value = False
        mock_mt5.last_error.return_value = (1, "Init failed")

        with patch("src.executor.silicon_mt5._import_silicon_mt5", return_value=mock_mt5):
            executor = SiliconMT5Executor(12345, "pass", "server")
            result = await executor.connect()
            assert result is False
            assert executor._connected is False

    @pytest.mark.asyncio
    async def test_disconnect(self):
        """Disconnect shuts down MT5."""
        mock_mt5 = MagicMock()
        executor = SiliconMT5Executor(12345, "pass", "server")
        executor._mt5 = mock_mt5
        executor._connected = True

        await executor.disconnect()
        assert executor._connected is False
        mock_mt5.shutdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_is_connected(self):
        """is_connected returns current connection state."""
        executor = SiliconMT5Executor(12345, "pass", "server")
        assert await executor.is_connected() is False
        executor._connected = True
        assert await executor.is_connected() is True


class TestSiliconMT5ExecutorTrading:
    """Trading method tests — verify BaseMT5Executor logic through SiliconMT5Executor."""

    def _make_mock_mt5(self, positions=None):
        """Helper: create a mock mt5 module with sensible defaults."""
        mt5 = MagicMock()
        mt5.ORDER_TYPE_BUY = 0
        mt5.ORDER_TYPE_SELL = 1
        mt5.ORDER_TYPE_BUY_LIMIT = 2
        mt5.ORDER_TYPE_BUY_STOP = 3
        mt5.ORDER_TYPE_SELL_LIMIT = 4
        mt5.ORDER_TYPE_SELL_STOP = 5
        mt5.TRADE_ACTION_DEAL = 1
        mt5.TRADE_ACTION_PENDING = 5
        mt5.TRADE_ACTION_SLTP = 6
        mt5.TRADE_ACTION_REMOVE = 8
        mt5.ORDER_FILLING_FOK = 0
        mt5.ORDER_FILLING_IOC = 1
        mt5.ORDER_FILLING_RETURN = 2
        mt5.ORDER_TIME_GTC = 0
        mt5.TRADE_RETCODE_DONE = 10009
        mt5.DEAL_ENTRY_OUT = 1
        mt5.DEAL_TYPE_SELL = 1
        mt5.DEAL_REASON_SL = 1
        mt5.DEAL_REASON_TP = 2
        mt5.DEAL_REASON_CLIENT = 3
        mt5.DEAL_REASON_EXPERT = 4
        mt5.symbol_info.return_value = MagicMock(visible=True, filling_mode=1, trade_stops_level=0, point=0.01)
        mt5.symbol_info_tick.return_value = MagicMock(ask=2600.0, bid=2599.0, last=2599.5)
        mt5.positions_get.return_value = positions or []
        return mt5

    @pytest.mark.asyncio
    async def test_execute_signal_market_buy_success(self):
        """Market buy order succeeds."""
        mt5 = self._make_mock_mt5()
        mt5.order_send.return_value = MagicMock(retcode=10009, order=12345, price=2600.0, comment="done")

        executor = SiliconMT5Executor(12345, "pass", "server")
        executor._mt5 = mt5
        executor._connected = True

        from src.analyzer.base import TradingSignal, SignalType
        signal = TradingSignal(signal_type=SignalType.OPEN_LONG, amount=0.02, stop_loss=2590.0, take_profit=2610.0)
        result = await executor.execute_signal(signal)

        assert result.success is True
        assert result.order_id == "12345"

    @pytest.mark.asyncio
    async def test_execute_signal_not_connected(self):
        """Returns error when not connected."""
        executor = SiliconMT5Executor(12345, "pass", "server")

        from src.analyzer.base import TradingSignal, SignalType
        signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        result = await executor.execute_signal(signal)

        assert result.success is False
        assert "Not connected" in result.error

    @pytest.mark.asyncio
    async def test_get_positions(self):
        """Returns PositionInfo list."""
        mt5 = self._make_mock_mt5()
        pos = MagicMock()
        pos.type = mt5.ORDER_TYPE_BUY
        pos.symbol = "XAUUSD"
        pos.volume = 0.02
        pos.price_open = 2600.0
        pos.price_current = 2610.0
        pos.profit = 100.0
        mt5.positions_get.return_value = [pos]

        executor = SiliconMT5Executor(12345, "pass", "server")
        executor._mt5 = mt5
        executor._connected = True

        positions = await executor.get_positions()
        assert len(positions) == 1
        assert positions[0].direction == "long"
        assert positions[0].size == 0.02

    @pytest.mark.asyncio
    async def test_get_balance(self):
        """Returns BalanceInfo list."""
        mt5 = self._make_mock_mt5()
        info = MagicMock()
        info.currency = "USD"
        info.balance = 10000.0
        info.margin = 500.0
        mt5.account_info.return_value = info

        executor = SiliconMT5Executor(12345, "pass", "server")
        executor._mt5 = mt5
        executor._connected = True

        balances = await executor.get_balance()
        assert len(balances) == 1
        assert balances[0].currency == "USD"
        assert balances[0].available == 9500.0

    @pytest.mark.asyncio
    async def test_place_pending_order_success(self):
        """Pending order placed successfully."""
        mt5 = self._make_mock_mt5()
        mt5.order_send.return_value = MagicMock(retcode=10009, order=99999, comment="done")

        executor = SiliconMT5Executor(12345, "pass", "server")
        executor._mt5 = mt5
        executor._connected = True

        from src.analyzer.base import SignalType
        result = await executor.place_pending_order(
            signal_type=SignalType.OPEN_LONG,
            price=2580.0,
            volume=0.02,
        )
        assert result.success is True
        assert result.order_id == "99999"

    @pytest.mark.asyncio
    async def test_cancel_pending_order_success(self):
        """Cancel pending order."""
        mt5 = self._make_mock_mt5()
        mt5.order_send.return_value = MagicMock(retcode=10009, comment="done")

        executor = SiliconMT5Executor(12345, "pass", "server")
        executor._mt5 = mt5
        executor._connected = True

        result = await executor.cancel_pending_order("99999")
        assert result.success is True
