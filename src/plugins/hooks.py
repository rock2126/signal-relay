"""Hook 生命周期系统

参考 OpenClaw 的 Hook 模型，在关键生命周期点提供拦截/扩展能力。

## Hook 点语义

| Hook 点 | 输入 | 返回值 | 特殊行为 |
|---------|------|--------|---------|
| BEFORE_PARSE | (message_content, history) | str | 修改消息内容后返回；无 handler 时返回原消息；返回 None = 不修改（非否决） |
| AFTER_PARSE | (signal, message) | signal / None | 返回 None = 否决信号（Abort pipeline） |
| BEFORE_EXECUTE | (signal) | signal / None | 返回 None = 否决交易（Abort pipeline） |
| AFTER_EXECUTE | (signal, result) | 无返回值 | 后处理，返回值被忽略 |
| ON_ERROR | (phase: str, exception) | bool | 返回 True = 抑制错误日志；无 handler 时返回 False（不抑制）。**必须显式返回 True/False** |

## 重要约定

- `HookRegistry._chains` 是类级可变单例，多实例/并行测试时需调用 `HookRegistry.clear()`
- None 否决语义仅对 BEFORE_EXECUTE 和 AFTER_PARSE 生效
- ON_ERROR 必须显式返回 True/False，返回非布尔值可能导致不可预期行为
"""

from enum import Enum, auto
from typing import Callable, Any, Awaitable
from dataclasses import dataclass, field
import asyncio

from loguru import logger


class HookPoint(Enum):
    """Hook 切入点"""
    BEFORE_PARSE = auto()      # (message_content, history) -> str | None
    AFTER_PARSE = auto()       # (signal, message) -> signal | None (None = veto)
    BEFORE_EXECUTE = auto()    # (signal) -> signal | None (None = veto)
    AFTER_EXECUTE = auto()     # (signal, result) -> 无（后处理，返回值忽略）
    ON_ERROR = auto()          # (phase, exception) -> bool (True = suppress log)


HookHandler = Callable[..., Any]


@dataclass
class HookChain:
    """Hook 链，按注册顺序依次执行"""
    handlers: list[HookHandler] = field(default_factory=list)

    def add(self, handler: HookHandler) -> None:
        self.handlers.append(handler)

    async def run(self, *args, **kwargs) -> Any:
        result = args[0] if args else None
        phase = kwargs.get("_phase")
        for handler in self.handlers:
            try:
                if asyncio.iscoroutinefunction(handler):
                    r = await handler(result, **kwargs)
                else:
                    r = handler(result, **kwargs)
                # None 否决：仅对 BEFORE_EXECUTE 和 AFTER_PARSE 生效
                if r is None and phase in (HookPoint.BEFORE_EXECUTE, HookPoint.AFTER_PARSE):
                    return None
                if r is not None:
                    result = r
            except Exception as e:
                logger.error(f"Hook handler error ({phase.name if phase else 'unknown'}): {e}")
        return result


class HookRegistry:
    """全局 Hook 注册表

    注意：_chains 是类级单例，多实例/并行测试时需调用 clear()。
    """

    _chains: dict[HookPoint, HookChain] = {}

    @classmethod
    def register(cls, point: HookPoint):
        """注册一个 Hook handler"""
        def decorator(fn: HookHandler):
            cls._chains.setdefault(point, HookChain()).add(fn)
            return fn
        return decorator

    @classmethod
    async def run(cls, point: HookPoint, *args, **kwargs) -> Any:
        """执行指定 Hook 点的所有 handler

        特殊返回值：
        - ON_ERROR: 返回 bool（True=抑制日志，False=不抑制）。无 handler 时返回 False。
        - BEFORE_EXECUTE / AFTER_PARSE: 返回 None = 否决
        - 其他：返回最终 result（原值或被 handler 修改后的值）
        """
        chain = cls._chains.get(point)
        if not chain or not chain.handlers:
            # ON_ERROR 无 handler 时返回 False（不抑制日志），避免运维盲区
            if point == HookPoint.ON_ERROR:
                return False
            return args[0] if args else None
        return await chain.run(*args, _phase=point, **kwargs)

    @classmethod
    def clear(cls) -> None:
        """清空所有 Hook（测试用）"""
        cls._chains.clear()

    @classmethod
    def list_hooks(cls) -> dict[str, int]:
        """列出各 Hook 点的 handler 数量"""
        return {k.name: len(v.handlers) for k, v in cls._chains.items()}
