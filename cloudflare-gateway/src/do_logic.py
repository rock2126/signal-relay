"""GatewayBroadcaster 的核心状态逻辑（纯 Python，可本地单测）。

设计差异 vs relay 内存版 GatewayBroadcaster：
- 信号日志 / worker 注册表 / 连接元数据全部落 SQLite（DO storage），
  DO 被驱逐重启后 seq 与 backlog 不丢 —— 这修掉了 VM 版"进程重启
  丢 backlog"的弱点。
- 推送模型从 in-memory queue 改为 pull：SSE 桥接层短轮询 /pull，
  WebSocket 路径（实验性）仍由 DO 直推。
- supersede/disable 语义保留：同 api_key 新连接注册会使旧 conn_token
  失效，旧连接下次 pull 收到 disconnect。
"""

import json
import time
import uuid
from typing import Any, Optional, Protocol


class SqlStore(Protocol):
    """最小 SQL 接口：exec 返回 list[dict]。生产为 DO storage.sql 包装，测试为 sqlite3。"""

    def exec(self, query: str, *params) -> list[dict]: ...


ONLINE_THRESHOLD_SECS = 30

_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS signals (
        seq INTEGER PRIMARY KEY,
        ts REAL NOT NULL,
        payload TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS workers (
        worker_id TEXT PRIMARY KEY,
        api_key TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS conns (
        api_key TEXT PRIMARY KEY,
        worker_id TEXT NOT NULL,
        conn_token TEXT NOT NULL,
        connected_at REAL NOT NULL,
        last_seq INTEGER NOT NULL DEFAULT 0,
        last_seen REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        line TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS dedup (
        event_id TEXT PRIMARY KEY,
        ts REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sources (
        name TEXT PRIMARY KEY,
        source_type TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active',
        msg_count INTEGER NOT NULL DEFAULT 0,
        last_seen REAL NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS kv (
        k TEXT PRIMARY KEY,
        v TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS telemetry (
        worker_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        updated_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS control_results (
        control_id TEXT PRIMARY KEY,
        worker_id TEXT NOT NULL,
        ok INTEGER NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        ts REAL NOT NULL
    )""",
]


class BroadcasterCore:
    def __init__(self, store: SqlStore, *, secret: str = "", backlog: int = 200):
        self._db = store
        self._secret = secret
        self._backlog = backlog
        for stmt in _SCHEMA:
            self._db.exec(stmt)

    # ── 注册表 ──────────────────────────────────────────────────────

    def list_workers(self) -> list[dict]:
        return self._db.exec("SELECT * FROM workers ORDER BY created_at")

    def verify_api_key(self, api_key: str) -> bool:
        if not api_key:
            return False
        workers = self.list_workers()
        if workers:
            return any(w["api_key"] == api_key and w["status"] == "active" for w in workers)
        if self._secret:
            return api_key == self._secret
        return True

    def validate_worker_id(self, api_key: str, query_worker_id: str) -> tuple[bool, str]:
        workers = self.list_workers()
        if not workers:
            return True, query_worker_id if query_worker_id else api_key[:8]
        entry = next((w for w in workers if w["api_key"] == api_key), None)
        if not entry:
            return False, ""
        registered = entry["worker_id"] or ""
        if registered and query_worker_id and registered != query_worker_id:
            return False, registered
        return True, registered or query_worker_id or api_key[:8]

    def add_worker(self, worker_id: str, api_key: str) -> dict:
        now = time.time()
        self._db.exec(
            "INSERT OR REPLACE INTO workers (worker_id, api_key, status, created_at) VALUES (?, ?, 'active', ?)",
            worker_id, api_key, now,
        )
        return {"worker_id": worker_id, "api_key": api_key, "status": "active", "created_at": now}

    def delete_worker(self, worker_id: str) -> bool:
        row = self._db.exec("SELECT api_key FROM workers WHERE worker_id = ?", worker_id)
        if not row:
            return False
        self._db.exec("DELETE FROM workers WHERE worker_id = ?", worker_id)
        self._db.exec("DELETE FROM conns WHERE api_key = ?", row[0]["api_key"])
        return True

    def toggle_worker(self, worker_id: str) -> Optional[dict]:
        rows = self._db.exec("SELECT * FROM workers WHERE worker_id = ?", worker_id)
        if not rows:
            return None
        w = rows[0]
        new_status = "disabled" if w["status"] == "active" else "active"
        self._db.exec("UPDATE workers SET status = ? WHERE worker_id = ?", new_status, worker_id)
        if new_status == "disabled":
            # 使当前连接失效 → 下次 pull 收到 disconnect
            self._db.exec("DELETE FROM conns WHERE api_key = ?", w["api_key"])
        w["status"] = new_status
        return w

    def masked_workers(self) -> list[dict]:
        result = []
        for w in self.list_workers():
            key = w["api_key"]
            masked = key[:6] + "****" + key[-4:] if len(key) > 10 else "****"
            conn = self._db.exec("SELECT last_seen FROM conns WHERE api_key = ?", key)
            result.append({
                "worker_id": w["worker_id"],
                "api_key": masked,
                "status": w["status"],
                "created_at": w["created_at"],
                "last_seen": conn[0]["last_seen"] if conn else None,
            })
        return result

    # ── 连接生命周期（pull 模型） ────────────────────────────────────

    def register(self, api_key: str, worker_id: str, last_seq: int) -> Optional[dict]:
        """Returns {worker_id, conn_token, replay} 或 None（worker_id 不匹配）。

        同 api_key 重复注册直接覆盖 conn_token（supersede 旧连接）。
        """
        is_valid, canonical = self.validate_worker_id(api_key, worker_id)
        if not is_valid:
            return None
        token = uuid.uuid4().hex
        now = time.time()
        self._db.exec(
            "INSERT OR REPLACE INTO conns (api_key, worker_id, conn_token, connected_at, last_seq, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            api_key, canonical, token, now, last_seq, now,
        )
        replay = self._entries_after(last_seq)
        return {"worker_id": canonical, "conn_token": token, "replay": replay}

    def pull(self, api_key: str, conn_token: str, after_seq: int) -> dict:
        """Returns {entries, disconnect}。disconnect 非空时连接应结束。"""
        rows = self._db.exec("SELECT conn_token FROM conns WHERE api_key = ?", api_key)
        if not rows:
            return {"entries": [], "disconnect": "disabled"}
        if rows[0]["conn_token"] != conn_token:
            return {"entries": [], "disconnect": "superseded"}
        entries = self._entries_after(after_seq)
        now = time.time()
        new_last_seq = entries[-1]["seq"] if entries else after_seq
        self._db.exec(
            "UPDATE conns SET last_seen = ?, last_seq = ? WHERE api_key = ?",
            now, new_last_seq, api_key,
        )
        return {"entries": entries, "disconnect": None}

    def unregister(self, api_key: str, conn_token: str) -> None:
        """WS 关闭时注销；token 比对防止误删已 supersede 的新连接。"""
        rows = self._db.exec("SELECT conn_token FROM conns WHERE api_key = ?", api_key)
        if rows and rows[0]["conn_token"] == conn_token:
            self._db.exec("DELETE FROM conns WHERE api_key = ?", api_key)

    def touch(self, api_key: str, conn_token: str, last_seq: int) -> None:
        """WS 推送成功后刷新 last_seen / last_seq。"""
        self._db.exec(
            "UPDATE conns SET last_seen = ?, last_seq = ? WHERE api_key = ? AND conn_token = ?",
            time.time(), last_seq, api_key, conn_token,
        )

    def online_workers(self) -> list[dict]:
        cutoff = time.time() - ONLINE_THRESHOLD_SECS
        rows = self._db.exec(
            "SELECT worker_id, connected_at, last_seq FROM conns WHERE last_seen >= ?", cutoff,
        )
        return rows

    # ── 信号日志 ────────────────────────────────────────────────────

    def _entries_after(self, seq: int) -> list[dict]:
        rows = self._db.exec(
            "SELECT seq, ts, payload FROM signals WHERE seq > ? ORDER BY seq", seq,
        )
        return [
            {"seq": r["seq"], "ts": r["ts"], "signal": json.loads(r["payload"])}
            for r in rows
        ]

    def append_signal(self, signal_dict: dict) -> int:
        rows = self._db.exec("SELECT COALESCE(MAX(seq), 0) AS m FROM signals")
        seq = int(rows[0]["m"]) + 1
        self._db.exec(
            "INSERT INTO signals (seq, ts, payload) VALUES (?, ?, ?)",
            seq, time.time(), json.dumps(signal_dict),
        )
        self._db.exec(
            "DELETE FROM signals WHERE seq <= (SELECT MAX(seq) FROM signals) - ?",
            self._backlog,
        )
        return seq

    @property
    def signal_count(self) -> int:
        rows = self._db.exec("SELECT COALESCE(MAX(seq), 0) AS m FROM signals")
        return int(rows[0]["m"])

    # ── 解析上下文（滚动消息历史，最多 10 条） ────────────────────────

    def recent_history(self, limit: int = 10) -> list[str]:
        rows = self._db.exec(
            "SELECT line FROM history ORDER BY id DESC LIMIT ?", limit,
        )
        return [r["line"] for r in reversed(rows)]

    def append_history(self, line: str, keep: int = 10) -> None:
        self._db.exec("INSERT INTO history (line) VALUES (?)", line)
        self._db.exec(
            "DELETE FROM history WHERE id <= (SELECT MAX(id) FROM history) - ?", keep,
        )

    # ── 信号源管理（对等 VM 版 collectors 卡片：自动发现 + 启停 + 统计） ──

    def touch_source(self, name: str, source_type: str) -> str:
        """消息入链时登记来源并计数。Returns 该源当前 status（disabled 则调用方丢弃）。"""
        if not name:
            name = source_type or "unknown"
        now = time.time()
        rows = self._db.exec("SELECT status FROM sources WHERE name = ?", name)
        if rows:
            self._db.exec(
                "UPDATE sources SET msg_count = msg_count + 1, last_seen = ?, source_type = ? WHERE name = ?",
                now, source_type, name,
            )
            return rows[0]["status"]
        self._db.exec(
            "INSERT INTO sources (name, source_type, status, msg_count, last_seen) VALUES (?, ?, 'active', 1, ?)",
            name, source_type, now,
        )
        return "active"

    def list_sources(self) -> list[dict]:
        return self._db.exec("SELECT * FROM sources ORDER BY name")

    def toggle_source(self, name: str) -> Optional[dict]:
        rows = self._db.exec("SELECT * FROM sources WHERE name = ?", name)
        if not rows:
            return None
        new_status = "disabled" if rows[0]["status"] == "active" else "active"
        self._db.exec("UPDATE sources SET status = ? WHERE name = ?", new_status, name)
        rows[0]["status"] = new_status
        return rows[0]

    # ── 运行时 KV（自定义解析规则等） ────────────────────────────────

    def kv_get(self, key: str) -> Optional[str]:
        rows = self._db.exec("SELECT v FROM kv WHERE k = ?", key)
        return rows[0]["v"] if rows else None

    def kv_set(self, key: str, value: str) -> None:
        self._db.exec("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", key, value)

    def get_custom_rules(self) -> dict:
        raw = self.kv_get("parser_rules")
        return json.loads(raw) if raw else {}

    def set_custom_rules(self, rules: dict) -> None:
        self.kv_set("parser_rules", json.dumps(rules, ensure_ascii=False))

    # ── Worker 遥测与控制回执 ───────────────────────────────────────

    def save_telemetry(self, worker_id: str, payload_json: str) -> None:
        self._db.exec(
            "INSERT OR REPLACE INTO telemetry (worker_id, payload, updated_at) VALUES (?, ?, ?)",
            worker_id, payload_json, time.time(),
        )

    def get_telemetry(self, worker_id: str) -> Optional[dict]:
        rows = self._db.exec("SELECT payload, updated_at FROM telemetry WHERE worker_id = ?", worker_id)
        if not rows:
            return None
        return {"data": json.loads(rows[0]["payload"]), "updated_at": rows[0]["updated_at"]}

    def save_control_result(self, control_id: str, worker_id: str, ok: bool, detail: str) -> None:
        now = time.time()
        self._db.exec(
            "INSERT OR REPLACE INTO control_results (control_id, worker_id, ok, detail, ts) VALUES (?, ?, ?, ?, ?)",
            control_id, worker_id, 1 if ok else 0, detail, now,
        )
        self._db.exec("DELETE FROM control_results WHERE ts < ?", now - 3600)

    def get_control_result(self, control_id: str) -> Optional[dict]:
        rows = self._db.exec("SELECT * FROM control_results WHERE control_id = ?", control_id)
        if not rows:
            return None
        r = rows[0]
        return {"control_id": r["control_id"], "worker_id": r["worker_id"],
                "ok": bool(r["ok"]), "detail": r["detail"], "ts": r["ts"]}

    # ── 事件去重（Lark/TG 重推） ─────────────────────────────────────

    def seen_event(self, event_id: str, ttl: int = 3600) -> bool:
        """已见过返回 True；未见过记录并返回 False。"""
        if not event_id:
            return False
        now = time.time()
        rows = self._db.exec("SELECT ts FROM dedup WHERE event_id = ?", event_id)
        if rows:
            return True
        self._db.exec("INSERT INTO dedup (event_id, ts) VALUES (?, ?)", event_id, now)
        self._db.exec("DELETE FROM dedup WHERE ts < ?", now - ttl)
        return False
