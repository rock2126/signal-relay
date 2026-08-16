"""Web UI 页面路由 — 渲染 Jinja2 模板"""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pathlib import Path

router = APIRouter()

BASE_DIR = Path(__file__).parent.parent.parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.cache = None  # Python 3.14 compat


@router.get("/", response_class=HTMLResponse)
async def admin_home(request: Request):
    return templates.TemplateResponse(request=request, name="dashboard.html",
        context={"request": request, "page": "dashboard", "initial_balance": 0})


@router.get("/config", response_class=HTMLResponse)
async def config_page(request: Request):
    return templates.TemplateResponse(request=request, name="config_worker.html", context={"request": request, "page": "config"})


@router.get("/chat", response_class=HTMLResponse)
async def chat_page(request: Request):
    return templates.TemplateResponse(request=request, name="chat.html", context={"request": request, "page": "chat"})


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(request: Request):
    agent = getattr(request.app.state, "agent", None)
    initial_balance = 0
    mode = "worker"
    if agent:
        initial_balance = agent.settings.trading.initial_balance
        mode = getattr(agent.settings, "mode", "worker")
    return templates.TemplateResponse(
        request=request, name="dashboard.html",
        context={"request": request, "page": "dashboard", "initial_balance": initial_balance, "mode": mode},
    )
