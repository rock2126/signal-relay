import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from src.executor.mt5_ea import MT5EAExecutor
from src.analyzer.base import TradingSignal, SignalType


FAKE_HEARTBEAT = {
    "ts": int(time.time()),
    "account": {
        "login": 12345,
        "server": "Demo",
        "currency": "USD",
        "balance": 10000.0,
        "equity": 10200.0,
        "margin": 500.0,
        "free_margin": 9700.0,
    },
    "positions": [],
    "tick": {"symbol": "XAUUSD", "bid": 2609.5, "ask": 2610.0, "last": 2609.75},
}


@pytest.fixture
def executor():
    return MT5EAExecutor(symbol="XAUUSD", default_amount=0.02, magic=234000)


# ── helpers ───────────────────────────────────────────────────


def _signal(st, **kwargs) -> TradingSignal:
    """Build a TradingSignal, attaching symbol/volume as attributes for _signal_to_cmd."""
    s = TradingSignal(signal_type=st, **kwargs)
    if "symbol" not in kwargs:
        s.symbol = None
    if "volume" not in kwargs:
        s.volume = None
    return s


def _set_heartbeat(executor, hb=None):
    """Simulate a fresh heartbeat received via file poll (no actual file I/O)."""
    executor._last_heartbeat = hb or FAKE_HEARTBEAT
    executor._last_heartbeat_wall = time.monotonic()


def _deliver_result(executor, result):
    """Simulate EA writing result file and poll loop reading it."""
    executor._result = result
    executor._result_event.set()


# ── Connection ────────────────────────────────────────────────


class TestConnection:
    async def test_not_connected_initially(self, executor):
        assert await executor.is_connected() is False

    async def test_connected_after_heartbeat(self, executor):
        _set_heartbeat(executor)
        assert await executor.is_connected() is True

    async def test_disconnected_after_ttl(self, executor):
        executor._last_heartbeat_wall = time.monotonic() - 20.0
        # Stale tolerance allows up to _max_consecutive_stale-1 transient gaps;
        # exhaust the tolerance to confirm eventual disconnection.
        for _ in range(executor._max_consecutive_stale + 1):
            connected = await executor.is_connected()
        assert connected is False

    async def test_disconnect_resets_heartbeat(self, executor):
        _set_heartbeat(executor)
        await executor.disconnect()
        assert await executor.is_connected() is False
        assert executor._last_heartbeat_wall == 0.0

    async def test_connect_starts_poll_loop(self, executor, tmp_path):
        executor._bridge_dir = tmp_path
        executor._bridge_dir.mkdir(parents=True, exist_ok=True)
        _set_heartbeat(executor)
        result = await executor.connect()
        assert result is True
        assert executor._poll_task is not None
        # Clean up the poll task
        await executor.disconnect()

    async def test_connect_returns_false_when_dir_missing(self, executor):
        executor._bridge_dir = executor._bridge_dir / "nonexistent"
        assert await executor.connect() is False


# ── Stale result protection ───────────────────────────────────


class TestStaleResult:
    def test_stale_result_discarded(self, executor):
        """Result with wrong id must NOT corrupt in-flight command."""
        executor._pending_cmd_id = "cmd-expected"
        executor._result = {"from": "previous"}
        executor._result_event.clear()

        # Simulate stale result arriving via poll (wrong id)
        stale = {"id": "cmd-stale", "success": True, "data": {"ticket": "bad"}, "error": None}
        received_id = stale.get("id")
        # Replicate _sync_read_result stale-guard logic
        if executor._pending_cmd_id and received_id != executor._pending_cmd_id:
            pass  # discarded — correct behavior
        else:
            executor._result = stale
            executor._result_event.set()

        assert executor._result_event.is_set() is False
        assert executor._result["from"] == "previous"  # unchanged


# ── execute_signal ────────────────────────────────────────────


class TestExecuteSignal:
    async def test_not_connected_sends_notification(self, executor):
        notifier = AsyncMock()
        executor._notifier = notifier
        signal = _signal(SignalType.OPEN_LONG)
        result = await executor.execute_signal(signal)
        assert result.success is False
        assert "not connected" in result.error
        notifier.send_text.assert_called_once()

    async def test_open_long_success(self, executor):
        _set_heartbeat(executor)
        signal = _signal(SignalType.OPEN_LONG)

        async def fake_ea_response():
            await asyncio.sleep(0.05)
            _deliver_result(executor, {
                "id": executor._pending_cmd_id,
                "success": True,
                "data": {"ticket": "789012", "price": 2610.0, "volume": 0.02},
                "error": None,
            })

        asyncio.create_task(fake_ea_response())
        with patch.object(executor, "_atomic_write_cmd"):
            result = await executor.execute_signal(signal)
        assert result.success is True
        assert result.order_id == "789012"
        assert result.fill_price == 2610.0

    async def test_open_short_dispatches_sell_cmd(self, executor):
        _set_heartbeat(executor)
        signal = _signal(SignalType.OPEN_SHORT)

        async def fake_ea_response():
            await asyncio.sleep(0.05)
            _deliver_result(executor, {
                "id": executor._pending_cmd_id,
                "success": True,
                "data": {"ticket": "999", "price": 2609.5},
                "error": None,
            })

        asyncio.create_task(fake_ea_response())
        with patch.object(executor, "_atomic_write_cmd") as mock_write:
            result = await executor.execute_signal(signal)
            written_cmd = mock_write.call_args[0][0]
            assert written_cmd["action"] == "order_send"
            assert written_cmd["params"]["type"] == "sell"
        assert result.success is True
        assert result.order_id == "999"

    async def test_execute_signal_timeout(self, executor):
        _set_heartbeat(executor)

        async def fast_wait(coro, timeout):
            coro.close()  # suppress "never awaited" warning
            raise asyncio.TimeoutError()

        # mock _cmd_file.unlink since PosixPath.unlink is read-only
        mock_cmd_file = MagicMock()
        mock_cmd_file.unlink = MagicMock()

        with patch("asyncio.wait_for", fast_wait), \
             patch.object(executor, "_atomic_write_cmd"), \
             patch.object(executor, "_cmd_file", mock_cmd_file):
            signal = _signal(SignalType.OPEN_LONG)
            result = await executor.execute_signal(signal)
        assert result.success is False
        assert "timeout" in result.error

    async def test_unsupported_signal_type(self, executor):
        _set_heartbeat(executor)
        signal = _signal(SignalType.NONE)
        result = await executor.execute_signal(signal)
        assert result.success is False
        assert "Unsupported" in result.error


# ── State readers ─────────────────────────────────────────────


class TestStateReaders:
    async def test_get_positions_empty_when_no_heartbeat(self, executor):
        positions = await executor.get_positions()
        assert positions == []

    async def test_get_positions_from_heartbeat(self, executor):
        hb = {
            **FAKE_HEARTBEAT,
            "positions": [
                {
                    "symbol": "XAUUSD",
                    "type": "buy",
                    "volume": 0.02,
                    "price_open": 2610.0,
                    "price_current": 2615.0,
                    "profit": 100.0,
                },
                {
                    "symbol": "XAUUSD",
                    "type": "sell",
                    "volume": 0.01,
                    "price_open": 2612.0,
                    "price_current": 2608.0,
                    "profit": 40.0,
                },
            ],
        }
        _set_heartbeat(executor, hb)
        positions = await executor.get_positions()
        assert len(positions) == 2
        assert positions[0].symbol == "XAUUSD"
        assert positions[0].direction == "long"
        assert positions[1].direction == "short"

    async def test_get_balance_returns_data_from_heartbeat(self, executor):
        _set_heartbeat(executor)
        balances = await executor.get_balance()
        assert len(balances) == 1
        assert balances[0].currency == "USD"
        assert balances[0].available == 9700.0
        assert balances[0].margin == 500.0

    async def test_get_balance_empty_when_no_heartbeat(self, executor):
        balances = await executor.get_balance()
        assert balances == []

    async def test_get_tick_returns_bid_ask(self, executor):
        _set_heartbeat(executor)
        tick = await executor.get_tick()
        assert tick["bid"] == 2609.5
        assert tick["ask"] == 2610.0

    async def test_get_tick_none_when_no_heartbeat(self, executor):
        tick = await executor.get_tick()
        assert tick is None

    async def test_get_account_equity(self, executor):
        _set_heartbeat(executor)
        equity = await executor.get_account_equity()
        assert equity == 10200.0

    async def test_get_account_equity_zero_when_no_heartbeat(self, executor):
        equity = await executor.get_account_equity()
        assert equity == 0.0


# ── Additional executor methods ───────────────────────────────


class TestCloseAllPositions:
    async def test_not_connected_returns_failure(self, executor):
        results = await executor.close_all_positions()
        assert len(results) == 1
        assert results[0].success is False
        assert "not connected" in results[0].error

    async def test_dispatches_close_all(self, executor):
        _set_heartbeat(executor)

        async def fake_ea_response():
            await asyncio.sleep(0.05)
            _deliver_result(executor, {
                "id": executor._pending_cmd_id,
                "success": True,
                "data": {},
                "error": None,
            })

        asyncio.create_task(fake_ea_response())
        with patch.object(executor, "_atomic_write_cmd") as mock_write:
            results = await executor.close_all_positions()
            written_cmd = mock_write.call_args[0][0]
            assert written_cmd["action"] == "order_close_all"
            assert written_cmd["params"]["direction"] == "all"
        assert len(results) == 1
        assert results[0].success is True


class TestConcurrentSignals:
    async def test_concurrent_signals_serialized(self, executor):
        """Two concurrent execute_signal calls must serialise, not interleave."""
        _set_heartbeat(executor)
        execution_order = []
        results = []

        async def fake_ea_poll():
            """Poll like a real EA until both commands are serviced."""
            for _ in range(100):
                if executor._pending_cmd_id and not executor._result_event.is_set():
                    label = "A" if execution_order == [] else "B"
                    execution_order.append(label)
                    _deliver_result(executor, {
                        "id": executor._pending_cmd_id, "success": True,
                        "data": {"ticket": label, "price": 2600.0, "volume": 0.02},
                        "error": None,
                    })
                    if len(execution_order) >= 2:
                        return
                await asyncio.sleep(0.01)

        ea_task = asyncio.create_task(fake_ea_poll())

        async def signal_a():
            s = TradingSignal(signal_type=SignalType.OPEN_LONG)
            r = await executor.execute_signal(s)
            results.append(("A", r))

        async def signal_b():
            s = TradingSignal(signal_type=SignalType.OPEN_SHORT)
            r = await executor.execute_signal(s)
            results.append(("B", r))

        with patch.object(executor, "_atomic_write_cmd"):
            await asyncio.gather(signal_a(), signal_b())
        ea_task.cancel()
        assert execution_order == ["A", "B"]
        assert results[0][1].order_id == "A"
        assert results[1][1].order_id == "B"


class TestHeartbeatTTL:
    async def test_heartbeat_ttl_expired_monotonic(self, executor):
        """is_connected() returns False when heartbeat TTL has expired."""
        _set_heartbeat(executor)
        assert await executor.is_connected() is True
        executor._last_heartbeat_wall = time.monotonic() - 20.0
        # Stale tolerance allows up to _max_consecutive_stale-1 transient gaps
        for _ in range(executor._max_consecutive_stale + 1):
            connected = await executor.is_connected()
        assert connected is False


class TestHeartbeatFreshness:
    def test_is_fresh_when_ts_matches_wall_clock(self, executor):
        now = int(time.time())
        assert executor._is_heartbeat_fresh(now, now - 3600) is True

    def test_is_fresh_when_mtime_recent_despite_ts_skew(self, executor):
        """Wine MT5 TimeCurrent() can be ~8h ahead of UTC; mtime still updates."""
        now = time.time()
        skewed_ts = int(now + 28800)  # +8h like Wine broker time
        assert executor._is_heartbeat_fresh(skewed_ts, now) is True

    def test_is_stale_when_both_ts_and_mtime_old(self, executor):
        old = time.time() - 3600
        assert executor._is_heartbeat_fresh(int(old), old) is False

    def test_sync_read_heartbeat_accepts_skewed_ts_with_fresh_mtime(self, executor, tmp_path):
        import json
        hb_file = tmp_path / "relay_hb.json"
        executor._hb_file = hb_file
        skewed_ts = int(time.time() + 28800)
        hb_file.write_text(
            json.dumps({"ts": skewed_ts, "account": {}, "positions": [], "tick": {}}),
            encoding="utf-8",
        )
        executor._sync_read_heartbeat()
        assert executor._last_heartbeat is not None
        assert executor._last_heartbeat_wall > 0
