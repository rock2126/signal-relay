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
from typing import Optional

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


def _make_workers_ai_client(ai_binding, model: str):
    """Workers AI (env.AI.run) 适配成 LLMClient 接口。

    继承 vendored LLMClient 复用 chat_json 的 markdown 清理逻辑，
    只重写 chat() 走 AI binding FFI —— 推理跑在 Cloudflare 边缘 GPU，
    没有出站到第三方 API 的公网往返。
    """
    import re as _re

    import js
    from pyodide.ffi import to_js

    from vendor.analyzer.llm_client import LLMClient

    class _WorkersAIClient(LLMClient):
        def __init__(self):  # noqa: D401 — 不走基类 provider 装配
            self._ai = ai_binding
            self._model = model

        async def chat(self, prompt: str) -> str:
            raw = await self._ai.run(self._model, to_js({
                "messages": [{"role": "user", "content": prompt}],
                "max_completion_tokens": 2048,
            }, dict_converter=js.Object.fromEntries))
            data = raw.to_py() if hasattr(raw, "to_py") else raw
            # 本模型输出为 OpenAI chat.completion 格式（见模型文档 Output schema）
            text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "") \
                or data.get("response", "")
            # 剥掉思考模式的 <think> 段（DeepSeek V4 支持 thinking mode）
            return _re.sub(r"<think>.*?</think>", "", str(text), flags=_re.DOTALL).strip()

    return _WorkersAIClient()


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
        # 自定义意图 Prompt（DO 重启后从存储恢复；默认值先留档）
        from vendor.analyzer import signal_parser as _sp
        self._default_intent_prompt = _sp.INTENT_PROMPT
        custom_prompt = self._core.kv_get("parser_prompt")
        if custom_prompt:
            _sp.INTENT_PROMPT = custom_prompt

    _PROMPT_PLACEHOLDERS = ("history_section", "learning_section", "skills_section", "message")

    def _apply_prompt(self, prompt: str) -> Optional[str]:
        """校验并热应用自定义 Prompt。Returns 错误信息或 None。"""
        from vendor.analyzer import signal_parser as _sp
        target = prompt or self._default_intent_prompt
        # 1) 必需占位符必须全部出现（缺 {message} 等会让解析静默失效）
        missing = [k for k in self._PROMPT_PLACEHOLDERS if f"{{{k}}}" not in target]
        if missing:
            return "Prompt 模板缺少必需占位符: " + " ".join(f"{{{k}}}" for k in missing)
        # 2) 模板必须可 format（捕获多余/非法的花括号）
        try:
            target.format(**{k: "x" for k in self._PROMPT_PLACEHOLDERS})
        except (KeyError, IndexError, ValueError) as e:
            return f"Prompt 模板无法渲染（JSON 示例等字面花括号需写成 {{{{ }}}}）: {e}"
        self._core.kv_set("parser_prompt", prompt)
        _sp.INTENT_PROMPT = target
        return None

    # ── 解析器（isolate 内惰性单例，vendor 自 relay src/analyzer） ────

    def _build_rule_parser(self):
        """按 DO 存储的自定义规则构建规则解析器（未自定义时用内置默认）。"""
        from vendor.analyzer.rule_parser import RuleSignalParser

        custom = self._core.get_custom_rules()
        return RuleSignalParser(
            open_long_rules=custom.get("open_long") or None,
            open_short_rules=custom.get("open_short") or None,
            close_rules=custom.get("close") or None,
            close_all_rules=custom.get("close_all") or None,
        )

    def _get_parser(self):
        if self._parser is not None:
            return self._parser
        from vendor.analyzer.llm_client import LLMClient
        from vendor.analyzer.signal_parser import LLMSignalParser

        provider = getattr(self.env, "LLM_PROVIDER", "custom") or "custom"
        api_key = getattr(self.env, "LLM_API_KEY", "") or ""
        min_conf = float(getattr(self.env, "MIN_CONFIDENCE", "0.7") or "0.7")
        fallback = self._build_rule_parser()

        if provider == "workers-ai" and getattr(self.env, "AI", None) is not None:
            client = _make_workers_ai_client(
                self.env.AI,
                getattr(self.env, "WORKERS_AI_MODEL", "") or "@cf/deepseek-ai/deepseek-v4-flash-0731",
            )
            self._parser = LLMSignalParser(client, min_conf, fallback_parser=fallback)
        elif api_key:
            client = LLMClient(
                provider=provider,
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

        if method == "GET" and path == "/telemetry":
            t = self._core.get_telemetry(params.get("worker_id", ""))
            if t is None:
                return _json_response({"error": "no telemetry"}, status=404)
            return _json_response(t)

        if method == "POST" and path == "/control":
            body = json.loads(await request.text())
            worker_id = body.get("worker_id", "")
            import uuid as _uuid
            control_id = _uuid.uuid4().hex[:12]
            frame = json.dumps({
                "event": "control", "control_id": control_id,
                "action": body.get("action", ""), "params": body.get("params") or {},
            }, ensure_ascii=False)
            sent = False
            for ws in self.ctx.getWebSockets():
                if self._ws_meta(ws).get("worker_id") == worker_id:
                    try:
                        ws.send(frame)
                        sent = True
                    except Exception:
                        pass
            return _json_response({"control_id": control_id, "sent": sent})

        if method == "GET" and path == "/control-result":
            r = self._core.get_control_result(params.get("control_id", ""))
            if r is None:
                return _json_response({"pending": True})
            return _json_response(r)

        if method == "GET" and path == "/state":
            return _json_response({
                "workers": self._core.online_workers(),
                "signal_count": self._core.signal_count,
            })

        if method == "GET" and path == "/signals":
            after = int(params.get("after", 0))
            limit = min(int(params.get("limit", 50)), 200)
            entries = self._core._entries_after(after)[-limit:]
            return _json_response({"entries": entries})

        # ── 源管理 ──
        if method == "GET" and path == "/sources":
            return _json_response({"sources": self._core.list_sources()})
        if method == "POST" and path == "/sources/toggle":
            body = json.loads(await request.text())
            s = self._core.toggle_source(body.get("name", ""))
            if s is None:
                return _json_response({"error": "not found"}, status=404)
            return _json_response(s)

        # ── 规则管理（对等 VM 版 rules 页：查看/保存/测试/LLM 提取） ──
        if path == "/rules":
            from vendor.analyzer.rule_parser import RuleSignalParser
            if method == "GET":
                custom = self._core.get_custom_rules()
                return _json_response({
                    "custom": custom,
                    "defaults": {
                        "open_long": RuleSignalParser.DEFAULT_OPEN_LONG_RULES,
                        "open_short": RuleSignalParser.DEFAULT_OPEN_SHORT_RULES,
                        "close": RuleSignalParser.DEFAULT_CLOSE_RULES,
                        "close_all": RuleSignalParser.DEFAULT_CLOSE_ALL_RULES,
                    },
                })
            if method == "PUT":
                body = json.loads(await request.text())
                # 校验正则可编译，坏规则直接拒绝
                import re as _re
                for kind, patterns in (body or {}).items():
                    for p in patterns or []:
                        try:
                            _re.compile(p)
                        except _re.error as e:
                            return _json_response(
                                {"error": f"无效正则 [{kind}] {p!r}: {e}"}, status=400)
                self._core.set_custom_rules(body or {})
                self._parser = None  # 热生效：下次解析重建
                return _json_response({"status": "ok"})

        if method == "POST" and path == "/rules/test":
            body = json.loads(await request.text())
            signal = await self._build_rule_parser().parse(body.get("content", ""))
            symbol = getattr(self.env, "SYMBOL", "XAUUSD") or "XAUUSD"
            msg = {"content": body.get("content", ""), "sender_name": "规则测试",
                   "source_type": "test", "source_name": "规则测试", "collector_name": "AdminUI"}
            return _json_response({"signal": build_signal_dict(signal, msg, symbol)})

        # ── Prompt 管理（对等 VM 版 /prompt：在线编辑意图识别提示词，热生效） ──
        if path == "/prompt":
            if method == "GET":
                return _json_response({
                    "custom": self._core.kv_get("parser_prompt") or "",
                    "default": self._default_intent_prompt,
                })
            if method == "PUT":
                body = json.loads(await request.text())
                err = self._apply_prompt(body.get("prompt", "") or "")
                if err:
                    return _json_response({"error": err}, status=400)
                return _json_response({"status": "ok"})

        if method == "POST" and path == "/rules/extract":
            body = json.loads(await request.text())
            return _json_response(await self._extract_rule(body.get("content", "")))

        if method == "POST" and path == "/parse":
            # 喊单解析测试：只解析不广播、不入历史（管理后台 Chat 页）
            # 可选 body.model 临时指定 Workers AI 模型（用于横评延迟/质量）
            body = json.loads(await request.text())
            content = body.get("content", "")
            override_model = body.get("model", "")
            if override_model and getattr(self.env, "AI", None) is not None:
                from vendor.analyzer.signal_parser import LLMSignalParser
                client = _make_workers_ai_client(self.env.AI, override_model)
                parser = LLMSignalParser(client, 0.7, fallback_parser=self._build_rule_parser())
            else:
                parser = self._get_parser()
            signal = await parser.parse(content, history=self._core.recent_history())
            symbol = getattr(self.env, "SYMBOL", "XAUUSD") or "XAUUSD"
            msg = {"content": content, "sender_name": body.get("sender_name", "测试"),
                   "source_type": "test", "source_name": "解析测试", "collector_name": "AdminUI"}
            return _json_response({"signal": build_signal_dict(signal, msg, symbol)})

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
        """Worker 上行帧：telemetry（状态快照）/ control_result（控制回执）。"""
        meta = self._ws_meta(ws)
        if not meta:
            return
        try:
            frame = json.loads(str(message))
        except (json.JSONDecodeError, TypeError):
            return
        event = frame.get("event")
        if event == "telemetry":
            self._core.save_telemetry(
                meta.get("worker_id", ""),
                json.dumps(frame.get("data") or {}, ensure_ascii=False),
            )
        elif event == "control_result":
            self._core.save_control_result(
                frame.get("control_id", ""),
                meta.get("worker_id", ""),
                bool(frame.get("ok")),
                str(frame.get("detail", "")),
            )

    async def webSocketClose(self, ws, code, reason, wasClean):  # noqa: N802
        meta = self._ws_meta(ws)
        if meta:
            self._core.unregister(meta.get("api_key", ""), meta.get("conn_token", ""))

    async def webSocketError(self, ws, error):  # noqa: N802
        meta = self._ws_meta(ws)
        if meta:
            self._core.unregister(meta.get("api_key", ""), meta.get("conn_token", ""))

    # ── LLM 规则提取（对等 VM 版 rules/extract） ─────────────────────

    async def _extract_rule(self, content: str) -> dict:
        # 复用解析器的 LLM 客户端（Workers AI 或第三方，与 _get_parser 一致）
        client = getattr(self._get_parser(), "llm_client", None)
        if client is None:
            return {"error": "未配置 LLM（Workers AI binding 或 LLM_API_KEY），无法智能提取"}
        prompt = (
            "你是交易信号正则规则专家。给定一条中文喊单示例，生成一条 Python 正则（re 模块、"
            "配合 re.IGNORECASE 使用）用于匹配同类表达，并判断其信号类型。\n"
            f"喊单示例：{content}\n\n"
            '只输出 JSON：{"kind": "open_long|open_short|close|close_all", '
            '"pattern": "正则表达式", "explanation": "一句话解释匹配逻辑"}'
        )
        try:
            result = await client.chat_json(prompt)
        except Exception as e:
            return {"error": f"LLM 提取失败: {e}"}
        import re as _re
        pattern = result.get("pattern", "")
        try:
            _re.compile(pattern)
        except _re.error as e:
            return {"error": f"LLM 生成的正则无效: {e}", "raw": result}
        return {"kind": result.get("kind", ""), "pattern": pattern,
                "explanation": result.get("explanation", "")}

    # ── 消息 → 解析 → 广播 ──────────────────────────────────────────

    async def _ingest(self, msg: dict) -> dict:
        """与 relay core.py Gateway 模式行为一致：解析所有消息并广播（含无效信号）。"""
        event_id = msg.get("event_id", "")
        if event_id and self._core.seen_event(event_id):
            return {"status": "duplicate", "event_id": event_id}

        # 源级开关：停用的源直接丢弃（对等 VM 版 collector toggle）
        status = self._core.touch_source(
            msg.get("collector_name", "") or msg.get("source_type", ""),
            msg.get("source_type", ""),
        )
        if status == "disabled":
            return {"status": "source_disabled"}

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
