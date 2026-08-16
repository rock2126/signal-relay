"""Session 操作 — 开仓注册、ticket 解析、平仓同步"""

from typing import Optional

from loguru import logger

from ..analyzer.base import TradingSignal
from ..executor.base import OrderResult
from ..collector.base import Message
from .mt5_like import MT5LikeExecutor
from .session import SessionRegistry, SessionState, TradeSession
from .notifications import AgentNotifier


class SessionOps:
    """Session 生命周期操作"""

    def __init__(
        self,
        session_registry: SessionRegistry,
        notifier: AgentNotifier,
    ):
        self._session_registry = session_registry
        self._notifier = notifier

    async def register_session_after_open(
        self,
        *,
        trace_prefix: str,
        signal: TradingSignal,
        msg: Message,
        result: OrderResult,
        symbol: str,
        is_test_mode: bool,
        executor: Optional["MT5LikeExecutor"] = None,
    ) -> None:
        """开仓成功后统一注册 TradeSession（Legacy + Pipeline 共享）"""
        if not signal.is_open_signal or is_test_mode or not result.order_id:
            return
        try:
            real_ticket = await self._resolve_position_ticket(
                signal=signal, symbol=symbol, order_id=result.order_id, executor=executor,
            )
            session_id = msg.message_id or ""
            session = self._session_registry.create(
                session_id=session_id,
                symbol=symbol,
                direction=signal.direction,
                entry_low=signal.entry_low,
                entry_high=signal.entry_high,
                stop_loss=signal.stop_loss,
                take_profit=signal.take_profit,
                volume=signal.amount,
                raw_message=msg.content,
                tag=signal.tag_hint or "",
                ttl_seconds=0,
            )
            if real_ticket:
                self._session_registry.update_filled(session.session_id, real_ticket)
            if "naked" in (result.message or ""):
                self._session_registry.update_state(
                    session.session_id,
                    SessionState.RISKY,
                    reason=f"SL/TP retry failed: {result.message}",
                )
                logger.warning(
                    f"{trace_prefix}Session {session.session_id} marked RISKY "
                    f"(naked position {real_ticket or result.order_id})"
                )
                try:
                    await self._notifier.send_risky_alert(session, msg, result.message or "naked")
                except Exception as e:
                    logger.error(f"{trace_prefix}Risky alert send failed: {e}")
        except Exception as e:
            logger.warning(f"{trace_prefix}Failed to register trade session: {e}")

    def register_session_pending(
        self,
        *,
        signal: TradingSignal,
        msg: Message,
        result: OrderResult,
        symbol: str,
        planned_price: float,
        ttl_seconds: int = 3600,
    ) -> TradeSession:
        """注册挂单 session（未成交），供 executor 返回 is_pending 后使用。

        Extracted from :meth:`GateEngine.place_pending_and_register`
        to avoid duplicating session-creation logic across callers.
        """
        volume = signal.amount if signal.amount else 0.02
        session = self._session_registry.create(
            session_id=msg.message_id or "",
            symbol=symbol,
            direction=signal.direction,
            entry_low=signal.entry_low,
            entry_high=signal.entry_high,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            volume=volume,
            raw_message=msg.content,
            tag=signal.tag_hint or "",
            ttl_seconds=ttl_seconds,
        )
        self._session_registry.update_pending(session.session_id, result.order_id, planned_price)
        return session

    async def _resolve_position_ticket(
        self,
        *,
        signal: TradingSignal,
        symbol: str,
        order_id: str,
        executor: Optional["MT5LikeExecutor"] = None,
    ) -> Optional[str]:
        """通过 positions_get + magic/方向 找到开仓后的真实持仓 ticket

        MT5 上 order_send 返回的 result.order 与持仓 ticket 不一定相同。
        此方法优先尝试精确匹配，回退到 magic + 方向 + 时间窗口匹配。
        """
        if not executor:
            return order_id
        try:
            mt5 = executor._mt5
            all_pos = mt5.positions_get(symbol=symbol) or []
            candidates = []
            for rp in all_pos:
                if getattr(rp, "magic", 0) != 234000:
                    continue
                rp_dir = "long" if rp.type == mt5.ORDER_TYPE_BUY else "short"
                if rp_dir != signal.direction:
                    continue
                candidates.append(str(rp.ticket))
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1:
                return candidates[-1]
            return order_id
        except Exception as e:
            logger.debug(f"resolve_position_ticket failed: {e}")
            return order_id

    def close_sessions_for_signal(
        self, signal: TradingSignal, closed_pos: list[dict],
    ) -> None:
        """平仓成功后把受影响的 session 标为 CLOSED（Legacy + Pipeline 共享）"""
        if not signal.is_close_signal or not closed_pos:
            return
        for p in closed_pos:
            s = self._session_registry.find_by_position(p.get("ticket", ""))
            if s:
                self._session_registry.update_state(s.session_id, SessionState.CLOSED)
