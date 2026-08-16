"""Gateway 对外路由：Worker SSE 流 + 状态查询"""
import json
import asyncio
from fastapi import APIRouter, Request, HTTPException, Query
from fastapi.responses import StreamingResponse

router = APIRouter()


@router.get("/worker/stream")
async def worker_stream(
    request: Request,
    api_key: str = Query(""),
    last_seq: int = Query(0),
    worker_id: str = Query(""),
):
    """Worker 主动长连接此端点，接收实时信号 SSE 流"""
    broadcaster = getattr(request.app.state, "broadcaster", None)
    if not broadcaster:
        raise HTTPException(status_code=503, detail="Gateway broadcaster not initialized")
    if not broadcaster.verify_api_key(api_key):
        raise HTTPException(status_code=401, detail="Invalid api_key")

    conn = await broadcaster.register(api_key, worker_id, last_seq)
    if conn is None:
        raise HTTPException(status_code=403, detail="worker_id mismatch or registration failed")

    async def generator():
        try:
            yield f"event: connected\ndata: {json.dumps({'worker_id': conn.worker_id})}\n\n"
            # Drain the replay backlog (older signals) before the live queue so
            # the worker receives signals strictly in seq order.
            for entry in conn.replay:
                yield f"event: signal\ndata: {json.dumps(entry)}\n\n"
            conn.replay = []
            while True:
                try:
                    entry = await asyncio.wait_for(conn.queue.get(), timeout=15.0)
                    if isinstance(entry, dict) and entry.get("event") == "disconnect":
                        yield f"event: disconnect\ndata: {json.dumps(entry.get('data', {}))}\n\n"
                        break
                    yield f"event: signal\ndata: {json.dumps(entry)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            await broadcaster.unregister(api_key, conn)

    return StreamingResponse(generator(), media_type="text/event-stream")


@router.get("/worker/status")
async def worker_status(
    request: Request,
    api_key: str = Query(""),
):
    """返回在线 Worker 列表（管理后台用）"""
    broadcaster = getattr(request.app.state, "broadcaster", None)
    if not broadcaster:
        return {"workers": [], "signal_count": 0}
    if not broadcaster.verify_api_key(api_key):
        raise HTTPException(status_code=401, detail="Invalid api_key")
    return {
        "workers": broadcaster.online_workers(),
        "signal_count": broadcaster.signal_count,
    }
