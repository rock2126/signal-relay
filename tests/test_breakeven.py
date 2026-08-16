"""单元测试 — is_breakeven_message 保本损关键词检测"""

import pytest

from src.agent.breakeven import is_breakeven_message, BREAKEVEN_KEYWORDS


class TestBreakevenMessage:
    """保本损关键词检测"""

    def test_empty_text_returns_false(self):
        assert not is_breakeven_message("")
        assert not is_breakeven_message(None)  # type: ignore

    def test_keyword_match(self):
        assert is_breakeven_message("止损设保本")
        assert is_breakeven_message("改开仓点位")
        assert is_breakeven_message("设开仓价止损")
        assert is_breakeven_message("移动到成本价")
        assert is_breakeven_message("保本损不亏")

    def test_case_insensitive(self):
        # Chinese doesn't have case, but ensure lower() doesn't corrupt
        assert is_breakeven_message("保本")

    def test_no_keyword_returns_false(self):
        assert not is_breakeven_message("止损4675止盈4700")
        assert not is_breakeven_message("开仓做多")

    def test_all_keywords_present(self):
        assert len(BREAKEVEN_KEYWORDS) >= 5
        assert "保本" in BREAKEVEN_KEYWORDS
        assert isinstance(BREAKEVEN_KEYWORDS, frozenset)
