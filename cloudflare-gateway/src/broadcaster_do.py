"""GatewayBroadcasterDO — Durable Object 运行时胶水。

状态逻辑全部在 do_logic.BroadcasterCore（纯 Python，可单测）；
本文件只做三件事：
1. 用 DO 内置 SQLite (ctx.storage.sql) 实现 SqlStore 接口
2. 在 DO 内完成 消息 → LLM/规则解析 → append_signal（解析进 DO 的原因：
   滚动历史与 seq 都在这里，单点串行天然一致）
3. HTTP JSON 路由（供入口 Worker 的 SSE 桥接层与管理 API 调用）

注意：Python Workers 仍是 beta，ctx.storage.sql 行对象的字段访问形式
（attribute vs dict）以 workerd 实际行为为准，_SqlStoreDO 已两种都处理。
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
            return _json_response({"worker_id": w["worker_id"], "status": w["status"]})

        if method == "DELETE" and path.startswith("/workers/"):
            worker_id = path.rsplit("/", 1)[1]
            ok = self._core.delete_worker(worker_id)
            return _json_response({"deleted": ok}, status=200 if ok else 404)

        return _json_response({"error": f"no route {method} {path}"}, status=404)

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
        return {"status": "ok", "seq": seq, "signal": signal_dict}
