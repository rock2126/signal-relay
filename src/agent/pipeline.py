"""消息处理管线

参考 Claude Code 的 Query Engine 模式，将单体 process_message
拆分为离散、可组合、可测试的步骤。
"""

from dataclasses import dataclass
from typing import Optional, Protocol, Callable

from loguru import logger

from ..collector.base import Message, MessageSourceType
from ..analyzer.base import TradingSignal
from ..executor.base import BaseExecutor
from .mt5_like import MT5LikeExecutor
from ..config.settings import Settings
from .state import AgentState
from .learning import ParseRecord
from .utils import is_in_trading_window


@dataclass
class PipelineContext:
    """管线上下文，累积处理结果"""
    message: Message
    trace_id: str = ""                     # 全链路追踪 ID
    signal: Optional[TradingSignal] = None
    result: Optional[object] = None
    executor: Optional[BaseExecutor] = None
    is_test_mode: bool = False             # 是否测试模式（mock 执行器）
    is_learnable: bool = False             # 是否可学习（来自测试群，有人反馈）
    is_lark_source: bool = False
    aborted: bool = False
    abort_reason: str = ""
    parse_record_id: str = ""             # 学习记录 ID，供 RecordStep / cleanup 按 id 更新
    # Cancel / Gate / RouteModification 已在步骤内发过 Lark，NotifyStep 勿重复推送
    suppress_notify: bool = False
    # 供下游步骤使用的附加数据
    _rate_limit_now: float = 0.0


class PipelineStep(Protocol):
    """管线步骤协议"""
    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None: ...


class MessagePipeline:
    """消息处理管线"""

    def __init__(self, steps: list[PipelineStep]):
        self.steps = steps

    async def run(self, message: Message, state: AgentState, settings: Settings, trace_id: str = "") -> PipelineContext:
        ctx = PipelineContext(message=message, trace_id=trace_id)
        # 在 ParseStep 之前就设置 is_learnable（仅测试群可学习）
        sources = settings.message_sources
        ctx.is_learnable = (
            message.source_type == MessageSourceType.LARK
            or (
                message.source_type == MessageSourceType.TELEGRAM
                and any(
                    tg_cfg.test_chat_id and message.chat_id == str(tg_cfg.test_chat_id)
                    for tg_cfg in sources.telegram
                )
            )
        )
        for step in self.steps:
            if ctx.aborted:
                break
            try:
                await step.run(ctx, state, settings)
            except Exception as e:
                # ON_ERROR hook: return True = suppress logging
                # 无 handler 时返回 False，不会抑制错误日志
                suppressed = False
                try:
                    from ..plugins.hooks import HookRegistry, HookPoint
                    suppressed = await HookRegistry.run(
                        HookPoint.ON_ERROR,
                        f"step.{step.__class__.__name__}",
                        exception=e,
                    )
                except Exception:
                    pass
                if not suppressed:
                    logger.error(f"Pipeline step {step.__class__.__name__} error: {e}")
                ctx.aborted = True
                ctx.abort_reason = f"Step error: {e}"

        # 学习闭环清理（仅测试群可学习）
        if ctx.is_learnable and ctx.aborted and ctx.signal and ctx.signal.is_valid and ctx.result is None:
            if self._memory_store:
                self._memory_store.update_by_record_id(
                    ctx.parse_record_id,
                    trade_success=False,
                    execution_error=f"Pipeline aborted: {ctx.abort_reason}",
                )
        return ctx

    def set_memory_store(self, memory_store) -> None:
        """供清理步骤访问 memory_store（由 _init_pipeline 调用）"""
        self._memory_store = memory_store


# =============================================================================
# Pipeline Steps
# =============================================================================

class PausedStep:
    """暂停检查"""
    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        from .state import AgentStatus
        if state.status == AgentStatus.PAUSED:
            ctx.aborted = True
            ctx.abort_reason = "Agent is paused"


class DedupStep:
    """消息去重（编辑事件独立 key，避免同一 message_id 的编辑版本被误 dedup）"""
    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        msg = ctx.message
        if msg.message_id:
            dedup_key = msg.message_id
            if getattr(msg, "is_edit", False):
                ts = int(msg.timestamp.timestamp()) if msg.timestamp else 0
                dedup_key = f"edit:{msg.message_id}:{ts}"
            if state.is_duplicate_id(dedup_key):
                ctx.aborted = True
                ctx.abort_reason = f"Duplicate message: {dedup_key}"
                return
            state.add_processed_id(dedup_key)


class LogStep:
    """记录消息到状态（含 trace_id）"""
    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        trace_prefix = f"[{ctx.trace_id}] " if ctx.trace_id else ""
        logger.info(f"{trace_prefix}{ctx.message.source_type.value} {ctx.message.sender_name}: {ctx.message.content[:50]}...")
        state.record_message()


class TimeWindowStep:
    """时间窗口检查"""
    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        in_window, reason = is_in_trading_window(
            ctx.message.timestamp,
            settings.trading.trading_hours,
            settings.trading.window_duration,
            settings.trading.strict_time_window,
        )
        if not in_window:
            ctx.aborted = True
            ctx.abort_reason = reason


class ParseStep:
    """解析信号（含 BEFORE_PARSE / AFTER_PARSE Hook，支持学习/技能上下文）"""
    def __init__(self, parser, context_engine=None, memory_store=None, skill_registry=None):
        self.parser = parser
        self.context_engine = context_engine
        self.memory_store = memory_store
        self.skill_registry = skill_registry

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        from ..plugins.hooks import HookRegistry, HookPoint

        # BEFORE_PARSE hook: 允许修改消息内容
        content = await HookRegistry.run(
            HookPoint.BEFORE_PARSE,
            ctx.message.content,
            history=state.message_history,
        )
        if content is not None:
            ctx.message.content = content

        # 构建历史上下文
        if self.context_engine:
            context_messages = self.context_engine.build_context(
                state.message_history, ctx.message.content, settings.context.max_entries,
            )
        else:
            context_messages = state.message_history[:] if state.message_history else None

        # 构建学习上下文
        learning_context = ""
        if self.memory_store:
            learning_context = self.memory_store.build_learning_context()

        # 构建技能上下文
        skills_context = ""
        if self.skill_registry:
            matched = self.skill_registry.match_skills(ctx.message.content)
            skills_context = self.skill_registry.build_skills_context(matched)

        signal = await self.parser.parse(
            ctx.message.content, ctx.message.timestamp,
            history=context_messages,
            learning_context=learning_context,
            skills_context=skills_context,
        )
        state.append_history(f"{ctx.message.sender_name}: {ctx.message.content}")

        # AFTER_PARSE hook: 允许修改信号（return None = 否决）
        signal = await HookRegistry.run(HookPoint.AFTER_PARSE, signal, message=ctx.message)

        if signal is None:
            ctx.aborted = True
            ctx.abort_reason = "Signal vetoed by AFTER_PARSE hook"
            return

        ctx.signal = signal

        # 与 Legacy 对齐：绑定 TG/Lark message_id；修改/取消类补充方向消歧词
        if ctx.signal:
            ctx.signal.message_id = ctx.message.message_id or ""
            ctx.signal.reply_to_message_id = getattr(ctx.message, "reply_to_message_id", "") or ""
            ctx.signal.is_edit = getattr(ctx.message, "is_edit", False)
            from ..analyzer.signal_parser import extract_direction_hint
            if ctx.signal.is_modification_signal or ctx.signal.is_cancel_signal:
                dh = extract_direction_hint(ctx.message.content)
                if dh:
                    ctx.signal.direction_hint = dh

        # 记录解析结果（用于学习闭环 — 仅测试群可学习）
        if ctx.is_learnable and self.memory_store:
            if signal.is_valid:
                # 有效信号：记录解析结果，等待 RecordStep 更新执行结果
                ctx.parse_record_id = self.memory_store.add_record(ParseRecord(
                    message=ctx.message.content,
                    predicted_action=signal.signal_type.value,
                    confidence=signal.confidence,
                    actual_signal_type=signal.signal_type.value,
                    source=ctx.message.source_type.value,
                ))
            else:
                # 非交易指令：记录为 none
                self.memory_store.add_record(ParseRecord(
                    message=ctx.message.content,
                    predicted_action="none",
                    confidence=signal.confidence,
                    actual_signal_type="none",
                    source=ctx.message.source_type.value,
                ))


class ValidityStep:
    """检查信号有效性"""
    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        if ctx.signal and not ctx.signal.is_valid:
            ctx.aborted = True
            ctx.abort_reason = f"Not a signal: {ctx.signal.reason}"


class AmountStep:
    """金额验证（复用 TradingValidator）"""
    def __init__(self, validator):
        self.validator = validator

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        signal = ctx.signal
        if signal and signal.amount is not None:
            valid, reason = self.validator.validate_amount(signal.amount)
            if not valid:
                ctx.aborted = True
                ctx.abort_reason = f"Amount validation failed: {reason}"


class SelectExecutorStep:
    """选择执行器（real vs mock）"""
    def __init__(self, executor: Optional[BaseExecutor], mock_executor: Optional[BaseExecutor], collectors=None):
        self.executor = executor
        self.mock_executor = mock_executor
        self._collectors = collectors or []

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        sources = settings.message_sources
        is_test_source = (
            ctx.message.source_type == MessageSourceType.LARK
            or (
                ctx.message.source_type == MessageSourceType.TELEGRAM
                and any(
                    tg_cfg.test_chat_id and ctx.message.chat_id == str(tg_cfg.test_chat_id)
                    for tg_cfg in sources.telegram
                )
            )
        )

        mode = "test"
        for c in self._collectors:
            if getattr(c, 'name', '') == ctx.message.collector_name:
                mode = getattr(c, 'trading_mode', 'test')
                break
        use_real_mt5_for_test = mode == "live"
        if is_test_source and not use_real_mt5_for_test:
            ctx.is_test_mode = True
            ctx.executor = self.mock_executor
        else:
            ctx.is_test_mode = False
            ctx.executor = self.executor

        ctx.is_lark_source = ctx.message.source_type == MessageSourceType.LARK

        if not ctx.executor:
            ctx.aborted = True
            ctx.abort_reason = "No executor available"


class CancelStep:
    """拦截 CANCEL：撤 pending / 提示已成交（与 Legacy `_handle_cancel_signal` 等价）"""

    def __init__(self, gate_engine):
        self._gate_engine = gate_engine

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        if ctx.aborted or not ctx.signal or not ctx.signal.is_cancel_signal:
            return
        if not ctx.executor:
            ctx.aborted = True
            ctx.abort_reason = "No executor for cancel"
            return
        trace_prefix = f"[{ctx.trace_id}] " if ctx.trace_id else ""
        await self._gate_engine.handle_cancel_signal(
            trace_prefix=trace_prefix,
            signal=ctx.signal,
            msg=ctx.message,
            executor=ctx.executor,
            is_test_mode=ctx.is_test_mode,
        )
        ctx.aborted = True
        ctx.abort_reason = "cancel_handled"
        ctx.suppress_notify = True


class GateOpenStep:
    """开仓：SL/TP 守卫 + 持仓冲突 + 价格区间 / Pending（与 Legacy `_gate_open_signal` 等价）"""

    def __init__(self, gate_engine):
        self._gate_engine = gate_engine

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        if ctx.aborted or not ctx.signal or not ctx.signal.is_open_signal:
            return
        if ctx.is_test_mode:
            return
        trace_prefix = f"[{ctx.trace_id}] " if ctx.trace_id else ""
        outcome = await self._gate_engine.gate_open_signal(
            trace_prefix=trace_prefix,
            signal=ctx.signal,
            msg=ctx.message,
            executor=ctx.executor,
        )
        if outcome == "proceed":
            return
        ctx.aborted = True
        ctx.abort_reason = f"gate_open:{outcome}"
        ctx.suppress_notify = True


class RouteModificationStep:
    """止损/止盈修改：按 TradeSession 路由 ticket（与 Legacy `_route_modification_via_session` 等价）"""

    def __init__(self, gate_engine):
        self._gate_engine = gate_engine

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        if ctx.aborted or not ctx.signal or not ctx.signal.is_modification_signal:
            return
        if ctx.is_test_mode or not isinstance(ctx.executor, MT5LikeExecutor):
            return
        trace_prefix = f"[{ctx.trace_id}] " if ctx.trace_id else ""
        handled = await self._gate_engine.route_modification_via_session(
            trace_prefix=trace_prefix,
            signal=ctx.signal,
            msg=ctx.message,
            executor=ctx.executor,
        )
        if handled:
            ctx.aborted = True
            ctx.abort_reason = "route_modification_handled"
            ctx.suppress_notify = True


class RegisterSessionStep:
    """开仓成交后注册 TradeSession（与 Legacy 共享 SessionOps）"""

    def __init__(self, session_ops):
        self._session_ops = session_ops

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        if not ctx.result or not ctx.signal or not ctx.result.success:
            return
        trace_prefix = f"[{ctx.trace_id}] " if ctx.trace_id else ""
        await self._session_ops.register_session_after_open(
            trace_prefix=trace_prefix,
            signal=ctx.signal,
            msg=ctx.message,
            result=ctx.result,
            symbol=settings.executor.mt5.symbol if settings.executor.mt5.enabled else settings.executor.bifu.default_symbol,
            is_test_mode=ctx.is_test_mode,
            executor=ctx.executor if isinstance(ctx.executor, MT5LikeExecutor) else None,
        )
        if ctx.signal.is_close_signal:
            closed = getattr(ctx.result, "closed_positions", None)
            if closed:
                self._session_ops.close_sessions_for_signal(ctx.signal, closed)


class RateLimitStep:
    """交易频率/去重限制"""
    def __init__(self, rate_limiter):
        self.rate_limiter = rate_limiter

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        import time
        signal = ctx.signal
        if not signal:
            return

        now = time.time()
        ctx._rate_limit_now = now

        is_dup, dup_reason = self.rate_limiter.is_duplicate_signal(
            signal.signal_type.value, ctx.message.content, now
        )
        if is_dup:
            ctx.aborted = True
            ctx.abort_reason = f"Signal rate limited: {dup_reason}"


class ExecuteStep:
    """执行交易（含 BEFORE_EXECUTE / AFTER_EXECUTE Hook）"""
    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        from ..plugins.hooks import HookRegistry, HookPoint

        if not ctx.executor or not ctx.signal:
            ctx.aborted = True
            ctx.abort_reason = "No executor or signal"
            return

        # BEFORE_EXECUTE hook: return None = veto
        signal = await HookRegistry.run(HookPoint.BEFORE_EXECUTE, ctx.signal)
        if signal is None:
            ctx.aborted = True
            ctx.abort_reason = "Execution vetoed by BEFORE_EXECUTE hook"
            return

        ctx.signal = signal  # hook 可能修改了信号
        state.current_intent = f"{ctx.signal.signal_type.value} @ {ctx.signal.entry_price}"
        mode_str = "[测试模式]" if ctx.is_test_mode else ""
        trace_prefix = f"[{ctx.trace_id}] " if ctx.trace_id else ""
        logger.info(f"{trace_prefix}Executing {mode_str}: {ctx.signal.signal_type.value}")

        result = await ctx.executor.execute_signal(ctx.signal)
        ctx.result = result

        state.record_trade(result.success)

        if result.success:
            logger.info(f"{trace_prefix}Success: {result.message}")
        else:
            logger.error(f"{trace_prefix}Failed: {result.error}")

        # AFTER_EXECUTE hook
        await HookRegistry.run(HookPoint.AFTER_EXECUTE, signal=ctx.signal, result=result)


class RecordStep:
    """记录交易到频率限制器 + 学习记忆"""
    def __init__(self, rate_limiter, memory_store=None):
        self.rate_limiter = rate_limiter
        self.memory_store = memory_store

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        # 记录交易到频率限制器
        if ctx.result and ctx.result.success and ctx.signal:
            ok, limit_reason = self.rate_limiter.record_trade(
                ctx.signal.signal_type.value, ctx.message.content, ctx._rate_limit_now
            )
            if not ok:
                logger.warning(f"Trade recorded but limit reached: {limit_reason}")

        # 更新学习记忆（执行结果 — 仅测试群可学习）
        if ctx.is_learnable and self.memory_store and ctx.result and ctx.signal and ctx.parse_record_id:
            self.memory_store.update_by_record_id(
                ctx.parse_record_id,
                trade_success=ctx.result.success,
                execution_error=ctx.result.error or "",
            )


class LearningCircuitBreakerStep:
    """学习层熔断 — 连续失败 N 次熔断该学习模式，不暂停系统"""
    def __init__(self, circuit_breaker, notify_fn=None):
        self.cb = circuit_breaker
        self.notify_fn = notify_fn

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        # 仅测试群可学习（与 RecordStep 门控一致）
        if not ctx.is_learnable:
            return
        if not ctx.result or not ctx.signal or not self.cb:
            return

        if ctx.result.success:
            self.cb.on_success(ctx.signal.signal_type.value)
        else:
            alerts = self.cb.on_failure(
                ctx.signal.signal_type.value,
                ctx.result.error or "",
            )
            if alerts and self.notify_fn:
                trace_prefix = f"[{ctx.trace_id}] " if ctx.trace_id else ""
                logger.warning(f"{trace_prefix}Learning circuit broken: {alerts[0]}")
                try:
                    await self.notify_fn(
                        signal_type=ctx.signal.signal_type.value,
                        symbol="",
                        amount=0,
                        price=None,
                        success=False,
                        error=f"🧠 学习熔断: {alerts[0]}",
                        source=ctx.message.source_type.value,
                        is_test_mode=ctx.is_test_mode,
                        raw_message=ctx.message.content,
                    )
                except Exception as e:
                    logger.error(f"{trace_prefix}Failed to send learning circuit alert: {e}")
        # 不设置 ctx.aborted — 系统继续运行


class NotifyStep:
    """发送交易通知"""
    def __init__(self, notify_fn: Callable):
        self.notify_fn = notify_fn

    async def run(self, ctx: PipelineContext, state: AgentState, settings: Settings) -> None:
        if ctx.suppress_notify:
            state.current_intent = None
            return
        if not ctx.result or not ctx.signal:
            return

        signal = ctx.signal
        result = ctx.result

        # 获取交易参数
        symbol = settings.executor.mt5.symbol if settings.executor.mt5.enabled else settings.executor.bifu.default_symbol
        if ctx.executor:
            default_amount = getattr(ctx.executor, "default_amount", 0.02)
        else:
            # 无执行器极少见；用 MT5 块默认手数（模型默认 0.02）作通知展示回退
            default_amount = settings.executor.mt5.default_amount
        amount = signal.amount if signal.amount else default_amount

        closed_pos = getattr(result, "closed_positions", None) if signal.is_close_signal else None

        # 账户净值（仅实盘 MT5，与 Legacy 对齐；异常时返回 0 不阻断通知）
        current_equity = 0.0
        trace_prefix = f"[{ctx.trace_id}] " if ctx.trace_id else ""
        if not ctx.is_test_mode and isinstance(ctx.executor, MT5LikeExecutor):
            try:
                current_equity = await ctx.executor.get_account_equity()
            except Exception as e:
                logger.warning(f"{trace_prefix}Failed to get account equity: {e}")

        await self.notify_fn(
            signal_type=signal.signal_type.value,
            symbol=symbol,
            amount=amount,
            price=signal.entry_price,
            success=result.success,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            source=ctx.message.source_type.value,
            is_test_mode=ctx.is_test_mode,
            raw_message=ctx.message.content,
            target_chat_id=ctx.message.chat_id if ctx.is_lark_source else None,
            error=result.error or "",
            closed_positions=closed_pos,
            current_equity=current_equity,
        )

        state.current_intent = None
