"""单元测试 - LLM信号解析"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from datetime import datetime, timezone

from src.analyzer.signal_parser import (
    SignalType,
    TradingSignal,
    LLMSignalParser,
)
from src.analyzer.llm_client import LLMClient
from src.agent.utils import is_in_trading_window


class TestLLMSignalParser:
    """LLM信号解析器测试"""

    @pytest.fixture
    def mock_llm_client(self):
        client = MagicMock(spec=LLMClient)
        client.chat_json = AsyncMock()
        return client

    @pytest.fixture
    def parser(self, mock_llm_client):
        return LLMSignalParser(mock_llm_client, min_confidence=0.7)

    @pytest.mark.asyncio
    async def test_parse_open_long(self, parser, mock_llm_client):
        """LLM解析开多"""
        mock_llm_client.chat_json.return_value = {
            "action": "open_long",
            "entry_price": 4500,
            "target_price": None,
            "amount": None,
            "confidence": 0.95,
            "reason": "明确的做多信号",
        }

        signal = await parser.parse("现在多 4500")

        assert signal.is_valid is True
        assert signal.signal_type == SignalType.OPEN_LONG
        assert signal.entry_price == 4500
        assert signal.confidence == 0.95

    @pytest.mark.asyncio
    async def test_parse_non_signal(self, parser, mock_llm_client):
        """LLM解析非交易消息"""
        mock_llm_client.chat_json.return_value = {
            "action": "none",
            "confidence": 0.9,
            "reason": "这是讨论，不是交易指令",
        }

        signal = await parser.parse("今天天气不错")

        assert signal.is_valid is False
        assert signal.signal_type == SignalType.NONE

    @pytest.mark.asyncio
    async def test_low_confidence_rejected(self, parser, mock_llm_client):
        """低置信度信号被拒绝"""
        mock_llm_client.chat_json.return_value = {
            "action": "open_long",
            "entry_price": 4500,
            "confidence": 0.5,  # 低于阈值
            "reason": "不太确定",
        }

        signal = await parser.parse("可能做多？")

        assert signal.is_valid is False
        assert signal.signal_type == SignalType.NONE


class TestTradingSignal:
    """交易信号测试"""

    def test_is_open_signal(self):
        signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        assert signal.is_open_signal is True
        assert signal.is_close_signal is False

    def test_is_close_signal(self):
        signal = TradingSignal(signal_type=SignalType.CLOSE_LONG)
        assert signal.is_open_signal is False
        assert signal.is_close_signal is True

    def test_direction(self):
        long_signal = TradingSignal(signal_type=SignalType.OPEN_LONG)
        short_signal = TradingSignal(signal_type=SignalType.OPEN_SHORT)

        assert long_signal.direction == "long"
        assert short_signal.direction == "short"


class TestTimeWindowChecker:
    """时间窗口测试"""

    def test_in_window(self):
        # Naive datetimes are treated as UTC by the checker:
        # 12:30 UTC = 20:30 Beijing -> matches window 20:00
        dt = datetime(2024, 1, 1, 12, 30)
        in_window, _ = is_in_trading_window(dt, [12, 16, 20], 1, strict=True)
        assert in_window is True

        # 08:45 UTC = 16:45 Beijing -> matches window 16:00
        dt = datetime(2024, 1, 1, 8, 45)
        in_window, _ = is_in_trading_window(dt, [12, 16, 20], 1, strict=True)
        assert in_window is True

    def test_outside_window(self):
        dt = datetime(2024, 1, 1, 15, 0)
        in_window, _ = is_in_trading_window(dt, [12, 16, 20], 1, strict=True)
        assert in_window is False

    def test_disabled(self):
        dt = datetime(2024, 1, 1, 15, 0)
        in_window, _ = is_in_trading_window(dt, [], 0, strict=False)
        assert in_window is True

# ── extract_prices「看」变体（止盈看4560 / 止损看4480） ──────────────

def test_extract_prices_kan_variant():
    from src.analyzer.signal_parser import extract_prices

    r = extract_prices("这个位置我觉得可以做个多，止损放4480，止盈看4560")
    assert r["stop_loss"] == 4480.0
    assert r["take_profit"] == 4560.0

    r = extract_prices("止损看4480")
    assert r["stop_loss"] == 4480.0

    # 「看」后无数字不得误命中
    r = extract_prices("止盈看情况再说")
    assert "take_profit" not in r
