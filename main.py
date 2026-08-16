"""Relay — AI Trading Agent"""

import argparse
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.middleware.sessions import SessionMiddleware

from src.config.settings import load_settings
from src.web.auth import require_admin

# ── CLI ────────────────────────────────────────────────────────────
parser = argparse.ArgumentParser(description="Relay Trading Agent")
parser.add_argument(
    "--config",
    default="configs/config.worker.yaml",
    help="Path to config file (default: configs/config.worker.yaml)",
)
args, _ = parser.parse_known_args()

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

# VM Gateway 已退役：信号收集与广播由 cloudflare-gateway/ 承担
if _settings.mode == "gateway":
    raise RuntimeError(
        "mode=gateway 已移除：Gateway 已迁移至 Cloudflare Workers"
        "（见 cloudflare-gateway/README.md），本进程只支持 mode=worker。"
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

if _settings.mode == "worker":
    from src.web.worker_api import router as wk_api_router
    app.include_router(wk_api_router, prefix="/admin/api", dependencies=[Depends(require_admin)])
    logger.info("Worker admin API mounted (headless; 管理 UI 在 Cloudflare Gateway)")

# ── Headless：Worker 不再提供本地页面（管理 UI 见 Cloudflare Gateway）。
# /admin/api/* 仍可用：本机免密（is_local_request），远程无会话入口。
BASE_DIR = Path(__file__).parent


# ── Webhook Endpoints ──────────────────────────────────────────────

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
