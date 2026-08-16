"""公共工具函数（Agent 内共享）"""

from datetime import datetime, timezone, timedelta
from typing import Optional

# 北京时间 UTC+8
BEIJING_TZ = timezone(timedelta(hours=8))


def is_in_trading_window(
    dt: datetime,
    trading_hours: list[int],
    window_duration: int,
    strict: bool,
) -> tuple[bool, str]:
    """检查消息时间是否在交易时段内（北京时间）。

    Args:
        dt: 消息时间戳
        trading_hours: 交易小时列表，如 [12, 16, 20]
        window_duration: 每个时段持续小时数
        strict: 是否严格模式（False 则永远放行）

    Returns:
        (in_window: bool, reason: str)
    """
    if not strict:
        return True, "Time window check disabled"

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    beijing_time = dt.astimezone(BEIJING_TZ)
    hour = beijing_time.hour

    for trading_hour in trading_hours:
        if trading_hour <= hour < trading_hour + window_duration:
            return True, f"In trading window {trading_hour}:00 (Beijing)"

    return False, f"Outside trading windows (Beijing time: {hour}:00)"
