"""Worker 侧：主动连接 Gateway WebSocket，接收信号后触发本地执行"""
import asyncio
import json
import time
from collections import OrderedDict
from pathlib import Path
from typing import Optional, Callable, Awaitable
from loguru import logger

# 超过此时间的回放信号只推进 last_seq，不触发下单（防止 Worker 重启重放历史）
STALE_EXECUTION_SECS = 90


class GatewayClient:
    """
    维持到 Gateway 的持久 WebSocket 连接（gateway_url 须为 ws:// 或 wss://）。
    收到 signal 事件后调用 on_signal(signal_dict) 异步回调。
    自动断线重连，携带 last_seq 供 Gateway replay 补发信号。
    同一条 WS 承载遥测上行与控制下行。
    """

    def __init__(
        self,
        gateway_url: str,
        api_key: str,
        worker_id: str = "",
        on_signal: Optional[Callable[[dict], Awaitable[None]]] = None,
        reconnect_interval: float = 5.0,
        state_path: Optional[str] = None,
        telemetry_provider: Optional[Callable[[], Awaitable[dict]]] = None,
        on_control: Optional[Callable[[str, dict], Awaitable[tuple[bool, str]]]] = None,
        telemetry_interval: float = 30.0,
    ):
        self._gateway_url = gateway_url.rstrip("/")
        if self._gateway_url and not self._gateway_url.startswith(("ws://", "wss://")):
            raise ValueError(f"gateway_url 必须是 ws:// 或 wss://，got: {gateway_url}")
        self._api_key = api_key
        self._worker_id = worker_id
        self._on_signal = on_signal
        self._reconnect_interval = reconnect_interval
        self._state_path = Path(state_path) if state_path else None
        self._last_seq: int = self._load_last_seq()
        self._executed_trace_ids: OrderedDict[str, None] = OrderedDict()
        self._running = False
        self._connected = False  # True only after WS connection established
        self._task: Optional[asyncio.Task] = None
        # 双向能力：遥测上行 + 控制下行
        self._telemetry_provider = telemetry_provider
        self._on_control = on_control
        self._telemetry_interval = telemetry_interval
        self._ws = None
        self._telemetry_task: Optional[asyncio.Task] = None

    def _load_last_seq(self) -> int:
        if not self._state_path or not self._state_path.exists():
            return 0
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            seq = int(data.get("last_seq", 0))
            if seq > 0:
                logger.info(f"GatewayClient restored last_seq={seq} from {self._state_path}")
            return seq
        except Exception as e:
            logger.warning(f"Failed to load worker last_seq state: {e}")
            return 0

    def _persist_last_seq(self) -> None:
        if not self._state_path or self._last_seq <= 0:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(
                json.dumps({"last_seq": self._last_seq, "updated_at": int(time.time())}),
                encoding="utf-8",
            )
        except Exception as e:
            logger.warning(f"Failed to persist worker last_seq: {e}")

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info(f"GatewayClient started → {self._gateway_url} (last_seq={self._last_seq})")

    async def stop(self) -> None:
        self._running = False
        self._connected = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._persist_last_seq()

    async def _run_loop(self) -> None:
        while self._running:
            try:
                await self._connect_and_receive()
            except Exception as e:
                logger.warning(f"Gateway connection error: {e}. Reconnecting in {self._reconnect_interval}s")
            if self._running:
                await asyncio.sleep(self._reconnect_interval)

    async def _connect_and_receive(self) -> None:
        """WebSocket 传输：每条文本消息 = 一个 JSON entry。

        服务端事件帧 {"event": "connected"|"disconnect"|"control", ...} 与信号
        entry {"seq", "ts", "signal"} 共用一条消息流。
        """
        from urllib.parse import urlencode

        import websockets

        qs = urlencode({
            "api_key": self._api_key,
            "last_seq": self._last_seq,
            "worker_id": self._worker_id,
        })
        url = f"{self._gateway_url}/worker/stream?{qs}"
        logger.info(
            f"Connecting to Gateway (WS): {self._gateway_url} "
            f"(worker_id={self._worker_id}, last_seq={self._last_seq})"
        )
        async with websockets.connect(url, ping_interval=20, ping_timeout=20) as ws:
            self._ws = ws
            self._connected = True
            logger.info("Gateway WebSocket connected")
            if self._telemetry_provider:
                self._telemetry_task = asyncio.create_task(self._telemetry_loop())
            try:
                async for raw in ws:
                    if not self._running:
                        break
                    try:
                        frame = json.loads(raw)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    event = frame.get("event")
                    if event == "connected":
                        continue
                    if event == "disconnect":
                        logger.info("Gateway sent disconnect event (WS); will reconnect")
                        break
                    if event == "control":
                        await self._handle_control_frame(frame)
                        continue
                    await self._process_entry(frame)
            finally:
                if self._telemetry_task:
                    self._telemetry_task.cancel()
                    self._telemetry_task = None
                self._ws = None
        self._connected = False

    async def _telemetry_loop(self) -> None:
        """每 telemetry_interval 秒经 WS 上报一帧遥测（MT5 状态/净值/持仓/源规则）。"""
        while self._running and self._ws is not None:
            try:
                data = await self._telemetry_provider()
                await self._ws.send(json.dumps({"event": "telemetry", "data": data}, ensure_ascii=False))
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.debug(f"telemetry send failed: {e}")
            await asyncio.sleep(self._telemetry_interval)

    async def _handle_control_frame(self, frame: dict) -> None:
        """处理 Gateway 下发的控制命令并回执结果。"""
        control_id = frame.get("control_id", "")
        action = frame.get("action", "")
        params = frame.get("params") or {}
        if not self._on_control:
            ok, detail = False, "worker has no control handler"
        else:
            try:
                ok, detail = await self._on_control(action, params)
            except Exception as e:
                ok, detail = False, f"control handler error: {e}"
        logger.info(f"control {action}({params}) → ok={ok} {detail}")
        try:
            if self._ws is not None:
                await self._ws.send(json.dumps({
                    "event": "control_result", "control_id": control_id,
                    "ok": ok, "detail": detail,
                }, ensure_ascii=False))
        except Exception as e:
            logger.debug(f"control result send failed: {e}")

    async def _process_entry(self, entry: dict) -> None:
        """处理一条信号 entry。"""
        seq = entry.get("seq", 0)
        if seq:
            self._last_seq = seq  # in-memory only; persisted after successful execution

        signal_dict = entry.get("signal")
        if not signal_dict:
            return

        trace_id = signal_dict.get("trace_id", "")
        if trace_id:
            if trace_id in self._executed_trace_ids:
                logger.debug(f"Duplicate signal skipped: {trace_id}")
                return
            self._executed_trace_ids[trace_id] = None
            while len(self._executed_trace_ids) > 500:
                self._executed_trace_ids.popitem(last=False)

        signal_ts = signal_dict.get("ts") or entry.get("ts") or 0
        if signal_ts:
            age = time.time() - float(signal_ts)
            if age > STALE_EXECUTION_SECS:
                logger.info(
                    f"Skipping stale signal replay (age={age:.0f}s, trace={trace_id}, seq={seq})"
                )
                # Persist so reconnects don't keep replaying the same stale signal.
                # Stale signals are intentionally consumed without execution.
                if seq:
                    self._persist_last_seq()
                return

        if self._on_signal:
            try:
                await self._on_signal(signal_dict)
            except Exception as e:
                logger.error(f"on_signal error (trace={trace_id}): {e}")

        # Persist after execution so a crash mid-execute doesn't lose the signal permanently
        if seq:
            self._persist_last_seq()
