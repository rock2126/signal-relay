"""E2E 探针：验证 DO WebSocket 直推链路（用 relay venv 运行，需要 websockets）。

流程：WS 连接（last_seq=0 收 replay）→ 投第二条喊单 webhook → 断言实时直推帧。
"""

import asyncio
import json
import sys
import time
import urllib.request

import websockets

PORT = sys.argv[1] if len(sys.argv) > 1 else "8797"


async def main():
    uri = f"ws://127.0.0.1:{PORT}/worker/stream?api_key=testkey&worker_id=w2&last_seq=0"
    async with websockets.connect(uri, open_timeout=150) as ws:
        frames = []
        # connected + replay（seq=1，SSE 步骤已投过一条）
        for _ in range(2):
            frames.append(json.loads(await asyncio.wait_for(ws.recv(), 30)))

        # 连接保持期间投递第二条喊单 → 应被 DO 实时直推
        body = json.dumps({
            "update_id": 2,
            "message": {
                "message_id": 43, "date": int(time.time()),
                "chat": {"id": -100123, "title": "信号群"},
                "from": {"id": 777, "first_name": "李四"},
                "text": "全部平仓",
            },
        }).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{PORT}/webhook/telegram", data=body,
            headers={"content-type": "application/json"}, method="POST",
        )
        t0 = time.time()
        urllib.request.urlopen(req, timeout=60)
        frames.append(json.loads(await asyncio.wait_for(ws.recv(), 30)))
        push_latency = time.time() - t0

        assert frames[0].get("event") == "connected", frames[0]
        assert frames[1]["signal"]["signal_type"] == "open_long", frames[1]
        assert frames[2]["signal"]["raw_message"] == "全部平仓", frames[2]
        assert frames[2]["signal"]["signal_type"] == "close_all", frames[2]
        print(f"replay: seq={frames[1]['seq']} {frames[1]['signal']['signal_type']}")
        print(f"live push: seq={frames[2]['seq']} {frames[2]['signal']['signal_type']} "
              f"(webhook→WS 帧 {push_latency*1000:.0f}ms 含解析)")
        print("WS_PROBE_OK")


asyncio.run(main())
