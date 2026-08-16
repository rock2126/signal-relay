"""Gateway Admin API routes — collector management, rules, prompt, config."""

import datetime
import re
import secrets
import shutil
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Request
from loguru import logger

router = APIRouter()

_BASE = Path(__file__).parent.parent.parent
PROMPT_CONFIG_PATH = _BASE / "configs" / "prompt.yaml"


def _get_config_path(request: Request) -> Path:
    """Return the runtime config path (from --config CLI arg), fallback to config.gateway.yaml."""
    path = getattr(request.app.state, "config_path", None)
    if path:
        return Path(path)
    return _BASE / "configs" / "config.gateway.yaml"


def _get_env_path(request: Request) -> Path:
    """Return the matching .env path for the current role config."""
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


RULE_TYPE_MAP = {
    "open_long": "open_long_rules",
    "open_short": "open_short_rules",
    "close": "close_rules",
    "close_all": "close_all_rules",
}


def _get_rule_parser_config(config: dict) -> dict:
    return config.get("parser", {}).get("rule", {})


# ═══════════════════════════════════════════════════════════════════════
# Gateway State
# ═══════════════════════════════════════════════════════════════════════

@router.get("/state")
async def get_gateway_state(request: Request):
    agent = getattr(request.app.state, "agent", None)
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not running")

    collectors = []
    for c in agent.collectors:
        collectors.append({
            "name": getattr(c, 'name', ''),
            "source": c.source_type.value,
            "running": c.is_running() if hasattr(c, 'is_running') else False,
            "last_message_at": getattr(c, '_last_message_at', None),
            "messages_today": getattr(c, '_messages_today', 0),
        })

    broadcaster = getattr(agent, '_broadcaster', None)
    workers = broadcaster.online_workers() if broadcaster else []
    signal_count = broadcaster.signal_count if broadcaster else 0

    return {"collectors": collectors, "workers": workers, "signal_count": signal_count}


@router.get("/stream")
async def gateway_stream(request: Request):
    """Gateway SSE stream — pushes message/parse events to dashboard in real-time."""
    import asyncio
    from fastapi.responses import StreamingResponse

    agent = getattr(request.app.state, "agent", None)
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not running")

    queue = agent._gateway_sse_subscribe()

    async def generator():
        try:
            yield f"event: connected\ndata: {{}}\n\n"
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield payload
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            agent._gateway_sse_unsubscribe(queue)

    return StreamingResponse(generator(), media_type="text/event-stream")


# ═══════════════════════════════════════════════════════════════════════
# Collectors
# ═══════════════════════════════════════════════════════════════════════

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


@router.post("/collectors/toggle")
async def toggle_collector(request: Request):
    agent = getattr(request.app.state, "agent", None)
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not running")
    body = await request.json()
    name = body.get("name", "")
    enabled = body.get("enabled", True)

    target = None
    for c in agent.collectors:
        if getattr(c, 'name', '') == name:
            target = c
            break
    if not target:
        raise HTTPException(status_code=400, detail=f"Unknown collector: {name}")

    try:
        if enabled and hasattr(target, 'start'):
            await target.start()
        elif not enabled and hasattr(target, 'stop'):
            await target.stop()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {
        "collectors": [
            {
                "name": getattr(c, 'name', ''),
                "source": c.source_type.value,
                "running": c.is_running() if hasattr(c, 'is_running') else False,
                "trading_mode": getattr(c, 'trading_mode', 'test'),
            }
            for c in agent.collectors
        ]
    }


# ═══════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════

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


@router.post("/config/reload")
async def reload_config(request: Request):
    """Reload config from disk and re-init collectors (Gateway mode)."""
    agent = request.app.state.agent if hasattr(request.app.state, "agent") else None
    if not agent:
        raise HTTPException(status_code=503, detail="Agent not running")

    try:
        from src.config.settings import load_settings

        config_path = getattr(request.app.state, 'config_path', None)
        settings = load_settings(config_path) if config_path else load_settings()
        agent.settings = settings

        # Gateway: reload collectors + parser
        for c in list(agent.collectors):
            try:
                await c.stop()
            except Exception:
                pass
        agent.collectors.clear()
        agent._init_collectors()
        logger.info("Gateway collectors reloaded")

        return {"status": "ok", "reloaded": True, "mode": "gateway"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ═══════════════════════════════════════════════════════════════════════
# Rules
# ═══════════════════════════════════════════════════════════════════════

@router.get("/rules")
async def get_rules(request: Request):
    from src.analyzer.rule_parser import RuleSignalParser
    config = _read_config(request)
    rule_config = _get_rule_parser_config(config)
    defaults = RuleSignalParser()
    return {
        key: rule_config.get(field_name) or getattr(defaults, field_name, [])
        for key, field_name in RULE_TYPE_MAP.items()
    }


@router.post("/rules/test")
async def test_rule_endpoint(request: Request):
    from src.analyzer.rule_parser import RuleSignalParser

    body = await request.json()
    text = body.get("text", "").strip()
    rule_type = body.get("rule_type", "open_long")

    if not text:
        raise HTTPException(status_code=400, detail="Text is required")
    if rule_type not in RULE_TYPE_MAP:
        raise HTTPException(status_code=400, detail=f"Unknown rule_type: {rule_type}")

    config = _read_config(request)
    rule_config = _get_rule_parser_config(config)
    field_name = RULE_TYPE_MAP[rule_type]
    rules = rule_config.get(field_name, [])

    if not rules:
        default_parser = RuleSignalParser()
        rule_defaults = {
            "open_long": default_parser.open_long_rules,
            "open_short": default_parser.open_short_rules,
            "close": default_parser.close_rules,
            "close_all": default_parser.close_all_rules,
        }
        rules = rule_defaults.get(rule_type, [])

    for i, rule in enumerate(rules):
        try:
            pattern = re.compile(rule, re.IGNORECASE)
            match = pattern.search(text)
            if match:
                extracted = {}
                if match.groups():
                    try:
                        extracted["price"] = float(match.group(1))
                    except (ValueError, IndexError):
                        pass
                return {
                    "matched": True,
                    "matched_rule": rule,
                    "matched_index": i,
                    "extracted": extracted,
                    "signal_type": rule_type.upper(),
                }
        except re.error as e:
            return {"matched": False, "error": f"Regex compile error in rule {i}: {e}"}

    return {"matched": False, "signal_type": "NONE", "extracted": {}}


@router.post("/rules/save")
async def save_rules_endpoint(request: Request):
    body = await request.json()
    rule_type = body.get("rule_type", "")
    rules = body.get("rules", [])

    if rule_type not in RULE_TYPE_MAP:
        raise HTTPException(status_code=400, detail=f"Unknown rule_type: {rule_type}")

    for i, rule in enumerate(rules):
        try:
            re.compile(rule, re.IGNORECASE)
        except re.error as e:
            raise HTTPException(status_code=400, detail=f"Rule {i} invalid: {e}")

    config = _read_config(request)

    config.setdefault("parser", {}).setdefault("rule", {})
    config["parser"]["rule"][RULE_TYPE_MAP[rule_type]] = rules

    cpath = _get_config_path(request)
    shutil.copy2(cpath, cpath.with_suffix(".yaml.bak"))

    with open(cpath, "w", encoding="utf-8") as f:
        yaml.dump(config, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

    return {"status": "ok"}


@router.post("/rules/extract")
async def extract_rule(request: Request):
    """LLM extracts a regex rule from sample text + expected signal type."""
    body = await request.json()
    text = body.get("text", "").strip()
    rule_type = body.get("rule_type", "open_long")

    if not text:
        raise HTTPException(status_code=400, detail="Text is required")
    if rule_type not in RULE_TYPE_MAP:
        raise HTTPException(status_code=400, detail=f"Unknown rule_type: {rule_type}")

    agent = getattr(request.app.state, "agent", None)
    if not agent or not agent.parser:
        raise HTTPException(status_code=503, detail="Agent not running")

    llm = getattr(agent.parser, "llm_client", None)
    if not llm:
        raise HTTPException(status_code=503, detail="LLM not available")

    type_labels = {"open_long": "做多/开多", "open_short": "做空/开空", "close": "平仓", "close_all": "全平/关仓"}
    label = type_labels.get(rule_type, rule_type)

    prompt = (
        f"你是一个正则表达式专家。请根据以下喊单示例，生成一条Python正则表达式，用于匹配「{label}」类型的交易信号。\n\n"
        f"示例喊单文本：\n{text}\n\n"
        f"要求：\n"
        f"1. 正则要足够通用，能匹配同类表述的不同变体（如数字不同、措辞略不同）\n"
        f"2. 如果有关键数字（价格、手数等），用捕获组 (\\d+\\.?\\d*) 提取\n"
        f"3. 使用 re.IGNORECASE 标志，不需要 (?i)\n"
        f"4. 只返回JSON格式：{{\"regex\": \"你的正则表达式\", \"explanation\": \"规则说明\"}}\n"
        f"5. 不要返回其他内容"
    )

    try:
        result = await llm.chat_json(prompt)
        regex = result.get("regex", "")
        explanation = result.get("explanation", "")
        if regex:
            try:
                re.compile(regex, re.IGNORECASE)
            except re.error as e:
                return {"regex": regex, "explanation": explanation, "valid": False, "error": str(e)}
        return {"regex": regex, "explanation": explanation, "valid": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"LLM extraction failed: {e}")


# ═══════════════════════════════════════════════════════════════════════
# Prompt
# ═══════════════════════════════════════════════════════════════════════

@router.get("/prompt")
async def get_prompt():
    """Get current LLM prompt configuration."""
    if not PROMPT_CONFIG_PATH.exists():
        return {"system": "", "examples": []}
    with open(PROMPT_CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


@router.post("/prompt")
async def save_prompt(payload: dict):
    """Save LLM prompt configuration."""
    with open(PROMPT_CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.dump(payload, f, default_flow_style=False, allow_unicode=True)
    return {"status": "ok"}


# ═══════════════════════════════════════════════════════════════════════
# Env
# ═══════════════════════════════════════════════════════════════════════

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


# ── Worker Management ──────────────────────────────────────

def _persist_gateway_config(request: Request, config: dict) -> None:
    """Write the gateway config dict back to config.gateway.yaml."""
    cpath = _get_config_path(request)
    with open(cpath, "w", encoding="utf-8") as f:
        yaml.safe_dump(config, f, allow_unicode=True, default_flow_style=False, sort_keys=False)


def _reload_broadcaster_workers(request: Request) -> None:
    """Update the broadcaster's in-memory workers list from config file."""
    agent = getattr(request.app.state, 'agent', None)
    if not agent or not hasattr(agent, '_broadcaster'):
        return
    try:
        from src.config.settings import load_settings
        settings = load_settings(str(_get_config_path(request)))
        agent._broadcaster.reload_workers(settings.gateway.workers)
    except Exception as e:
        logger.warning(f"Failed to reload broadcaster workers from config: {e}")


@router.get("/workers")
async def list_workers(request: Request):
    """List registered workers (api_key masked)."""
    agent = getattr(request.app.state, 'agent', None)
    if not agent or not hasattr(agent, '_broadcaster'):
        return {"workers": []}
    workers = agent._broadcaster.get_workers()
    return {"workers": workers}


@router.post("/workers")
async def create_worker(request: Request):
    """Create a new worker. Body: {worker_id: "..."}. Returns {worker_id, api_key}."""
    payload = await request.json()
    worker_id = payload.get("worker_id", "")
    if not worker_id:
        worker_id = "w_" + secrets.token_urlsafe(4)[:8]

    # Check for duplicate worker_id
    config = _read_config(request)
    gw_cfg = config.get("gateway", {})
    workers = gw_cfg.get("workers", [])
    for w in workers:
        if w.get("worker_id") == worker_id:
            raise HTTPException(status_code=409, detail=f"Worker '{worker_id}' already exists")

    # Generate API key
    api_key = "gwk_" + secrets.token_urlsafe(24)

    entry = {
        "worker_id": worker_id,
        "api_key": api_key,
        "status": "active",
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    workers.append(entry)
    gw_cfg["workers"] = workers
    config["gateway"] = gw_cfg
    _persist_gateway_config(request, config)
    _reload_broadcaster_workers(request)

    return {"worker_id": worker_id, "api_key": api_key}


@router.post("/workers/toggle")
async def toggle_worker(request: Request):
    """Toggle worker status. Body: {worker_id: "..."}."""
    payload = await request.json()
    worker_id = payload.get("worker_id", "")
    if not worker_id:
        raise HTTPException(status_code=400, detail="worker_id is required")

    agent = getattr(request.app.state, 'agent', None)
    if not agent or not hasattr(agent, '_broadcaster'):
        raise HTTPException(status_code=503, detail="Broadcaster not running")

    result = agent._broadcaster.toggle_worker(worker_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Worker '{worker_id}' not found")

    # Persist to config
    config = _read_config(request)
    gw_cfg = config.get("gateway", {})
    workers = gw_cfg.get("workers", [])
    for w in workers:
        if w.get("worker_id") == worker_id:
            w["status"] = result.status
            break
    gw_cfg["workers"] = workers
    config["gateway"] = gw_cfg
    _persist_gateway_config(request, config)

    return {"worker_id": worker_id, "status": result.status}
