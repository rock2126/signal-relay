"""MT5 trading executor base class — shared logic for MetaTrader 5 executors."""

from abc import abstractmethod
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional

from loguru import logger

from .base import BaseExecutor, OrderResult, PositionInfo, BalanceInfo, ExchangeType
from ..analyzer.base import TradingSignal, SignalType

# MT5 magic number — identifies orders placed by this system.
# Override via config if multiple strategies share an account.
DEFAULT_MT5_MAGIC = 234000


class BaseMT5Executor(BaseExecutor):
    """Base class for MetaTrader 5 executors.

    Contains all common MT5 trading logic shared across executor implementations
    (native MetaTrader5 package and siliconmetatrader5 Docker bridge).

    Subclasses must override:
        _get_mt5_module()  — return the MT5 module for constant access
        from_settings()    — factory from Settings
        exchange_name      — human-readable exchange name (property)
        connect()          — establish connection
        disconnect()       — tear down connection
    """

    # ── Hooks subclasses must override ──────────────────────────────

    @abstractmethod
    def _get_mt5_module(self):
        """Return the MetaTrader5 module for constant access.

        Used as a fallback in _get_filling_mode() when self._mt5 is None,
        and by subclasses in connect() to obtain the correct MT5 package.
        """
        ...

    @classmethod
    @abstractmethod
    def from_settings(cls, settings):
        """Build executor from Settings. Subclasses must implement."""
        ...

    @property
    @abstractmethod
    def exchange_name(self) -> str:
        ...

    @abstractmethod
    async def connect(self) -> bool:
        ...

    @abstractmethod
    async def disconnect(self) -> None:
        ...

    # ── Constructor ─────────────────────────────────────────────────

    def __init__(
        self,
        login: int,
        password: str,
        server: str,
        symbol: str = "XAUUSD",
        default_amount: float = 0.02,
        magic: int = DEFAULT_MT5_MAGIC,
    ):
        self.login = login
        self.password = password
        self.server = server
        self.symbol = symbol
        self.default_amount = default_amount
        self._magic = magic
        self._mt5 = None
        self._connected = False

    # ── Properties ──────────────────────────────────────────────────

    @property
    def exchange_type(self) -> ExchangeType:
        return ExchangeType.MT5

    async def is_connected(self) -> bool:
        return self._connected

    # ── Symbol / order helpers ──────────────────────────────────────

    def _get_filling_mode(self, symbol: str):
        """Get the broker-supported filling mode.

        Uses _get_mt5_module() as fallback when self._mt5 is None,
        so this method NEVER returns None.

        filling_mode bitmask: 0=unsupported, 1=FOK (bit 0), 2=IOC (bit 1), 4=RETURN (bit 2)
        Prefer FOK (fill-or-kill), then IOC (immediate-or-cancel).
        """
        if not self._mt5:
            mt5_mod = self._get_mt5_module()
            return mt5_mod.ORDER_FILLING_FOK

        symbol_info = self._mt5.symbol_info(symbol)
        if symbol_info is None:
            return self._mt5.ORDER_FILLING_FOK

        filling_mode = getattr(symbol_info, "filling_mode", 0)
        if filling_mode & 1:  # FOK
            return self._mt5.ORDER_FILLING_FOK
        elif filling_mode & 2:  # IOC
            return self._mt5.ORDER_FILLING_IOC
        elif filling_mode & 4:  # RETURN
            return self._mt5.ORDER_FILLING_RETURN
        return self._mt5.ORDER_FILLING_FOK  # default

    def _validate_sl_tp(self, signal_type, tick, sl: float, tp: float) -> tuple[float, float]:
        """Validate stop-loss / take-profit values against broker constraints.

        Raises ValueError if SL/TP is on the wrong side of the entry price.
        Silently clamps SL/TP to 0 if within the broker's minimum distance.
        """
        mt5 = self._mt5
        if not mt5:
            return sl, tp

        # Get stops_level (broker's minimum stop distance, in points)
        symbol_info = mt5.symbol_info(self.symbol)
        stops_level = getattr(symbol_info, "trade_stops_level", 0) if symbol_info else 0
        point = getattr(symbol_info, "point", 0) if symbol_info else 0
        min_distance = stops_level * point if stops_level and point else 0

        if signal_type == SignalType.OPEN_LONG:
            price = tick.ask
            # SL must be below entry, TP must be above entry
            if sl > 0:
                if sl >= price:
                    raise ValueError(f"SL {sl} must be below entry price {price} for long position")
                if min_distance and (price - sl) < min_distance:
                    logger.warning(f"SL distance {price - sl:.2f} < minimum {min_distance:.2f}, removing SL")
                    sl = 0.0
            if tp > 0:
                if tp <= price:
                    raise ValueError(f"TP {tp} must be above entry price {price} for long position")
                if min_distance and (tp - price) < min_distance:
                    logger.warning(f"TP distance {tp - price:.2f} < minimum {min_distance:.2f}, removing TP")
                    tp = 0.0

        elif signal_type == SignalType.OPEN_SHORT:
            price = tick.bid
            # SL must be above entry, TP must be below entry
            if sl > 0:
                if sl <= price:
                    raise ValueError(f"SL {sl} must be above entry price {price} for short position")
                if min_distance and (sl - price) < min_distance:
                    logger.warning(f"SL distance {sl - price:.2f} < minimum {min_distance:.2f}, removing SL")
                    sl = 0.0
            if tp > 0:
                if tp >= price:
                    raise ValueError(f"TP {tp} must be below entry price {price} for short position")
                if min_distance and (price - tp) < min_distance:
                    logger.warning(f"TP distance {price - tp:.2f} < minimum {min_distance:.2f}, removing TP")
                    tp = 0.0

        return sl, tp

    def _validate_sl_tp_for_position(self, position, sl: float, tp: float) -> tuple[bool, str]:
        """Direction-aware validation: check sl/tp against an existing position.

        Long:  SL <= entry (breakeven stop allowed), TP > entry
        Short: SL >= entry, TP < entry
        """
        if not self._mt5:
            return True, ""
        mt5 = self._mt5
        entry = float(position.price_open)
        is_long = position.type == mt5.ORDER_TYPE_BUY

        if sl > 0:
            if is_long and sl > entry:
                return False, f"long SL {sl} must be <= entry {entry}"
            if not is_long and sl < entry:
                return False, f"short SL {sl} must be >= entry {entry}"
        if tp > 0:
            if is_long and tp <= entry:
                return False, f"long TP {tp} must be > entry {entry}"
            if not is_long and tp >= entry:
                return False, f"short TP {tp} must be < entry {entry}"
        return True, ""

    # ── Pending order helper (entry-range → limit/stop) ──────────────

    async def _execute_signal_pending(
        self, signal: TradingSignal, ttl_seconds: int = 3600,
    ) -> OrderResult:
        """Place a pending order for a signal that specifies an entry price range.

        Computes the limit price using the same logic as
        :class:`GateEngine.place_pending_and_register`: pick the edge
        of ``[entry_low, entry_high]`` closest to the current market
        price, then delegate to :meth:`place_pending_order`.
        """
        tick = await self.get_tick(self.symbol)
        if tick is None:
            return OrderResult(success=False, error="Failed to get tick for pending order")

        lo = signal.entry_low or 0.0
        hi = signal.entry_high or 0.0

        # Price selection (same logic as gate.py :meth:`place_pending_and_register`)
        if signal.signal_type == SignalType.OPEN_LONG:
            ref = tick["ask"]
            planned = hi if ref > hi else (lo if ref < lo else ref)
        else:
            ref = tick["bid"]
            planned = lo if ref < lo else (hi if ref > hi else ref)

        volume = signal.amount if signal.amount else self.default_amount
        sl = signal.stop_loss or 0.0
        tp = signal.take_profit or 0.0

        result = await self.place_pending_order(
            signal_type=signal.signal_type,
            price=planned,
            volume=volume,
            sl=sl,
            tp=tp,
            ttl_seconds=ttl_seconds,
        )

        if result.success:
            result.is_pending = True
            result.fill_price = planned  # propagate planned price for session + notification

        return result

    # ── Signal execution ────────────────────────────────────────────

    async def execute_signal(self, signal: TradingSignal) -> OrderResult:
        """Execute a trading signal.

        Handles: OPEN_LONG, OPEN_SHORT, CLOSE_LONG, CLOSE_SHORT, CLOSE_ALL,
        SET_STOP_LOSS, SET_TAKE_PROFIT.

        Includes SL/TP post-open attach logic: if the broker drops SL/TP
        due to stops_level constraints, this method retries the modify
        after the position is filled.
        """
        if not self._connected:
            return OrderResult(success=False, error="Not connected to MT5")

        try:
            mt5 = self._mt5

            # Get symbol info
            symbol_info = mt5.symbol_info(self.symbol)
            if symbol_info is None:
                return OrderResult(success=False, error=f"Symbol {self.symbol} not found")

            # Ensure symbol is visible in Market Watch
            if not symbol_info.visible:
                mt5.symbol_select(self.symbol, True)

            # Detect broker-supported filling mode
            filling_type = self._get_filling_mode(self.symbol)

            # Close / modify: bypass SL/TP validation and avoid UnboundLocalError
            if signal.signal_type in (SignalType.CLOSE_LONG, SignalType.CLOSE_SHORT, SignalType.CLOSE_ALL):
                return await self._close_positions(signal)
            if signal.signal_type == SignalType.SET_STOP_LOSS:
                return await self._modify_position(sl=signal.stop_loss or 0.0)
            if signal.signal_type == SignalType.SET_TAKE_PROFIT:
                return await self._modify_position(tp=signal.take_profit or 0.0)
            if signal.signal_type not in (SignalType.OPEN_LONG, SignalType.OPEN_SHORT):
                return OrderResult(success=False, error="Unknown signal type")

            # ── Entry range → pending order (not market) ──────────────
            if signal.has_entry_range:
                return await self._execute_signal_pending(signal)

            # ── Market order (OPEN_LONG / OPEN_SHORT) ───────────────
            tick = mt5.symbol_info_tick(self.symbol)
            if tick is None:
                return OrderResult(success=False, error="Failed to get tick")

            volume = signal.amount if signal.amount else self.default_amount
            sl = signal.stop_loss if signal.stop_loss else 0.0
            tp = signal.take_profit if signal.take_profit else 0.0
            sl, tp = self._validate_sl_tp(signal.signal_type, tick, sl, tp)

            if signal.signal_type == SignalType.OPEN_LONG:
                # Open long
                request = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "symbol": self.symbol,
                    "volume": volume,
                    "type": mt5.ORDER_TYPE_BUY,
                    "price": tick.ask,
                    "sl": sl,
                    "tp": tp,
                    "deviation": 20,
                    "magic": self._magic,
                    "comment": "Relay Auto Trade",
                    "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": filling_type,
                }
            else:
                # OPEN_SHORT
                request = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "symbol": self.symbol,
                    "volume": volume,
                    "type": mt5.ORDER_TYPE_SELL,
                    "price": tick.bid,
                    "sl": sl,
                    "tp": tp,
                    "deviation": 20,
                    "magic": self._magic,
                    "comment": "Relay Auto Trade",
                    "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": filling_type,
                }

            # Send order
            result = mt5.order_send(request)

            if result is None:
                error_code, error_msg = mt5.last_error()
                logger.error(f"order_send returned None: {error_code} - {error_msg}")
                # Parameter errors do not trigger reconnect
                if error_msg and ("Invalid" in str(error_msg) and ("sl" in str(error_msg) or "tp" in str(error_msg))):
                    return OrderResult(success=False, error=str(error_msg))

                # Only attempt reconnect for suspected connection/session errors
                logger.warning(f"Possible connection issue, attempting reconnect...")
                self._connected = False
                reconnected = await self.connect()
                if reconnected:
                    mt5 = self._mt5
                    # Refresh tick and price after reconnect
                    tick = mt5.symbol_info_tick(self.symbol)
                    if tick is None:
                        return OrderResult(success=False, error="Failed to get tick after reconnect")
                    if signal.signal_type in (SignalType.OPEN_LONG, SignalType.OPEN_SHORT):
                        request["price"] = tick.bid if signal.signal_type == SignalType.OPEN_SHORT else tick.ask
                    result = mt5.order_send(request)
                    if result is None:
                        error_code, error_msg = mt5.last_error()
                        return OrderResult(success=False, error=f"order_send still None after reconnect: {error_code} - {error_msg}")
                else:
                    return OrderResult(success=False, error=f"order_send returned None and reconnect failed: {error_code} - {error_msg}")

            if result.retcode != mt5.TRADE_RETCODE_DONE:
                logger.error(f"Order failed: {result.retcode} - {result.comment}")
                return OrderResult(success=False, error=f"{result.retcode}: {result.comment}")

            logger.info(f"Order success: {result.order}")

            # ★ SL/TP post-open attach: _validate_sl_tp may have cleared SL/TP
            # due to stops_level; if the original signal requested SL/TP but the
            # filled position doesn't have them, retry via modify.
            desired_sl = signal.stop_loss or 0.0
            desired_tp = signal.take_profit or 0.0
            try:
                new_pos = mt5.positions_get(symbol=self.symbol) or []
                my_pos = None
                # Primary: exact ticket match
                for p in new_pos:
                    if str(p.ticket) == str(result.order):
                        my_pos = p
                        break
                # Fallback: magic + recent time window (broker may reassign ticket)
                if my_pos is None:
                    now_ts = int(datetime.now(tz=timezone.utc).timestamp())
                    for p in new_pos:
                        if getattr(p, "magic", 0) == self._magic and getattr(p, "time", 0) >= now_ts - 10:
                            logger.warning(
                                f"Ticket {result.order} not found in positions, "
                                f"matched by magic={self._magic} + time (ticket={p.ticket})"
                            )
                            my_pos = p
                            break
                if my_pos and (desired_sl > 0 or desired_tp > 0):
                    missing_sl = desired_sl > 0 and (my_pos.sl == 0 or abs(my_pos.sl - desired_sl) > 0.01)
                    missing_tp = desired_tp > 0 and (my_pos.tp == 0 or abs(my_pos.tp - desired_tp) > 0.01)
                    if missing_sl or missing_tp:
                        logger.warning(
                            f"SL/TP not attached on open (ticket={my_pos.ticket}): "
                            f"want sl={desired_sl} tp={desired_tp}, got sl={my_pos.sl} tp={my_pos.tp}, retrying modify"
                        )
                        modify_res = await self.modify_position_by_ticket(
                            str(my_pos.ticket),
                            sl=desired_sl if missing_sl else 0.0,
                            tp=desired_tp if missing_tp else 0.0,
                        )
                        if not modify_res.success:
                            logger.error(f"SL/TP retry failed: {modify_res.error}")
                            # Do not auto-close; core layer decides based on message
                            return OrderResult(
                                success=True,
                                order_id=str(result.order),
                                message=f"Order filled at {result.price} (naked: {modify_res.error})",
                            )
            except Exception as e:
                logger.warning(f"SL/TP post-open attach check failed: {e}")

            # Get real fill price (MT5 order_send result.price may be 0)
            fill_price = getattr(result, "price", 0) or 0
            if fill_price == 0:
                try:
                    for p in (mt5.positions_get(symbol=self.symbol) or []):
                        if str(p.ticket) == str(result.order):
                            fill_price = p.price_open
                            break
                except Exception:
                    pass

            price_str = f"{fill_price}" if fill_price > 0 else "unknown"
            return OrderResult(
                success=True,
                order_id=str(result.order),
                fill_price=fill_price if fill_price > 0 else None,
                message=f"Order filled at {price_str}",
            )

        except Exception as e:
            logger.error(f"Execute signal failed: {e}")
            return OrderResult(success=False, error=str(e))

    async def _close_positions(self, signal: TradingSignal) -> OrderResult:
        """Close positions, collecting pre-close details (entry price, P&L)."""
        mt5 = self._mt5
        positions = mt5.positions_get(symbol=self.symbol)

        if not positions:
            return OrderResult(success=False, error="No positions to close")

        closed_count = 0
        closed_details: list[dict] = []
        for position in positions:
            if signal.signal_type == SignalType.CLOSE_LONG and position.type != mt5.ORDER_TYPE_BUY:
                continue
            if signal.signal_type == SignalType.CLOSE_SHORT and position.type != mt5.ORDER_TYPE_SELL:
                continue

            # Record position info before closing (position object gone after close)
            # profit is floating P&L before close; approximate due to slippage/commission
            direction = "long" if position.type == mt5.ORDER_TYPE_BUY else "short"
            pos_info = {
                "ticket": str(position.ticket),
                "symbol": position.symbol,
                "direction": direction,
                "volume": position.volume,
                "open_price": position.price_open,
                "profit": position.profit,
            }

            tick = mt5.symbol_info_tick(self.symbol)
            if tick is None:
                logger.error(f"Failed to get tick for {self.symbol}")
                continue
            if position.type == mt5.ORDER_TYPE_BUY:
                close_type = mt5.ORDER_TYPE_SELL
                price = tick.bid
            else:
                close_type = mt5.ORDER_TYPE_BUY
                price = tick.ask

            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": self.symbol,
                "volume": position.volume,
                "position": position.ticket,
                "type": close_type,
                "price": price,
                "deviation": 20,
                "magic": self._magic,
                "comment": "Relay Close Position",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._get_filling_mode(self.symbol),
            }

            result = mt5.order_send(request)
            if result is None:
                logger.warning(f"order_send returned None for position {position.ticket}, skipping")
                continue
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                closed_count += 1
                pos_info["close_price"] = price
                closed_details.append(pos_info)
                logger.info(
                    f"Position {position.ticket} closed: "
                    f"{direction} {position.volume} @ {position.price_open} -> {price}, P&L={position.profit:+.2f}"
                )
            else:
                logger.error(
                    f"Failed to close position {position.ticket}: "
                    f"retcode={result.retcode}, comment={getattr(result, 'comment', 'N/A')}"
                )

        if closed_count > 0:
            return OrderResult(
                success=True,
                message=f"Closed {closed_count} positions",
                closed_positions=closed_details,
            )
        else:
            return OrderResult(success=False, error="No positions matched")

    async def _modify_position(self, sl: float = 0, tp: float = 0) -> OrderResult:
        """Modify SL/TP for all positions on the configured symbol (legacy).

        Note: prefer modify_position_by_ticket() for precise per-ticket control
        (used by TradeSession). This method is retained for historical paths
        and fallback scenarios.
        """
        mt5 = self._mt5
        positions = mt5.positions_get(symbol=self.symbol)

        if not positions:
            return OrderResult(success=False, error="No positions to modify")

        modified_count = 0
        for position in positions:
            # Direction-aware guard: reject TP below entry for long, etc.
            if sl > 0 or tp > 0:
                ok, reason = self._validate_sl_tp_for_position(position, sl, tp)
                if not ok:
                    logger.warning(
                        f"Skip modify position {position.ticket}: {reason} "
                        f"(type={position.type}, entry={position.price_open}, sl={sl}, tp={tp})"
                    )
                    continue

            request = {
                "action": mt5.TRADE_ACTION_SLTP,
                "symbol": self.symbol,
                "position": position.ticket,
                "sl": sl if sl > 0 else position.sl,
                "tp": tp if tp > 0 else position.tp,
            }

            result = mt5.order_send(request)
            if result is None:
                logger.warning(f"order_send returned None for position {position.ticket}, skipping")
                continue
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                modified_count += 1
                logger.info(f"Position {position.ticket} modified: SL={sl}, TP={tp}")
            else:
                logger.error(f"Failed to modify position {position.ticket}: {result.comment}")

        if modified_count > 0:
            parts = []
            if sl > 0:
                parts.append(f"SL={sl}")
            if tp > 0:
                parts.append(f"TP={tp}")
            return OrderResult(success=True, message=f"{', '.join(parts)} set for {modified_count} positions")
        else:
            return OrderResult(success=False, error="Failed to modify positions")

    async def modify_position_by_ticket(
        self,
        ticket: str,
        *,
        sl: float = 0.0,
        tp: float = 0.0,
    ) -> OrderResult:
        """Modify SL/TP for a specific position by ticket (TradeSession path).

        Returns success=False when:
        - Ticket not found (position may have been closed)
        - Direction-aware validation fails (wrong-side SL/TP)
        - Broker rejects (stops_level / stale price)
        """
        if not self._connected:
            return OrderResult(success=False, error="Not connected to MT5")
        mt5 = self._mt5
        try:
            tk = int(ticket)
        except (TypeError, ValueError):
            return OrderResult(success=False, error=f"invalid ticket: {ticket}")
        positions = mt5.positions_get(ticket=tk) or []
        if not positions:
            return OrderResult(success=False, error=f"position {ticket} not found")
        position = positions[0]

        ok, reason = self._validate_sl_tp_for_position(position, sl, tp)
        if not ok:
            return OrderResult(success=False, error=f"direction mismatch: {reason}")

        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": position.symbol,
            "position": position.ticket,
            "sl": sl if sl > 0 else position.sl,
            "tp": tp if tp > 0 else position.tp,
        }
        result = mt5.order_send(request)
        if result is None:
            err_code, err_msg = mt5.last_error()
            return OrderResult(success=False, error=f"order_send None: {err_code}-{err_msg}")
        if result.retcode != mt5.TRADE_RETCODE_DONE:
            return OrderResult(success=False, error=f"{result.retcode}: {result.comment}")
        return OrderResult(
            success=True,
            order_id=str(position.ticket),
            message=f"ticket {position.ticket} SL={sl} TP={tp}",
        )

    # ── Market data ─────────────────────────────────────────────────

    async def get_tick(self, symbol: Optional[str] = None) -> Optional[dict]:
        """Get latest tick for a symbol (used by core price gating)."""
        if not self._connected:
            return None
        mt5 = self._mt5
        sym = symbol or self.symbol
        tick = mt5.symbol_info_tick(sym)
        if tick is None:
            return None
        return {"bid": float(tick.bid), "ask": float(tick.ask), "last": float(getattr(tick, "last", 0))}

    async def get_account_equity(self) -> float:
        """Get current account equity."""
        if not self._connected or not self._mt5:
            return 0.0
        mt5 = self._mt5
        info = mt5.account_info()
        if not info:
            return 0.0
        return float(getattr(info, "equity", 0))

    # ── Pending orders ──────────────────────────────────────────────

    async def place_pending_order(
        self,
        *,
        signal_type: SignalType,
        price: float,
        volume: float,
        sl: float = 0.0,
        tp: float = 0.0,
        ttl_seconds: int = 1800,
        comment: str = "Relay Pending",
    ) -> OrderResult:
        """Place an MT5 native pending order (ORDER_TIME_GTC).

        TTL expiry is enforced client-side: _sync_pending_sessions detects
        expired TradeSession and calls cancel_pending_order.

        Type selection (core layer decides via callback strategy):
        - Long:  BUY_LIMIT (below current) or BUY_STOP (above current)
        - Short: SELL_LIMIT (above current) or SELL_STOP (below current)
        """
        if not self._connected:
            return OrderResult(success=False, error="Not connected to MT5")
        mt5 = self._mt5
        tick = mt5.symbol_info_tick(self.symbol)
        if tick is None:
            return OrderResult(success=False, error="Failed to get tick")
        # Select pending sub-type based on signal_type + price vs current
        order_type = self._select_pending_type(signal_type, price, tick)
        if order_type is None:
            return OrderResult(
                success=False,
                error=f"cannot select pending type for {signal_type.value} @ {price} "
                      f"(ask={tick.ask}, bid={tick.bid})"
            )

        # SL/TP validation (use price as entry for pending orders)
        fake_tick = SimpleNamespace(ask=price, bid=price)
        # _validate_sl_tp open_long/open_short logic matches pending semantics
        sl, tp = self._validate_sl_tp(signal_type, fake_tick, sl, tp)

        request: dict = {
            "action": mt5.TRADE_ACTION_PENDING,
            "symbol": self.symbol,
            "volume": volume,
            "type": order_type,
            "price": price,
            "sl": sl,
            "tp": tp,
            "deviation": 20,
            "magic": self._magic,
            "comment": comment,
            "type_filling": self._get_filling_mode(self.symbol),
            "type_time": mt5.ORDER_TIME_GTC,
        }

        result = mt5.order_send(request)
        if result is None:
            err_code, err_msg = mt5.last_error()
            return OrderResult(success=False, error=f"order_send None: {err_code}-{err_msg}")
        if result.retcode != mt5.TRADE_RETCODE_DONE:
            return OrderResult(success=False, error=f"{result.retcode}: {result.comment}")
        logger.info(
            f"Pending order placed: {order_type} @ {price} vol={volume} "
            f"sl={sl} tp={tp} ttl={ttl_seconds}s order_id={result.order}"
        )
        return OrderResult(
            success=True,
            order_id=str(result.order),
            message=f"pending @ {price}",
        )

    def _select_pending_type(self, signal_type: SignalType, price: float, tick) -> Optional[int]:
        """Select pending order sub-type (see place_pending_order docstring)."""
        mt5 = self._mt5
        ask = float(tick.ask)
        bid = float(tick.bid)
        if signal_type == SignalType.OPEN_LONG:
            if price < ask:
                return mt5.ORDER_TYPE_BUY_LIMIT
            if price > ask:
                return mt5.ORDER_TYPE_BUY_STOP
            return mt5.ORDER_TYPE_BUY_LIMIT
        if signal_type == SignalType.OPEN_SHORT:
            if price > bid:
                return mt5.ORDER_TYPE_SELL_LIMIT
            if price < bid:
                return mt5.ORDER_TYPE_SELL_STOP
            return mt5.ORDER_TYPE_SELL_LIMIT
        return None

    async def cancel_pending_order(self, order_id: str) -> OrderResult:
        """Cancel a pending order by ID."""
        if not self._connected:
            return OrderResult(success=False, error="Not connected to MT5")
        mt5 = self._mt5
        try:
            oid = int(order_id)
        except (TypeError, ValueError):
            return OrderResult(success=False, error=f"invalid order_id: {order_id}")
        request = {"action": mt5.TRADE_ACTION_REMOVE, "order": oid}
        result = mt5.order_send(request)
        if result is None:
            err_code, err_msg = mt5.last_error()
            return OrderResult(success=False, error=f"order_send None: {err_code}-{err_msg}")
        if result.retcode != mt5.TRADE_RETCODE_DONE:
            return OrderResult(success=False, error=f"{result.retcode}: {result.comment}")
        logger.info(f"Pending order cancelled: {order_id}")
        return OrderResult(success=True, message=f"pending {order_id} cancelled")

    async def get_pending_order(self, order_id: str) -> Optional[dict]:
        """Check whether a pending order is still active.

        Returns None if triggered/filled (check history_deals instead).
        """
        if not self._connected:
            return None
        mt5 = self._mt5
        try:
            oid = int(order_id)
        except (TypeError, ValueError):
            return None
        orders = mt5.orders_get(ticket=oid) or []
        if not orders:
            return None
        o = orders[0]
        return {
            "ticket": str(o.ticket),
            "type": int(o.type),
            "price_open": float(o.price_open),
            "sl": float(o.sl),
            "tp": float(o.tp),
            "volume": float(o.volume_current),
        }

    # ── Account info ────────────────────────────────────────────────

    def _deal_symbol_matches_config(self, deal_symbol: str) -> bool:
        """Match deal symbol against config: XAUUSD matches XAUUSD.m / XAUUSD# etc."""
        cfg = (self.symbol or "").strip().upper()
        d = (deal_symbol or "").strip().upper()
        if not cfg or not d:
            return False
        if d == cfg:
            return True
        cfg_base = cfg.split(".")[0].split("#")[0]
        d_base = d.split(".")[0].split("#")[0]
        return cfg_base == d_base

    async def get_closed_deals(self, from_time: int, to_time: int) -> list[dict] | None:
        """Get closed position history (DEAL_ENTRY_OUT events).

        Returns:
            list[dict]: Closed deal records (empty list when not connected;
                        callers should guard with is_connected() to avoid
                        advancing the time window prematurely).
            None: MT5 API query failed; callers should NOT advance the
                  time window to avoid missing notifications.
        """
        if not self._connected or not self._mt5:
            return []

        try:
            mt5 = self._mt5
            # Overlap 600s backward to avoid permanent miss from MT5 execution delay
            from_ts = max(0, int(from_time) - 600)
            to_ts = int(to_time)
            # Always use UTC datetime — MT5 API requires UTC timezone
            dt_from = datetime.fromtimestamp(from_ts, tz=timezone.utc)
            dt_to = datetime.fromtimestamp(to_ts, tz=timezone.utc)

            select_fn = getattr(mt5, "history_select", None)
            if callable(select_fn):
                try:
                    if not select_fn(dt_from, dt_to):
                        logger.debug(
                            f"MT5 history_select returned False: {dt_from} -> {dt_to}, err={mt5.last_error()}"
                        )
                except Exception as sel_ex:
                    logger.debug(f"MT5 history_select error (ignored): {sel_ex}")

            deals = mt5.history_deals_get(dt_from, dt_to)
            if deals is None:
                # Older MetaTrader5 packages may not accept datetime; fallback to int timestamps
                err = mt5.last_error()
                logger.debug(f"history_deals_get with datetime returned None ({err}), retrying with int timestamps")
                deals = mt5.history_deals_get(from_ts, to_ts)
            if deals is None:
                logger.warning(f"history_deals_get returned None: {mt5.last_error()}")
                return None
            if len(deals) == 0:
                return []

            # Reason constant -> human-readable mapping
            reason_map = {
                mt5.DEAL_REASON_SL: "止损",
                mt5.DEAL_REASON_TP: "止盈",
                mt5.DEAL_REASON_CLIENT: "手动",
                mt5.DEAL_REASON_EXPERT: "EA/系统",
            }

            result = []
            for deal in deals:
                try:
                    # Deal ticket: prefer ticket (official Python binding), then deal/order
                    deal_ticket = getattr(deal, "ticket",
                                     getattr(deal, "deal",
                                       getattr(deal, "order", None)))
                    if deal_ticket is None:
                        logger.warning(f"TradeDeal has no ticket field, skipping: {[a for a in dir(deal) if not a.startswith('_')]}")
                        continue
                    if not self._deal_symbol_matches_config(deal.symbol):
                        continue
                    if deal.entry != mt5.DEAL_ENTRY_OUT:
                        continue

                    reason = getattr(deal, "reason", 0)
                    direction = "long" if deal.type == mt5.DEAL_TYPE_SELL else "short"
                    reason_str = reason_map.get(reason, f"其他({reason})")
                    magic = getattr(deal, "magic", 0)

                    logger.debug(
                        f"Deal OUT: ticket={deal_ticket}, {direction}, vol={deal.volume}, "
                        f"price={deal.price}, profit={deal.profit:+.2f}, reason={reason_str}, magic={magic}"
                    )

                    result.append({
                        "ticket": str(deal_ticket),
                        "symbol": deal.symbol,
                        "direction": direction,
                        "volume": deal.volume,
                        "price": deal.price,
                        "profit": deal.profit,
                        "reason": reason_str,
                        "magic": magic,
                        "position_id": str(getattr(deal, "position_id", "")),
                        "time": deal.time,  # epoch seconds, notification layer formats in local timezone
                    })
                except Exception as e:
                    logger.warning(f"get_closed_deals: skip bad deal record: {e}")
                    continue
            return result
        except Exception as e:
            logger.error(f"Failed to get closed deals: {e}")
            return None  # Return None = query failed, monitor should not advance last_check

    async def get_positions(self) -> list[PositionInfo]:
        """Get current positions."""
        if not self._connected:
            return []

        mt5 = self._mt5
        positions = mt5.positions_get(symbol=self.symbol) or []

        result = []
        for pos in positions:
            direction = "long" if pos.type == mt5.ORDER_TYPE_BUY else "short"
            result.append(PositionInfo(
                symbol=pos.symbol,
                direction=direction,
                size=pos.volume,
                entry_price=pos.price_open,
                current_price=pos.price_current,
                unrealized_pnl=pos.profit,
            ))

        return result

    async def get_balance(self) -> list[BalanceInfo]:
        """Get account balance."""
        if not self._connected:
            return []

        mt5 = self._mt5
        info = mt5.account_info()

        if not info:
            return []

        return [BalanceInfo(
            currency=info.currency,
            available=info.balance - info.margin,
            margin=info.margin,
        )]

    async def close_all_positions(self) -> list[OrderResult]:
        """Close all positions."""
        signal = TradingSignal(signal_type=SignalType.CLOSE_ALL)
        result = await self.execute_signal(signal)
        return [result]
