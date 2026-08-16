"""Agent 状态管理 —— 统一 AppState"""

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from loguru import logger

if TYPE_CHECKING:
    import asyncio

SL_TP_TICKETS_FILE = os.path.expanduser("~/.relay/notified_tickets.json")


class AgentStatus(Enum):
    """Agent 状态"""
    INITIALIZING = "initializing"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"
    ERROR = "error"


@dataclass
class AgentState:
    """统一 Agent 状态对象，所有组件通过 self.state 访问"""

    # === 生命周期 ===
    status: AgentStatus = AgentStatus.INITIALIZING
    running: bool = False
    started_at: Optional[datetime] = None
    last_message_at: Optional[datetime] = None
    last_trade_at: Optional[datetime] = None

    # === 统计 ===
    total_messages: int = 0
    total_trades: int = 0
    successful_trades: int = 0
    failed_trades: int = 0
    current_intent: Optional[str] = None
    error_message: Optional[str] = None

    # === 消息去重 ===
    processed_message_ids: set[str] = field(default_factory=set)
    max_dedup_size: int = 1000

    # === SL/TP 监控去重 ===
    notified_sl_tp_tickets: set[str] = field(default_factory=set)
    max_sl_tp_dedup: int = 500

    # === LLM 上下文 ===
    message_history: list[str] = field(default_factory=list)
    max_history: int = 10

    # === 异步任务 ===
    tasks: list["asyncio.Task"] = field(default_factory=list)

    # --- 生命周期方法 ---
    def start(self) -> None:
        self.status = AgentStatus.RUNNING
        self.started_at = datetime.now()
        self.running = True

    def pause(self) -> None:
        self.status = AgentStatus.PAUSED

    def resume(self) -> None:
        self.status = AgentStatus.RUNNING

    def stop(self) -> None:
        self.status = AgentStatus.STOPPED
        self.running = False

    def error(self, message: str) -> None:
        self.status = AgentStatus.ERROR
        self.error_message = message
        self.running = False

    def record_message(self) -> None:
        self.total_messages += 1
        self.last_message_at = datetime.now()

    def record_trade(self, success: bool) -> None:
        self.total_trades += 1
        if success:
            self.successful_trades += 1
        else:
            self.failed_trades += 1
        self.last_trade_at = datetime.now()

    # --- 去重辅助 ---
    def is_duplicate_id(self, msg_id: str) -> bool:
        return msg_id in self.processed_message_ids

    def add_processed_id(self, msg_id: str) -> None:
        self.processed_message_ids.add(msg_id)
        if len(self.processed_message_ids) > self.max_dedup_size:
            to_remove = list(self.processed_message_ids)[: self.max_dedup_size // 2]
            for rid in to_remove:
                self.processed_message_ids.discard(rid)

    def is_duplicate_ticket(self, ticket: str) -> bool:
        return ticket in self.notified_sl_tp_tickets

    def add_sl_tp_ticket(self, ticket: str) -> None:
        self.notified_sl_tp_tickets.add(ticket)
        if len(self.notified_sl_tp_tickets) > self.max_sl_tp_dedup:
            to_keep = list(self.notified_sl_tp_tickets)[-self.max_sl_tp_dedup // 2:]
            self.notified_sl_tp_tickets = set(to_keep)
        self._persist_sl_tp_tickets()

    def load_sl_tp_tickets(self) -> None:
        """启动时从磁盘恢复已通知 ticket 集合，避免重启重复通知"""
        try:
            path = Path(SL_TP_TICKETS_FILE)
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                self.notified_sl_tp_tickets = {str(t) for t in data.get("tickets", [])}
                logger.info(f"SL/TP tickets loaded: {len(self.notified_sl_tp_tickets)} from disk")
        except Exception as e:
            logger.warning(f"Failed to load SL/TP tickets: {e}")

    def _persist_sl_tp_tickets(self) -> None:
        try:
            path = Path(SL_TP_TICKETS_FILE)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"tickets": list(self.notified_sl_tp_tickets)}), encoding="utf-8")
        except Exception as e:
            logger.warning(f"Failed to persist SL/TP tickets: {e}")

    def append_history(self, entry: str) -> None:
        self.message_history.append(entry)
        if len(self.message_history) > self.max_history:
            self.message_history = self.message_history[-self.max_history:]

    def to_dict(self) -> dict:
        return {
            "status": self.status.value,
            "running": self.running,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "last_message_at": self.last_message_at.isoformat() if self.last_message_at else None,
            "last_trade_at": self.last_trade_at.isoformat() if self.last_trade_at else None,
            "total_messages": self.total_messages,
            "total_trades": self.total_trades,
            "successful_trades": self.successful_trades,
            "failed_trades": self.failed_trades,
            "current_intent": self.current_intent,
            "error_message": self.error_message,
        }