"""Worker Admin API routes — chat test, dashboard, stream, sources toggle."""

import asyncio as _asyncio
import json as _json
import re
import shutil
import time
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from loguru import logger

router = APIRouter()

_BASE = Path(__file__).parent.parent.parent


def _get_config_path(request: Request) -> Path:
    """Return the runtime config path (from --config CLI arg), fallback to config.worker.yaml."""
    return Path(getattr(request.app.state, 'config_path', str(_BASE / "configs" / "config.worker.yaml")))


def _get_env_path(request: Request) -> Path:
    """Return the matching .env path for the current role config."""
    import re
    cpath = _get_config_path(request)
    match = re.search(r"\.(gateway|worker)\.", cpath.name)
    if match:
        return _BASE / "configs" / f".env.{match.group(1)}"
    return _BASE / ".env"

MASKED_FIELDS = {"password", "api_key", "app_secret", "encrypt_key", "bot_token", "verification_token"}


def _read_config(request: Request) -> dict:
    """Read the runtime config file."""
    cpath = _get_config_path(request)
    if not cpath.exists():
        raise HTTPException(status_code=500, detail=f"Config file not found: {cpath}")
    with open(cpath, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _deep_merge(base: dict, overlay: dict) -> None:
    """Merge overlay into base in-place."""
    for k, v in overlay.items():
        if k in base and isinstance(base[k], dict) and isinstance(v, dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v


def _mask_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: "****" if k in MASKED_FIELDS else _mask_secrets(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_mask_secrets(item) for item in obj]
    return obj


def _unmask_config(obj: Any, current: Any | None = None) -> Any:
    if current is None:
        return obj
    if isinstance(obj, dict) and isinstance(current, dict):
        result = {}
        for k, v in obj.items():
            if k in MASKED_FIELDS and (v == "****" or v == ""):
                result[k] = current.get(k, "")
            else:
                result[k] = _unmask_config(v, current.get(k))
        return result
    return obj


@router.get("/config")
async def get_config(request: Request):
    return _mask_secrets(_read_config(request))


@router.put("/config")
async def save_config(request: Request, payload: dict):
    cpath = _get_config_path(request)
    current = _read_config(request)

    payload = _unmask_config(payload, current)

    try:
        from src.config.settings import replace_env_vars, Settings
        config_for_validation = replace_env_vars(payload)
        Settings(**config_for_validation)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Config validation failed: {e}")

    shutil.copy2(cpath, cpath.with_suffix(".yaml.bak"))

    with open(cpath, "w", encoding="utf-8") as f:
        yaml.dump(payload, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

    return {"status": "ok", "restart_needed": True}


RULE_TYPE_MAP = {
    "open_long": "open_long_rules",
    "open_short": "open_short_rules",
    "close": "close_rules",
    "close_all": "close_all_rules",
}


@router.post("/chat/test")
async def test_chat(request: Request):
    from src.collector.base import Message, MessageSourceType
    from datetime import datetime

    body = await request.json()
    message_text = body.get("message", "").strip()
    if not message_text:
        raise HTTPException(status_code=400, detail="Message is required")

    agent = request.app.state.agent if hasattr(request.app.state, "agent") else None
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not running")

    logger.info(f"📨 [web] WebTest: {message_text}")

    test_msg = Message(
        message_id=f"web_test_{id(body)}",
        source_type=MessageSourceType.LARK,
        chat_id="web_chat",
        sender_id="web_user",
        sender_name="WebTest",
        content=message_text,
        timestamp=datetime.now(),
    )

    try:
        signal = await agent.parser.parse(message_text, test_msg.timestamp)
    except Exception as e:
        return {
            "signal_type": "none",
            "confidence": 0.0,
            "reason": f"解析失败: {e}",
            "executed": False,
            "exec_result": None,
        }

    # Log parse result
    _parse_source = "LLM" if signal.reason.startswith("LLM") else ("规则" if signal.reason.startswith("Rule") else "?")
    _parse_detail = f"{signal.signal_type.value}"
    if signal.confidence and signal.confidence < 1.0:
        _parse_detail += f" (conf={signal.confidence:.2f})"
    _prices = []
    if signal.entry_price: _prices.append(f"entry={signal.entry_price}")
    if signal.stop_loss: _prices.append(f"SL={signal.stop_loss}")
    if signal.take_profit: _prices.append(f"TP={signal.take_profit}")
    if signal.amount: _prices.append(f"lot={signal.amount}")
    _price_str = (" — " + " ".join(_prices)) if _prices else ""
    logger.info(f"🔍 {_parse_source}: {_parse_detail}{_price_str} | {signal.reason}")

    result = {
        "signal_type": signal.signal_type.value,
        "confidence": signal.confidence,
        "reason": signal.reason,
        "executed": False,
        "exec_result": None,
        "entry_price": signal.entry_price,
        "stop_loss": signal.stop_loss,
        "take_profit": signal.take_profit,
    }

    # Add rule matching results
    config = _read_config(request)
    rule_config = config.get("parser", {}).get("rule", {})
    rule_matches = []
    for rule_type, field_name in RULE_TYPE_MAP.items():
        for i, rule in enumerate(rule_config.get(field_name, [])):
            try:
                m = re.search(rule, message_text, re.IGNORECASE)
                rule_matches.append({"rule": rule, "type": rule_type, "matched": bool(m)})
            except re.error:
                pass
    result["rule_matches"] = rule_matches

    # Ensure these fields are always present
    if "signal_type" not in result:
        result["signal_type"] = "none"
    if "confidence" not in result:
        result["confidence"] = 0.0

    if signal.is_valid and agent.executor:
        try:
            use_mock = body.get("test_mode", False)
            executor = agent.mock_executor if use_mock else agent.executor
            mode_str = "[测试]" if use_mock else "[实盘]"
            _symbol = getattr(executor, 'symbol', '?')
            _amount = signal.amount or getattr(executor, 'default_amount', 0.02)
            _trade_detail = f"{_symbol} {_amount}手"
            if signal.entry_price: _trade_detail += f" @{signal.entry_price}"
            if signal.stop_loss: _trade_detail += f" SL={signal.stop_loss}"
            if signal.take_profit: _trade_detail += f" TP={signal.take_profit}"
            logger.info(f"📊 执行 {mode_str}: {signal.signal_type.value} {_trade_detail}")
            exec_result = await executor.execute_signal(signal)
            result["executed"] = exec_result.success
            result["exec_result"] = exec_result.message
            result["test_mode"] = use_mock
            if exec_result.success:
                logger.info(f"✅ 成交: {signal.signal_type.value} {_symbol} {_amount}手"
                            f"{' @' + str(signal.entry_price) if signal.entry_price else ''}"
                            f" — {exec_result.message}")
            else:
                logger.error(f"❌ 失败: {signal.signal_type.value} {_symbol} {_amount}手"
                             f"{' @' + str(signal.entry_price) if signal.entry_price else ''}"
                             f" — {exec_result.error or ''}")

            # Push trade result to dashboard SSE
            if hasattr(agent.executor, '_sse_push'):
                from src.notify.lark_notify import LarkNotifier
                trace_id = f"web_{int(time.time())}"
                body = LarkNotifier.format_trade_message(
                    signal_type=signal.signal_type.value,
                    symbol=getattr(signal, 'symbol', None) or "XAUUSD",
                    amount=getattr(signal, 'amount', None) or 0.01,
                    price=getattr(signal, 'entry_price', None),
                    success=exec_result.success,
                    error=exec_result.error or "",
                    source="web",
                    is_test_mode=use_mock,
                    raw_message=message_text,
                    current_equity=agent.settings.trading.initial_balance,
                    initial_balance=agent.settings.trading.initial_balance,
                )
                agent.executor._sse_push("trade", {
                    "ts": int(time.time()),
                    "trace_id": trace_id,
                    "body": body,
                    "source": "web",
                    "source_name": "本地测试",
                    "collector_name": "本地测试",
                    "is_test_mode": use_mock,
                    "success": exec_result.success,
                })
                agent.executor._sse_push("signal", {
                    "ts": int(time.time()),
                    "trace_id": trace_id,
                    "source": "web",
                    "source_name": "本地测试",
                    "collector_name": "本地测试",
                    "raw": message_text[:200],
                    "signal_type": signal.signal_type.value,
                    "success": exec_result.success,
                    "error": exec_result.error or "",
                })
        except Exception as e:
            result["exec_result"] = f"Execute error: {e}"

    return result


@router.post("/config/reload")
async def reload_config(request: Request):
    """Reload config from disk and re-init executor (Worker mode)."""
    agent = request.app.state.agent if hasattr(request.app.state, "agent") else None
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not running")

    try:
        from src.config.settings import load_settings

        config_path = getattr(request.app.state, 'config_path', None)
        settings = load_settings(config_path) if config_path else load_settings()
        agent.settings = settings

        # Worker: reload executor
        from src.executor.mt5_ea import MT5EAExecutor
        new_exec = MT5EAExecutor.from_settings(settings)
        if new_exec:
            old = agent.executor
            if old and hasattr(old, "_poll_task") and old._poll_task:
                old._poll_task.cancel()
            agent.executor = new_exec
            if hasattr(agent, '_monitor') and agent._monitor:
                new_exec._on_deal_closed = agent._monitor.process_closed_deal
            await new_exec.connect()
            logger.info("Worker executor reloaded")

        return {"status": "ok", "reloaded": True, "mode": settings.mode}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/bridge-dir")
async def detect_bridge_dir():
    """Auto-detect the Wine MT5 bridge directory."""
    from pathlib import Path as _Path

    patterns = [
        _Path.home() / "Library/Application Support/net.metaquotes.wine.metatrader5/"
        "drive_c/Program Files/MetaTrader 5/MQL5/Files",
        _Path.home() / ".wine/drive_c/Program Files/MetaTrader 5/MQL5/Files",
    ]
    for p in patterns:
        if p.exists():
            return {"path": str(p)}
    return {"path": ""}


@router.get("/stream")
async def sse_stream(request: Request):
    """SSE endpoint for real-time dashboard updates (heartbeat + signals)."""
    agent = request.app.state.agent if hasattr(request.app.state, "agent") else None
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not running")

    executor = agent.executor
    if not hasattr(executor, "sse_subscribe"):
        raise HTTPException(status_code=503, detail="SSE not available for this executor")

    queue = executor.sse_subscribe()

    async def generator():
        try:
            # Send initial state immediately
            try:
                hb = executor._heartbeat_data()
            except AttributeError:
                hb = None
            if hb:
                yield f"event: heartbeat\ndata: {_json.dumps(hb)}\n\n"

            # Replay recent signal and trade history
            for s in getattr(executor, '_signal_history', []):
                yield f"event: signal\ndata: {_json.dumps(s)}\n\n"
            for t in getattr(executor, '_trade_history', []):
                yield f"event: trade\ndata: {_json.dumps(t)}\n\n"

            while True:
                try:
                    msg = await _asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: {msg['event']}\ndata: {_json.dumps(msg['data'])}\n\n"
                except _asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except _asyncio.CancelledError:
            pass
        finally:
            executor.sse_unsubscribe(queue)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/state")
async def get_dashboard_state(request: Request):
    """Return current dashboard state: heartbeat + connection status."""
    agent = request.app.state.agent if hasattr(request.app.state, "agent") else None
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not running")

    executor = agent.executor
    hb = {}
    if hasattr(executor, "_heartbeat_data"):
        hb = executor._heartbeat_data() or {}

    connected = False
    if hasattr(executor, "is_connected"):
        connected = await executor.is_connected()

    mode = getattr(agent.settings, "mode", "worker")
    gateway_url = ""
    gateway_connected = False
    if hasattr(agent, "_gateway_client"):
        gateway_url = getattr(agent._gateway_client, "_gateway_url", "")
        gateway_connected = getattr(agent._gateway_client, "_connected", False)

    # Build sources list from worker source_rules
    sources = []
    rules = getattr(agent.settings, 'source_rules', {})
    for name, rule in rules.items():
        if hasattr(rule, 'model_dump'):
            sources.append({"name": name, "status": rule.status})
        else:
            sources.append({
                "name": name,
                "status": rule.get("status", "test"),
            })

    return {
        "mode": mode,
        "heartbeat": hb,
        "connected": connected,
        "gateway_url": gateway_url,
        "gateway_connected": gateway_connected,
        "sources": sources,
    }


@router.get("/collectors")
async def get_collectors(request: Request):
    agent = getattr(request.app.state, "agent", None)
    if not agent:
        return {"collectors": []}
    return {
        "collectors": [
            {
                "name": getattr(c, 'name', ''),
                "source": c.source_type.value,
                "trading_mode": getattr(c, 'trading_mode', 'test'),
            }
            for c in agent.collectors
        ]
    }

@router.post("/sources/toggle")
async def toggle_source(request: Request):
    """Toggle per-source status (Worker mode only). Persists to config.

    Cycles: disabled -> test -> live -> disabled
    """
    body = await request.json()
    name = body.get("name", "")
    action = body.get("action", "next")  # "next" | "set"
    value = body.get("value")  # only used when action="set"

    agent = getattr(request.app.state, "agent", None)
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not running")

    rules = getattr(agent.settings, 'source_rules', {})
    if name not in rules:
        raise HTTPException(status_code=404, detail=f"Source '{name}' not found")

    rule = rules[name]
    if hasattr(rule, 'model_dump'):
        current = rule.status
    else:
        current = rule.get("status", "test")

    if action == "next":
        cycle = {"disabled": "test", "test": "live", "live": "disabled"}
        new_status = cycle[current]
    else:
        new_status = value
        if new_status not in ("disabled", "test", "live"):
            raise HTTPException(status_code=400, detail=f"Invalid status: {new_status}")

    if hasattr(rule, 'model_dump'):
        rule.status = new_status
    else:
        rule["status"] = new_status
    result = {"name": name, "status": new_status}

    if hasattr(agent, '_save_source_rules'):
        agent._save_source_rules()

    return result


@router.get("/env")
async def get_env(request: Request):
    """Read role-specific .env as key-value pairs."""
    env_path = _get_env_path(request)
    if not env_path.exists():
        return {"items": {}}
    items = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.split("#")[0].strip()  # strip inline comments
            items[k.strip()] = v
    return {"items": items}


@router.post("/env")
async def save_env(request: Request, payload: dict):
    """Save key-value pairs to role-specific .env. Merges with existing keys."""
    env_path = _get_env_path(request)
    items = payload.get("items", {})
    has_header = False
    lines = []
    merged = set()
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped == "# Relay 本地部署凭证":
                has_header = True
                lines.append(line)
                continue
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k = stripped.split("=", 1)[0].strip()
                if k in items:
                    lines.append(f"{k}={items[k]}")
                    merged.add(k)
                    continue
            lines.append(line)
    if not has_header:
        lines.insert(0, "# Relay 本地部署凭证")
    for k, v in items.items():
        if k not in merged:
            lines.append(f"{k}={v}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"status": "ok"}
