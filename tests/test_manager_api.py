"""ManagerAPIExecutor 测试 — httpx.MockTransport 模拟 mt5-manager-api"""

import json

import httpx
import pytest

from src.agent.mt5_like import MT5LikeExecutor
from src.analyzer.base import SignalType, TradingSignal
from src.executor.manager_api import ManagerAPIExecutor

BASE = "http://mgr:8080"
LOGIN = 50009647


def _resp(payload: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


def _ok(extra: dict | None = None) -> dict:
    d = {"ret_code": 0, "ret_msg": "OK", "time_now": 0}
    if extra:
        d.update(extra)
    return d


class FakeAPI:
    """按 (method, path) 路由的 mock 服务端，记录全部请求。"""

    def __init__(self):
        self.routes: dict[tuple[str, str], dict | list] = {}
        self.calls: list[tuple[str, str, dict]] = []

    def set(self, method: str, path: str, payload: dict):
        self.routes[(method, path)] = payload

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = {}
        if request.content:
            body = json.loads(request.content)
        self.calls.append((request.method, request.url.path, body))
        payload = self.routes.get((request.method, request.url.path))
        if payload is None:
            return _resp({"ret_code": 404, "ret_msg": f"no route {request.method} {request.url.path}"})
        return _resp(payload)

    def called(self, method: str, path: str) -> list[dict]:
        return [b for m, p, b in self.calls if m == method and p == path]


@pytest.fixture
def api():
    return FakeAPI()


@pytest.fixture
def executor(api):
    client = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
    ex = ManagerAPIExecutor(
        base_url=BASE, login=LOGIN, symbol="XAUUSD",
        default_amount=0.02, magic=234000, token="tok", client=client,
    )
    return ex


def _account(equity=10200.0):
    return _ok({"result": {"login": LOGIN, "balance": 10000.0, "equity": equity, "margin": 500.0}})


def _tick(bid=2609.5, ask=2610.0):
    return _ok({"result": {"symbol": "XAUUSD", "bid": bid, "ask": ask, "last": bid}})


def _position(ticket=111, action="POSITION_BUY", sl=0.0, tp=0.0, volume="200",
              price_open=2610.0, symbol="XAUUSD", time_create=0):
    # volume 为 int64 → JSON 字符串，0.02 手 = 200
    return {
        "position": str(ticket), "login": str(LOGIN), "symbol": symbol, "action": action,
        "price_open": price_open, "price_current": 2611.0, "price_sl": sl, "price_tp": tp,
        "volume": volume, "profit": 5.0, "time_create": str(time_create),
    }


async def _connect(executor, api):
    api.set("GET", f"/api/v1/query/accounts/{LOGIN}", _account())
    assert await executor.connect() is True


# ── 协议与连接 ──────────────────────────────────────────────────────

def test_implements_mt5_like_protocol(executor):
    assert isinstance(executor, MT5LikeExecutor)


async def test_connect_failure(executor, api):
    api.set("GET", f"/api/v1/query/accounts/{LOGIN}", {"ret_code": 3, "ret_msg": "not found"})
    assert await executor.connect() is False
    assert await executor.is_connected() is False


async def test_execute_requires_connection(executor):
    res = await executor.execute_signal(TradingSignal(signal_type=SignalType.OPEN_LONG))
    assert not res.success
    assert "Not connected" in res.error


# ── 市价开仓 ────────────────────────────────────────────────────────

async def test_open_long_market(executor, api):
    await _connect(executor, api)
    api.set("GET", "/api/v1/quotes/latest", _tick())
    api.set("POST", "/api/v1/trade/orders", _ok({"order_id": 111}))
    api.set("GET", f"/api/v1/query/positions/{LOGIN}",
            _ok({"data": [_position(ticket=111, sl=2600.0, tp=2620.0)]}))

    signal = TradingSignal(signal_type=SignalType.OPEN_LONG, stop_loss=2600.0, take_profit=2620.0)
    res = await executor.execute_signal(signal)

    assert res.success
    assert res.order_id == "111"
    assert res.fill_price == 2610.0
    sent = api.called("POST", "/api/v1/trade/orders")[0]
    assert sent["login"] == LOGIN
    assert sent["type"] == "buy"
    assert sent["price"] == 0.0
    assert sent["volume"] == 0.02
    assert sent["sl"] == 2600.0


async def test_open_long_rejects_wrong_side_sl(executor, api):
    await _connect(executor, api)
    api.set("GET", "/api/v1/quotes/latest", _tick())
    signal = TradingSignal(signal_type=SignalType.OPEN_LONG, stop_loss=2650.0)  # SL 高于 ask
    res = await executor.execute_signal(signal)
    assert not res.success
    assert "must be below" in res.error
    assert not api.called("POST", "/api/v1/trade/orders")


async def test_open_sl_attach_retry(executor, api):
    """服务端丢弃 SL 时，开仓后应发 PUT 重试挂 SL。"""
    await _connect(executor, api)
    api.set("GET", "/api/v1/quotes/latest", _tick())
    api.set("POST", "/api/v1/trade/orders", _ok({"order_id": 111}))
    api.set("GET", f"/api/v1/query/positions/{LOGIN}",
            _ok({"data": [_position(ticket=111, sl=0.0, tp=2620.0)]}))  # SL 缺失
    api.set("PUT", "/api/v1/trade/orders/111", _ok())

    signal = TradingSignal(signal_type=SignalType.OPEN_LONG, stop_loss=2600.0, take_profit=2620.0)
    res = await executor.execute_signal(signal)

    assert res.success
    puts = api.called("PUT", "/api/v1/trade/orders/111")
    assert len(puts) == 1
    assert puts[0]["sl"] == 2600.0
    assert puts[0]["tp"] == 2620.0  # 0 值沿用持仓现值


async def test_send_order_failure_surfaces_ret_msg(executor, api):
    await _connect(executor, api)
    api.set("GET", "/api/v1/quotes/latest", _tick())
    api.set("POST", "/api/v1/trade/orders", {"ret_code": 10019, "ret_msg": "No enough money"})
    res = await executor.execute_signal(TradingSignal(signal_type=SignalType.OPEN_LONG))
    assert not res.success
    assert "No enough money" in res.error


# ── 平仓 ────────────────────────────────────────────────────────────

async def test_close_long_filters_direction(executor, api):
    await _connect(executor, api)
    api.set("GET", f"/api/v1/query/positions/{LOGIN}", _ok({"data": [
        _position(ticket=111, action="POSITION_BUY"),
        _position(ticket=222, action="POSITION_SELL"),
    ]}))
    api.set("POST", "/api/v1/trade/positions/111/close",
            _ok({"order_id": 333, "close_price": 2612.5, "profit": 7.5}))

    res = await executor.execute_signal(TradingSignal(signal_type=SignalType.CLOSE_LONG))

    assert res.success
    assert len(res.closed_positions) == 1
    detail = res.closed_positions[0]
    assert detail["ticket"] == "111"
    assert detail["close_price"] == 2612.5
    assert detail["profit"] == 7.5
    assert detail["volume"] == 0.02
    assert not api.called("POST", "/api/v1/trade/positions/222/close")
    # 平仓记录用于 get_closed_deals 回填 magic
    assert "111" in executor._recent_closed


async def test_close_no_positions(executor, api):
    await _connect(executor, api)
    api.set("GET", f"/api/v1/query/positions/{LOGIN}", _ok({"data": []}))
    res = await executor.execute_signal(TradingSignal(signal_type=SignalType.CLOSE_ALL))
    assert not res.success
    assert "No positions to close" in res.error


# ── 改 SL/TP ────────────────────────────────────────────────────────

async def test_set_stop_loss_skips_wrong_direction(executor, api):
    """多单现价 2611：SL 2605 对多单合法、对空单非法 → 只改多单。"""
    await _connect(executor, api)
    api.set("GET", f"/api/v1/query/positions/{LOGIN}", _ok({"data": [
        _position(ticket=111, action="POSITION_BUY", tp=2620.0),
        _position(ticket=222, action="POSITION_SELL"),
    ]}))
    api.set("PUT", "/api/v1/trade/orders/111", _ok())

    res = await executor.execute_signal(
        TradingSignal(signal_type=SignalType.SET_STOP_LOSS, stop_loss=2605.0))

    assert res.success
    puts = api.called("PUT", "/api/v1/trade/orders/111")
    assert puts[0]["sl"] == 2605.0
    assert puts[0]["tp"] == 2620.0  # 沿用原 TP
    assert not api.called("PUT", "/api/v1/trade/orders/222")


async def test_modify_by_ticket_not_found(executor, api):
    await _connect(executor, api)
    api.set("GET", f"/api/v1/query/positions/{LOGIN}", _ok({"data": []}))
    res = await executor.modify_position_by_ticket("999", sl=2600.0)
    assert not res.success
    assert "not found" in res.error


# ── 挂单 ────────────────────────────────────────────────────────────

async def test_entry_range_routes_to_pending(executor, api):
    """ask=2610 高于区间 [2600, 2605] → buy_limit @ 2605（区间靠近现价一侧）。"""
    await _connect(executor, api)
    api.set("GET", "/api/v1/quotes/latest", _tick())
    api.set("POST", "/api/v1/trade/orders", _ok({"order_id": 555}))

    signal = TradingSignal(
        signal_type=SignalType.OPEN_LONG, entry_low=2600.0, entry_high=2605.0, stop_loss=2590.0)
    res = await executor.execute_signal(signal)

    assert res.success
    assert res.is_pending
    assert res.fill_price == 2605.0
    sent = api.called("POST", "/api/v1/trade/orders")[0]
    assert sent["type"] == "buy_limit"
    assert sent["price"] == 2605.0


async def test_cancel_and_get_pending(executor, api):
    await _connect(executor, api)
    api.set("DELETE", "/api/v1/trade/orders/555", _ok())
    res = await executor.cancel_pending_order("555")
    assert res.success

    # 活跃挂单
    api.set("GET", "/api/v1/query/orders/single/555", _ok({"result": {
        "order": "555", "type": "buy_limit", "state": "ORDER_STATE_PLACED",
        "price_order": 2605.0, "price_sl": 2590.0, "price_tp": 0.0, "volume_current_lots": 0.02,
    }}))
    info = await executor.get_pending_order("555")
    assert info is not None
    assert info["price_open"] == 2605.0

    # 已成交挂单 → None
    api.set("GET", "/api/v1/query/orders/single/555", _ok({"result": {
        "order": "555", "state": "ORDER_STATE_FILLED", "price_order": 2605.0,
    }}))
    assert await executor.get_pending_order("555") is None


# ── 平仓历史（SL/TP 监控） ──────────────────────────────────────────

def _deal(deal_id, entry="1", action="DEAL_SELL", comment="", position_id="111", symbol="XAUUSD"):
    return {
        "deal": str(deal_id), "symbol": symbol, "entry": entry, "action": action,
        "volume": 0.02, "price": 2620.0, "profit": 20.0, "comment": comment,
        "position_id": position_id, "time": "1755300000", "expert_id": "0", "reason": 0,
    }


async def test_get_closed_deals_filters_and_reason(executor, api):
    await _connect(executor, api)
    api.set("GET", f"/api/v1/query/deals/{LOGIN}", _ok({"data": [
        _deal(1, comment="[tp 2620.00]"),                      # TP 触发平多
        _deal(2, entry="0"),                                   # 开仓 deal → 过滤
        _deal(3, symbol="EURUSD"),                             # 其他品种 → 过滤
        _deal(4, action="DEAL_BUY", comment="[sl 2630.00]"),   # SL 触发平空
    ]}))

    deals = await executor.get_closed_deals(1755290000, 1755300100)

    assert deals is not None
    assert [d["ticket"] for d in deals] == ["1", "4"]
    assert deals[0]["reason"] == "止盈"
    assert deals[0]["direction"] == "long"
    assert deals[1]["reason"] == "止损"
    assert deals[1]["direction"] == "short"
    # 回看窗口 600s
    assert api.calls[-1][1] == f"/api/v1/query/deals/{LOGIN}"


async def test_get_closed_deals_backfills_relay_magic(executor, api):
    await _connect(executor, api)
    executor._mark_relay_closed("111")
    api.set("GET", f"/api/v1/query/deals/{LOGIN}", _ok({"data": [
        _deal(1, position_id="111"),   # relay 自己平的
        _deal(2, position_id="999"),   # 外部平的
    ]}))
    deals = await executor.get_closed_deals(0, 1755300100)
    assert deals[0]["magic"] == 234000
    assert deals[1]["magic"] == 0


async def test_get_closed_deals_query_failure_returns_none(executor, api):
    await _connect(executor, api)
    api.set("GET", f"/api/v1/query/deals/{LOGIN}", {"ret_code": 8, "ret_msg": "timeout"})
    assert await executor.get_closed_deals(0, 100) is None


# ── 查询映射 ────────────────────────────────────────────────────────

async def test_get_positions_maps_lots_and_direction(executor, api):
    await _connect(executor, api)
    api.set("GET", f"/api/v1/query/positions/{LOGIN}", _ok({"data": [
        _position(ticket=111, action="POSITION_SELL", volume="20000"),
    ]}))
    positions = await executor.get_positions()
    assert len(positions) == 1
    assert positions[0].direction == "short"
    assert positions[0].size == 2.0  # 20000 / 10000
    assert positions[0].ticket == "111"


async def test_get_balance_and_equity(executor, api):
    await _connect(executor, api)
    equity = await executor.get_account_equity()
    assert equity == 10200.0
    balances = await executor.get_balance()
    assert balances[0].available == 9500.0  # balance - margin
    assert balances[0].margin == 500.0


async def test_auth_header_sent(executor, api):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["token"] = request.headers.get("X-Api-Key") or request.headers.get("X-Internal-Token")
        return _resp(_account())

    executor._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await executor.connect()
    assert captured["token"] == "tok"
