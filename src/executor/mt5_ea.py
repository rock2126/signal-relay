"""MT5 EA Bridge Executor — macOS native MT5 via shared-file protocol (no HTTP, no Docker)."""

import asyncio
import json
import time
from pathlib import Path
from typing import Optional, List, Callable, TYPE_CHECKING
from uuid import uuid4

from loguru import logger

from .base import BaseExecutor, OrderResult, PositionInfo, BalanceInfo, ExchangeType
from ..analyzer.base import TradingSignal, SignalType

if TYPE_CHECKING:
    from ..config.settings import Settings

def _detect_default_bridge_dir() -> Path:
    """Auto-detect MT5 MQL5/Files directory for current platform."""
    import platform
    home = Path.home()
    if platform.system() == "Windows":
        terminal_base = home / "AppData" / "Roaming" / "MetaQuotes" / "Terminal"
        if terminal_base.exists():
            for entry in terminal_base.iterdir():
                if entry.is_dir() and len(entry.name) == 32:
                    files_dir = entry / "MQL5" / "Files"
                    if files_dir.exists():
                        return files_dir
    # macOS Wine default
    return home / (
        "Library/Application Support/net.metaquotes.wine.metatrader5/"
        "drive_c/Program Files/MetaTrader 5/MQL5/Files"
    )

_DEFAULT_BRIDGE_DIR = _detect_default_bridge_dir()

# NOTE: _sync_read_* methods run in a thread pool (asyncio.to_thread) and
# access shared attributes (_last_heartbeat, _pending_cmd_id, _result, _loop,
# _on_deal_closed) without synchronisation. In CPython, the GIL makes single-
# attribute reads/writes atomic, so this is safe. This assumption does NOT
# hold on free-threaded Python (3.13t+) or PyPy.


class MT5EAExecutor(BaseExecutor):
    """Execute trades via MQL5 EA shared-file bridge on macOS native MT5 (Wine)."""

    def __init__(
        self,
        bridge_dir: str = "",
        symbol: str = "XAUUSD",
        default_amount: float = 0.02,
        magic: int = 234000,
        notifier: object = None,
    ):
        self.symbol = symbol
        self.default_amount = default_amount
        self._magic = magic
        self._notifier = notifier

        self._bridge_dir = Path(bridge_dir) if bridge_dir else _DEFAULT_BRIDGE_DIR
        self._bridge_dir.mkdir(parents=True, exist_ok=True)

        self._cmd_file = self._bridge_dir / "relay_cmd.json"
        self._result_file = self._bridge_dir / "relay_result.json"
        self._hb_file = self._bridge_dir / "relay_hb.json"
        self._evt_file = self._bridge_dir / "relay_evt.jsonl"

        self._last_heartbeat: Optional[dict] = None
        self._last_heartbeat_wall: float = 0.0
        self._heartbeat_ttl: float = 12.0

        self._result_event: asyncio.Event = asyncio.Event()
        self._result: Optional[dict] = None
        self._pending_cmd_id: Optional[str] = None
        self._cmd_lock: asyncio.Lock = asyncio.Lock()

        self._evt_offset: int = 0
        self._evt_max_size: int = 1024 * 1024  # truncate event file when > 1 MB
        self._poll_task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._on_deal_closed: Optional[Callable] = None
        self._sse_queues: list[asyncio.Queue] = []
        self._history_file = self._bridge_dir / "relay_history.jsonl"
        self._signal_history: list[dict] = []  # recent signals for SSE replay
        self._trade_history: list[dict] = []   # recent trades for SSE replay
        self._poll_error_count: int = 0
        self._persist_count: int = 0  # periodic truncation counter
        self._load_history()  # restore from previous session
        self._history_loaded = True  # prevent double-load in BaseExecutor.sse_subscribe

        # Track connection state
        self._consecutive_stale: int = 0
        self._max_consecutive_stale: int = 2

    # ── Factory ─────────────────────────────────────────────

    @classmethod
    def from_settings(cls, settings: "Settings") -> Optional["MT5EAExecutor"]:
        cfg = settings.executor.mt5
        if not cfg.ea_bridge:
            return None
        return cls(
            bridge_dir=cfg.ea_bridge_dir,
            symbol=cfg.symbol,
            default_amount=cfg.default_amount,
            magic=cfg.magic,
        )

    # ── Exchange identity ───────────────────────────────────

    @property
    def exchange_type(self) -> ExchangeType:
        return ExchangeType.MT5

    @property
    def exchange_name(self) -> str:
        return "mt5_ea"

    # ── Connection ───────────────────────────────────────────

    async def connect(self) -> bool:
        if not self._bridge_dir.exists():
            logger.warning(f"MT5 EA: bridge dir not found: {self._bridge_dir}")
            return False
        if not self._poll_task or self._poll_task.done():
            self._loop = asyncio.get_running_loop()
            self._poll_task = asyncio.create_task(self._poll_loop())
            logger.info(f"MT5 EA: poll loop started ({self._bridge_dir})")
        return await self.is_connected()

    async def disconnect(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()
            self._poll_task = None
        self._last_heartbeat_wall = 0.0
        self._consecutive_stale = 0

    async def is_connected(self) -> bool:
        if self._last_heartbeat_wall == 0.0:
            return False
        fresh = (time.monotonic() - self._last_heartbeat_wall) <= self._heartbeat_ttl
        if fresh:
            self._consecutive_stale = 0
            return True
        self._consecutive_stale += 1
        return self._consecutive_stale < self._max_consecutive_stale

    # ── Background poll loop ─────────────────────────────────

    async def _poll_loop(self) -> None:
        """Background: poll heartbeat, result, and event files every 500ms."""
        while True:
            try:
                await asyncio.to_thread(self._sync_read_heartbeat)
                await asyncio.to_thread(self._sync_read_result)
                await asyncio.to_thread(self._sync_read_events)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._poll_error_count += 1
                if self._poll_error_count <= 3 or self._poll_error_count % 10 == 0:
                    logger.warning(
                        f"MT5 EA poll error (count={self._poll_error_count}): {e}"
                    )
                else:
                    logger.debug(
                        f"MT5 EA poll error (count={self._poll_error_count}): {e}"
                    )
            else:
                if self._poll_error_count > 0:
                    logger.info(
                        f"MT5 EA poll recovered after {self._poll_error_count} error(s)"
                    )
                    self._poll_error_count = 0
            await asyncio.sleep(0.5)

    # ── Synchronous file readers (called via to_thread) ─────

    def _is_heartbeat_fresh(self, ts: int, file_mtime: float) -> bool:
        """Return True if heartbeat is from a live EA session.

        Accept when either:
        - ts matches Python wall clock (EA uses TimeGMT), or
        - file mtime is recent (Wine MT5 TimeCurrent() can skew ~8h vs UTC).

        Reject stale files left from a previous MT5 session (old ts AND old mtime).
        """
        now = time.time()
        ts_fresh = abs(now - ts) <= self._heartbeat_ttl
        mtime_fresh = abs(now - file_mtime) <= self._heartbeat_ttl
        return ts_fresh or mtime_fresh

    def _sync_read_heartbeat(self) -> None:
        """Read heartbeat file (called in thread pool)."""
        try:
            if not self._hb_file.exists():
                return
            file_mtime = self._hb_file.stat().st_mtime
            data = json.loads(self._hb_file.read_text(encoding="utf-8"))
            if not self._is_heartbeat_fresh(data.get("ts", 0), file_mtime):
                return
            self._last_heartbeat = data
            self._last_heartbeat_wall = time.monotonic()
            loop = self._loop
            if loop:
                loop.call_soon_threadsafe(self._sse_push, "heartbeat", data)
        except json.JSONDecodeError:
            pass  # partial write from EA, retry next cycle
        except Exception as e:
            self._poll_error_count += 1
            logger.warning(f"MT5 EA heartbeat read error: {e}")

    def _sync_read_result(self) -> None:
        """Read result file if present, validate id, signal event (called in thread pool)."""
        try:
            if not self._result_file.exists():
                return
            data = json.loads(self._result_file.read_text(encoding="utf-8"))
            received_id = data.get("id")
            if self._pending_cmd_id and received_id != self._pending_cmd_id:
                logger.warning(
                    f"MT5 EA: stale result id={received_id},"
                    f" expected={self._pending_cmd_id}"
                )
                self._result_file.unlink(missing_ok=True)
                return
            self._result = data
            self._result_file.unlink(missing_ok=True)
            if self._loop:
                self._loop.call_soon_threadsafe(self._result_event.set)
        except json.JSONDecodeError:
            pass  # file still being written, retry next cycle
        except Exception as e:
            self._poll_error_count += 1
            logger.warning(f"MT5 EA read result error: {e}")

    def _sync_read_events(self) -> None:
        """Read new lines from event file (called in thread pool)."""
        try:
            if not self._evt_file.exists():
                return
            with open(self._evt_file, "r", encoding="utf-8") as f:
                if self._evt_offset > 0:
                    f.seek(self._evt_offset)
                lines = f.readlines()
                new_offset = f.tell()
                if new_offset < self._evt_offset:
                    self._evt_offset = 0
                else:
                    self._evt_offset = new_offset
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                    if event.get("event") == "deal_closed" and self._on_deal_closed:
                        if self._loop:
                            self._loop.call_soon_threadsafe(
                                lambda coro=self._on_deal_closed(
                                    event.get("deal", {})
                                ): asyncio.create_task(coro),
                            )
                except json.JSONDecodeError:
                    pass
        except Exception as e:
            self._poll_error_count += 1
            logger.warning(f"MT5 EA read events error: {e}")
        # Truncate event file when offset exceeds max to prevent unbounded growth
        if self._evt_offset > self._evt_max_size:
            try:
                self._evt_file.unlink(missing_ok=True)
                self._evt_offset = 0
                logger.info("MT5 EA: truncated event file (>1 MB)")
            except OSError:
                pass

    # ── SSE event bus ───────────────────────────────────────

    def _load_history(self) -> None:
        """Restore recent signal/trade history from persistent file. Truncate at 200 lines."""
        try:
            if not self._history_file.exists():
                return
            lines = self._history_file.read_text(encoding="utf-8").splitlines()
            if len(lines) > 1000:
                self._history_file.write_text("\n".join(lines[-300:]) + "\n", encoding="utf-8")
                lines = lines[-300:]
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                evt = json.loads(line)
                if evt.get("type") == "signal":
                    self._signal_history.append(evt["data"])
                elif evt.get("type") == "trade":
                    self._trade_history.append(evt["data"])
        except Exception:
            pass

    def _persist_event(self, evt_type: str, data: dict) -> None:
        """Append a signal/trade event to the persistent history file. Append-only.
        Periodically truncates to keep the file bounded."""
        try:
            with open(self._history_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": evt_type, "data": data}) + "\n")
            self._persist_count += 1
            # Periodic truncation: every 50 appends, trim to ~300 lines if > 1000
            if self._persist_count % 50 == 0 and self._history_file.exists():
                lines = self._history_file.read_text(encoding="utf-8").splitlines()
                if len(lines) > 1000:
                    self._history_file.write_text("\n".join(lines[-300:]) + "\n", encoding="utf-8")
        except Exception:
            pass

    def _sse_push(self, event: str, data: dict) -> None:
        """Push event to SSE + persist to bridge-specific history file."""
        super()._sse_push(event, data)  # in-memory history + file persistence + queue push

    # ── Signal execution ────────────────────────────────────

    async def execute_signal(self, signal: TradingSignal) -> OrderResult:
        if not await self.is_connected():
            if self._notifier:
                try:
                    await self._notifier.send_text(
                        f"❌ 无法执行信号（MT5 未运行）: {signal.signal_type.value}\n"
                        "请打开 MT5 并确认 RelayBridge EA 正在运行"
                    )
                except Exception:
                    pass
            return OrderResult(success=False, error="MT5 not connected")

        async with self._cmd_lock:
            action, params = self._signal_to_cmd(signal)
            if action is None:
                return OrderResult(success=False, error=f"Unsupported: {signal.signal_type}")

            cmd_id = uuid4().hex[:8]
            cmd = {"id": cmd_id, "action": action, "params": params}
            self._result_event.clear()
            self._result = None
            self._pending_cmd_id = cmd_id

            await asyncio.to_thread(self._atomic_write_cmd, cmd)

            try:
                await asyncio.wait_for(self._result_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                self._cmd_file.unlink(missing_ok=True)
                logger.warning(
                    f"MT5 EA: timeout waiting for result of {action} (id={cmd_id})"
                )
                return OrderResult(
                    success=False, error="timeout — EA did not respond in 5s"
                )

            result = self._result or {}
            if result.get("success"):
                data = result.get("data") or {}
                return OrderResult(
                    success=True,
                    order_id=str(data.get("ticket", "")),
                    fill_price=float(data["price"]) if data.get("price") else None,
                    message=f"MT5 EA: {action} ok",
                )
            return OrderResult(
                success=False,
                error=result.get("error", "unknown"),
                message=f"MT5 EA: {action} failed",
            )

    def _atomic_write_cmd(self, cmd: dict) -> None:
        """Atomic write: tmp → rename to avoid EA reading half-written file."""
        tmp = self._cmd_file.with_name("relay_cmd.json.tmp")
        tmp.write_text(json.dumps(cmd), encoding="utf-8")
        tmp.rename(self._cmd_file)

    def _signal_to_cmd(self, signal: TradingSignal) -> tuple:
        params = {
            "symbol": getattr(signal, "symbol", None) or self.symbol,
            "volume": getattr(signal, "volume", None) or self.default_amount,
            "magic": self._magic,
        }
        st = signal.signal_type
        if st == SignalType.OPEN_LONG:
            params.update({
                "type": "buy", "sl": signal.stop_loss or 0,
                "tp": signal.take_profit or 0,
                "comment": "Relay Auto Trade", "filling": "fok",
            })
            return ("order_send", params)
        elif st == SignalType.OPEN_SHORT:
            params.update({
                "type": "sell", "sl": signal.stop_loss or 0,
                "tp": signal.take_profit or 0,
                "comment": "Relay Auto Trade", "filling": "fok",
            })
            return ("order_send", params)
        elif st == SignalType.CLOSE_LONG:
            params["direction"] = "long"
            if getattr(signal, "target_ticket", "") and getattr(signal, "close_ratio", 0) > 0:
                params["ticket"] = int(signal.target_ticket)
                # Calculate partial close volume from actual position size
                _vol = self._get_position_volume(signal.target_ticket)
                if _vol > 0:
                    params["volume"] = round(_vol * signal.close_ratio, 2)
                    return ("order_close", params)
                logger.warning(f"partial close: ticket {signal.target_ticket} not in heartbeat, skipping")
                return (None, {})
            return ("order_close_all", params)
        elif st == SignalType.CLOSE_SHORT:
            params["direction"] = "short"
            if getattr(signal, "target_ticket", "") and getattr(signal, "close_ratio", 0) > 0:
                params["ticket"] = int(signal.target_ticket)
                _vol = self._get_position_volume(signal.target_ticket)
                if _vol > 0:
                    params["volume"] = round(_vol * signal.close_ratio, 2)
                    return ("order_close", params)
                logger.warning(f"partial close: ticket {signal.target_ticket} not in heartbeat, skipping")
                return (None, {})
            return ("order_close_all", params)
        elif st == SignalType.CLOSE_ALL:
            params["direction"] = "all"
            return ("order_close_all", params)
        return (None, {})

    # ── State readers (from heartbeat cache) ─────────────────

    def _heartbeat_data(self) -> Optional[dict]:
        return self._last_heartbeat

    def _get_position_volume(self, ticket: str) -> float:
        """Get current position volume from heartbeat cache."""
        hb = self._last_heartbeat or {}
        for p in hb.get("positions", []):
            if str(p.get("ticket", "")) == str(ticket):
                return float(p.get("volume", 0))
        return 0.0

    async def get_positions(self) -> List[PositionInfo]:
        hb = self._heartbeat_data()
        if not hb:
            return []
        return [
            PositionInfo(
                symbol=p.get("symbol", ""),
                direction="long" if p.get("type") == "buy" else "short",
                size=float(p.get("volume", 0)),
                entry_price=float(p.get("price_open", 0)),
                current_price=float(p.get("price_current", 0)),
                unrealized_pnl=float(p.get("profit", 0)),
                ticket=str(p.get("ticket", "")),
            )
            for p in hb.get("positions", [])
        ]

    async def get_balance(self) -> List[BalanceInfo]:
        hb = self._heartbeat_data()
        if not hb:
            return []
        acct = hb.get("account", {})
        return [BalanceInfo(
            currency=acct.get("currency", "USD"),
            available=float(acct.get("free_margin", 0)),
            margin=float(acct.get("margin", 0)),
        )]

    async def close_all_positions(self) -> List[OrderResult]:
        result = await self.execute_signal(TradingSignal(
            signal_type=SignalType.CLOSE_ALL,
        ))
        return [result]

    # ── MT5LikeExecutor Protocol methods ────────────────────

    async def get_tick(self, symbol: str = None) -> Optional[dict]:
        hb = self._heartbeat_data()
        if not hb:
            return None
        tick = hb.get("tick", {})
        if not tick:
            return None
        return {
            "symbol": tick.get("symbol", symbol or self.symbol),
            "bid": float(tick.get("bid", 0)),
            "ask": float(tick.get("ask", 0)),
            "last": float(tick.get("last", 0)),
        }

    async def get_account_equity(self) -> float:
        hb = self._heartbeat_data()
        if not hb:
            return 0.0
        return float(hb.get("account", {}).get("equity", 0))

    async def _dispatch_cmd(self, action: str, params: dict) -> dict:
        async with self._cmd_lock:
            cmd_id = uuid4().hex[:8]
            cmd = {"id": cmd_id, "action": action, "params": params}
            self._result_event.clear()
            self._result = None
            self._pending_cmd_id = cmd_id

            await asyncio.to_thread(self._atomic_write_cmd, cmd)

            try:
                await asyncio.wait_for(self._result_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                self._cmd_file.unlink(missing_ok=True)
                return {"success": False, "error": "timeout"}
            return self._result or {"success": False, "error": "unknown"}

    async def place_pending_order(
        self, *, signal_type: SignalType, price: float, volume: float,
        sl: float = 0.0, tp: float = 0.0, ttl_seconds: int = 1800,
    ) -> OrderResult:
        if not await self.is_connected():
            return OrderResult(success=False, error="MT5 not connected")
        type_map = {SignalType.OPEN_LONG: "buy_limit", SignalType.OPEN_SHORT: "sell_limit"}
        result = await self._dispatch_cmd("order_pending", {
            "symbol": self.symbol,
            "type": type_map.get(signal_type, "buy_limit"),
            "price": price, "volume": volume, "sl": sl, "tp": tp, "magic": self._magic,
        })
        if result.get("success"):
            return OrderResult(
                success=True,
                order_id=str((result.get("data") or {}).get("ticket", "")),
            )
        return OrderResult(success=False, error=result.get("error", "timeout"))

    async def cancel_pending_order(self, order_id: str) -> OrderResult:
        if not await self.is_connected():
            return OrderResult(success=False, error="MT5 not connected")
        result = await self._dispatch_cmd("order_cancel", {"ticket": int(order_id)})
        if result.get("success"):
            return OrderResult(success=True, order_id=order_id)
        return OrderResult(success=False, error=result.get("error", "timeout"))

    async def get_pending_order(self, order_id: str) -> Optional[dict]:
        """Check if a pending order is still active via EA command. Returns None if filled/cancelled."""
        if not await self.is_connected():
            return None
        result = await self._dispatch_cmd("order_get_pending", {"ticket": int(order_id)})
        if result.get("success") and result.get("data", {}).get("exists"):
            return {"ticket": str(order_id), "status": "pending"}
        return None  # order not found = filled or cancelled

    async def modify_position_by_ticket(
        self, ticket: str, *, sl: float = 0.0, tp: float = 0.0,
    ) -> OrderResult:
        if not await self.is_connected():
            return OrderResult(success=False, error="MT5 not connected")
        result = await self._dispatch_cmd(
            "order_modify", {"ticket": int(ticket), "sl": sl, "tp": tp},
        )
        if result.get("success"):
            return OrderResult(success=True, order_id=ticket)
        return OrderResult(success=False, error=result.get("error", "timeout"))

    async def _close_positions(self, signal: TradingSignal) -> OrderResult:
        return await self.execute_signal(signal)

    async def get_closed_deals(self, from_time: int, to_time: int) -> Optional[List[dict]]:
        if not await self.is_connected():
            return None
        result = await self._dispatch_cmd(
            "history_deals_get", {"from_ts": from_time, "to_ts": to_time},
        )
        if result.get("success") and result.get("data"):
            return result["data"].get("deals", [])
        return None
