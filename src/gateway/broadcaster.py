"""GatewayBroadcaster: 维护在线 Worker SSE 连接队列，分发已解析信号"""
import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional

from loguru import logger

from src.config.settings import WorkerRegistryEntry


@dataclass
class WorkerConnection:
    worker_id: str
    api_key: str
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=50))
    connected_at: float = field(default_factory=time.time)
    last_seq: int = 0
    # Replay backlog captured atomically at register time. The SSE generator
    # drains this (older signals) BEFORE reading `queue` (live signals), which
    # guarantees ordering and avoids blocking the broadcaster lock on a queue
    # whose consumer hasn't started yet.
    replay: list = field(default_factory=list)


class GatewayBroadcaster:

    def __init__(self, secret: str = "", backlog: int = 200,
                 workers: list[WorkerRegistryEntry] = None):
        self._secret = secret
        self._backlog = backlog
        self._connections: dict[str, WorkerConnection] = {}  # api_key → conn
        self._signal_log: list[dict] = []   # 带 seq_id 的信号历史
        self._seq: int = 0
        self._lock = asyncio.Lock()
        # Workers registry
        self._workers: list[WorkerRegistryEntry] = workers or []
        # last_seen tracking: api_key → timestamp
        self._last_seen: dict[str, float] = {}

    def verify_api_key(self, api_key: str) -> bool:
        """Verify API key against workers registry or broadcast_secret."""
        if not api_key:
            return False
        # If workers list is non-empty, only accept listed active keys
        if self._workers:
            for w in self._workers:
                if w.api_key == api_key and w.status == "active":
                    return True
            return False
        # Fallback: broadcast_secret or any non-empty key
        if self._secret:
            return api_key == self._secret
        return True

    def _lookup_worker(self, api_key: str) -> Optional[WorkerRegistryEntry]:
        """Find the registry entry for an api_key."""
        for w in self._workers:
            if w.api_key == api_key:
                return w
        return None

    def validate_worker_id(self, api_key: str, query_worker_id: str) -> tuple[bool, str]:
        """Validate the worker_id provided by the connecting worker against the registry.

        Returns (is_valid, canonical_worker_id).
        When workers registry is empty (legacy broadcast_secret mode), skip registry
        validation and use the old logic: worker_id or api_key[:8].
        """
        if not self._workers:
            # Legacy mode: no registry, accept any worker_id
            canonical = query_worker_id if query_worker_id else api_key[:8]
            return True, canonical

        entry = self._lookup_worker(api_key)
        if not entry:
            return False, ""
        # If registry has a worker_id, it must match
        if entry.worker_id and query_worker_id and entry.worker_id != query_worker_id:
            return False, entry.worker_id
        # Use registry's worker_id as canonical
        canonical = entry.worker_id if entry.worker_id else (query_worker_id if query_worker_id else api_key[:8])
        return True, canonical

    async def register(self, api_key: str, worker_id: str, last_seq: int) -> Optional[WorkerConnection]:
        """Worker 连接时注册。Returns None if worker_id mismatch.

        如果同一 api_key 已有旧连接，先发送 disconnect poison pill 唤醒旧 generator，
        再用新连接覆盖。旧 generator 退出时调用 unregister(api_key, conn) 做 identity 比对，
        不会误踢新连接。
        """
        is_valid, canonical_id = self.validate_worker_id(api_key, worker_id)
        if not is_valid:
            return None

        async with self._lock:
            old_conn = self._connections.get(api_key)
            conn = WorkerConnection(
                worker_id=canonical_id,
                api_key=api_key,
                last_seq=last_seq,
            )
            # Capture replay and register atomically: any broadcast after this
            # block sees the conn and enqueues live signals (higher seq) onto
            # conn.queue, while older signals live in conn.replay. The generator
            # drains replay first, so ordering is preserved with no missed signals.
            conn.replay = [e for e in self._signal_log if e["seq"] > last_seq]
            self._connections[api_key] = conn
            self._last_seen[api_key] = time.time()
        if old_conn is not None:
            try:
                old_conn.queue.put_nowait({"event": "disconnect", "data": {"reason": "superseded"}})
            except asyncio.QueueFull:
                pass
        return conn

    async def unregister(self, api_key: str, conn: Optional[WorkerConnection] = None) -> None:
        """注销连接。如果传入 conn，必须 identity 匹配才会 pop（避免重连竞态踢掉新连接）。"""
        async with self._lock:
            current = self._connections.get(api_key)
            if conn is not None and current is not conn:
                return
            self._connections.pop(api_key, None)
            self._last_seen.pop(api_key, None)

    async def broadcast(self, signal_dict: dict) -> None:
        """向所有在线 Worker 推送信号，自动清理已断开的连接"""
        async with self._lock:
            self._seq += 1
            entry = {"seq": self._seq, "ts": time.time(), "signal": signal_dict}
            self._signal_log.append(entry)
            if len(self._signal_log) > self._backlog:
                self._signal_log = self._signal_log[-self._backlog:]
            # Snapshot under the lock so it's consistent with the seq just appended
            targets = list(self._connections.items())
        dead: list[tuple[str, WorkerConnection]] = []
        for api_key, conn in targets:
            try:
                conn.queue.put_nowait(entry)
                conn.last_seq = entry["seq"]
            except asyncio.QueueFull:
                logger.warning(
                    f"Worker {conn.worker_id} queue full (seq={entry['seq']}), dropping connection"
                )
                dead.append((api_key, conn))
        if dead:
            async with self._lock:
                for api_key, conn in dead:
                    # identity-check so a fresh reconnect at this key isn't kicked
                    if self._connections.get(api_key) is conn:
                        self._connections.pop(api_key, None)
                        self._last_seen.pop(api_key, None)

    def online_workers(self) -> list[dict]:
        return [
            {"worker_id": c.worker_id, "connected_at": c.connected_at, "last_seq": c.last_seq}
            for c in self._connections.values()
        ]

    def get_workers(self) -> list[dict]:
        """Return registered workers with masked api_key and in-memory last_seen."""
        result = []
        for w in self._workers:
            masked_key = w.api_key[:6] + "****" + w.api_key[-4:] if len(w.api_key) > 10 else "****"
            result.append({
                "worker_id": w.worker_id,
                "api_key": masked_key,
                "status": w.status,
                "created_at": w.created_at,
                "last_seen": self._last_seen.get(w.api_key),
            })
        return result

    def toggle_worker(self, worker_id: str) -> Optional[WorkerRegistryEntry]:
        """Toggle a worker's status. Returns the entry after toggle, or None if not found."""
        for w in self._workers:
            if w.worker_id == worker_id:
                w.status = "disabled" if w.status == "active" else "active"
                # If disabled, kick the connection
                if w.status == "disabled" and w.api_key in self._connections:
                    conn = self._connections.pop(w.api_key)
                    self._last_seen.pop(w.api_key, None)
                    # Send poison pill to stop SSE generator
                    try:
                        conn.queue.put_nowait({"event": "disconnect", "data": {"reason": "disabled"}})
                    except asyncio.QueueFull:
                        pass
                return w
        return None

    def reload_workers(self, workers: list[WorkerRegistryEntry]) -> None:
        """Replace the workers registry with a new list. Called after CRUD operations."""
        old_keys = {w.api_key for w in self._workers}
        new_keys = {w.api_key for w in workers}
        for key in old_keys - new_keys:
            self._last_seen.pop(key, None)
        self._workers = workers

    @property
    def workers(self) -> list[WorkerRegistryEntry]:
        return self._workers

    @property
    def signal_count(self) -> int:
        return self._seq
