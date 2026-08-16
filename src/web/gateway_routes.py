"""Gateway admin page routes — plain HTMLResponse (no Jinja2, Python 3.14 compat)."""
from pathlib import Path
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

router = APIRouter()
_BASE = Path(__file__).parent.parent.parent
_TEMPLATES = _BASE / "templates"


def _html(filename: str) -> HTMLResponse:
    return HTMLResponse((_TEMPLATES / filename).read_text(encoding="utf-8"))


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return _html("dashboard_gateway_full.html")


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(request: Request):
    return _html("dashboard_gateway_full.html")


@router.get("/config", response_class=HTMLResponse)
async def config_page(request: Request):
    return _html("config_gateway_full.html")


@router.get("/rules", response_class=HTMLResponse)
async def rules_page(request: Request):
    return _html("rules_full.html")
