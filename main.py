"""Relay — AI Trading Agent"""

import argparse
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Depends, Request, Form
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse
from loguru import logger
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from src.config.settings import load_settings
from src.web.auth import require_admin

# ── CLI ────────────────────────────────────────────────────────────
parser = argparse.ArgumentParser(description="Relay Trading Agent")
parser.add_argument(
    "--config",
    default="configs/config.worker.yaml",
    help="Path to config file (e.g., configs/config.gateway.yaml or configs/config.worker.yaml)",
)
args, _ = parser.parse_known_args()

# ── Simple rate limiter for webhooks ───────────────────────────────
_webhook_rate_limits: dict[str, float] = {}
WEBHOOK_RATE_LIMIT_SECONDS = 0.5  # minimum interval between webhook calls per endpoint


def _check_rate_limit(endpoint: str) -> bool:
    """Return True if request should be rate-limited."""
    now = time.monotonic()
    last = _webhook_rate_limits.get(endpoint, 0)
    if now - last < WEBHOOK_RATE_LIMIT_SECONDS:
        return True
    _webhook_rate_limits[endpoint] = now
    return False


# ── FastAPI app ────────────────────────────────────────────────────

# Init admin password and session secret at module level (before app starts)
from src.web.auth import init_admin_password, get_session_secret
init_admin_password()
_session_secret = get_session_secret()

# Load settings at module level so admin routes can mount synchronously.
# TestClient(app) without `with` block does not trigger lifespan, so routes
# attached inside lifespan would be unreachable from tests.
logger.info("Loading configuration...")
_settings = load_settings(args.config)
logger.info(f"Running in {_settings.mode} mode")

# Fail-fast: experimental_pipeline has no broadcast step, so a Gateway running
# in pipeline mode would silently stop sending signals to Workers.
if _settings.mode == "gateway" and getattr(_settings.agent, "experimental_pipeline", False):
    raise RuntimeError(
        "Configuration error: agent.experimental_pipeline=true is incompatible with "
        "mode=gateway. Pipeline mode does not include a broadcast step, so Workers "
        "would receive no signals. Disable agent.experimental_pipeline in Gateway "
        "config or switch back to mode=worker/standalone."
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown as a single async context manager (FastAPI lifespan)."""
    # ── Startup ──
    app.state.config_path = args.config

    # Create agent
    from src.agent.core import RelayAgent
    agent = RelayAgent(_settings, config_path=args.config)
    app.state.agent = agent

    if _settings.mode == "gateway":
        from src.gateway.broadcaster import GatewayBroadcaster
        broadcaster = GatewayBroadcaster(
            secret=_settings.gateway.broadcast_secret,
            backlog=_settings.gateway.signal_backlog,
            workers=_settings.gateway.workers,
        )
        agent._broadcaster = broadcaster
        app.state.broadcaster = broadcaster
        logger.info("Gateway broadcaster initialized")

    await agent.start()

    if _settings.mode == "worker":
        if not _settings.worker.gateway_url or not _settings.worker.api_key:
            logger.error("Worker mode requires worker.gateway_url and worker.api_key in config")
            raise RuntimeError("Missing worker gateway config")
        await agent._gateway_client.start()
        logger.info(f"Worker mode: connecting to {_settings.worker.gateway_url}")

    logger.info("Relay Agent started")

    # ── Yield ──
    yield

    # ── Shutdown ──
    if hasattr(agent, '_gateway_client'):
        await agent._gateway_client.stop()
    await agent.stop()
    logger.info("Relay Agent stopped")


app = FastAPI(title="Relay Agent", lifespan=lifespan)
# same_site=strict reduces CSRF surface for admin endpoints
app.add_middleware(SessionMiddleware, secret_key=_session_secret, same_site="strict")
# Pre-populate config_path so TestClient(app) (no lifespan) can still read it
app.state.config_path = args.config

# ── Mount role-specific admin routes at module level ───────────────
# Required so TestClient(app) (without lifespan) can hit /admin/api/*.
from src.web.shared_routes import router as shared_router
app.include_router(shared_router, prefix="/admin/api", dependencies=[Depends(require_admin)])

if _settings.mode == "gateway":
    from src.gateway.routes import router as gw_router
    from src.web.gateway_routes import router as gw_page_router
    from src.web.gateway_api import router as gw_api_router
    app.include_router(gw_router, tags=["gateway"])
    app.include_router(gw_page_router, prefix="/admin", dependencies=[Depends(require_admin)])
    app.include_router(gw_api_router, prefix="/admin/api", dependencies=[Depends(require_admin)])
    logger.info("Gateway routes mounted (/worker/stream, /admin/*)")

if _settings.mode == "worker":
    from src.web.worker_routes import router as wk_page_router
    from src.web.worker_api import router as wk_api_router
    app.include_router(wk_page_router, prefix="/admin", dependencies=[Depends(require_admin)])
    app.include_router(wk_api_router, prefix="/admin/api", dependencies=[Depends(require_admin)])
    logger.info("Worker admin routes mounted")

# ── Web UI ─────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
try:
    from src.web.auth import verify_password as _verify

    def _read_login_html() -> str:
        return (BASE_DIR / "templates" / "login.html").read_text(encoding="utf-8")

    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    # ── Magic Link Routes (no require_admin, localhost-only for generation) ──
    from src.web.auth import consume_magic_link, generate_magic_link, is_local_request

    @app.get("/admin/login/{token}")
    async def login_with_token(request: Request, token: str):
        """Consume a magic link token and authenticate the user."""
        if consume_magic_link(token):
            request.session["admin_authenticated"] = True
            return RedirectResponse("/admin/dashboard", status_code=303)
        return HTMLResponse(
            _read_login_html().replace(
                "</form>", '<div class="login-error">Invalid or expired link</div></form>'
            )
        )

    @app.post("/admin/api/generate-magic-link")
    async def api_generate_magic_link(request: Request):
        """Generate a magic link (localhost only). Returns the URL for copying."""
        client_host = request.client.host if request.client else ""
        if request.client and is_local_request(client_host):
            try:
                from src.config.settings import load_settings
                settings = load_settings(args.config)
                public_url = settings.server.public_url
            except Exception:
                public_url = ""
            base_url = public_url if public_url else str(request.base_url).rstrip("/")
            url, token = generate_magic_link(client_host, base_url)
            if url and token:
                return {"url": url}
            return JSONResponse(status_code=429, content={"error": "Rate limited"})
        raise HTTPException(status_code=403, detail="Magic link generation is localhost only")

    @app.get("/admin/login", response_class=HTMLResponse)
    async def login_page():
        return HTMLResponse(_read_login_html())

    @app.post("/admin/login")
    async def login(request: Request, password: str = Form(...)):
        if _verify(password):
            request.session["admin_authenticated"] = True
            return RedirectResponse("/admin/dashboard", status_code=303)
        html = _read_login_html().replace(
            "</form>", '<div class="login-error">Wrong password</div></form>'
        )
        return HTMLResponse(html)

    @app.get("/admin/logout")
    async def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/admin/login", status_code=303)

    logger.info("Web UI base routes mounted (jinja2 available)")
except ImportError:
    logger.warning("Web UI not available (jinja2 missing)")


# ── Webhook Endpoints ──────────────────────────────────────────────

@app.post("/webhook/telegram")
async def telegram_webhook(request: Request):
    """Telegram Webhook

    Note: Currently using Long Polling mode, Webhook is optional supplement.
    """
    agent = request.app.state.agent
    if not agent or not agent.is_running:
        raise HTTPException(status_code=503, detail="Agent not running")

    if _check_rate_limit("telegram"):
        raise HTTPException(status_code=429, detail="Rate limited")

    try:
        import json

        body = await request.body()
        update_data = json.loads(body)

        # Find the existing Telegram collector and reuse it
        for collector in agent.collectors:
            if collector.source_type.value == "telegram":
                # Reuse the existing collector's processing logic
                # instead of creating a new instance
                from src.collector.telegram import TelegramWebhookCollector

                webhook_collector = TelegramWebhookCollector(
                    bot_token=collector.bot_token,
                    chat_id=collector.chat_id,
                    user_ids=collector.user_ids,
                    test_chat_id=getattr(collector, "test_chat_id", 0),
                )
                # Copy the user names cache from the running collector
                if hasattr(collector, "_user_names"):
                    webhook_collector._user_names = dict(collector._user_names)

                message = webhook_collector.process_webhook_update(update_data)
                if message:
                    await agent.process_message(message)
                    logger.info(f"Telegram webhook processed: {message.content[:50]}...")
                break

        return JSONResponse(content={"status": "ok"})

    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    except Exception as e:
        logger.error(f"Telegram webhook error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/webhook/lark")
async def lark_webhook(request: Request):
    """Lark/Feishu Webhook"""
    agent = request.app.state.agent
    if not agent or not agent.is_running:
        raise HTTPException(status_code=503, detail="Agent not running")

    if _check_rate_limit("lark"):
        raise HTTPException(status_code=429, detail="Rate limited")

    try:
        import json

        # Get signature-related headers
        timestamp = request.headers.get("X-Lark-Request-Timestamp", "")
        nonce = request.headers.get("X-Lark-Request-Nonce", "")
        signature = request.headers.get("X-Lark-Signature", "")

        body = await request.body()
        body_str = body.decode("utf-8")
        event_data = json.loads(body_str)

        # URL Verification
        if event_data.get("type") == "url_verification":
            challenge = event_data.get("challenge", "")
            return JSONResponse(content={"challenge": challenge})

        # Process
        success, response_data = await agent.handle_lark_webhook(
            timestamp, nonce, signature, body_str, event_data
        )

        if response_data:
            return JSONResponse(content={"challenge": response_data})
        return JSONResponse(content={"status": "ok" if success else "ignored"})

    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    except Exception as e:
        logger.error(f"Lark webhook error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── Management Endpoints ───────────────────────────────────────────

@app.get("/health")
async def health(request: Request):
    """Health check"""
    agent = request.app.state.agent
    return {
        "status": "healthy",
        "agent_initialized": agent is not None,
    }


@app.get("/state", dependencies=[Depends(require_admin)])
async def get_state(request: Request):
    """Get agent state"""
    agent = request.app.state.agent
    if agent:
        return agent.get_state()
    return {"status": "not_initialized"}


@app.post("/pause", dependencies=[Depends(require_admin)])
async def pause_agent(request: Request):
    """Pause agent"""
    agent = request.app.state.agent
    if agent:
        success = agent.pause()
        return {"status": "paused" if success else "already_paused"}
    return {"status": "error", "message": "Agent not initialized"}


@app.post("/resume", dependencies=[Depends(require_admin)])
async def resume_agent(request: Request):
    """Resume agent"""
    agent = request.app.state.agent
    if agent:
        success = agent.resume()
        return {"status": "running" if success else "already_running"}
    return {"status": "error", "message": "Agent not initialized"}


@app.post("/stop", dependencies=[Depends(require_admin)])
async def stop_agent(request: Request):
    """Stop agent"""
    agent = request.app.state.agent
    if agent:
        await agent.stop()
        return {"status": "stopped"}
    return {"status": "error", "message": "Agent not initialized"}


# ── Entry point ────────────────────────────────────────────────────
if __name__ == "__main__":
    settings = load_settings(args.config)
    uvicorn.run(
        "main:app",
        host=settings.server.host,
        port=settings.server.port,
        reload=False,
        workers=1,
    )
