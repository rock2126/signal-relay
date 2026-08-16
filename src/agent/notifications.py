"""Agent 通知层 — 格式化并发送各类交易通知到 Lark"""

import asyncio
from datetime import datetime
from typing import Optional

from loguru import logger

from ..config.settings import Settings
from ..analyzer.base import TradingSignal
from ..collector.base import Message, MessageSourceType
from .session import TradeSession


class AgentNotifier:
    """Agent 通知器 — 8 个通知方法"""

    def __init__(self, settings: Settings, collectors: list, parser):
        self._settings = settings
        self._collectors = collectors
        self._parser = parser

    async def send_startup_notification(
        self,
        mt5_connected: bool,
        mt5_server: str,
        mt5_error: str,
    ) -> bool:
        """发送启动通知"""
        from ..notify.lark_notify import notify_startup

        mode = self._settings.mode
        telegram_enabled = any(
            c.source_type == MessageSourceType.TELEGRAM
            for c in self._collectors
        )
        lark_enabled = any(
            c.source_type == MessageSourceType.LARK
            for c in self._collectors
        )
        parser_strategy = self._parser.strategy.value if self._parser else "None"
        trading_hours = self._settings.trading.trading_hours

        async def _do_notify():
            return await notify_startup(
                mt5_connected=mt5_connected,
                mt5_server=mt5_server,
                mt5_error=mt5_error,
                mode=mode,
                telegram_enabled=telegram_enabled,
                lark_enabled=lark_enabled,
                parser_strategy=parser_strategy,
                trading_hours=trading_hours,
            )

        try:
            result = await asyncio.wait_for(_do_notify(), timeout=15)
            if result:
                logger.info("Startup notification sent successfully")
            else:
                logger.warning("Startup notification: notifier not configured or failed to send")
            return result
        except asyncio.TimeoutError:
            logger.error("Startup notification timed out after 15s")
            return False

    async def send_learning_circuit_alert(
        self, trace_prefix: str, signal: TradingSignal, msg: Message, alert_msg: str,
    ) -> None:
        """发送学习层熔断通知（不暂停系统）"""
        from ..notify.lark_notify import notify_trade
        await notify_trade(
            signal_type=signal.signal_type.value,
            symbol="",
            amount=0,
            price=None,
            success=False,
            error=f"🧠 学习模式熔断：{alert_msg}，系统继续运行",
            source=msg.source_type.value,
            is_test_mode=False,
            raw_message=msg.content,
        )

    async def send_trade_notification(
        self,
        signal_type: str,
        symbol: str,
        amount: float,
        price: Optional[float],
        success: bool,
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
        source: str = "telegram",
        is_test_mode: bool = False,
        raw_message: str = "",
        error: str = "",
        target_chat_id: Optional[str] = None,
        closed_positions: Optional[list[dict]] = None,
        current_equity: float = 0.0,
    ) -> None:
        """发送交易通知

        TG 消息 → 走全局 notifier（LARK_WEBHOOK_URL 或 LARK_NOTIFY_*）
        Lark 消息 → 走消息源自身 app 发回当前群
        """
        from ..notify import LarkNotifier, notify_trade

        if target_chat_id:
            sources = self._settings.message_sources
            lark_items = sources.lark if isinstance(sources.lark, list) else [sources.lark]
            lark_cfg = next((c for c in lark_items if c.enabled and c.app_id), None)
            if not lark_cfg:
                return
            lark_notifier = LarkNotifier(
                app_id=lark_cfg.app_id,
                app_secret=lark_cfg.app_secret,
                chat_id=target_chat_id,
            )
            content = lark_notifier.format_trade_message(
                signal_type=signal_type,
                symbol=symbol,
                amount=amount,
                price=price,
                success=success,
                error=error,
                stop_loss=stop_loss,
                take_profit=take_profit,
                source=source,
                is_test_mode=is_test_mode,
                raw_message=raw_message,
                closed_positions=closed_positions,
                current_equity=current_equity,
                initial_balance=self._settings.trading.initial_balance,
            )
            await lark_notifier.send_message(content)
        else:
            await notify_trade(
                signal_type=signal_type,
                symbol=symbol,
                amount=amount,
                price=price,
                success=success,
                error=error,
                stop_loss=stop_loss,
                take_profit=take_profit,
                source=source,
                is_test_mode=is_test_mode,
                raw_message=raw_message,
                closed_positions=closed_positions,
                current_equity=current_equity,
                initial_balance=self._settings.trading.initial_balance,
            )

    async def send_naked_guard_alert(
        self, signal: TradingSignal, msg: Message, missing: list,
    ) -> None:
        await self.send_trade_notification(
            signal_type=signal.signal_type.value,
            symbol=self._settings.executor.mt5.symbol,
            amount=0.0,
            price=signal.entry_price,
            success=False,
            error=f"🛡️ SL/TP 守卫：缺失 {','.join(missing)}，已拒绝开仓",
            source=msg.source_type.value,
            is_test_mode=False,
            raw_message=msg.content,
        )

    async def send_conflict_alert(
        self, signal: TradingSignal, msg: Message, reason: str,
    ) -> None:
        await self.send_trade_notification(
            signal_type=signal.signal_type.value,
            symbol=self._settings.executor.mt5.symbol,
            amount=0.0,
            price=signal.entry_price,
            success=False,
            error=f"⚠️ 持仓冲突：{reason}，按策略 skip",
            source=msg.source_type.value,
            is_test_mode=False,
            raw_message=msg.content,
        )

    async def send_risky_alert(
        self, session: TradeSession, msg: Message, detail: str,
    ) -> None:
        await self.send_trade_notification(
            signal_type="risky",
            symbol=session.symbol,
            amount=session.volume or 0.0,
            price=session.planned_entry,
            success=False,
            error=f"🚨 裸单风险：{detail}（session={session.session_id}, ticket={session.position_ticket}）",
            source=msg.source_type.value,
            is_test_mode=False,
            raw_message=msg.content,
        )

    async def send_close_event_notification(self, deal: dict) -> None:
        """发送平仓事件通知（SL/TP/手动/外部）"""
        reason = deal.get("reason", "未知")
        direction = deal.get("direction", "")
        d_str = {"long": "多", "short": "空"}.get(direction, "未知")
        signal_type = f"close_{direction}" if direction else "close"
        profit = deal.get("profit", 0)
        pnl_emoji = "📈" if profit >= 0 else "📉"

        is_sl_tp = reason in ("止损", "止盈")
        title = f"Relay {reason}触发" if is_sl_tp else f"Relay 平仓通知（{reason}）"

        deal_ts = deal.get("time")
        deal_time = (
            datetime.fromtimestamp(deal_ts).strftime("%Y-%m-%d %H:%M:%S")
            if deal_ts
            else datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        )
        content = (
            f"📊 {title}\n"
            f"⏰ 时间: {deal_time}\n"
            f"🔴 [MT5实盘]\n"
            f"📋 操作: {signal_type} ({reason})\n"
            f"📉 品种: {deal.get('symbol', '')}\n"
            f"🔢 手数: {deal.get('volume', 0)}\n"
            f"↕️ 方向: {d_str}\n"
            f"💰 平仓价: {deal.get('price', 0)}\n"
            f"{pnl_emoji} 盈亏: {profit:+.2f}"
        )

        from ..notify.lark_notify import get_notifier
        notifier = get_notifier()
        if notifier:
            await notifier.send_message(content)
        else:
            logger.warning("Notifier not configured, skipping close event notification")

    async def send_pending_filled_notification(self, session: TradeSession, price: float, volume: float) -> None:
        """挂单成交通知（PENDING → FILLED）"""
        d_str = {"long": "多", "short": "空"}.get(session.direction, "未知")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        content = (
            f"📊 Relay 挂单成交\n"
            f"⏰ 时间: {now}\n"
            f"🔴 [MT5实盘]\n"
            f"📋 操作: open_{session.direction}\n"
            f"📉 品种: {session.symbol}\n"
            f"🔢 手数: {volume}\n"
            f"↕️ 方向: {d_str}\n"
            f"💰 成交价: {price}"
        )
        from ..notify.lark_notify import get_notifier
        notifier = get_notifier()
        if notifier:
            await notifier.send_message(content)
        else:
            logger.debug("Notifier not configured, skipping pending filled notification")

    async def send_text(self, text: str) -> None:
        """发送纯文本通知（心跳/重连/运维告警等）。

        双通道：优先 Lark notifier，若不可用则尝试 Telegram collector，
        确保纯 Telegram 用户也能收到告警。
        """
        # 通道 1: Lark notifier
        try:
            from ..notify.lark_notify import get_notifier
            notifier = get_notifier()
            if notifier:
                await notifier.send_message(text)
                return
        except Exception as e:
            logger.warning(f"Lark send_text failed: {e}")

        # 通道 2: Telegram collector（fallback）
        import httpx
        for c in self._collectors:
            bot_token = getattr(c, 'bot_token', None)
            if not bot_token:
                continue
            chat_id = getattr(c, 'chat_id', None)
            if not chat_id:
                continue
            try:
                url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                async with httpx.AsyncClient(timeout=10) as client:
                    await client.post(url, json={
                        "chat_id": chat_id,
                        "text": text,
                    })
                return
            except Exception as e:
                logger.warning(f"Telegram send_text failed: {e}")

        logger.warning(f"No notification channel available, skipping text: {text[:80]}")
