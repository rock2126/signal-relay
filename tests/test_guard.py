"""单元测试 — TradingValidator + TradeRateLimiter"""

import time as _time
import pytest

from src.agent.guard import TradingValidator, TradeRateLimiter


class TestTradingValidator:
    """TradingValidator 金额验证"""

    @pytest.mark.parametrize("amount,max_amount,expected_ok,expected_msg", [
        (None, 10.0, True, "No amount specified"),
        (0.0, 10.0, False, "Amount 0.0 must be positive"),
        (-1.0, 10.0, False, "Amount -1.0 must be positive"),
        (0.001, 10.0, False, "Amount 0.001 below minimum lot size 0.01"),
        (10.01, 10.0, False, "Amount 10.01 exceeds max 10.0"),
        (1.123456789, 10.0, False, "has too many decimal places"),
        (5.0, 10.0, True, "OK"),
        (0.01, 10.0, True, "OK"),
        (10.0, 10.0, True, "OK"),
    ])
    def test_validate_amount(self, amount, max_amount, expected_ok, expected_msg):
        v = TradingValidator(max_amount=max_amount)
        ok, msg = v.validate_amount(amount)
        assert ok == expected_ok, f"Expected ok={expected_ok} but got ok={ok}, msg={msg}"
        assert expected_msg in msg, f"Expected msg containing '{expected_msg}' but got '{msg}'"

    def test_validate_amount_respects_min_lot(self):
        v = TradingValidator(max_amount=100.0, min_lot=0.1)
        ok, _ = v.validate_amount(0.05)
        assert not ok

    def test_validate_amount_respects_min_amount(self):
        v = TradingValidator(max_amount=100.0, min_amount=1.0)
        ok, _ = v.validate_amount(0.5)
        assert not ok


class TestTradeRateLimiter:
    """TradeRateLimiter 频率限制"""

    def test_is_duplicate_signal_same_key_within_120s(self):
        limiter = TradeRateLimiter(max_trades_per_day=10)
        # First check — never marked as duplicate (no prior record)
        is_dup, _ = limiter.is_duplicate_signal("OPEN_LONG", "buy signal here", 100.0)
        assert not is_dup
        limiter.record_trade("OPEN_LONG", "buy signal here", 100.0)
        # Same key within 120s — should be duplicate
        is_dup, msg = limiter.is_duplicate_signal("OPEN_LONG", "buy signal here", 110.0)
        assert is_dup
        assert "Duplicate" in msg

    def test_is_duplicate_signal_different_key(self):
        limiter = TradeRateLimiter(max_trades_per_day=10)
        limiter.record_trade("OPEN_LONG", "buy signal here", 100.0)
        is_dup, _ = limiter.is_duplicate_signal("OPEN_LONG", "different signal", 110.0)
        assert not is_dup

    def test_is_duplicate_signal_after_120s_window(self):
        limiter = TradeRateLimiter(max_trades_per_day=10)
        limiter.record_trade("OPEN_LONG", "buy signal here", 100.0)
        is_dup, _ = limiter.is_duplicate_signal("OPEN_LONG", "buy signal here", 300.0)
        assert not is_dup

    def test_record_trade_within_limit(self):
        limiter = TradeRateLimiter(max_trades_per_day=3)
        now = _time.time()
        ok1, _ = limiter.record_trade("OPEN_LONG", "s1", now)
        ok2, _ = limiter.record_trade("OPEN_SHORT", "s2", now)
        ok3, _ = limiter.record_trade("CLOSE", "s3", now)
        assert ok1 and ok2 and ok3

    def test_record_trade_exceeds_daily_limit(self):
        limiter = TradeRateLimiter(max_trades_per_day=2)
        now = _time.time()
        limiter.record_trade("OPEN_LONG", "s1", now)
        limiter.record_trade("OPEN_SHORT", "s2", now + 1)
        ok, msg = limiter.record_trade("CLOSE", "s3", now + 2)
        assert not ok
        assert "Daily trade limit" in msg
