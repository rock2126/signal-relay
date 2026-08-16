"""GatewayBroadcasterDO — Durable Object 运行时胶水。

状态逻辑全部在 do_logic.BroadcasterCore（纯 Python，可单测）；本文件负责：
1. 用 DO 内置 SQLite (ctx.storage.sql) 实现 SqlStore 接口
2. 在 DO 内完成 消息 → LLM/规则解析 → append_signal（滚动历史与 seq
   都在这里，单点串行天然一致）
3. HTTP JSON 路由（SSE 桥接层与管理 API 调用）
4. WebSocket 直推端点（hibernation API）：/worker/stream 带 Upgrade 头
   时升级为 WS，信号 append 后毫秒级 ws.send，DO 空闲时可休眠省时长费

WS 帧协议 = SSE data 帧的同一 JSON：
  连接确认 {"event": "connected", "worker_id": ...}
  信号     {"seq", "ts", "signal": {...}}
  踢线     {"event": "disconnect", "data": {"reason": ...}} 后跟 close
"""

import json

from workers import DurableObject, Response

from do_logic import BroadcasterCore
from pipeline import build_signal_dict


class _SqlStoreDO:
    """把 ctx.storage.sql 适配成 do_logic.SqlStore（list[dict]）。"""

    def __init__(self, sql):
        self._sql = sql

    def exec(self, query: str, *params) -> list[dict]:
        cursor = self._sql.exec(query, *params)
        rows = []
        try:
            raw = cursor.toArray()
        except AttributeError:
            raw = list(cursor)
        for row in raw:
            try:
                rows.append(dict(row))
            except (TypeError, ValueError):
                # JsProxy 行对象：按列名取属性
                cols = list(cursor.columnNames) if hasattr(cursor, "columnNames") else []
                rows.append({c: getattr(row, c) for c in cols})
        return rows


def _json_response(payload: dict, status: int = 200) -> Response:
    return Response(json.dumps(payload), status=status,
                    headers={"content-type": "application/json"})


class GatewayBroadcasterDO(DurableObject):
    def __init__(self, ctx, env):
        super().__init__(ctx, env)
        self.ctx = ctx
        self.env = env
        self._core = BroadcasterCore(
            _SqlStoreDO(ctx.storage.sql),
            secret=getattr(env, "BROADCAST_SECRET", "") or "",
            backlog=int(getattr(env, "SIGNAL_BACKLOG", "200") or "200"),
        )
        self._parser = None

    # ── 解析器（isolate 内惰性单例，vendor 自 relay src/analyzer） ────

    def _get_parser(self):
        if self._parser is not None:
            return self._parser
        from vendor.analyzer.llm_client import LLMClient
        from vendor.analyzer.rule_parser import RuleSignalParser
        from vendor.analyzer.signal_parser import LLMSignalParser

        api_key = getattr(self.env, "LLM_API_KEY", "") or ""
        min_conf = float(getattr(self.env, "MIN_CONFIDENCE", "0.7") or "0.7")
        fallback = RuleSignalParser()
        if api_key:
            client = LLMClient(
                provider=getattr(self.env, "LLM_PROVIDER", "custom") or "custom",
                api_key=api_key,
                model=getattr(self.env, "LLM_MODEL", "") or "",
                base_url=getattr(self.env, "LLM_BASE_URL", "") or "",
            )
            self._parser = LLMSignalParser(client, min_conf, fallback_parser=fallback)
        else:
            self._parser = fallback
        return self._parser

    # ── 路由 ────────────────────────────────────────────────────────

    async def fetch(self, request):
        from urllib.parse import parse_qs, urlparse

        url = urlparse(request.url)
        path = url.path
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        method = request.method

        # WebSocket 升级（入口 Worker 原样转发的 /worker/stream）
        upgrade = (request.headers.get("Upgrade") or "").lower()
        if path == "/worker/stream" and upgrade == "websocket":
            return self._handle_ws_upgrade(params)

        if method == "POST" and path == "/ingest":
            body = json.loads(await request.text())
            return _json_response(await self._ingest(body))

        if method == "POST" and path == "/register":
            body = json.loads(await request.text())
            api_key = body.get("api_key", "")
            if not self._core.verify_api_key(api_key):
                return _json_response({"error": "invalid api_key"}, status=401)
            reg = self._core.register(api_key, body.get("worker_id", ""), int(body.get("last_seq", 0)))
            if reg is None:
                return _json_response({"error": "worker_id mismatch"}, status=403)
            # SSE 注册也会 supersede 同 api_key 的旧 WS 连接
            self._close_ws_connections(api_key, "superseded", except_token=reg["conn_token"])
            return _json_response(reg)

        if method == "GET" and path == "/pull":
            return _json_response(self._core.pull(
                params.get("api_key", ""),
                params.get("token", ""),
                int(params.get("after", 0)),
            ))

        if method == "GET" and path == "/state":
            return _json_response({
                "workers": self._core.online_workers(),
                "signal_count": self._core.signal_count,
            })

        if path == "/workers":
            if method == "GET":
                return _json_response({"workers": self._core.masked_workers()})
            if method == "POST":
                body = json.loads(await request.text())
                created = self._core.add_worker(body["worker_id"], body["api_key"])
                return _json_response(created)

        if method == "POST" and path == "/workers/toggle":
            body = json.loads(await request.text())
            w = self._core.toggle_worker(body.get("worker_id", ""))
            if w is None:
                return _json_response({"error": "not found"}, status=404)
            if w["status"] == "disabled":
                self._close_ws_connections(w["api_key"], "disabled")
            return _json_response({"worker_id": w["worker_id"], "status": w["status"]})

        if method == "DELETE" and path.startswith("/workers/"):
            worker_id = path.rsplit("/", 1)[1]
            entry = next((x for x in self._core.list_workers() if x["worker_id"] == worker_id), None)
            ok = self._core.delete_worker(worker_id)
            if ok and entry:
                self._close_ws_connections(entry["api_key"], "deleted")
            return _json_response({"deleted": ok}, status=200 if ok else 404)

        return _json_response({"error": f"no route {method} {path}"}, status=404)

    # ── WebSocket 直推（hibernation API） ────────────────────────────

    def _handle_ws_upgrade(self, params: dict):
        import js
        from js import Object, WebSocketPair
        from pyodide.ffi import to_js

        api_key = params.get("api_key", "")
        if not self._core.verify_api_key(api_key):
            return _json_response({"error": "invalid api_key"}, status=401)
        reg = self._core.register(
            api_key, params.get("worker_id", ""), int(params.get("last_seq", 0)),
        )
        if reg is None:
            return _json_response({"error": "worker_id mismatch"}, status=403)

        # supersede：踢掉同 api_key 的旧 WS 连接
        self._close_ws_connections(api_key, "superseded", except_token=reg["conn_token"])

        pair = WebSocketPair.new()
        client, server = Object.values(pair)
        self.ctx.acceptWebSocket(server)
        # attachment 在 hibernation 唤醒后仍可读，存 JSON 字符串避免结构化克隆差异
        server.serializeAttachment(json.dumps({
            "api_key": api_key,
            "worker_id": reg["worker_id"],
            "conn_token": reg["conn_token"],
        }))

        server.send(json.dumps({"event": "connected", "worker_id": reg["worker_id"]}))
        for entry in reg["replay"]:
            server.send(json.dumps(entry))

        return js.Response.new(
            None, to_js({"status": 101, "webSocket": client}, dict_converter=Object.fromEntries),
        )

    @staticmethod
    def _ws_meta(ws) -> dict:
        try:
            raw = ws.deserializeAttachment()
            return json.loads(raw) if isinstance(raw, str) else {}
        except Exception:
            return {}

    def _close_ws_connections(self, api_key: str, reason: str, except_token: str = "") -> None:
        for ws in self.ctx.getWebSockets():
            meta = self._ws_meta(ws)
            if meta.get("api_key") != api_key or meta.get("conn_token") == except_token:
                continue
            try:
                ws.send(json.dumps({"event": "disconnect", "data": {"reason": reason}}))
                ws.close(1000, reason)
            except Exception:
                pass

    def _push_ws(self, entry: dict) -> None:
        payload = json.dumps(entry)
        for ws in self.ctx.getWebSockets():
            meta = self._ws_meta(ws)
            if not meta:
                continue
            try:
                ws.send(payload)
                self._core.touch(meta["api_key"], meta["conn_token"], entry["seq"])
            except Exception:
                try:
                    ws.close(1011, "send failed")
                except Exception:
                    pass

    # hibernation 回调（运行时按 camelCase 方法名派发）
    async def webSocketMessage(self, ws, message):  # noqa: N802
        # Worker 客户端不发业务消息；容忍心跳类文本
        return

    async def webSocketClose(self, ws, code, reason, wasClean):  # noqa: N802
        meta = self._ws_meta(ws)
        if meta:
            self._core.unregister(meta.get("api_key", ""), meta.get("conn_token", ""))

    async def webSocketError(self, ws, error):  # noqa: N802
        meta = self._ws_meta(ws)
        if meta:
            self._core.unregister(meta.get("api_key", ""), meta.get("conn_token", ""))

    # ── 消息 → 解析 → 广播 ──────────────────────────────────────────

    async def _ingest(self, msg: dict) -> dict:
        """与 relay core.py Gateway 模式行为一致：解析所有消息并广播（含无效信号）。"""
        event_id = msg.get("event_id", "")
        if event_id and self._core.seen_event(event_id):
            return {"status": "duplicate", "event_id": event_id}

        history = self._core.recent_history()
        parser = self._get_parser()
        signal = await parser.parse(msg.get("content", ""), history=history)
        self._core.append_history(f"{msg.get('sender_name', '')}: {msg.get('content', '')}")

        symbol = getattr(self.env, "SYMBOL", "XAUUSD") or "XAUUSD"
        signal_dict = build_signal_dict(signal, msg, symbol)
        seq = self._core.append_signal(signal_dict)
        # WS 在线连接毫秒级直推；SSE 桥接连接靠 /pull 轮询取走
        self._push_ws({"seq": seq, "ts": signal_dict["ts"], "signal": signal_dict})
        return {"status": "ok", "seq": seq, "signal": signal_dict}
