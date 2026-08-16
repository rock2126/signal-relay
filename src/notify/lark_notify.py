"""通知模块 - 发送交易结果到 Lark"""

import json
import time
from loguru import logger
from typing import Optional
from datetime import datetime

from ..utils.http_client import get_http_client as _get_http_client


class LarkNotifier:
    """飞书通知器"""

    def __init__(
        self,
        webhook_url: str = "",
        app_id: str = "",
        app_secret: str = "",
        chat_id: str = "",
    ):
        self.webhook_url = webhook_url
        self.app_id = app_id
        self.app_secret = app_secret
        self.chat_id = chat_id  # supports comma-separated: "oc_xxx,oc_yyy"
        self._chat_ids: list[str] = [c.strip() for c in chat_id.split(",") if c.strip()] if chat_id else []
        self._access_token: Optional[str] = None
        self._token_fetched_at: float = 0

    async def _get_access_token(self) -> Optional[str]:
        """获取访问令牌（缓存 2 小时，7200s）"""
        if self._access_token and (time.time() - self._token_fetched_at < 7000):
            return self._access_token
        if not self.app_id or not self.app_secret:
            return None

        try:
            client = _get_http_client()
            response = await client.post(
                "https://open.larksuite.com/open-apis/auth/v3/tenant_access_token/internal",
                json={
                    "app_id": self.app_id,
                    "app_secret": self.app_secret,
                },
                timeout=10,
            )
            result = response.json()
            if result.get("code") == 0:
                self._access_token = result.get("tenant_access_token")
                self._token_fetched_at = time.time()
                return self._access_token
        except Exception as e:
            logger.error(f"Failed to get Lark access token: {e}")
        return None

    async def send_message(self, content: str) -> bool:
        """发送消息到 Lark 群（与 agentic_dev 一致：webhook 优先，API 兜底）"""
        # 优先使用 Webhook
        if self.webhook_url:
            return await self._send_via_webhook(content)

        # API 模式：遍历所有 chat_id
        if self.app_id and self.app_secret and self._chat_ids:
            ok = True
            for cid in self._chat_ids:
                if not await self._send_via_api(content, cid):
                    ok = False
            return ok

        logger.warning("Lark notifier not configured")
        return False

    async def _send_via_webhook(self, content: str) -> bool:
        """通过 Webhook 发送"""
        try:
            client = _get_http_client()
            response = await client.post(
                self.webhook_url,
                json={
                    "msg_type": "text",
                    "content": {"text": content},
                },
                timeout=10,
            )
            result = response.json()
            if result.get("StatusCode") == 0 or result.get("code") == 0:
                logger.info("Lark notification sent via webhook")
                return True
            else:
                logger.error(f"Lark webhook failed: {result}")
        except Exception as e:
            logger.error(f"Failed to send Lark message via webhook: {e}")
        return False

    async def _send_via_api(self, content: str, chat_id: str = "") -> bool:
        """通过 API 发送到指定 chat_id"""
        target = chat_id or self.chat_id
        if not target:
            return False
        token = await self._get_access_token()
        if not token:
            return False

        try:
            client = _get_http_client()
            response = await client.post(
                f"https://open.larksuite.com/open-apis/im/v1/messages?receive_id_type=chat_id",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json={
                    "receive_id": target,
                    "msg_type": "text",
                    "content": json.dumps({"text": content}),
                },
                timeout=10,
            )
            result = response.json()
            if result.get("code") == 0:
                logger.info("Lark notification sent via API")
                return True
            else:
                logger.error(f"Lark API failed: {result}")
        except Exception as e:
            logger.error(f"Failed to send Lark message via API: {e}")
        return False

    @staticmethod
    def format_trade_message(
        signal_type: str,
        symbol: str,
        amount: float,
        price: Optional[float] = None,
        pnl: Optional[float] = None,
        success: bool = True,
        error: str = "",
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
        source: str = "telegram",
        is_test_mode: bool = False,
        raw_message: str = "",
        closed_positions: Optional[list[dict]] = None,
        current_equity: float = 0.0,
        initial_balance: float = 0.0,
    ) -> str:
        """格式化交易消息"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if is_test_mode:
            mode_tag = "🧪 [模拟交易] "
        else:
            mode_tag = "🔴 [MT5实盘] "
        source_name = {"lark": "Lark群喊单", "telegram": "TG通道", "web": "本地测试"}.get(source, source)

        if not success:
            msg = f"""📊 Relay 交易通知
⏰ 时间: {now}
{mode_tag}❌ 状态: 失败
📋 操作: {signal_type}
📉 品种: {symbol}
📢 来源: {source_name}
🔢 数量: {amount}"""
            if raw_message:
                safe = raw_message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                msg += f"\n💬 原文: {safe}"
            safe_error = error.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            msg += f"\n⚠️ 错误: {safe_error}"
            return msg

        # 成功消息
        message = f"""📊 Relay 交易通知
⏰ 时间: {now}
{mode_tag}✅ 状态: 成功
📋 操作: {signal_type}
📉 品种: {symbol}
📢 来源: {source_name}
🔢 数量: {amount}"""

        if raw_message:
            safe = raw_message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            message += f"\n💬 原文: {safe}"

        # 平仓详情（含开仓价、平仓价、盈亏）
        if closed_positions:
            total_pnl = 0.0
            for i, pos in enumerate(closed_positions, 1):
                d = {"long": "多", "short": "空"}.get(pos.get("direction"), "未知")
                op = pos.get("open_price", 0)
                cp = pos.get("close_price", 0)
                pf = pos.get("profit", 0)
                vol = pos.get("volume", 0)
                total_pnl += pf
                if len(closed_positions) > 1:
                    message += f"\n[{i}] {d} {vol}手  开仓 {op} → 平仓 {cp}  盈亏 {pf:+.2f}"
                else:
                    message += f"\n💰 开仓价: {op}"
                    message += f"\n💰 平仓价: {cp}"
                    pnl_emoji = "📈" if pf >= 0 else "📉"
                    message += f"\n{pnl_emoji} 盈亏: {pf:+.2f}"
            if len(closed_positions) > 1:
                pnl_emoji = "📈" if total_pnl >= 0 else "📉"
                message += f"\n{pnl_emoji} 合计盈亏: {total_pnl:+.2f}"
        else:
            if price:
                message += f"\n💰 价格: {price}"

            if stop_loss:
                message += f"\n🛑 止损: {stop_loss}"

            if take_profit:
                message += f"\n🎯 止盈: {take_profit}"

            if pnl is not None:
                pnl_emoji = "📈" if pnl >= 0 else "📉"
                message += f"\n{pnl_emoji} 盈亏: {pnl:+.2f}"

        # 账户净值（仅 MT5 实盘 + 配置了初值时显示）
        if current_equity > 0 and initial_balance > 0:
            nav_ratio = current_equity / initial_balance
            nav_emoji = "📈" if nav_ratio >= 1 else "📉"
            message += f"\n💰 账户现值: {current_equity:.2f}"
            message += f"\n{nav_emoji} 净值率: {nav_ratio:.2%}"

        return message


class NotifierRegistry:
    """通知器注册表 — 模块级单例，支持测试注入"""

    _instance: Optional["NotifierRegistry"] = None

    def __new__(cls) -> "NotifierRegistry":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._notifier: Optional[LarkNotifier] = None
        return cls._instance

    def init(
        self,
        webhook_url: str = "",
        app_id: str = "",
        app_secret: str = "",
        chat_id: str = "",
    ) -> LarkNotifier:
        self._notifier = LarkNotifier(
            webhook_url=webhook_url,
            app_id=app_id,
            app_secret=app_secret,
            chat_id=chat_id,
        )
        return self._notifier

    def get(self) -> Optional[LarkNotifier]:
        return self._notifier

    def set(self, notifier: Optional[LarkNotifier]) -> None:
        """注入通知器实例（用于测试）"""
        self._notifier = notifier


def init_notifier(
    webhook_url: str = "",
    app_id: str = "",
    app_secret: str = "",
    chat_id: str = "",
) -> LarkNotifier:
    """初始化通知器"""
    return NotifierRegistry().init(
        webhook_url=webhook_url,
        app_id=app_id,
        app_secret=app_secret,
        chat_id=chat_id,
    )


def get_notifier() -> Optional[LarkNotifier]:
    """获取通知器"""
    return NotifierRegistry().get()


async def notify_trade(
    signal_type: str,
    symbol: str,
    amount: float,
    price: Optional[float] = None,
    pnl: Optional[float] = None,
    success: bool = True,
    error: str = "",
    stop_loss: Optional[float] = None,
    take_profit: Optional[float] = None,
    source: str = "telegram",
    is_test_mode: bool = False,
    raw_message: str = "",
    closed_positions: Optional[list[dict]] = None,
    current_equity: float = 0.0,
    initial_balance: float = 0.0,
) -> bool:
    """发送交易通知"""
    notifier = get_notifier()
    if not notifier:
        return False

    content = notifier.format_trade_message(
        signal_type=signal_type,
        symbol=symbol,
        amount=amount,
        price=price,
        pnl=pnl,
        success=success,
        error=error,
        stop_loss=stop_loss,
        take_profit=take_profit,
        source=source,
        is_test_mode=is_test_mode,
        raw_message=raw_message,
        closed_positions=closed_positions,
        current_equity=current_equity,
        initial_balance=initial_balance,
    )
    return await notifier.send_message(content)


async def notify_startup(
    mt5_connected: bool = False,
    mt5_server: str = "",
    mt5_error: str = "",
    mode: str = "",
    telegram_enabled: bool = False,
    lark_enabled: bool = False,
    parser_strategy: str = "",
    trading_hours: list = None,
) -> bool:
    """发送启动通知"""
    notifier = get_notifier()
    if not notifier:
        logger.warning("notify_startup: notifier is None")
        return False

    logger.info(f"notify_startup: using notifier (webhook={notifier.webhook_url != ''}, app_id={notifier.app_id}, chat_id={notifier.chat_id})")

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # MT5 状态
    if mt5_connected:
        mt5_status = f"✅ 已连接 ({mt5_server})"
    else:
        mt5_status = f"❌ 未连接"
        if mt5_error:
            mt5_status += f" - {mt5_error}"

    # 交易时段
    hours_str = ""
    if trading_hours:
        hours_str = ", ".join([f"{h}:00" for h in trading_hours])

    # Build message source line based on mode
    if mode == "worker":
        source_line = "🌐 信号源: 由 Gateway 统一管理"
    elif mode == "gateway":
        parts = []
        if telegram_enabled: parts.append("✅ TG")
        else: parts.append("⏸️ TG")
        if lark_enabled: parts.append("✅ Lark")
        else: parts.append("⏸️ Lark")
        source_line = f"📡 采集器: {'  '.join(parts)}"
    else:
        source_line = f"📱 Telegram: {'✅ 已启用' if telegram_enabled else '❌ 未启用'}"

    content = f"""🚀 Relay 启动报告
⏰ 时间: {now}
━━━━━━━━━━━━━━━
📊 MT5 状态: {mt5_status}
{source_line}
🧠 解析策略: {parser_strategy}
⏱️ 交易时段: {hours_str}
━━━━━━━━━━━━━━━
{"✅ 系统就绪，开始监听信号" if mt5_connected else "⚠️ MT5 未连接，请检查"}"""

    return await notifier.send_message(content)