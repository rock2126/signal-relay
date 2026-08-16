"""风控门控引擎 — 开仓门控、取消信号、修改路由、挂单注册"""

from typing import Optional

from loguru import logger

from ..config.settings import Settings
from ..analyzer.base import TradingSignal, SignalType
from ..executor.base import BaseExecutor
from .mt5_like import MT5LikeExecutor
from ..collector.base import Message
from .session import SessionRegistry, SessionState, TradeSession
from .breakeven import is_breakeven_message as _is_breakeven_message
from .notifications import AgentNotifier


class GateEngine:
    """开仓门控 + 取消 + 修改路由引擎"""

    def __init__(
        self,
        settings: Settings,
        session_registry: SessionRegistry,
        notifier: AgentNotifier,
    ):
        self._settings = settings
        self._session_registry = session_registry
        self._notifier = notifier

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------

    async def gate_open_signal(
        self,
        *,
        trace_prefix: str,
        signal: TradingSignal,
        msg: Message,
        executor: BaseExecutor,
    ) -> str:
        """开仓前置门控：SL/TP 守卫 + 持仓冲突 + 价格区间判定

        返回：
        - "skipped"  — 被拒绝（SL/TP 缺失 / 持仓冲突 / 其他风控），调用方 return
        - "pending"  — 已挂 pending 订单并建立 session，调用方 return
        - "proceed"  — 当前价在区间内 or 无区间，走原来的市价路径
        """
        # --- 1) SL/TP 守卫 ---
        require_sl_tp = self._settings.trading.require_sl_tp_on_open
        if require_sl_tp and (not signal.stop_loss or not signal.take_profit):
            missing = []
            if not signal.stop_loss:
                missing.append("stop_loss")
            if not signal.take_profit:
                missing.append("take_profit")
            logger.warning(f"{trace_prefix}OPEN rejected: missing {missing} — refuse to open naked position")
            await self._notifier.send_naked_guard_alert(signal, msg, missing)
            return "skipped"

        # --- 2) 持仓冲突检查（仅对 MT5 真实账户）---
        if isinstance(executor, MT5LikeExecutor):
            symbol = self._settings.executor.mt5.symbol
            try:
                positions = await executor.get_positions()
            except Exception as e:
                positions = []
                logger.warning(f"{trace_prefix}Failed to get positions: {e}")
            policy = self._settings.trading.conflict_policy
            if positions:
                same_dir = [p for p in positions if p.direction == signal.direction and p.symbol == symbol]
                opp_dir = [p for p in positions if p.direction != signal.direction and p.symbol == symbol]
                if not same_dir and not opp_dir:
                    pass
                elif policy == "skip":
                    reason = (
                        f"existing same-direction {len(same_dir)}" if same_dir
                        else f"opposite-direction {len(opp_dir)}"
                    )
                    logger.warning(f"{trace_prefix}OPEN skipped by conflict policy (skip): {reason}")
                    await self._notifier.send_conflict_alert(signal, msg, reason)
                    return "skipped"
                elif policy == "allow_hedge":
                    if opp_dir:
                        logger.info(f"{trace_prefix}Hedge allowed: opp_dir={len(opp_dir)}, proceeding with {signal.direction}")
                    if same_dir:
                        logger.info(f"{trace_prefix}Same-direction stacking: same_dir={len(same_dir)}, proceeding with {signal.direction}")
                elif policy == "reverse":
                    if same_dir:
                        reason = f"existing same-direction {len(same_dir)}"
                        logger.warning(f"{trace_prefix}OPEN skipped (reverse): {reason}")
                        await self._notifier.send_conflict_alert(signal, msg, reason)
                        return "skipped"
                    if opp_dir:
                        await self._close_opposite_positions(
                            trace_prefix=trace_prefix,
                            executor=executor,
                            symbol=symbol,
                            direction=signal.direction,
                        )
                else:
                    logger.warning(
                        f"{trace_prefix}OPEN skipped: unknown conflict_policy={policy!r}, "
                        "expected skip | allow_hedge | reverse"
                    )
                    await self._notifier.send_conflict_alert(signal, msg, f"unknown policy {policy}")
                    return "skipped"

        # --- 3) 价格区间门控（仅 MT5 且有区间）---
        if signal.has_entry_range and isinstance(executor, MT5LikeExecutor):
            tick = None
            try:
                tick = await executor.get_tick(self._settings.executor.mt5.symbol)
            except Exception as e:
                logger.warning(f"{trace_prefix}get_tick failed: {e}")

            if not tick:
                logger.warning(f"{trace_prefix}No tick, falling back to pending")
                return await self.place_pending_and_register(
                    trace_prefix=trace_prefix, signal=signal, msg=msg, executor=executor,
                )

            lo = signal.entry_low or 0.0
            hi = signal.entry_high or 0.0
            tolerance = self._settings.trading.entry_range_tolerance
            ref_price = tick["ask"] if signal.signal_type == SignalType.OPEN_LONG else tick["bid"]

            if (lo - tolerance) <= ref_price <= (hi + tolerance):
                logger.info(
                    f"{trace_prefix}Price {ref_price} in range [{lo},{hi}], proceed market"
                )
                # Clear entry range so execute_signal uses market order
                # (pending at current price would be redundant)
                signal.entry_low = None
                signal.entry_high = None
                return "proceed"

            logger.info(
                f"{trace_prefix}Price {ref_price} outside [{lo},{hi}], place pending order"
            )
            return await self.place_pending_and_register(
                trace_prefix=trace_prefix, signal=signal, msg=msg, executor=executor,
            )

        return "proceed"

    async def place_pending_and_register(
        self,
        *,
        trace_prefix: str,
        signal: TradingSignal,
        msg: Message,
        executor: "MT5LikeExecutor",
    ) -> str:
        """挂 pending 单 + 注册 TradeSession，返回 "pending"（成功）或 "skipped"（失败）"""
        existing = self._session_registry.get(msg.message_id or "")
        if existing and existing.state in (
            SessionState.FILLED,
            SessionState.CLOSED,
            SessionState.CANCELLED,
            SessionState.EXPIRED,
            SessionState.REJECTED,
        ):
            logger.info(f"{trace_prefix}Session {msg.message_id} already {existing.state.value}, skip edit re-fire")
            return "skipped"

        if existing and existing.state == SessionState.PENDING and existing.pending_order_id:
            cancel_res = await executor.cancel_pending_order(existing.pending_order_id)
            if cancel_res.success:
                logger.info(f"{trace_prefix}Cancelled old pending {existing.pending_order_id} for edit update")
            else:
                logger.warning(f"{trace_prefix}Failed to cancel old pending {existing.pending_order_id}: {cancel_res.error}, skip new pending")
                return "skipped"

        lo = signal.entry_low or signal.entry_price or 0.0
        hi = signal.entry_high or signal.entry_price or 0.0
        tick = await executor.get_tick(self._settings.executor.mt5.symbol)
        if not tick:
            logger.error(f"{trace_prefix}place_pending: no tick")
            return "skipped"

        if signal.signal_type == SignalType.OPEN_LONG:
            ref = tick["ask"]
            planned = hi if ref > hi else (lo if ref < lo else ref)
        else:
            ref = tick["bid"]
            planned = lo if ref < lo else (hi if ref > hi else ref)

        volume = signal.amount if signal.amount else executor.default_amount
        ttl = self._settings.trading.pending_ttl_seconds
        res = await executor.place_pending_order(
            signal_type=signal.signal_type,
            price=planned,
            volume=volume,
            sl=signal.stop_loss or 0.0,
            tp=signal.take_profit or 0.0,
            ttl_seconds=ttl,
        )
        if not res.success:
            logger.error(f"{trace_prefix}Pending order failed: {res.error}")
            await self._notifier.send_trade_notification(
                signal_type=signal.signal_type.value,
                symbol=self._settings.executor.mt5.symbol,
                amount=volume,
                price=planned,
                success=False,
                error=f"挂单失败：{res.error}",
                source=msg.source_type.value,
                is_test_mode=False,
                raw_message=msg.content,
            )
            return "skipped"

        session = self._session_registry.create(
            session_id=msg.message_id or "",
            symbol=self._settings.executor.mt5.symbol,
            direction=signal.direction,
            entry_low=signal.entry_low,
            entry_high=signal.entry_high,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            volume=volume,
            raw_message=msg.content,
            tag=signal.tag_hint or "",
            ttl_seconds=ttl,
        )
        self._session_registry.update_pending(session.session_id, res.order_id, planned)

        try:
            await self._notifier.send_trade_notification(
                signal_type=signal.signal_type.value,
                symbol=self._settings.executor.mt5.symbol,
                amount=volume,
                price=planned,
                success=True,
                stop_loss=signal.stop_loss,
                take_profit=signal.take_profit,
                source=msg.source_type.value,
                is_test_mode=False,
                raw_message=f"[挂单-等待触发@{planned}] {msg.content}",
            )
        except Exception as e:
            logger.warning(f"{trace_prefix}Pending notify failed: {e}")
        return "pending"

    async def handle_cancel_signal(
        self,
        *,
        trace_prefix: str,
        signal: TradingSignal,
        msg: Message,
        executor: BaseExecutor,
        is_test_mode: bool,
    ) -> None:
        """CANCEL：定位最近 active session → 撤 pending / 对已成交提示"""
        symbol = self._settings.executor.mt5.symbol
        dh = (signal.direction_hint or "").strip().lower()
        session, reason = self._session_registry.resolve(
            symbol=symbol,
            message_id=signal.message_id,
            reply_to_message_id=signal.reply_to_message_id,
            direction_hint=dh,
            prefer_pending=True,
        )
        if not session:
            logger.info(f"{trace_prefix}CANCEL no active session: {reason}")
            await self._notifier.send_trade_notification(
                signal_type="cancel",
                symbol=symbol,
                amount=0.0,
                price=None,
                success=False,
                error=f"未找到可取消的订单（{reason}）",
                source=msg.source_type.value,
                is_test_mode=is_test_mode,
                raw_message=msg.content,
            )
            return

        if session.state == SessionState.PENDING and isinstance(executor, MT5LikeExecutor) and session.pending_order_id:
            res = await executor.cancel_pending_order(session.pending_order_id)
            if res.success:
                self._session_registry.update_state(session.session_id, SessionState.CANCELLED, reason="user cancel")
                logger.info(f"{trace_prefix}Pending cancelled: {session.pending_order_id}")
                await self._notifier.send_trade_notification(
                    signal_type="cancel",
                    symbol=symbol,
                    amount=session.volume or 0.0,
                    price=session.planned_entry,
                    success=True,
                    source=msg.source_type.value,
                    is_test_mode=is_test_mode,
                    raw_message=f"[已撤销挂单 #{session.pending_order_id}] {msg.content}",
                )
            else:
                logger.error(f"{trace_prefix}Cancel pending failed: {res.error}")
                await self._notifier.send_trade_notification(
                    signal_type="cancel",
                    symbol=symbol,
                    amount=session.volume or 0.0,
                    price=session.planned_entry,
                    success=False,
                    error=f"撤单失败：{res.error}",
                    source=msg.source_type.value,
                    is_test_mode=is_test_mode,
                    raw_message=msg.content,
                )
            return

        logger.warning(
            f"{trace_prefix}CANCEL on filled session {session.session_id} "
            f"(ticket={session.position_ticket}): not auto-closing, notifying only"
        )
        await self._notifier.send_trade_notification(
            signal_type="cancel",
            symbol=symbol,
            amount=session.volume or 0.0,
            price=session.planned_entry,
            success=False,
            error=f"信号要求取消，但持仓 #{session.position_ticket} 已成交，需人工决定是否平仓",
            source=msg.source_type.value,
            is_test_mode=is_test_mode,
            raw_message=msg.content,
        )

    async def route_modification_via_session(
        self,
        *,
        trace_prefix: str,
        signal: TradingSignal,
        msg: Message,
        executor: "MT5LikeExecutor",
    ) -> bool:
        """SET_STOP_LOSS / SET_TAKE_PROFIT：按 TradeSession 找到具体 ticket 再改

        返回 True 表示已处理（无论成功失败都不再走 legacy 路径）；
        返回 False 表示未找到可路由的 session，调用方可以走 legacy fallback。
        """
        symbol = self._settings.executor.mt5.symbol
        direction_hint = (signal.direction_hint or "").strip().lower()
        tag_hint = (signal.tag_hint or "").strip()

        session, reason = self._session_registry.resolve(
            symbol=symbol,
            message_id=signal.message_id,
            reply_to_message_id=signal.reply_to_message_id,
            direction_hint=direction_hint,
            tag_hint=tag_hint,
        )
        if session is None:
            if "no active session" in reason:
                logger.info(f"{trace_prefix}Modify: no active session → fallback legacy")
                return False
            logger.warning(f"{trace_prefix}Modify refused: {reason}")
            await self._notifier.send_trade_notification(
                signal_type=signal.signal_type.value,
                symbol=symbol,
                amount=0.0,
                price=None,
                success=False,
                error=f"修改指令归属不明确：{reason}，请人工确认",
                source=msg.source_type.value,
                is_test_mode=False,
                raw_message=msg.content,
            )
            return True

        if session.is_risky:
            logger.warning(f"{trace_prefix}Modify skipped: session {session.session_id} is RISKY")
            await self._notifier.send_trade_notification(
                signal_type=signal.signal_type.value,
                symbol=symbol,
                amount=0.0,
                price=None,
                success=False,
                error=f"会话 {session.session_id} 处于 RISKY 状态（{session.risky_reason}），拒绝修改",
                source=msg.source_type.value,
                is_test_mode=False,
                raw_message=msg.content,
            )
            return True

        if session.state == SessionState.PENDING:
            logger.info(
                f"{trace_prefix}Modify on PENDING session not yet supported, "
                f"notify and skip (session={session.session_id})"
            )
            await self._notifier.send_trade_notification(
                signal_type=signal.signal_type.value,
                symbol=symbol,
                amount=0.0,
                price=None,
                success=False,
                error="挂单尚未触发，修改将在成交后自动附加（TODO）",
                source=msg.source_type.value,
                is_test_mode=False,
                raw_message=msg.content,
            )
            return True

        if session.state == SessionState.FILLED and session.position_ticket:
            sl = signal.stop_loss or 0.0
            tp = signal.take_profit or 0.0

            if sl == 0.0 and _is_breakeven_message(msg.content):
                ref_price = None
                try:
                    mt5 = executor._mt5
                    raw = (mt5.positions_get(ticket=int(session.position_ticket)) or [])
                    if raw:
                        ref_price = raw[0].price_open
                except Exception as e:
                    logger.debug(f"{trace_prefix}Breakeven: position price lookup failed: {e}")
                if not ref_price:
                    if session.entry_low and session.entry_high:
                        ref_price = round((session.entry_low + session.entry_high) / 2, 4)
                    else:
                        ref_price = session.planned_entry
                if ref_price:
                    sl = round(ref_price, 4)
                    logger.info(f"{trace_prefix}Breakeven SL from position/session: {sl}")

            if sl == 0.0 and tp == 0.0:
                logger.warning(f"{trace_prefix}Modify no-op: no sl/tp value provided")
                await self._notifier.send_trade_notification(
                    signal_type=signal.signal_type.value,
                    symbol=symbol,
                    amount=0.0,
                    price=None,
                    success=False,
                    error="未解析到止损/止盈价格，请使用'止损4675'或'止盈4700'格式",
                    source=msg.source_type.value,
                    is_test_mode=False,
                    raw_message=msg.content,
                )
                return True

            res = await executor.modify_position_by_ticket(
                session.position_ticket, sl=sl, tp=tp,
            )
            if res.success:
                if sl > 0:
                    session.stop_loss = sl
                if tp > 0:
                    session.take_profit = tp
                logger.info(f"{trace_prefix}Session-routed modify OK: {res.message}")
            else:
                logger.error(f"{trace_prefix}Session-routed modify FAIL: {res.error}")
            await self._notifier.send_trade_notification(
                signal_type=signal.signal_type.value,
                symbol=symbol,
                amount=session.volume or 0.0,
                price=None,
                success=res.success,
                error=res.error or "",
                stop_loss=sl if sl > 0 else signal.stop_loss,
                take_profit=signal.take_profit,
                source=msg.source_type.value,
                is_test_mode=False,
                raw_message=f"[绑定 session={session.session_id} ticket={session.position_ticket}] {msg.content}",
            )
            return True

        logger.info(
            f"{trace_prefix}Modify no-op: session={session.session_id} state={session.state.value}"
        )
        await self._notifier.send_trade_notification(
            signal_type=signal.signal_type.value,
            symbol=symbol,
            amount=0.0,
            price=None,
            success=False,
            error=f"会话 {session.session_id} 处于 {session.state.value}，无可修改目标",
            source=msg.source_type.value,
            is_test_mode=False,
            raw_message=msg.content,
        )
        return True

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    async def _close_opposite_positions(
        self, *, trace_prefix: str, executor: "MT5LikeExecutor", symbol: str, direction: str,
    ) -> None:
        """reverse 策略：平掉与将要开仓方向相反的持仓（做多→平空，做空→平多）"""
        close_type = (
            SignalType.CLOSE_SHORT if direction == "long" else SignalType.CLOSE_LONG
        )
        fake_signal = TradingSignal(signal_type=close_type)
        result = await executor._close_positions(fake_signal)
        if result.success:
            logger.info(f"{trace_prefix}Reverse: closed {len(result.closed_positions)} opposite position(s)")
        else:
            logger.warning(f"{trace_prefix}Reverse: failed to close opposite: {result.error}")
