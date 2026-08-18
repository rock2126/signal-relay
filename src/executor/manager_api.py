"""MT5 Manager API 执行器 — 经 mt5-manager-api HTTP 服务直连自家 MT5 服务器。

无需 MT5 终端 / Wine / EA Bridge：所有交易与查询走 mt5-manager-api 的
REST 接口（/api/v1/trade/* 与 /api/v1/query/* 等），执行器本身是纯网络
客户端，可部署在任何环境。

与 BaseMT5Executor 的语义对齐（实现 MT5LikeExecutor 协议）：
- execute_signal: 市价开仓 / 平仓 / 改 SL/TP / 入场区间→挂单
- 开仓后 SL/TP attach 兜底重试
- get_closed_deals: 平仓事件轮询（SL/TP 原因从 deal comment 标记推断）

差异说明：
- Manager 通道下单不带 EA magic（服务端 ExpertID 为 0），因此
  get_closed_deals 用本地 _recent_closed 记录（本执行器发起的平仓
  position_id）回填 magic，供 monitor 跳过 Relay 自身平仓。
- 券商 stops_level 最小距离不在本地校验，交给服务端拒单。
"""

import time as _time
from typing import Optional

import httpx
from loguru import logger

from ..analyzer.base import SignalType, TradingSignal
from ..utils.http_client import get_http_client
from .base import BalanceInfo, BaseExecutor, ExchangeType, OrderResult, PositionInfo

# proto int64 经 JSON 序列化为字符串；MT5 内部 volume 单位 = 手数 * 10000
_VOLUME_SCALE = 10000.0

# 挂单终态（GetOrder 可能返回历史单，这些状态视为"不再活跃"）
_ORDER_DEAD_STATES = ("FILLED", "CANCEL", "REJECT", "EXPIRE", "DONE")

# 本执行器发起的平仓记录保留窗口（秒），覆盖 monitor 的回看区间
_RECENT_CLOSED_TTL = 7200


def _f(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


class ManagerAPIExecutor(BaseExecutor):
    """通过 mt5-manager-api 执行交易的 MT5 执行器"""

    def __init__(
        self,
        *,
        base_url: str,
        login: int,
        # 服务器上的完整品种名，bifu 带后缀（如 XAUUSD.e），裸名会被 10013 拒单
        symbol: str = "XAUUSD",
        default_amount: float = 0.02,
        magic: int = 234000,
        token: str = "",
        server: str = "",
        client: Optional[httpx.AsyncClient] = None,
    ):
        self._base = base_url.rstrip("/")
        self._login = int(login)
        self.symbol = symbol
        self.default_amount = default_amount
        self._magic = magic
        self._token = token
        self.server = server or "ManagerAPI"
        self._client = client  # 测试注入；生产走共享连接池
        self._connected = False
        # position_id -> 时间戳：本执行器发起的平仓，供 get_closed_deals 回填 magic
        self._recent_closed: dict[str, float] = {}

    @classmethod
    def from_settings(cls, settings) -> Optional["ManagerAPIExecutor"]:
        cfg = settings.executor.mt5
        if not cfg.manager_api_url:
            logger.error("manager_api mode enabled but executor.mt5.manager_api_url is empty")
            return None
        if not cfg.login:
            logger.error("manager_api mode requires executor.mt5.login (trade account)")
            return None
        return cls(
            base_url=cfg.manager_api_url,
            login=cfg.login,
            symbol=cfg.symbol,
            default_amount=cfg.default_amount,
            magic=cfg.magic,
            token=cfg.manager_api_token,
            server=cfg.server,
        )

    # ── BaseExecutor 基本属性 ────────────────────────────────────────

    @property
    def exchange_type(self) -> ExchangeType:
        return ExchangeType.MT5

    @property
    def exchange_name(self) -> str:
        return "MT5 (Manager API)"

    # ── HTTP 基础设施 ────────────────────────────────────────────────

    def _http(self) -> httpx.AsyncClient:
        return self._client or get_http_client("manager_api", timeout=15)

    def _headers(self) -> dict:
        return {"X-Internal-Token": self._token} if self._token else {}

    async def _request(
        self, method: str, path: str, *, json: Optional[dict] = None, params: Optional[dict] = None,
    ) -> tuple[bool, dict, str]:
        """统一请求封装。Returns (ok, response_json, error_msg)。"""
        try:
            resp = await self._http().request(
                method, self._base + path, json=json, params=params, headers=self._headers(),
            )
        except Exception as e:
            return False, {}, f"manager-api request failed: {e}"
        if resp.status_code != 200:
            return False, {}, f"HTTP {resp.status_code}: {resp.text[:200]}"
        try:
            data = resp.json()
        except Exception as e:
            return False, {}, f"bad json: {e}"
        ret_code = data.get("ret_code", -1)
        if ret_code != 0:
            return False, data, data.get("ret_msg", f"ret_code={ret_code}")
        return True, data, ""

    # ── 连接管理 ────────────────────────────────────────────────────

    async def connect(self) -> bool:
        ok, data, err = await self._request("GET", f"/api/v1/query/accounts/{self._login}")
        if not ok:
            logger.error(f"Manager API connect failed (login={self._login}): {err}")
            self._connected = False
            return False
        equity = _f((data.get("result") or {}).get("equity"))
        logger.info(f"Manager API connected: login={self._login} equity={equity:.2f} "
                    f"symbol={self.symbol} ({self._base})")
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False

    async def is_connected(self) -> bool:
        return self._connected

    # ── 行情与账户 ──────────────────────────────────────────────────

    async def get_tick(self, symbol: Optional[str] = None) -> Optional[dict]:
        if not self._connected:
            return None
        sym = symbol or self.symbol
        ok, data, err = await self._request("GET", "/api/v1/quotes/latest", params={"symbol": sym})
        if not ok:
            logger.debug(f"get_tick({sym}) failed: {err}")
            return None
        q = data.get("result") or {}
        bid, ask = _f(q.get("bid")), _f(q.get("ask"))
        if bid <= 0 or ask <= 0:
            return None
        return {"bid": bid, "ask": ask, "last": _f(q.get("last"))}

    async def get_account_equity(self) -> float:
        if not self._connected:
            return 0.0
        ok, data, _err = await self._request("GET", f"/api/v1/query/accounts/{self._login}")
        if not ok:
            return 0.0
        return _f((data.get("result") or {}).get("equity"))

    async def get_balance(self) -> list[BalanceInfo]:
        if not self._connected:
            return []
        ok, data, _err = await self._request("GET", f"/api/v1/query/accounts/{self._login}")
        if not ok:
            return []
        acc = data.get("result") or {}
        balance, margin = _f(acc.get("balance")), _f(acc.get("margin"))
        return [BalanceInfo(currency="USD", available=balance - margin, margin=margin)]

    # ── 持仓查询 ────────────────────────────────────────────────────

    async def _raw_positions(self) -> Optional[list[dict]]:
        """配置品种的原始持仓 dict 列表；查询失败返回 None。"""
        ok, data, err = await self._request("GET", f"/api/v1/query/positions/{self._login}")
        if not ok:
            logger.warning(f"positions query failed: {err}")
            return None
        result = []
        for p in data.get("data") or []:
            if not self._deal_symbol_matches_config(str(p.get("symbol", ""))):
                continue
            result.append(p)
        return result

    @staticmethod
    def _pos_direction(p: dict) -> str:
        return "long" if "BUY" in str(p.get("action", "")).upper() else "short"

    @staticmethod
    def _pos_lots(p: dict) -> float:
        return _f(p.get("volume")) / _VOLUME_SCALE

    @staticmethod
    def _pos_ticket(p: dict) -> str:
        return str(p.get("position", ""))

    async def get_positions(self) -> list[PositionInfo]:
        if not self._connected:
            return []
        raw = await self._raw_positions()
        if raw is None:
            return []
        return [
            PositionInfo(
                symbol=str(p.get("symbol", "")),
                direction=self._pos_direction(p),
                size=self._pos_lots(p),
                entry_price=_f(p.get("price_open")),
                current_price=_f(p.get("price_current")),
                unrealized_pnl=_f(p.get("profit")),
                ticket=self._pos_ticket(p),
            )
            for p in raw
        ]

    # ── SL/TP 方向校验（与 BaseMT5Executor 语义一致） ─────────────────

    @staticmethod
    def _validate_sl_tp_direction(signal_type: SignalType, price: float, sl: float, tp: float) -> None:
        """开仓方向校验；不合法直接抛 ValueError（stops_level 距离交给服务端）。"""
        if signal_type == SignalType.OPEN_LONG:
            if sl > 0 and sl >= price:
                raise ValueError(f"SL {sl} must be below entry price {price} for long position")
            if tp > 0 and tp <= price:
                raise ValueError(f"TP {tp} must be above entry price {price} for long position")
        elif signal_type == SignalType.OPEN_SHORT:
            if sl > 0 and sl <= price:
                raise ValueError(f"SL {sl} must be above entry price {price} for short position")
            if tp > 0 and tp >= price:
                raise ValueError(f"TP {tp} must be below entry price {price} for short position")

    def _validate_sl_tp_for_position(self, p: dict, sl: float, tp: float) -> tuple[bool, str]:
        """持仓改单方向校验。Returns (ok, reason)。"""
        current = _f(p.get("price_current")) or _f(p.get("price_open"))
        if self._pos_direction(p) == "long":
            if sl > 0 and sl >= current:
                return False, f"long SL {sl} >= current {current}"
            if tp > 0 and tp <= current:
                return False, f"long TP {tp} <= current {current}"
        else:
            if sl > 0 and sl <= current:
                return False, f"short SL {sl} <= current {current}"
            if tp > 0 and tp >= current:
                return False, f"short TP {tp} >= current {current}"
        return True, ""

    # ── 信号执行 ────────────────────────────────────────────────────

    async def execute_signal(self, signal: TradingSignal) -> OrderResult:
        if not self._connected:
            return OrderResult(success=False, error="Not connected to MT5")
        try:
            if signal.signal_type in (SignalType.CLOSE_LONG, SignalType.CLOSE_SHORT, SignalType.CLOSE_ALL):
                return await self._close_positions(signal)
            if signal.signal_type == SignalType.SET_STOP_LOSS:
                return await self._modify_position(sl=signal.stop_loss or 0.0)
            if signal.signal_type == SignalType.SET_TAKE_PROFIT:
                return await self._modify_position(tp=signal.take_profit or 0.0)
            if signal.signal_type not in (SignalType.OPEN_LONG, SignalType.OPEN_SHORT):
                return OrderResult(success=False, error="Unknown signal type")

            # 入场区间 → 挂单（与 BaseMT5Executor._execute_signal_pending 同逻辑）
            if signal.has_entry_range:
                return await self._execute_signal_pending(signal)

            tick = await self.get_tick(self.symbol)
            if tick is None:
                return OrderResult(success=False, error="Failed to get tick")

            volume = signal.amount if signal.amount else self.default_amount
            sl = signal.stop_loss or 0.0
            tp = signal.take_profit or 0.0
            is_long = signal.signal_type == SignalType.OPEN_LONG
            entry_ref = tick["ask"] if is_long else tick["bid"]
            self._validate_sl_tp_direction(signal.signal_type, entry_ref, sl, tp)

            ok, data, err = await self._request(
                "POST", "/api/v1/trade/orders",
                json={
                    "login": self._login,
                    "symbol": self.symbol,
                    "volume": volume,
                    "type": "buy" if is_long else "sell",
                    "price": 0.0,  # 市价
                    "sl": sl,
                    "tp": tp,
                    "comment": f"Relay m{self._magic}",
                },
            )
            if not ok:
                logger.error(f"SendOrder failed: {err}")
                return OrderResult(success=False, error=err)

            order_id = str(data.get("order_id", ""))
            logger.info(f"Order success: {order_id}")

            # SL/TP attach 兜底：服务端可能因 stops_level 丢弃 SL/TP
            fill_price = 0.0
            my_pos = await self._find_position_after_open(order_id, is_long)
            if my_pos:
                fill_price = _f(my_pos.get("price_open"))
                desired_sl, desired_tp = sl, tp
                if desired_sl > 0 or desired_tp > 0:
                    got_sl, got_tp = _f(my_pos.get("price_sl")), _f(my_pos.get("price_tp"))
                    missing_sl = desired_sl > 0 and (got_sl == 0 or abs(got_sl - desired_sl) > 0.01)
                    missing_tp = desired_tp > 0 and (got_tp == 0 or abs(got_tp - desired_tp) > 0.01)
                    if missing_sl or missing_tp:
                        logger.warning(
                            f"SL/TP not attached on open (ticket={self._pos_ticket(my_pos)}): "
                            f"want sl={desired_sl} tp={desired_tp}, got sl={got_sl} tp={got_tp}, retrying modify"
                        )
                        modify_res = await self.modify_position_by_ticket(
                            self._pos_ticket(my_pos),
                            sl=desired_sl if missing_sl else 0.0,
                            tp=desired_tp if missing_tp else 0.0,
                        )
                        if not modify_res.success:
                            logger.error(f"SL/TP retry failed: {modify_res.error}")
                            return OrderResult(
                                success=True,
                                order_id=order_id,
                                fill_price=fill_price if fill_price > 0 else None,
                                message=f"Order filled at {fill_price or 'unknown'} (naked: {modify_res.error})",
                            )

            price_str = f"{fill_price}" if fill_price > 0 else "unknown"
            return OrderResult(
                success=True,
                order_id=order_id,
                fill_price=fill_price if fill_price > 0 else None,
                message=f"Order filled at {price_str}",
            )
        except ValueError as e:
            logger.error(f"Execute signal failed: {e}")
            return OrderResult(success=False, error=str(e))
        except Exception as e:
            logger.error(f"Execute signal failed: {e}")
            return OrderResult(success=False, error=str(e))

    async def _find_position_after_open(self, order_id: str, is_long: bool) -> Optional[dict]:
        """开仓后定位新持仓：优先 ticket == order_id，兜底取同方向最新建仓。"""
        raw = await self._raw_positions()
        if not raw:
            return None
        for p in raw:
            if self._pos_ticket(p) == order_id:
                return p
        want_dir = "long" if is_long else "short"
        now_ts = int(_time.time())
        candidates = [
            p for p in raw
            if self._pos_direction(p) == want_dir and int(_f(p.get("time_create"))) >= now_ts - 30
        ]
        if candidates:
            newest = max(candidates, key=lambda p: _f(p.get("time_create")))
            logger.warning(
                f"Ticket {order_id} not found in positions, matched by direction+time "
                f"(ticket={self._pos_ticket(newest)})"
            )
            return newest
        return None

    # ── 挂单（入场区间路由） ─────────────────────────────────────────

    async def _execute_signal_pending(self, signal: TradingSignal, ttl_seconds: int = 3600) -> OrderResult:
        tick = await self.get_tick(self.symbol)
        if tick is None:
            return OrderResult(success=False, error="Failed to get tick for pending order")

        lo = signal.entry_low or 0.0
        hi = signal.entry_high or 0.0
        if signal.signal_type == SignalType.OPEN_LONG:
            ref = tick["ask"]
            planned = hi if ref > hi else (lo if ref < lo else ref)
        else:
            ref = tick["bid"]
            planned = lo if ref < lo else (hi if ref > hi else ref)

        result = await self.place_pending_order(
            signal_type=signal.signal_type,
            price=planned,
            volume=signal.amount if signal.amount else self.default_amount,
            sl=signal.stop_loss or 0.0,
            tp=signal.take_profit or 0.0,
            ttl_seconds=ttl_seconds,
        )
        if result.success:
            result.is_pending = True
            result.fill_price = planned
        return result

    @staticmethod
    def _select_pending_type(signal_type: SignalType, price: float, tick: dict) -> Optional[str]:
        ask, bid = tick["ask"], tick["bid"]
        if signal_type == SignalType.OPEN_LONG:
            return "buy_limit" if price <= ask else "buy_stop"
        if signal_type == SignalType.OPEN_SHORT:
            return "sell_limit" if price >= bid else "sell_stop"
        return None

    async def place_pending_order(
        self,
        *,
        signal_type: SignalType,
        price: float,
        volume: float,
        sl: float = 0.0,
        tp: float = 0.0,
        ttl_seconds: int = 1800,
        comment: str = "Relay Pending",
    ) -> OrderResult:
        """挂单（TTL 由客户端 sync_pending_sessions 强制，服务端不设 expiration）。"""
        if not self._connected:
            return OrderResult(success=False, error="Not connected to MT5")
        tick = await self.get_tick(self.symbol)
        if tick is None:
            return OrderResult(success=False, error="Failed to get tick")
        order_type = self._select_pending_type(signal_type, price, tick)
        if order_type is None:
            return OrderResult(
                success=False,
                error=f"cannot select pending type for {signal_type.value} @ {price} "
                      f"(ask={tick['ask']}, bid={tick['bid']})",
            )
        try:
            self._validate_sl_tp_direction(signal_type, price, sl, tp)
        except ValueError as e:
            return OrderResult(success=False, error=str(e))

        ok, data, err = await self._request(
            "POST", "/api/v1/trade/orders",
            json={
                "login": self._login,
                "symbol": self.symbol,
                "volume": volume,
                "type": order_type,
                "price": price,
                "sl": sl,
                "tp": tp,
                "comment": comment,
            },
        )
        if not ok:
            return OrderResult(success=False, error=err)
        order_id = str(data.get("order_id", ""))
        logger.info(
            f"Pending order placed: {order_type} @ {price} vol={volume} "
            f"sl={sl} tp={tp} ttl={ttl_seconds}s order_id={order_id}"
        )
        return OrderResult(success=True, order_id=order_id, message=f"pending @ {price}")

    async def cancel_pending_order(self, order_id: str) -> OrderResult:
        if not self._connected:
            return OrderResult(success=False, error="Not connected to MT5")
        try:
            oid = int(order_id)
        except (TypeError, ValueError):
            return OrderResult(success=False, error=f"invalid order_id: {order_id}")
        ok, _data, err = await self._request(
            "DELETE", f"/api/v1/trade/orders/{oid}", params={"login": self._login},
        )
        if not ok:
            return OrderResult(success=False, error=err)
        logger.info(f"Pending order cancelled: {order_id}")
        return OrderResult(success=True, message=f"pending {order_id} cancelled")

    async def get_pending_order(self, order_id: str) -> Optional[dict]:
        if not self._connected:
            return None
        try:
            oid = int(order_id)
        except (TypeError, ValueError):
            return None
        ok, data, _err = await self._request("GET", f"/api/v1/query/orders/single/{oid}")
        if not ok:
            return None
        o = data.get("result") or {}
        if not o:
            return None
        state = str(o.get("state", "")).upper()
        if any(dead in state for dead in _ORDER_DEAD_STATES):
            return None
        return {
            "ticket": str(o.get("order", oid)),
            "type": str(o.get("type", "")),
            "price_open": _f(o.get("price_order")),
            "sl": _f(o.get("price_sl")),
            "tp": _f(o.get("price_tp")),
            "volume": _f(o.get("volume_current_lots")),
        }

    # ── 平仓与改单 ──────────────────────────────────────────────────

    async def _close_positions(self, signal: TradingSignal) -> OrderResult:
        raw = await self._raw_positions()
        if not raw:
            return OrderResult(success=False, error="No positions to close")

        closed_count = 0
        closed_details: list[dict] = []
        for p in raw:
            direction = self._pos_direction(p)
            if signal.signal_type == SignalType.CLOSE_LONG and direction != "long":
                continue
            if signal.signal_type == SignalType.CLOSE_SHORT and direction != "short":
                continue

            ticket = self._pos_ticket(p)
            pos_info = {
                "ticket": ticket,
                "symbol": str(p.get("symbol", "")),
                "direction": direction,
                "volume": self._pos_lots(p),
                "open_price": _f(p.get("price_open")),
                "profit": _f(p.get("profit")),
            }
            ok, data, err = await self._request(
                "POST", f"/api/v1/trade/positions/{ticket}/close",
                json={"login": self._login, "volume": 0.0},
            )
            if not ok:
                logger.error(f"Failed to close position {ticket}: {err}")
                continue
            closed_count += 1
            close_price = _f(data.get("close_price"))
            real_profit = _f(data.get("profit"))
            pos_info["close_price"] = close_price
            if real_profit:
                pos_info["profit"] = real_profit
            closed_details.append(pos_info)
            self._mark_relay_closed(ticket)
            logger.info(
                f"Position {ticket} closed: {direction} {pos_info['volume']} "
                f"@ {pos_info['open_price']} -> {close_price}, P&L={pos_info['profit']:+.2f}"
            )

        if closed_count > 0:
            return OrderResult(
                success=True,
                message=f"Closed {closed_count} positions",
                closed_positions=closed_details,
            )
        return OrderResult(success=False, error="No positions matched")

    async def _put_position_sltp(self, p: dict, sl: float, tp: float) -> tuple[bool, str]:
        """PUT /trade/orders/{ticket}：sl/tp 传最终值（0 值沿用持仓现值）。"""
        final_sl = sl if sl > 0 else _f(p.get("price_sl"))
        final_tp = tp if tp > 0 else _f(p.get("price_tp"))
        ok, _data, err = await self._request(
            "PUT", f"/api/v1/trade/orders/{self._pos_ticket(p)}",
            json={"login": self._login, "sl": final_sl, "tp": final_tp},
        )
        return ok, err

    async def _modify_position(self, sl: float = 0, tp: float = 0) -> OrderResult:
        raw = await self._raw_positions()
        if not raw:
            return OrderResult(success=False, error="No positions to modify")

        modified_count = 0
        for p in raw:
            if sl > 0 or tp > 0:
                ok_dir, reason = self._validate_sl_tp_for_position(p, sl, tp)
                if not ok_dir:
                    logger.warning(f"Skip modify position {self._pos_ticket(p)}: {reason}")
                    continue
            ok, err = await self._put_position_sltp(p, sl, tp)
            if ok:
                modified_count += 1
                logger.info(f"Position {self._pos_ticket(p)} modified: SL={sl}, TP={tp}")
            else:
                logger.error(f"Failed to modify position {self._pos_ticket(p)}: {err}")

        if modified_count > 0:
            parts = []
            if sl > 0:
                parts.append(f"SL={sl}")
            if tp > 0:
                parts.append(f"TP={tp}")
            return OrderResult(success=True, message=f"{', '.join(parts)} set for {modified_count} positions")
        return OrderResult(success=False, error="Failed to modify positions")

    async def modify_position_by_ticket(self, ticket: str, *, sl: float = 0.0, tp: float = 0.0) -> OrderResult:
        if not self._connected:
            return OrderResult(success=False, error="Not connected to MT5")
        raw = await self._raw_positions()
        target = None
        for p in raw or []:
            if self._pos_ticket(p) == str(ticket):
                target = p
                break
        if target is None:
            return OrderResult(success=False, error=f"position {ticket} not found")
        ok_dir, reason = self._validate_sl_tp_for_position(target, sl, tp)
        if not ok_dir:
            return OrderResult(success=False, error=f"direction mismatch: {reason}")
        ok, err = await self._put_position_sltp(target, sl, tp)
        if not ok:
            return OrderResult(success=False, error=err)
        return OrderResult(success=True, order_id=str(ticket), message=f"ticket {ticket} SL={sl} TP={tp}")

    async def close_all_positions(self) -> list[OrderResult]:
        signal = TradingSignal(signal_type=SignalType.CLOSE_ALL)
        result = await self.execute_signal(signal)
        return [result]

    # ── 平仓历史（SL/TP 监控） ───────────────────────────────────────

    def _mark_relay_closed(self, position_id: str) -> None:
        now = _time.time()
        self._recent_closed[str(position_id)] = now
        # 惰性清理过期记录
        expired = [k for k, ts in self._recent_closed.items() if now - ts > _RECENT_CLOSED_TTL]
        for k in expired:
            del self._recent_closed[k]

    @staticmethod
    def _deal_reason(deal: dict) -> str:
        """从 deal comment 标记推断平仓原因（券商对 SL/TP 触发统一写入 [sl ..]/[tp ..]）。"""
        comment = str(deal.get("comment", "")).lower()
        if "[sl" in comment:
            return "止损"
        if "[tp" in comment:
            return "止盈"
        if "[so" in comment or "so:" in comment:
            return "强平"
        return f"其他({deal.get('reason', 0)})"

    def _deal_symbol_matches_config(self, deal_symbol: str) -> bool:
        cfg = (self.symbol or "").strip().upper()
        d = (deal_symbol or "").strip().upper()
        if not cfg or not d:
            return False
        if d == cfg:
            return True
        return cfg.split(".")[0].split("#")[0] == d.split(".")[0].split("#")[0]

    async def get_closed_deals(self, from_time: int, to_time: int) -> Optional[list[dict]]:
        if not self._connected:
            return []
        from_ts = max(0, int(from_time) - 600)  # 回看 600s 防漏单
        ok, data, err = await self._request(
            "GET", f"/api/v1/query/deals/{self._login}",
            params={"from_time": from_ts, "to_time": int(to_time)},
        )
        if not ok:
            logger.warning(f"get_closed_deals failed: {err}")
            return None  # 查询失败：monitor 不推进时间窗口

        result = []
        for deal in data.get("data") or []:
            try:
                if not self._deal_symbol_matches_config(str(deal.get("symbol", ""))):
                    continue
                entry = str(deal.get("entry", "")).upper()
                if entry != "1" and "OUT" not in entry:
                    continue
                action = str(deal.get("action", "")).upper()
                # 平仓 deal：卖出动作 = 平多，买入动作 = 平空
                is_sell = "SELL" in action or action == "1"
                direction = "long" if is_sell else "short"
                position_id = str(deal.get("position_id", ""))
                # 本执行器发起的平仓回填 magic，供 monitor 跳过重复通知
                magic = self._magic if position_id in self._recent_closed else int(_f(deal.get("expert_id")))
                result.append({
                    "ticket": str(deal.get("deal", "")),
                    "symbol": str(deal.get("symbol", "")),
                    "direction": direction,
                    "volume": _f(deal.get("volume")),  # manager-api 已转手数
                    "price": _f(deal.get("price")),
                    "profit": _f(deal.get("profit")),
                    "reason": self._deal_reason(deal),
                    "magic": magic,
                    "position_id": position_id,
                    "time": int(_f(deal.get("time"))),
                })
            except Exception as e:
                logger.warning(f"get_closed_deals: skip bad deal record: {e}")
                continue
        return result
