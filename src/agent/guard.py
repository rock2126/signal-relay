"""风控守卫 — 交易验证器 + 频率限制器"""

from typing import Optional


class TradingValidator:
    """交易验证器"""

    def __init__(self, max_amount: float, min_amount: float = 0.0, min_lot: float = 0.01):
        self.max_amount = max_amount
        self.min_amount = min_amount
        self.min_lot = min_lot

    def validate_amount(self, amount: Optional[float]) -> tuple[bool, str]:
        """验证金额是否在限制内"""
        if amount is None:
            return True, "No amount specified"

        if amount <= 0:
            return False, f"Amount {amount} must be positive"

        if amount < self.min_lot:
            return False, f"Amount {amount} below minimum lot size {self.min_lot}"

        if amount < self.min_amount:
            return False, f"Amount {amount} below minimum amount {self.min_amount}"

        if amount > self.max_amount:
            return False, f"Amount {amount} exceeds max {self.max_amount}"

        amount_str = repr(amount)
        if "." in amount_str:
            decimal_places = len(amount_str.split(".")[1])
            if decimal_places > 8:
                return False, f"Amount {amount} has too many decimal places"

        return True, "OK"


class TradeRateLimiter:
    """交易频率限制器"""

    def __init__(self, max_trades_per_day: int = 50):
        self.max_trades_per_day = max_trades_per_day
        self._trade_timestamps: list[float] = []
        self._last_signal_key: Optional[str] = None
        self._last_signal_time: float = 0

    def is_duplicate_signal(self, signal_type: str, raw_message: str, now: float) -> tuple[bool, str]:
        """检查是否为重复信号"""
        signal_key = f"{signal_type}:{raw_message[:30]}"
        if signal_key == self._last_signal_key and now - self._last_signal_time < 120:
            return True, "Duplicate signal within 2 minutes"

        return False, "OK"

    def record_trade(self, signal_type: str, raw_message: str, now: float) -> tuple[bool, str]:
        """记录交易并检查是否超过每日限制"""
        import time
        today = time.strftime("%Y-%m-%d", time.gmtime(now))

        self._trade_timestamps = [
            ts for ts in self._trade_timestamps
            if time.strftime("%Y-%m-%d", time.gmtime(ts)) == today
        ]

        if len(self._trade_timestamps) >= self.max_trades_per_day:
            return False, f"Daily trade limit reached ({self.max_trades_per_day})"

        self._trade_timestamps.append(now)
        self._last_signal_key = f"{signal_type}:{raw_message[:30]}"
        self._last_signal_time = now
        return True, "OK"
