"""消息 → 解析 → 广播 signal_dict 的纯逻辑层。

signal_dict schema 与 relay `core.py` Gateway 模式的 broadcaster.broadcast()
逐字段一致 —— Worker 端 `_execute_from_gateway_signal` 依赖这个 schema。
"""

import time
import uuid
from typing import Optional

from vendor.analyzer.base import TradingSignal


def build_signal_dict(signal: TradingSignal, msg: dict, symbol: str) -> dict:
    """与 relay core.py 广播 schema 保持一致（含 P3 修复的 entry_low/high）。"""
    return {
        "trace_id": f"tid_{uuid.uuid4().hex[:8]}",
        "signal_type": signal.signal_type.value,
        "is_valid": signal.is_valid,
        "reason": signal.reason if not signal.is_valid else "",
        "symbol": getattr(signal, "symbol", None) or symbol,
        "entry_price": signal.entry_price,
        "entry_low": signal.entry_low,
        "entry_high": signal.entry_high,
        "stop_loss": signal.stop_loss,
        "take_profit": signal.take_profit,
        "amount": signal.amount,
        "close_ratio": getattr(signal, "close_ratio", 0),
        "target_ticket": getattr(signal, "target_ticket", ""),
        "tag": getattr(signal, "tag_hint", ""),
        "raw_message": (msg.get("content") or "")[:300],
        "source_name": msg.get("source_name", ""),
        "collector_name": msg.get("collector_name", ""),
        "source_type": msg.get("source_type", ""),
        "ts": int(time.time()),
    }


# ── SSE 帧（与 relay gateway/routes.py 协议逐字节一致） ────────────────

def sse_connected(worker_id: str) -> str:
    import json
    return f"event: connected\ndata: {json.dumps({'worker_id': worker_id})}\n\n"


def sse_signal(entry: dict) -> str:
    import json
    return f"event: signal\ndata: {json.dumps(entry)}\n\n"


def sse_disconnect(data: Optional[dict] = None) -> str:
    import json
    return f"event: disconnect\ndata: {json.dumps(data or {})}\n\n"


SSE_KEEPALIVE = ": keepalive\n\n"


# ── api_key 校验（与 GatewayBroadcaster.verify_api_key 语义一致） ──────

def verify_api_key(api_key: str, workers: list[dict], secret: str) -> bool:
    """workers 注册表非空时只认表内 active key；否则回退 broadcast_secret。"""
    if not api_key:
        return False
    if workers:
        return any(w.get("api_key") == api_key and w.get("status") == "active" for w in workers)
    if secret:
        return api_key == secret
    return True


def validate_worker_id(api_key: str, query_worker_id: str, workers: list[dict]) -> tuple[bool, str]:
    """与 GatewayBroadcaster.validate_worker_id 语义一致。"""
    if not workers:
        return True, query_worker_id if query_worker_id else api_key[:8]
    entry = next((w for w in workers if w.get("api_key") == api_key), None)
    if not entry:
        return False, ""
    registered_id = entry.get("worker_id", "")
    if registered_id and query_worker_id and registered_id != query_worker_id:
        return False, registered_id
    canonical = registered_id or query_worker_id or api_key[:8]
    return True, canonical
