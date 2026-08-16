"""保本损识别 — 消息含"保本"/"开仓价"等关键词时，优先用实际开仓价设 SL"""

BREAKEVEN_KEYWORDS: frozenset[str] = frozenset([
    "保本", "开仓点位", "开仓价", "成本价", "不亏",
])


def is_breakeven_message(text: str) -> bool:
    """判断消息是否表达保本意图（止损设在开仓价）"""
    if not text:
        return False
    low = text.lower()
    return any(kw.lower() in low for kw in BREAKEVEN_KEYWORDS)
