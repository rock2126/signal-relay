"""GatewayClient WebSocket 传输测试 — 本地 websockets 服务端全链路"""

import asyncio
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest
import websockets

from src.worker.gateway_client import GatewayClient


class FakeGatewayWS:
    """模拟 Gateway 的 /worker/stream WebSocket 端点。"""

    def __init__(self, entries: list[dict]):
        self.entries = entries
        self.received_params: dict = {}
        self.server = None
        self.port = 0

    async def _handler(self, ws):
        q = parse_qs(urlparse(ws.request.path).query)
        self.received_params = {k: v[0] for k, v in q.items()}
        await ws.send(json.dumps({"event": "connected", "worker_id": self.received_params.get("worker_id", "")}))
        last_seq = int(self.received_params.get("last_seq", 0))
        for entry in self.entries:
            if entry.get("seq", 0) > last_seq:
                await ws.send(json.dumps(entry))
        await ws.send(json.dumps({"event": "disconnect", "data": {"reason": "test done"}}))

    async def __aenter__(self):
        self.server = await websockets.serve(self._handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


def _entry(seq: int, trace: str, ts: float = None) -> dict:
    return {
        "seq": seq,
        "ts": ts if ts is not None else time.time(),
        "signal": {"trace_id": trace, "signal_type": "open_long", "ts": ts or time.time()},
    }


async def test_ws_transport_receives_signals(tmp_path):
    received = []

    async def on_signal(signal_dict):
        received.append(signal_dict)

    async with FakeGatewayWS([_entry(1, "tid_a"), _entry(2, "tid_b")]) as server:
        client = GatewayClient(
            gateway_url=f"ws://127.0.0.1:{server.port}",
            api_key="k1",
            worker_id="w1",
            on_signal=on_signal,
            state_path=str(tmp_path / "seq.json"),
        )
        client._running = True
        await client._connect_and_receive_ws()

    assert [s["trace_id"] for s in received] == ["tid_a", "tid_b"]
    assert client._last_seq == 2
    assert server.received_params["api_key"] == "k1"
    assert server.received_params["worker_id"] == "w1"
    # last_seq 持久化
    persisted = json.loads((tmp_path / "seq.json").read_text())
    assert persisted["last_seq"] == 2


async def test_ws_transport_skips_stale_and_dedup(tmp_path):
    received = []

    async def on_signal(signal_dict):
        received.append(signal_dict)

    stale_ts = time.time() - 3600
    entries = [
        _entry(1, "tid_old", ts=stale_ts),  # 过期回放：只推进 seq 不执行
        _entry(2, "tid_new"),
        _entry(3, "tid_new"),               # 重复 trace_id：跳过
    ]
    async with FakeGatewayWS(entries) as server:
        client = GatewayClient(
            gateway_url=f"ws://127.0.0.1:{server.port}",
            api_key="k1",
            worker_id="w1",
            on_signal=on_signal,
            state_path=str(tmp_path / "seq.json"),
        )
        client._running = True
        await client._connect_and_receive_ws()

    assert [s["trace_id"] for s in received] == ["tid_new"]
    assert client._last_seq == 3


async def test_ws_resume_with_last_seq(tmp_path):
    """断线重连携带 last_seq，服务端只补发更高 seq。"""
    state = tmp_path / "seq.json"
    state.write_text(json.dumps({"last_seq": 2}))
    received = []

    async def on_signal(signal_dict):
        received.append(signal_dict)

    async with FakeGatewayWS([_entry(1, "tid_a"), _entry(2, "tid_b"), _entry(3, "tid_c")]) as server:
        client = GatewayClient(
            gateway_url=f"ws://127.0.0.1:{server.port}",
            api_key="k1",
            on_signal=on_signal,
            state_path=str(state),
        )
        assert client._last_seq == 2
        client._running = True
        await client._connect_and_receive_ws()

    assert [s["trace_id"] for s in received] == ["tid_c"]
    assert server.received_params["last_seq"] == "2"


async def test_url_scheme_selects_transport(tmp_path):
    """ws:// 走 WebSocket 分支（用 _connect_and_receive 顶层入口验证）。"""
    received = []

    async def on_signal(signal_dict):
        received.append(signal_dict)

    async with FakeGatewayWS([_entry(1, "tid_a")]) as server:
        client = GatewayClient(
            gateway_url=f"ws://127.0.0.1:{server.port}",
            api_key="k1",
            on_signal=on_signal,
        )
        client._running = True
        await client._connect_and_receive()

    assert [s["trace_id"] for s in received] == ["tid_a"]


# ── 遥测上行 + 控制下行 ─────────────────────────────────────────────

async def test_ws_telemetry_and_control(tmp_path):
    """服务端下发 control → 客户端执行并回执；遥测帧按周期上行。"""
    upstream: list[dict] = []
    done = asyncio.Event()

    async def handler(ws):
        await ws.send(json.dumps({"event": "connected", "worker_id": "w1"}))
        await ws.send(json.dumps({
            "event": "control", "control_id": "c123",
            "action": "set_source_rule", "params": {"source": "Telegram", "status": "test"},
        }))
        async for raw in ws:
            frame = json.loads(raw)
            upstream.append(frame)
            # 收到回执 + 至少一帧遥测后结束
            if any(f["event"] == "control_result" for f in upstream) and \
               any(f["event"] == "telemetry" for f in upstream):
                done.set()
                await ws.send(json.dumps({"event": "disconnect", "data": {"reason": "done"}}))
                return

    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    controls: list[tuple[str, dict]] = []

    async def on_control(action, params):
        controls.append((action, params))
        return True, f"{params['source']} → {params['status']}"

    async def telemetry():
        return {"equity": 10000.0, "mt5_connected": True}

    client = GatewayClient(
        gateway_url=f"ws://127.0.0.1:{port}", api_key="k1", worker_id="w1",
        on_control=on_control, telemetry_provider=telemetry, telemetry_interval=0.2,
    )
    client._running = True
    try:
        await asyncio.wait_for(client._connect_and_receive_ws(), timeout=10)
    finally:
        server.close()
        await server.wait_closed()

    assert controls == [("set_source_rule", {"source": "Telegram", "status": "test"})]
    results = [f for f in upstream if f["event"] == "control_result"]
    assert results[0]["control_id"] == "c123" and results[0]["ok"] is True
    assert any(f["event"] == "telemetry" and f["data"]["equity"] == 10000.0 for f in upstream)
