"""解析管线 + signal_dict schema 测试（vendor 的规则解析器真实跑）"""

import pytest

from pipeline import (
    SSE_KEEPALIVE,
    build_signal_dict,
    sse_connected,
    sse_disconnect,
    sse_signal,
)
from vendor.analyzer.rule_parser import RuleSignalParser

# Worker 端 _execute_from_gateway_signal 依赖的完整字段集（relay core.py 广播 schema）
EXPECTED_KEYS = {
    "trace_id", "signal_type", "is_valid", "reason", "symbol",
    "entry_price", "entry_low", "entry_high", "stop_loss", "take_profit",
    "amount", "close_ratio", "target_ticket", "tag",
    "raw_message", "source_name", "collector_name", "source_type", "ts",
}

MSG = {
    "content": "现在多 4500",
    "sender_name": "张三",
    "source_type": "telegram",
    "source_name": "信号群",
    "collector_name": "主群",
}


async def test_rule_parse_to_signal_dict_schema():
    signal = await RuleSignalParser().parse(MSG["content"])
    d = build_signal_dict(signal, MSG, symbol="XAUUSD")
    assert set(d.keys()) == EXPECTED_KEYS
    assert d["signal_type"] == "open_long"
    assert d["is_valid"] is True
    assert d["symbol"] == "XAUUSD"
    assert d["raw_message"] == "现在多 4500"
    assert d["source_type"] == "telegram"
    assert d["trace_id"].startswith("tid_")


async def test_non_signal_message_still_broadcast_shape():
    signal = await RuleSignalParser().parse("今天行情怎么样")
    d = build_signal_dict(signal, {**MSG, "content": "今天行情怎么样"}, symbol="XAUUSD")
    assert d["signal_type"] == "none"
    assert d["is_valid"] is False
    assert d["reason"] != ""


# ── SSE 帧格式（与 relay gateway/routes.py 逐字节一致） ───────────────

def test_sse_frames_match_vm_protocol():
    assert sse_connected("w1") == 'event: connected\ndata: {"worker_id": "w1"}\n\n'
    entry = {"seq": 3, "ts": 1.0, "signal": {"trace_id": "tid_x"}}
    assert sse_signal(entry).startswith("event: signal\ndata: {")
    assert sse_signal(entry).endswith("\n\n")
    assert sse_disconnect({"reason": "disabled"}) == 'event: disconnect\ndata: {"reason": "disabled"}\n\n'
    assert SSE_KEEPALIVE == ": keepalive\n\n"
