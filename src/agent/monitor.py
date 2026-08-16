"""Agent 监控 — SL/TP 事件监听、pending 单同步、孤儿清理"""

import asyncio
import time as _time
from datetime import datetime

from loguru import logger

from .state import AgentState
from .session import SessionRegistry, SessionState
from .notifications import AgentNotifier
from .mt5_like import MT5LikeExecutor


class AgentMonitor:
    """后台监控：SL/TP 平仓事件、pending 同步、孤儿清理"""

    def __init__(
        self,
        executor,
        state: AgentState,
        session_registry: SessionRegistry,
        notifier: AgentNotifier,
    ):
        self._executor = executor
        self._state = state
        self._session_registry = session_registry
        self._notifier = notifier

    async def sl_tp_monitor_loop(self) -> None:
        """监控 MT5 所有平仓事件（SL/TP/手动/外部EA）"""
        if not isinstance(self._executor, MT5LikeExecutor):
            logger.info("SL/TP monitor: executor is not MT5-like, exiting monitor loop")
            return

        now = int(_time.time())
        last_check = now - 7200
        while self._state.running:
            try:
                await asyncio.sleep(30)
                now = int(_time.time())
                if not await self._executor.is_connected():
                    continue

                deals = await self._executor.get_closed_deals(last_check, now)
                if deals is None:
                    logger.debug("SL/TP monitor: get_closed_deals failed, retry next cycle")
                    continue
                if deals:
                    logger.debug(f"SL/TP monitor: found {len(deals)} closed deal(s) in [{last_check}, {now}]")
                for deal in deals:
                    await self.process_closed_deal(deal)

                last_check = now

                await self.sync_pending_sessions()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"SL/TP monitor error: {e}")
                await asyncio.sleep(10)

    async def process_closed_deal(self, deal: dict) -> None:
        """Handle a single closed deal.

        Shared by Windows polling path (sl_tp_monitor_loop) and
        macOS EA push path (/internal/mt5_event route).
        """
        ticket = deal.get("ticket", "")
        if self._state.is_duplicate_ticket(ticket):
            logger.debug(f"SL/TP: skipping duplicate deal {ticket}")
            return

        reason = deal.get("reason", "")
        is_sl_tp = reason in ("止损", "止盈") or reason in (4, 5)
        magic = getattr(self._executor, '_magic', None)
        is_relay_order = (magic is not None and deal.get("magic") == magic)

        if is_relay_order and not is_sl_tp:
            self._state.add_sl_tp_ticket(ticket)
            logger.debug(f"SL/TP: skip Relay-initiated close {ticket}")
            return

        self._state.add_sl_tp_ticket(ticket)
        logger.info(f"SL/TP: processing deal {ticket} (reason={reason})")
        await self._notifier.send_close_event_notification(deal)

        # Push close event to Dashboard SSE
        if hasattr(self._executor, '_sse_push'):
            direction_map = {"long": "多(买)", "short": "空(卖)"}
            direction_zh = direction_map.get(deal.get("direction", ""), "未知")
            self._executor._sse_push("trade", {
                "ts": int(_time.time()),
                "trace_id": f"close_{ticket}",
                "signal_type": "close",
                "source": "mt5",
                "source_name": f"SL/TP Close ({reason})",
                "success": True,
                "body": (
                    f"📊 SL/TP 平仓通知\n"
                    f"⏰ 时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"📉 品种: {deal.get('symbol', '')}\n"
                    f"📋 方向: {direction_zh}\n"
                    f"💰 价格: {deal.get('price', 0):.2f}\n"
                    f"📈 盈亏: {deal.get('profit', 0):+.2f}\n"
                    f"🏷️ 原因: {reason}"
                ),
            })

        pid = deal.get("position_id", "")
        if pid:
            s = self._session_registry.find_by_position(pid)
            if s:
                self._session_registry.update_state(s.session_id, SessionState.CLOSED)

    async def cleanup_orphan_pending_orders(self) -> None:
        """启动时清理孤儿 pending 单（进程重启后 broker 上残留的 GTC 挂单）"""
        if not isinstance(self._executor, MT5LikeExecutor):
            return
        if not await self._executor.is_connected():
            return
        cfg_sym = (self._executor.symbol or "").strip().upper()
        cfg_base = cfg_sym.split(".")[0].split("#")[0] if cfg_sym else ""
        try:
            if not hasattr(self._executor, '_mt5'):
                logger.debug("skip orphan cleanup: executor has no direct MT5 API (EA bridge mode)")
                return
            mt5 = self._executor._mt5
            orders = mt5.orders_get() or []
            orphan_count = 0
            for o in orders:
                if getattr(o, "magic", 0) != getattr(self._executor, '_magic', 234000):
                    continue
                osym = (getattr(o, "symbol", "") or "").strip().upper()
                obase = osym.split(".")[0].split("#")[0] if osym else ""
                if cfg_base and obase != cfg_base:
                    continue
                order_id = str(o.ticket)
                if not self._session_registry.find_by_pending_order(order_id):
                    request = {
                        "action": mt5.TRADE_ACTION_REMOVE,
                        "order": o.ticket,
                    }
                    result = mt5.order_send(request)
                    if result and result.retcode == mt5.TRADE_RETCODE_DONE:
                        logger.info(f"cleanup_orphan: removed orphan pending order {order_id}")
                        orphan_count += 1
                    else:
                        err = mt5.last_error() if result is None else (result.retcode, result.comment)
                        logger.warning(f"cleanup_orphan: failed to remove order {order_id}: {err}")
            if orphan_count:
                logger.info(f"cleanup_orphan: removed {orphan_count} orphan pending order(s)")
        except Exception as e:
            logger.debug(f"cleanup_orphan: failed: {e}")

    async def sync_pending_sessions(self) -> None:
        """同步 PENDING 状态 session：
        - 若 pending 订单已不在 orders_get 中，说明已成交或被撤：
          * 能在当前 positions 里找到同 magic/symbol → 标 FILLED
          * 否则标 EXPIRED（不再主动推送，避免噪音）
        """
        if not isinstance(self._executor, MT5LikeExecutor):
            return
        registry = self._session_registry
        for ex in registry.expire_pending():
            logger.info(f"sync_pending: session {ex.session_id} marked EXPIRED (TTL client-side)")
            if ex.pending_order_id:
                try:
                    await self._executor.cancel_pending_order(ex.pending_order_id)
                    logger.info(f"sync_pending: cancelled pending order {ex.pending_order_id}")
                except Exception as e:
                    logger.debug(f"sync_pending: cancel pending order failed: {e}")
        pending = [s for s in registry.active_sessions() if s.state == SessionState.PENDING]
        if not pending:
            return
        try:
            live_positions = await self._executor.get_positions()
        except Exception as e:
            logger.warning(f"sync_pending: get_positions failed, skipping cycle: {e}")
            return
        for s in pending:
            if not s.pending_order_id:
                continue
            try:
                pending_info = await self._executor.get_pending_order(s.pending_order_id)
            except Exception as e:
                logger.debug(f"sync_pending: get_pending_order({s.pending_order_id}) failed: {e}")
                continue
            if pending_info:
                continue
            matched = None
            for p in live_positions:
                if p.symbol != s.symbol or p.direction != s.direction:
                    continue
                matched = p
                break
            if matched:
                try:
                    if not hasattr(self._executor, '_mt5'):
                        # EA Bridge mode: use matched position from get_positions()
                        registry.update_filled(s.session_id, matched.ticket)
                        logger.info(f"Session {s.session_id} pending->filled ticket={matched.ticket}")
                        if self._notifier:
                            try:
                                await self._notifier.send_pending_filled_notification(
                                    s, matched.entry_price, matched.size
                                )
                            except Exception:
                                pass
                        continue
                    mt5 = self._executor._mt5
                    raw = mt5.positions_get(symbol=s.symbol) or []
                    for rp in raw:
                        magic = getattr(self._executor, '_magic', None)
                        if magic is not None and getattr(rp, "magic", 0) != magic:
                            continue
                        rp_dir = "long" if rp.type == mt5.ORDER_TYPE_BUY else "short"
                        if rp_dir != s.direction:
                            continue
                        registry.update_filled(s.session_id, str(rp.ticket))
                        logger.info(
                            f"Session {s.session_id} pending->filled ticket={rp.ticket} @ {rp.price_open}"
                        )
                        opp_dir = "short" if s.direction == "long" else "long"
                        for opp in registry.active_sessions():
                            if (
                                opp.state == SessionState.PENDING
                                and opp.symbol == s.symbol
                                and opp.direction == opp_dir
                                and opp.pending_order_id
                            ):
                                try:
                                    cancel_res = await self._executor.cancel_pending_order(opp.pending_order_id)
                                    if cancel_res.success:
                                        registry.update_state(opp.session_id, SessionState.CANCELLED, reason="hedge filled")
                                        logger.info(
                                            f"Hedge cancel: cancelled opposite {opp.direction} pending {opp.pending_order_id} "
                                            f"(session {opp.session_id})"
                                        )
                                    else:
                                        logger.debug(f"Hedge cancel failed for {opp.pending_order_id}: {cancel_res.error}")
                                except Exception as e:
                                    logger.debug(f"Hedge cancel error: {e}")
                        try:
                            await self._notifier.send_pending_filled_notification(s, rp.price_open, rp.volume)
                        except Exception as e:
                            logger.debug(f"sync_pending: pending filled notify failed: {e}")
                        break
                except Exception as e:
                    logger.debug(f"sync_pending: ticket lookup failed: {e}")
            else:
                registry.update_state(s.session_id, SessionState.EXPIRED, reason="pending removed (ttl or cancelled)")
                logger.info(f"Session {s.session_id} pending expired/removed")
