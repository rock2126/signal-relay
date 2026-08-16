"""signal-relay Gateway on Cloudflare Workers — 入口 Worker。

FastAPI（Python Workers 官方支持的 ASGI 路径）承载：
- POST /webhook/telegram   Telegram Webhook（setWebhook 后 TG 主动推送）
- POST /webhook/lark       飞书事件订阅 Webhook（验签 + 解密）
- GET  /worker/stream      SSE 流 —— 与 relay VM 版协议逐帧兼容，
                           现有 gateway_client.py 不改一行即可连接
- GET  /health
- /admin/api/*             Worker 注册表管理（Bearer ADMIN_TOKEN）

状态与解析都在 GatewayBroadcasterDO（单实例 "main"）；SSE 由本层
短轮询 DO /pull 桥接（信号频率低，2s 轮询延迟可忽略）。
"""

import asyncio
import json

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

import lark_webhook
import tg_webhook
from pipeline import SSE_KEEPALIVE, sse_connected, sse_disconnect, sse_signal

app = FastAPI()

PULL_INTERVAL_SECS = 2.0
KEEPALIVE_EVERY_PULLS = 7  # ~14s 一次 keepalive，对齐 VM 版 15s


def _env(request: Request):
    return request.scope["env"]


def _do_stub(env):
    ns = env.BROADCASTER
    return ns.get(ns.idFromName("main"))


async def _do_call(env, method: str, path: str, payload: dict = None) -> dict:
    """调用 Broadcaster DO。DO fetch 的 URL host 部分无意义，仅 path/query 生效。"""
    stub = _do_stub(env)
    if payload is not None:
        resp = await stub.fetch(f"https://do{path}", method=method, body=json.dumps(payload))
    else:
        resp = await stub.fetch(f"https://do{path}", method=method)
    return json.loads(await resp.text())


# ── 健康检查 ────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "healthy", "gateway": "cloudflare-workers"}


# ── 消息接入 ────────────────────────────────────────────────────────

@app.post("/webhook/telegram")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str = Header(default=""),
):
    env = _env(request)
    expected = getattr(env, "TELEGRAM_WEBHOOK_SECRET", "") or ""
    if expected and x_telegram_bot_api_secret_token != expected:
        raise HTTPException(status_code=401, detail="bad secret token")

    update = await request.json()
    msg = tg_webhook.extract_message(
        update,
        chat_ids=tg_webhook.parse_id_set(getattr(env, "TELEGRAM_CHAT_IDS", "") or ""),
        user_ids=tg_webhook.parse_id_set(getattr(env, "TELEGRAM_USER_IDS", "") or ""),
    )
    if msg is None:
        return {"status": "ignored"}
    result = await _do_call(env, "POST", "/ingest", msg)
    return {"status": result.get("status", "ok")}


@app.post("/webhook/lark")
async def lark_webhook_route(request: Request):
    env = _env(request)
    body = (await request.body()).decode("utf-8")
    event_data = json.loads(body)

    # URL 验证（明文形态，未启用加密时）
    if event_data.get("type") == "url_verification":
        return {"challenge": event_data.get("challenge", "")}

    encrypt_key = getattr(env, "LARK_ENCRYPT_KEY", "") or ""
    verification_token = getattr(env, "LARK_VERIFICATION_TOKEN", "") or ""

    # 事件请求带签名头则验签；URL 验证请求可能不带签名头，
    # 由解密后的 token 字段校验来源
    ts = request.headers.get("X-Lark-Request-Timestamp", "")
    nonce = request.headers.get("X-Lark-Request-Nonce", "")
    signature = request.headers.get("X-Lark-Signature", "")
    has_sig = bool(ts and nonce and signature)
    if has_sig and not lark_webhook.verify_signature(
        ts, nonce, signature, body,
        encrypt_key=encrypt_key, verification_token=verification_token,
    ):
        raise HTTPException(status_code=401, detail="signature verification failed")

    decrypted = await lark_webhook.decrypt_event(event_data, encrypt_key)
    if decrypted is None:
        print("lark: decrypt failed, event discarded")
        return {"status": "ignored"}
    # 加密形态的 url_verification：解密后校验 token 再回 challenge
    if decrypted.get("type") == "url_verification":
        if verification_token and decrypted.get("token", "") != verification_token:
            raise HTTPException(status_code=401, detail="bad verification token")
        return {"challenge": decrypted.get("challenge", "")}
    # 真实事件必须带合法签名
    if not has_sig:
        raise HTTPException(status_code=401, detail="missing signature")

    chat_ids_raw = getattr(env, "LARK_CHAT_IDS", "") or ""
    chat_ids = {c.strip() for c in chat_ids_raw.split(",") if c.strip()}
    msg = lark_webhook.extract_message(decrypted, chat_ids=chat_ids or None)
    if msg is None:
        _m = (decrypted.get("event") or {}).get("message") or {}
        print(f"lark: extract None — message_type={_m.get('message_type')!r} "
              f"content={str(_m.get('content'))[:80]!r} keys={sorted(_m.keys())!r}")
        return {"status": "ignored"}
    result = await _do_call(env, "POST", "/ingest", msg)
    return {"status": result.get("status", "ok")}


# ── Worker SSE 流（协议与 relay gateway/routes.py 完全一致） ─────────

@app.get("/worker/stream")
async def worker_stream(
    request: Request,
    api_key: str = Query(""),
    last_seq: int = Query(0),
    worker_id: str = Query(""),
):
    env = _env(request)
    reg = await _do_call(env, "POST", "/register", {
        "api_key": api_key, "worker_id": worker_id, "last_seq": last_seq,
    })
    if "error" in reg:
        status = 401 if reg["error"] == "invalid api_key" else 403
        raise HTTPException(status_code=status, detail=reg["error"])

    conn_token = reg["conn_token"]
    canonical_id = reg["worker_id"]

    async def generator():
        yield sse_connected(canonical_id)
        cursor = last_seq
        for entry in reg.get("replay", []):
            cursor = entry["seq"]
            yield sse_signal(entry)
        pulls_since_data = 0
        while True:
            await asyncio.sleep(PULL_INTERVAL_SECS)
            result = await _do_call(
                env, "GET",
                f"/pull?api_key={api_key}&token={conn_token}&after={cursor}",
            )
            if result.get("disconnect"):
                yield sse_disconnect({"reason": result["disconnect"]})
                return
            entries = result.get("entries", [])
            if entries:
                pulls_since_data = 0
                for entry in entries:
                    cursor = entry["seq"]
                    yield sse_signal(entry)
            else:
                pulls_since_data += 1
                if pulls_since_data >= KEEPALIVE_EVERY_PULLS:
                    pulls_since_data = 0
                    yield SSE_KEEPALIVE

    return StreamingResponse(generator(), media_type="text/event-stream")


@app.get("/worker/status")
async def worker_status(request: Request, api_key: str = Query("")):
    env = _env(request)
    secret = getattr(env, "BROADCAST_SECRET", "") or ""
    if secret and api_key != secret:
        raise HTTPException(status_code=401, detail="Invalid api_key")
    state = await _do_call(env, "GET", "/state")
    return state


# ── 管理 API（Bearer ADMIN_TOKEN） ──────────────────────────────────

def _require_admin(request: Request, authorization: str):
    env = _env(request)
    token = getattr(env, "ADMIN_TOKEN", "") or ""
    if not token or authorization != f"Bearer {token}":
        raise HTTPException(status_code=401, detail="unauthorized")
    return env


@app.get("/admin/api/state")
async def admin_state(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return await _do_call(env, "GET", "/state")


@app.get("/admin/api/signals")
async def admin_signals(
    request: Request,
    authorization: str = Header(default=""),
    after: int = Query(0),
    limit: int = Query(50),
):
    env = _require_admin(request, authorization)
    return await _do_call(env, "GET", f"/signals?after={after}&limit={limit}")


@app.post("/admin/api/parse-test")
async def admin_parse_test(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    body = await request.json()
    return await _do_call(env, "POST", "/parse", body)


@app.get("/admin/api/sources")
async def admin_sources(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return await _do_call(env, "GET", "/sources")


@app.post("/admin/api/sources/toggle")
async def admin_toggle_source(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return await _do_call(env, "POST", "/sources/toggle", await request.json())


@app.get("/admin/api/rules")
async def admin_get_rules(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return await _do_call(env, "GET", "/rules")


def _bad_request_if_error(result: dict) -> dict:
    """DO 校验失败（error 字段）时透传为 HTTP 400。"""
    if isinstance(result, dict) and result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.put("/admin/api/rules")
async def admin_put_rules(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return _bad_request_if_error(await _do_call(env, "PUT", "/rules", await request.json()))


@app.post("/admin/api/rules/test")
async def admin_rules_test(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return await _do_call(env, "POST", "/rules/test", await request.json())


@app.post("/admin/api/rules/extract")
async def admin_rules_extract(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return await _do_call(env, "POST", "/rules/extract", await request.json())


@app.get("/admin/api/prompt")
async def admin_get_prompt(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return await _do_call(env, "GET", "/prompt")


@app.put("/admin/api/prompt")
async def admin_put_prompt(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return _bad_request_if_error(await _do_call(env, "PUT", "/prompt", await request.json()))


@app.get("/admin/api/config")
async def admin_config_view(request: Request, authorization: str = Header(default="")):
    """配置只读视图：非敏感 vars + 密钥就位状态。修改需 wrangler vars/secret + 部署。"""
    env = _require_admin(request, authorization)
    g = lambda k, d="": getattr(env, k, d) or d  # noqa: E731
    return {
        "vars": {
            "SYMBOL": g("SYMBOL", "XAUUSD"),
            "SIGNAL_BACKLOG": g("SIGNAL_BACKLOG", "200"),
            "MIN_CONFIDENCE": g("MIN_CONFIDENCE", "0.7"),
            "LLM_PROVIDER": g("LLM_PROVIDER"),
            "LLM_MODEL": g("LLM_MODEL"),
            "LLM_BASE_URL": g("LLM_BASE_URL"),
            "TELEGRAM_CHAT_IDS": g("TELEGRAM_CHAT_IDS"),
            "TELEGRAM_USER_IDS": g("TELEGRAM_USER_IDS"),
            "LARK_CHAT_IDS": g("LARK_CHAT_IDS"),
        },
        "secrets": {
            "LLM_API_KEY": bool(g("LLM_API_KEY")),
            "BROADCAST_SECRET": bool(g("BROADCAST_SECRET")),
            "ADMIN_TOKEN": bool(g("ADMIN_TOKEN")),
            "TELEGRAM_WEBHOOK_SECRET": bool(g("TELEGRAM_WEBHOOK_SECRET")),
            "LARK_ENCRYPT_KEY": bool(g("LARK_ENCRYPT_KEY")),
            "LARK_VERIFICATION_TOKEN": bool(g("LARK_VERIFICATION_TOKEN")),
        },
    }


@app.get("/admin/api/workers")
async def admin_list_workers(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    return await _do_call(env, "GET", "/workers")


@app.post("/admin/api/workers")
async def admin_add_worker(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    body = await request.json()
    return await _do_call(env, "POST", "/workers", body)


@app.get("/admin/api/workers/{worker_id}/telemetry")
async def admin_worker_telemetry(
    worker_id: str, request: Request, authorization: str = Header(default=""),
):
    env = _require_admin(request, authorization)
    from urllib.parse import quote
    return await _do_call(env, "GET", f"/telemetry?worker_id={quote(worker_id)}")


@app.post("/admin/api/workers/{worker_id}/control")
async def admin_worker_control(
    worker_id: str, request: Request, authorization: str = Header(default=""),
):
    env = _require_admin(request, authorization)
    body = await request.json()
    return await _do_call(env, "POST", "/control", {
        "worker_id": worker_id,
        "action": body.get("action", ""),
        "params": body.get("params") or {},
    })


@app.get("/admin/api/control-result/{control_id}")
async def admin_control_result(
    control_id: str, request: Request, authorization: str = Header(default=""),
):
    env = _require_admin(request, authorization)
    return await _do_call(env, "GET", f"/control-result?control_id={control_id}")


@app.post("/admin/api/workers/toggle")
async def admin_toggle_worker(request: Request, authorization: str = Header(default="")):
    env = _require_admin(request, authorization)
    body = await request.json()
    return await _do_call(env, "POST", "/workers/toggle", body)


@app.delete("/admin/api/workers/{worker_id}")
async def admin_delete_worker(
    worker_id: str, request: Request, authorization: str = Header(default=""),
):
    env = _require_admin(request, authorization)
    return await _do_call(env, "DELETE", f"/workers/{worker_id}")


# ── Workers 运行时入口 ──────────────────────────────────────────────

try:
    import asgi
    from workers import WorkerEntrypoint

    # DO 类需从入口模块导出，wrangler 按 class_name 绑定
    from broadcaster_do import GatewayBroadcasterDO  # noqa: F401

    class Default(WorkerEntrypoint):
        async def fetch(self, request):
            # WebSocket 升级绕过 ASGI，原样转发给 DO（保持 101 升级链路完整）
            upgrade = (request.headers.get("Upgrade") or "").lower()
            if upgrade == "websocket":
                ns = self.env.BROADCASTER
                stub = ns.get(ns.idFromName("main"))
                return await stub.fetch(request)
            return await asgi.fetch(app, request, self.env)
except ImportError:
    # 本地 pytest 环境没有 workers 运行时，只测 FastAPI app 的纯逻辑
    pass
