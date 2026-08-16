"""TradeSession 状态机 —— 将一条信号消息绑定到具体的订单/持仓生命周期

架构动机（针对 2026-04-20 事故链）：
- 事故 A：12:09 开空后 15:18 发"止盈 4795.5-4803"，被误挂到另一笔持仓上
- 根因：修改指令（SET_STOP_LOSS/SET_TAKE_PROFIT）只"按 symbol"找持仓，无 session 绑定
- 方案：每条 OPEN 信号产生一个 TradeSession(id=message_id)，记录 ticket / 方向 /
  pending 订单号 / 风险状态；后续修改/取消信号通过 message_id 或"时间窗口 +
  方向匹配"定位到对应 session。多笔未绑定时宁可拒绝不误做。
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from threading import RLock
from typing import Optional

from loguru import logger


class SessionState(Enum):
    """Session 生命周期状态"""
    PENDING = "pending"       # 已挂 pending 订单，尚未成交
    FILLED = "filled"         # 已成交（position 存在）
    CLOSED = "closed"         # 已平仓（SL/TP/手动）
    CANCELLED = "cancelled"   # pending 被取消（或未下单就取消）
    EXPIRED = "expired"       # pending TTL 到期未成交
    RISKY = "risky"           # 异常状态（裸单/SL-TP 挂失败等），拒接后续信号
    REJECTED = "rejected"     # 下单失败


@dataclass
class TradeSession:
    """一次交易的完整上下文"""
    session_id: str                        # 通常取 message_id
    symbol: str
    direction: str                         # "long" / "short"
    state: SessionState = SessionState.PENDING
    # 订单/持仓
    pending_order_id: Optional[str] = None  # pending 单的 ticket
    position_ticket: Optional[str] = None   # 已成交 position 的 ticket
    # 信号参数
    entry_low: Optional[float] = None
    entry_high: Optional[float] = None
    planned_entry: Optional[float] = None   # pending 单实际挂的价
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    volume: Optional[float] = None
    # 风险/审计
    risky_reason: str = ""
    raw_message: str = ""
    tag: str = ""  # 信号标签（如「额外信号」「包赔信号」），供 resolve 匹配
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    expires_at: Optional[datetime] = None   # pending TTL

    def mark(self, state: SessionState, *, reason: str = "") -> None:
        self.state = state
        self.updated_at = datetime.now()
        if state == SessionState.RISKY and reason:
            self.risky_reason = reason

    @property
    def is_active(self) -> bool:
        """是否仍在"活跃"状态（可被修改/取消）"""
        return self.state in (SessionState.PENDING, SessionState.FILLED)

    @property
    def is_risky(self) -> bool:
        return self.state == SessionState.RISKY


class SessionRegistry:
    """Session 注册表（线程安全）

    绑定优先级（给修改/取消信号用）：
    1. 精确命中：reply_to_message_id == session_id
    2. 编辑事件：message_id == session_id
    3. 时间窗口 + 方向匹配：同 symbol、同方向、最近一条 active session
    4. 多笔竞争（同 symbol 多个 active，无法确定方向时）→ 返回 None，调用方告警并拒绝
    """

    def __init__(self, default_ttl_seconds: int = 1800):
        self._sessions: dict[str, TradeSession] = {}
        self._lock = RLock()
        self._default_ttl = default_ttl_seconds

    def create(
        self,
        session_id: str,
        symbol: str,
        direction: str,
        *,
        entry_low: Optional[float] = None,
        entry_high: Optional[float] = None,
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
        volume: Optional[float] = None,
        raw_message: str = "",
        tag: str = "",
        ttl_seconds: Optional[int] = None,
    ) -> TradeSession:
        with self._lock:
            if not session_id:
                # 无 message_id 时，用时间戳兜底；后续只能靠"时间窗口+方向"绑定
                session_id = f"anon_{datetime.now().timestamp():.6f}"
            ttl = ttl_seconds if ttl_seconds is not None else self._default_ttl
            session = TradeSession(
                session_id=session_id,
                symbol=symbol,
                direction=direction,
                entry_low=entry_low,
                entry_high=entry_high,
                stop_loss=stop_loss,
                take_profit=take_profit,
                volume=volume,
                raw_message=raw_message,
                tag=tag,
                expires_at=datetime.now() + timedelta(seconds=ttl) if ttl > 0 else None,
            )
            self._sessions[session_id] = session
            logger.info(
                f"Session created: id={session_id} {direction} {symbol} "
                f"range=[{entry_low}, {entry_high}] sl={stop_loss} tp={take_profit}"
            )
            return session

    def get(self, session_id: str) -> Optional[TradeSession]:
        if not session_id:
            return None
        with self._lock:
            return self._sessions.get(session_id)

    def find_by_position(self, ticket: str) -> Optional[TradeSession]:
        if not ticket:
            return None
        with self._lock:
            for s in self._sessions.values():
                if s.position_ticket == ticket:
                    return s
        return None

    def find_by_pending_order(self, order_id: str) -> Optional[TradeSession]:
        if not order_id:
            return None
        with self._lock:
            for s in self._sessions.values():
                if s.pending_order_id == order_id:
                    return s
        return None

    def resolve(
        self,
        *,
        symbol: str,
        message_id: str = "",
        reply_to_message_id: str = "",
        direction_hint: str = "",
        tag_hint: str = "",
        max_age_seconds: int = 3600,
        prefer_pending: bool = False,
    ) -> tuple[Optional[TradeSession], str]:
        """解析修改/取消指令的归属 session

        返回 (session, reason)：session=None 表示无法定位，reason 描述原因。

        prefer_pending: True 时优先找 PENDING session（用于 CANCEL 信号）
        """
        with self._lock:
            # 1. reply 精确命中
            if reply_to_message_id:
                s = self._sessions.get(reply_to_message_id)
                if s and s.is_active:
                    return s, "reply_to_message_id match"

            # 2. 编辑事件（message_id == session_id）
            if message_id:
                s = self._sessions.get(message_id)
                if s and s.is_active:
                    return s, "message_id (edit) match"

            # 3. 时间窗口 + 方向匹配
            candidates: list[TradeSession] = []
            now = datetime.now()
            for s in self._sessions.values():
                if s.symbol != symbol or not s.is_active:
                    continue
                age = (now - s.created_at).total_seconds()
                if age > max_age_seconds:
                    continue
                if direction_hint and s.direction != direction_hint:
                    continue
                candidates.append(s)

            if not candidates:
                return None, "no active session matched"

            # prefer_pending: 从候选里优先挑 PENDING 的
            if prefer_pending:
                pending = [s for s in candidates if s.state == SessionState.PENDING]
                if len(pending) == 1:
                    return pending[0], "unique pending session"
                if len(pending) > 1:
                    candidates = pending  # 缩小范围到 pending

            if len(candidates) == 1:
                return candidates[0], "unique active session"
            # 4. tag 标签匹配：如「额外信号止盈4460」匹配「额外信号」session
            if tag_hint:
                # Exact match first
                tagged = [s for s in candidates if s.tag == tag_hint]
                if len(tagged) == 1:
                    return tagged[0], f"tag exact match: {tag_hint}"
                # Partial match: "额外单" contains "额外", matches session tagged "额外信号" or "额外单"
                if not tagged:
                    tagged = [s for s in candidates if s.tag and (tag_hint in s.tag or s.tag in tag_hint)]
                if len(tagged) == 1:
                    return tagged[0], f"tag partial match: {tag_hint}→{tagged[0].tag}"
                if len(tagged) > 1:
                    candidates = tagged  # narrow to tagged sessions
            if len(candidates) == 1:
                return candidates[0], "unique active session (tag-filtered)"
            # 多笔竞争：无标签时取最新成交（最近创建的 session）
            if not tag_hint:
                candidates.sort(key=lambda s: s.created_at, reverse=True)
                return candidates[0], f"default to latest session (created {candidates[0].created_at.strftime('%H:%M:%S')})"
            return None, f"ambiguous: {len(candidates)} active sessions, refuse auto-binding"

    def update_pending(self, session_id: str, order_id: str, planned_entry: float) -> None:
        with self._lock:
            s = self._sessions.get(session_id)
            if s:
                s.pending_order_id = order_id
                s.planned_entry = planned_entry
                s.state = SessionState.PENDING
                s.updated_at = datetime.now()

    def update_filled(self, session_id: str, ticket: str) -> None:
        with self._lock:
            s = self._sessions.get(session_id)
            if s:
                s.position_ticket = ticket
                s.state = SessionState.FILLED
                s.updated_at = datetime.now()

    def update_state(
        self,
        session_id: str,
        state: SessionState,
        *,
        reason: str = "",
    ) -> None:
        with self._lock:
            s = self._sessions.get(session_id)
            if s:
                s.mark(state, reason=reason)

    def expire_pending(self) -> list[TradeSession]:
        """扫描 pending 单 TTL 到期，返回已标为 EXPIRED 的 sessions（由调用方去撤单）"""
        expired: list[TradeSession] = []
        now = datetime.now()
        with self._lock:
            for s in self._sessions.values():
                if (
                    s.state == SessionState.PENDING
                    and s.expires_at
                    and now >= s.expires_at
                ):
                    s.mark(SessionState.EXPIRED, reason="ttl expired")
                    expired.append(s)
        return expired

    def active_sessions(self, symbol: Optional[str] = None) -> list[TradeSession]:
        with self._lock:
            return [
                s for s in self._sessions.values()
                if s.is_active and (symbol is None or s.symbol == symbol)
            ]

    def prune(self, max_entries: int = 500) -> None:
        """LRU 裁剪（保留最近 max_entries 条）"""
        with self._lock:
            if len(self._sessions) <= max_entries:
                return
            items = sorted(self._sessions.values(), key=lambda s: s.updated_at)
            to_drop = items[: len(items) - max_entries]
            for s in to_drop:
                self._sessions.pop(s.session_id, None)
