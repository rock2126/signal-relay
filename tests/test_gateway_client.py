"""GatewayClient: last_seq persistence and stale replay skip."""
import json
import time
from unittest.mock import AsyncMock

import pytest

from src.worker.gateway_client import GatewayClient, STALE_EXECUTION_SECS


@pytest.fixture
def state_file(tmp_path):
    return tmp_path / "worker_state.json"


@pytest.mark.asyncio
async def test_skips_stale_signal_but_advances_last_seq(state_file):
    client = GatewayClient(
        gateway_url="http://gw",
        api_key="k",
        on_signal=AsyncMock(),
        state_path=str(state_file),
    )
    old_ts = int(time.time()) - STALE_EXECUTION_SECS - 10
    line = (
        "data: "
        + json.dumps({
            "seq": 42,
            "ts": time.time(),
            "signal": {
                "trace_id": "tid_old",
                "signal_type": "open_long",
                "ts": old_ts,
            },
        })
    )
    await client._handle_sse_line(line)

    client._on_signal.assert_not_called()
    assert client._last_seq == 42
    assert state_file.exists()
    assert json.loads(state_file.read_text())["last_seq"] == 42


@pytest.mark.asyncio
async def test_executes_fresh_signal(state_file):
    client = GatewayClient(
        gateway_url="http://gw",
        api_key="k",
        on_signal=AsyncMock(),
        state_path=str(state_file),
    )
    fresh_ts = int(time.time())
    line = (
        "data: "
        + json.dumps({
            "seq": 7,
            "signal": {
                "trace_id": "tid_new",
                "signal_type": "open_long",
                "ts": fresh_ts,
            },
        })
    )
    await client._handle_sse_line(line)

    client._on_signal.assert_called_once()
    assert client._last_seq == 7


def test_load_last_seq_from_disk(state_file):
    state_file.write_text(json.dumps({"last_seq": 99, "updated_at": 1}))
    client = GatewayClient(
        gateway_url="http://gw",
        api_key="k",
        state_path=str(state_file),
    )
    assert client._last_seq == 99
