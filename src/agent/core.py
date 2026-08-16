"""Relay Agent核心模块 - 可扩展架构"""

import asyncio
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from loguru import logger

from .guard import TradingValidator, TradeRateLimiter
from .gate import GateEngine
from .notifications import AgentNotifier
from .session_ops import SessionOps
from .monitor import AgentMonitor
from .state import AgentState, AgentStatus
from .utils import is_in_trading_window
from .learning import TradeMemoryStore, ParseRecord
from .context_engine import create_context_engine, ContextEngine
from .skill_loader import SkillRegistry
from .session import SessionRegistry, SessionState
from ..config.settings import Settings
from ..collector.base import BaseCollector, Message, MessageSourceType
from ..collector.telegram import TelegramCollector
from ..collector.lark import LarkCollector
from ..analyzer.base import BaseSignalParser, TradingSignal, ParseStrategy
from ..analyzer.rule_parser import RuleSignalParser
from ..analyzer.signal_parser import LLMSignalParser
from ..analyzer.llm_client import LLMClient
from ..executor.base import BaseExecutor, OrderResult
from ..executor.bifu import BifuExecutor
from ..executor.mt5 import MT5Executor
from .mt5_like import MT5LikeExecutor
from ..executor.silicon_mt5 import SiliconMT5Executor
from ..executor.mt5_gui import MT5GUIExecutor
from ..executor.mt5_ea import MT5EAExecutor
from ..executor.manager_api import ManagerAPIExecutor
from ..executor.mock import MockExecutor
from ..executor.browser import BrowserAutomation
from ..notify import init_notifier, notify_trade, notify_startup




class RelayAgent:
    """Relay交易Agent

    支持多消息源、多解析策略、多交易所
    """

    def __init__(self, settings: Settings, config_path: str = ""):
        self.settings = settings
        self._config_path = config_path or "configs/config.worker.yaml"
        self.state = AgentState()
        self.state.load_sl_tp_tickets()

        # 组件
        self.collectors: list[BaseCollector] = []
        self.parser: Optional[BaseSignalParser] = None
        self.executor: Optional[BaseExecutor] = None  # 真实执行器（MT5/Bifu）
        self.mock_executor: Optional[MockExecutor] = None  # Mock执行器（测试用）
        self.browser: Optional[BrowserAutomation] = None
        self.validator: Optional[TradingValidator] = None

        # 运行时熔断器（已改为学习层熔断，见 memory_store.learning_cb）

        # Hermes-inspired 组件
        self.memory_store: Optional[TradeMemoryStore] = None
        self.context_engine: Optional[ContextEngine] = None
        self.skill_registry: Optional[SkillRegistry] = None

        # TradeSession 注册表（message_id -> TradeSession），用于修改/取消指令的绑定
        self.session_registry: SessionRegistry = SessionRegistry(
            default_ttl_seconds=settings.trading.pending_ttl_seconds,
        )

        # 初始化
        self._init_components()

        # 通知器（委托 AgentNotifier，保持方法兼容）
        self._notifier = AgentNotifier(settings, self.collectors, self.parser)

        # 风控门控引擎
        self._gate_engine = GateEngine(settings, self.session_registry, self._notifier)

        # Session 操作
        self._session_ops = SessionOps(self.session_registry, self._notifier)

        # 后台监控
        self._monitor = AgentMonitor(
            self.executor, self.state, self.session_registry, self._notifier,
        )
        # Inject deal-closed callback for EA Bridge event dispatch
        if (self.settings.executor.mt5.ea_bridge
                and hasattr(self.executor, '_on_deal_closed')):
            self.executor._on_deal_closed = self._monitor.process_closed_deal

        # Gateway SSE subscribers (lightweight, no executor needed)
        self._sse_queues: list[asyncio.Queue] = []

        # Worker 模式：创建 Gateway 客户端
        if self.settings.mode == "worker":
            from src.worker.gateway_client import GatewayClient
            _wid = self.settings.worker.worker_id or "default"
            _state_path = Path(self._config_path).parent / f".worker_gateway_state_{_wid}.json"
            self._gateway_client = GatewayClient(
                gateway_url=self.settings.worker.gateway_url,
                api_key=self.settings.worker.api_key,
                worker_id=self.settings.worker.worker_id,
                on_signal=self._execute_from_gateway_signal,
                state_path=str(_state_path),
            )

        # 构建 Pipeline（实验性，默认关闭）
        self._init_pipeline()
        self._use_pipeline = self.settings.agent.experimental_pipeline
        if self._use_pipeline:
            logger.warning("EXPERIMENTAL: Pipeline mode enabled (agent.experimental_pipeline=true)")
        else:
            logger.info("Using legacy message processing path")

    def _init_components(self) -> None:
        """初始化各组件"""
        mode = self.settings.mode

        # Collectors：仅 gateway 需要
        if mode == "gateway":
            self._init_collectors()

        # Parser：所有模式都需要（gateway 解析消息，Worker 本地 test chat）
        self._init_parser()

        # Executor：仅 worker 需要（gateway 不下单）
        if mode == "worker":
            self._init_executor()

        # 4. 交易验证器
        self.validator = TradingValidator(
            max_amount=self.settings.trading.max_amount_per_trade,
        )

        # 5. 交易频率限制器
        self.rate_limiter = TradeRateLimiter(
            max_trades_per_day=self.settings.trading.max_trades_per_day,
        )

        # 6. 学习层熔断器（集成在 TradeMemoryStore 中）

        # 7. 初始化通知器
        self._init_notifier()

        # 8. 初始化闭环学习循环
        self._init_learning()

        # 9. 初始化上下文引擎
        self._init_context_engine()

        # 10. 初始化 Skill 系统
        self._init_skills()

        # 11. 注意：_init_pipeline 移至 __init__ 中（依赖 _gate_engine）

    def _init_notifier(self) -> None:
        """初始化通知器"""
        notif_config = self.settings.notification
        if not notif_config.enabled:
            logger.info("Notification disabled")
            return

        sources = self.settings.message_sources

        # 优先使用第一个已启用 Lark 消息源的 chat_id 作为通知目标（同一个群）
        lark_cfgs = [c for c in sources.lark if c.enabled]
        first_lark = lark_cfgs[0] if lark_cfgs else None
        lark_chat_id = first_lark.chat_id if first_lark else ""
        notify_chat_id = notif_config.lark_chat_id or lark_chat_id

        webhook_url = notif_config.lark_webhook_url

        # Webhook 模式不需要 chat_id，API 模式需要
        if not webhook_url and not notify_chat_id:
            logger.info("No Lark webhook_url or chat_id configured for notifications, skipping")
            return

        init_notifier(
            webhook_url=webhook_url,
            app_id=notif_config.lark_app_id or (first_lark.app_id if first_lark else ""),
            app_secret=notif_config.lark_app_secret or (first_lark.app_secret if first_lark else ""),
            chat_id=notify_chat_id,
        )
        mode = "webhook" if webhook_url else f"API (chat: {notify_chat_id})"
        logger.info(f"Lark notifier enabled ({mode})")

    def _init_learning(self) -> None:
        """初始化闭环学习循环"""
        cfg = self.settings.learning
        if not cfg.enabled:
            logger.info("Learning loop disabled")
            return
        self.memory_store = TradeMemoryStore(
            memory_file=cfg.memory_file,
            max_records=cfg.max_records,
            seed_file=cfg.seed_file,
            max_consecutive_failures=cfg.max_consecutive_failures,
        )
        logger.info(f"Learning loop enabled (memory: {cfg.memory_file})")

    def _init_context_engine(self) -> None:
        """初始化上下文引擎"""
        cfg = self.settings.context
        self.context_engine = create_context_engine(cfg.strategy)
        logger.info(f"Context engine: {self.context_engine.name} (max_entries={cfg.max_entries})")

    def _init_skills(self) -> None:
        """初始化 Skill 系统"""
        cfg = self.settings.skills
        if not cfg.enabled:
            logger.info("Skills system disabled")
            return
        self.skill_registry = SkillRegistry(skills_dir=cfg.skills_dir)

    def _init_pipeline(self) -> None:
        """构建消息处理管线（实验性）"""
        from .pipeline import (
            MessagePipeline, PausedStep, DedupStep, LogStep, TimeWindowStep,
            ParseStep, ValidityStep, AmountStep, SelectExecutorStep,
            CancelStep, GateOpenStep, RouteModificationStep,
            RateLimitStep, ExecuteStep, RegisterSessionStep, RecordStep,
            LearningCircuitBreakerStep, NotifyStep,
        )

        self.pipeline = MessagePipeline([
            PausedStep(),
            DedupStep(),
            LogStep(),
            TimeWindowStep(),
            ParseStep(
                parser=self.parser,
                context_engine=self.context_engine,
                memory_store=self.memory_store,
                skill_registry=self.skill_registry,
            ),
            ValidityStep(),
            AmountStep(validator=self.validator),
            SelectExecutorStep(executor=self.executor, mock_executor=self.mock_executor, collectors=self.collectors),
            CancelStep(gate_engine=self._gate_engine),
            GateOpenStep(gate_engine=self._gate_engine),
            RouteModificationStep(gate_engine=self._gate_engine),
            RateLimitStep(rate_limiter=self.rate_limiter),
            ExecuteStep(),
            RegisterSessionStep(session_ops=self._session_ops),
            RecordStep(rate_limiter=self.rate_limiter, memory_store=self.memory_store),
            LearningCircuitBreakerStep(
                circuit_breaker=self.memory_store.learning_cb if self.memory_store else None,
                notify_fn=self._notifier.send_trade_notification,
            ),
            NotifyStep(notify_fn=self._notifier.send_trade_notification),
        ])
        self.pipeline.set_memory_store(self.memory_store)
        logger.info("Pipeline initialized (experimental)")

    def _init_collectors(self) -> None:
        """初始化消息收集器"""
        sources = self.settings.message_sources

        seen_bots: set[str] = set()
        for tg_cfg in sources.telegram:
            if tg_cfg.enabled and tg_cfg.bot_token:
                if tg_cfg.bot_token in seen_bots:
                    logger.warning(
                        f"TG collector '{tg_cfg.name}' shares bot_token with another collector. "
                        f"Skipping — Telegram API only allows one poll per bot. "
                        f"Use a separate bot_token for each collector."
                    )
                    continue
                seen_bots.add(tg_cfg.bot_token)
                self.collectors.append(TelegramCollector(
                    bot_token=tg_cfg.bot_token,
                    chat_id=tg_cfg.chat_id,
                    user_ids=tg_cfg.user_ids,
                    test_chat_id=tg_cfg.test_chat_id,
                    lark_mirror_webhook=tg_cfg.lark_mirror_webhook,
                    name=tg_cfg.name,
                    trading_mode=tg_cfg.trading_mode,
                ))
                logger.info(f"TG collector enabled: {tg_cfg.name} (mode={tg_cfg.trading_mode})")

        for lark_cfg in sources.lark:
            if lark_cfg.enabled and lark_cfg.app_id:
                self.collectors.append(LarkCollector(
                    app_id=lark_cfg.app_id,
                    app_secret=lark_cfg.app_secret,
                    verification_token=lark_cfg.verification_token,
                    encrypt_key=lark_cfg.encrypt_key,
                    chat_id=lark_cfg.chat_id,
                    user_ids=lark_cfg.user_ids,
                    mode=lark_cfg.mode,
                    name=lark_cfg.name,
                    trading_mode=lark_cfg.trading_mode,
                ))
                logger.info(f"Lark collector enabled: {lark_cfg.name} (mode={lark_cfg.trading_mode})")

        if not self.collectors:
            logger.warning("No message sources enabled!")

    def _init_parser(self) -> None:
        """初始化解析器"""
        parser_config = self.settings.parser
        strategy = ParseStrategy(parser_config.strategy)

        if strategy == ParseStrategy.RULE:
            self.parser = RuleSignalParser(
                open_long_rules=parser_config.rule.open_long_rules or None,
                open_short_rules=parser_config.rule.open_short_rules or None,
                close_rules=parser_config.rule.close_rules or None,
                close_all_rules=parser_config.rule.close_all_rules or None,
            )
            logger.info("Parser: Rule-based")

        elif strategy == ParseStrategy.LLM:
            if parser_config.llm.api_key:
                llm_client = LLMClient(
                    provider=parser_config.llm.provider,
                    api_key=parser_config.llm.api_key,
                    model=parser_config.llm.model,
                    base_url=parser_config.llm.base_url,
                )
                fallback = RuleSignalParser(
                    open_long_rules=parser_config.rule.open_long_rules or None,
                    open_short_rules=parser_config.rule.open_short_rules or None,
                    close_rules=parser_config.rule.close_rules or None,
                    close_all_rules=parser_config.rule.close_all_rules or None,
                )
                self.parser = LLMSignalParser(llm_client, parser_config.min_confidence, fallback_parser=fallback)
                logger.info(f"Parser: LLM intent + rule params with fallback ({parser_config.llm.provider}/{parser_config.llm.model})")
            else:
                self.parser = RuleSignalParser()
                logger.info("Parser: LLM strategy requested but no API key, falling back to rule-based")

    def _init_executor(self) -> None:
        """初始化执行器"""
        executor_config = self.settings.executor
        exchange = executor_config.default_exchange

        if exchange == "bifu" and executor_config.bifu.enabled:
            # 浏览器自动化
            self.browser = BrowserAutomation(
                user_data_dir=executor_config.user_data_dir,
                headless=executor_config.headless,
                timeout=executor_config.timeout,
            )
            self.executor = BifuExecutor(
                browser=self.browser,
                base_url=executor_config.bifu.base_url,
                default_symbol=executor_config.bifu.default_symbol,
                leverage=executor_config.bifu.leverage,
                default_amount=executor_config.bifu.default_amount,
            )
            logger.info("Executor: Bifu (Playwright)")

        elif exchange == "mt5" and executor_config.mt5.enabled:
            if executor_config.mt5.manager_api:
                self.executor = ManagerAPIExecutor.from_settings(self.settings)
                logger.info("Executor: MT5 (Manager API)")
            elif executor_config.mt5.docker_bridge:
                self.executor = SiliconMT5Executor.from_settings(self.settings)
                logger.info("Executor: MT5 (macOS Docker Bridge)")
            elif executor_config.mt5.ea_bridge:
                self.executor = MT5EAExecutor.from_settings(self.settings)
                logger.info("Executor: MT5 (macOS EA Bridge)")
            elif executor_config.mt5.gui_mode:
                self.executor = MT5GUIExecutor(
                    symbol=executor_config.mt5.symbol,
                    default_amount=executor_config.mt5.default_amount,
                )
                logger.info("Executor: MT5 (GUI mode)")
            else:
                self.executor = MT5Executor.from_settings(self.settings)
                logger.info("Executor: MT5 (API mode)")

        else:
            logger.warning(f"No executor configured for: {exchange}")

        # 初始化 Mock 执行器（用于 Lark 等测试场景）
        self.mock_executor = MockExecutor(
            symbol=executor_config.mt5.symbol if executor_config.mt5.enabled else "XAUUSD",
            default_amount=(
                executor_config.mt5.default_amount
                if executor_config.mt5.enabled
                else 0.02
            ),
        )
        logger.info("Mock executor initialized (for Lark test mode)")

    async def start(self) -> None:
        """启动Agent"""
        logger.info("Starting Relay Agent...")

        # 记录启动状态
        mt5_connected = False
        mt5_server = ""
        mt5_error = ""

        try:
            # 启动收集器
            for collector in self.collectors:
                await collector.start()

            # 连接执行器
            if self.executor:
                connected = await self.executor.connect()
                if not connected and hasattr(self.executor, '_poll_task'):
                    # EA Bridge 模式：poll loop 刚启动，等最多 3s 让第一次心跳读取完成
                    for _ in range(6):
                        await asyncio.sleep(0.5)
                        if await self.executor.is_connected():
                            connected = True
                            break
                if connected:
                    mt5_connected = True
                    # Start heartbeat loop for dashboard (MT5 API executor)
                    if hasattr(self.executor, 'start_heartbeat'):
                        self.executor.start_heartbeat()
                    # 获取 MT5 服务器名称
                    if hasattr(self.executor, 'server'):
                        mt5_server = self.executor.server
                else:
                    logger.warning("Executor not connected, may need manual login")
                    mt5_error = "连接失败"

            self.state.start()

            # 清理孤儿 pending 单（进程重启后 broker 上残留的 GTC 挂单）
            if self.executor and self.executor.exchange_type.value == "mt5":
                await self._monitor.cleanup_orphan_pending_orders()

            # 发送启动通知（如果通知已启用）
            if self.settings.notification.enabled:
                logger.info("Sending startup notification...")
                try:
                    success = await self._send_startup_notification(mt5_connected, mt5_server, mt5_error)
                    if not success:
                        logger.warning("Startup notification failed (notifier not configured or send error)")
                except Exception as e:
                    logger.warning(f"Startup notification exception: {e}")

            # 启动轮询任务
            for collector in self.collectors:
                task = asyncio.create_task(self._poll_loop(collector))
                self.state.tasks.append(task)

            # 启动 SL/TP 监控任务（仅当 MT5 执行器启用时）
            if self.executor and self.executor.exchange_type.value == "mt5":
                monitor_task = asyncio.create_task(self._monitor.sl_tp_monitor_loop())
                self.state.tasks.append(monitor_task)
                logger.info("SL/TP monitor task started")

                # 启动 executor 心跳重连任务
                health_task = asyncio.create_task(self._executor_health_loop())
                self.state.tasks.append(health_task)
                logger.info("Executor health loop started")

            logger.info("Relay Agent started")

        except Exception as e:
            logger.error(f"Failed to start: {e}")
            self.state.error(str(e))
            # 发送启动失败通知
            await self._send_startup_notification(False, "", str(e))
            raise

    async def _send_startup_notification(
        self,
        mt5_connected: bool,
        mt5_server: str,
        mt5_error: str,
    ) -> bool:
        return await self._notifier.send_startup_notification(mt5_connected, mt5_server, mt5_error)

    async def stop(self) -> None:
        """停止Agent

        停止后Agent不再处理消息，但实例仍存在。
        如需完全销毁，需要重新创建实例。
        """
        logger.info("Stopping Relay Agent...")

        self.state.stop()

        for task in self.state.tasks:
            task.cancel()
        # Await all cancelled tasks to prevent CancelledError leaking
        if self.state.tasks:
            await asyncio.gather(*self.state.tasks, return_exceptions=True)
            self.state.tasks.clear()

        for collector in self.collectors:
            await collector.stop()

        if self.executor:
            await self.executor.disconnect()

        if self.browser:
            await self.browser.stop()

        # Clean up shared HTTP client
        try:
            from ..analyzer.llm_client import close_shared_client
            await close_shared_client()
        except Exception:
            pass

        logger.info("Relay Agent stopped")

    async def _poll_loop(self, collector: BaseCollector) -> None:
        """消息轮询循环"""
        logger.info(f"Poll loop started: {collector.source_name}")

        while self.state.running:
            try:
                if self.state.status == AgentStatus.PAUSED:
                    await asyncio.sleep(1)
                    continue

                messages = await collector.poll_messages()

                if messages:
                    from datetime import datetime, timezone
                    now = datetime.now(tz=timezone.utc)
                    collector._last_message_at = now.isoformat()
                    today = now.strftime("%Y-%m-%d")
                    if getattr(collector, '_messages_date', '') != today:
                        collector._messages_date = today
                        collector._messages_today = 0
                    collector._messages_today += len(messages)

                for msg in messages:
                    await self.process_message(msg)

                if not messages:
                    await asyncio.sleep(1)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Poll error ({collector.source_name}): {e}")
                await asyncio.sleep(5)

        logger.info(f"Poll loop stopped: {collector.source_name}")

    async def _executor_health_loop(self) -> None:
        """每 60 秒检查 MT5 连接，断线或 RPC 卡住时自动重连并通知。

        状态去重：只在 连接→断连 和 断连→连接 转换时发送通知，
        避免持续断连期间每分钟推送重复告警（通知风暴）。
        PAUSED 时仍做 RPC 健康检测（防止恢复时僵尸状态），但不触发重连。
        """
        if self.settings.mode == "gateway":
            return  # Gateway has no executor
        await asyncio.sleep(60)
        was_broken = False
        while self.state.running:
            try:
                if not self.executor:
                    break

                is_paused = self.state.status == AgentStatus.PAUSED
                connected = await self.executor.is_connected()
                force_reconnect = False

                # Silicon-specific: 检查 RPC watchdog 状态（异步化，避免阻塞事件循环）
                if not is_paused or connected:
                    mt5_mod = getattr(self.executor, '_mt5', None)
                    if mt5_mod and hasattr(mt5_mod, 'health_status'):
                        try:
                            status = await asyncio.to_thread(mt5_mod.health_status)
                            if status.get("status") == "CALL_STUCK":
                                logger.error("MT5 RPC call stuck, forcing reconnect")
                                force_reconnect = True
                        except Exception:
                            pass

                is_broken = (not connected) or force_reconnect

                if is_broken and not is_paused:
                    if force_reconnect:
                        try:
                            await self.executor.disconnect()
                        except Exception:
                            pass
                    logger.warning("Executor disconnected, attempting reconnect...")
                    ok = await self.executor.connect()
                    currently_broken = not ok
                else:
                    currently_broken = is_broken

                # 只在状态转换时通知（避免通知风暴）
                if currently_broken and not was_broken and not is_paused:
                    logger.error("Executor disconnected / reconnect failed")
                    await self._notifier.send_text("❌ MT5 断连，持续尝试重连中...")
                elif not currently_broken and was_broken:
                    logger.info("Executor reconnected successfully")
                    await self._notifier.send_text("✅ MT5 重连成功")

                was_broken = currently_broken

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Executor health check error: {e}")

            await asyncio.sleep(60)

    async def process_message(self, msg: Message) -> None:
        """处理消息入口（管线调度）"""
        trace_id = f"tid_{uuid.uuid4().hex[:8]}"
        trace_prefix = f"[{trace_id}] "

        # 用户纠错：检测"错了"/"取消"等纠正消息（仅测试群可学习）
        sources = self.settings.message_sources
        is_learnable = (
            msg.source_type == MessageSourceType.LARK
            or (
                msg.source_type == MessageSourceType.TELEGRAM
                and any(
                    tg_cfg.test_chat_id and msg.chat_id == str(tg_cfg.test_chat_id)
                    for tg_cfg in sources.telegram
                )
            )
        )
        if is_learnable and self._is_correction(msg.content):
            logger.info(f"{trace_prefix}User correction detected: {msg.content[:50]}")
            if self.memory_store:
                self.memory_store.mark_last_trade_as_failed(reason=f"用户反馈：{msg.content[:100]}")
            return

        if self._use_pipeline:
            await self._process_via_pipeline(msg, trace_id)
        else:
            await self._process_message_legacy(msg, trace_id, is_learnable)

    @staticmethod
    def _is_correction(text: str) -> bool:
        """检测用户纠错消息（简洁规则，不依赖 LLM）"""
        correction_keywords = [
            "错了", "不对", "取消上一条", "撤销", "不该", "不该多", "不该空",
            "误操作", "发错了", "取消上一笔", "undo", "wrong", "mistake",
            "撤回", "别做了", "别做了刚才那条",
        ]
        text_lower = text.lower()
        return any(kw in text_lower for kw in correction_keywords)

    async def _process_message_legacy(self, msg: Message, trace_id: str, is_learnable: bool) -> None:
        """处理消息 — 分步序列（与 pipeline.py Step 模式对齐）"""
        trace_prefix = f"[{trace_id}] "

        # Step 1: Dedup — 编辑事件共享 message_id，走独立 key
        if msg.message_id:
            dedup_key = msg.message_id
            if getattr(msg, "is_edit", False):
                dedup_key = f"edit:{msg.message_id}:{int(msg.timestamp.timestamp()) if msg.timestamp else 0}"
            if self.state.is_duplicate_id(dedup_key):
                logger.debug(f"{trace_prefix}Duplicate message ignored: {dedup_key}")
                return
            self.state.add_processed_id(dedup_key)

        logger.info(f"{trace_prefix}📨 [{msg.source_type.value}] {msg.sender_name}: {msg.content}")

        if self.state.status == AgentStatus.PAUSED:
            return

        self.state.record_message()

        try:
            # Step 2: Time window check
            in_window, reason = is_in_trading_window(
                msg.timestamp,
                self.settings.trading.trading_hours,
                self.settings.trading.window_duration,
                self.settings.trading.strict_time_window,
            )
            if not in_window and self.settings.trading.strict_time_window:
                logger.warning(f"{trace_prefix}Outside window: {reason}")
                return
            if not in_window:
                logger.debug(f"{trace_prefix}Outside window (non-strict, continuing): {reason}")

            # Step 3: Parse signal
            signal = await self._step_parse_signal(msg)

            # Log parse result at INFO level for traceability
            _parse_source = "LLM" if signal.reason.startswith("LLM") else ("规则" if signal.reason.startswith("Rule") else "?")
            _parse_detail = f"{signal.signal_type.value}"
            if signal.confidence and signal.confidence < 1.0:
                _parse_detail += f" (conf={signal.confidence:.2f})"
            _prices = []
            if signal.entry_price:
                _prices.append(f"entry={signal.entry_price}")
            if signal.stop_loss:
                _prices.append(f"SL={signal.stop_loss}")
            if signal.take_profit:
                _prices.append(f"TP={signal.take_profit}")
            if signal.amount:
                _prices.append(f"lot={signal.amount}")
            _price_str = (" — " + " ".join(_prices)) if _prices else ""
            logger.info(f"{trace_prefix}🔍 {_parse_source}: {_parse_detail}{_price_str} | {signal.reason}")

            # Gateway SSE: push parse result
            if self.settings.mode == "gateway":
                self._gateway_sse_push("signal", {
                    "ts": int(time.time()),
                    "trace_id": trace_id,
                    "source": msg.source_type.value,
                    "source_name": getattr(msg, 'source_name', ''),
                    "collector_name": getattr(msg, 'collector_name', ''),
                    "sender": msg.sender_name,
                    "raw": msg.content[:300],
                    "signal_type": signal.signal_type.value,
                    "confidence": signal.confidence,
                    "reason": signal.reason,
                })

            # Push all messages to dashboard signal log (even non-trading ones)
            if hasattr(self.executor, '_sse_push'):
                self.executor._sse_push("signal", {
                    "ts": int(time.time()),
                    "trace_id": trace_prefix.strip("[] "),
                    "source": msg.source_type.value if hasattr(msg, 'source_type') else "unknown",
                    "source_name": getattr(msg, 'source_name', '') if hasattr(msg, 'source_name') else "",
                    "collector_name": getattr(msg, 'collector_name', '') if hasattr(msg, 'collector_name') else "",
                    "raw": msg.content[:200] if hasattr(msg, 'content') else "",
                    "signal_type": signal.signal_type.value if signal else "none",
                    "success": signal.is_valid if signal else False,
                    "error": signal.reason if not signal.is_valid else "",
                })

            # Gateway 模式：广播所有消息（含解析结果），不执行
            if self.settings.mode == "gateway":
                broadcaster = getattr(self, '_broadcaster', None)
                if broadcaster and signal:
                    asyncio.create_task(broadcaster.broadcast({
                        "trace_id": trace_id,
                        "signal_type": signal.signal_type.value,
                        "is_valid": signal.is_valid,
                        "reason": signal.reason if not signal.is_valid else "",
                        "symbol": getattr(signal, 'symbol', None) or self.settings.executor.mt5.symbol,
                        "entry_price": signal.entry_price,
                        "entry_low": signal.entry_low,
                        "entry_high": signal.entry_high,
                        "stop_loss": signal.stop_loss,
                        "take_profit": signal.take_profit,
                        "amount": signal.amount,
                        "close_ratio": getattr(signal, 'close_ratio', 0),
                        "target_ticket": getattr(signal, 'target_ticket', ''),
                        "tag": getattr(signal, 'tag_hint', ''),
                        "raw_message": (msg.content or "")[:300],
                        "source_name": getattr(msg, 'source_name', ''),
                        "collector_name": getattr(msg, 'collector_name', ''),
                        "source_type": msg.source_type.value,
                        "ts": int(time.time()),
                    }))
                return  # Gateway 不执行

            # Step 4: Record history + validate signal
            if self._step_check_signal(signal, msg, trace_prefix, is_learnable):
                return

            # Step 5: Amount validation
            if signal.amount is not None:
                valid, reason = self.validator.validate_amount(signal.amount)
                if not valid:
                    logger.warning(f"{trace_prefix}Amount validation failed: {reason}")
                    return

            # Step 6: Select executor
            executor, is_test_mode = self._step_select_executor(msg, is_learnable)
            if not executor:
                logger.error(f"{trace_prefix}No executor configured, cannot execute trade")
                return

            # Step 7: Cancel signal intercept
            if signal.is_cancel_signal:
                await self._gate_engine.handle_cancel_signal(
                    trace_prefix=trace_prefix, signal=signal, msg=msg,
                    executor=executor, is_test_mode=is_test_mode,
                )
                return

            # Step 8: Open signal gate (SL/TP guard + position conflict + price range)
            if signal.is_open_signal and not is_test_mode:
                gate_outcome = await self._gate_engine.gate_open_signal(
                    trace_prefix=trace_prefix, signal=signal, msg=msg, executor=executor,
                )
                if gate_outcome == "skipped":
                    return
                if gate_outcome == "pending":
                    return
                if gate_outcome == "proceed" and getattr(msg, "is_edit", False):
                    existing = self.session_registry.get(msg.message_id or "")
                    if existing and existing.state in (
                        SessionState.FILLED, SessionState.CLOSED, SessionState.CANCELLED,
                        SessionState.EXPIRED, SessionState.REJECTED,
                    ):
                        logger.info(
                            f"{trace_prefix}Session {msg.message_id} already {existing.state.value}, "
                            "skip edit re-fire (proceed path)"
                        )
                        return

            # Step 9: Close signal — resolve session for partial close (减仓)
            if signal.is_close_signal and signal.close_ratio > 0 and not is_test_mode:
                try:
                    session, reason = self.session_registry.resolve(
                        symbol=self.settings.executor.mt5.symbol,
                        direction_hint=signal.direction_hint or "",
                        tag_hint=signal.tag_hint or "",
                    )
                    if session and session.position_ticket:
                        signal.target_ticket = session.position_ticket
                        logger.info(f"{trace_prefix}Partial close: ticket={session.position_ticket} ratio={signal.close_ratio}")
                except Exception:
                    pass

            # Step 10: Modification signal routing
            if signal.is_modification_signal and not is_test_mode and isinstance(executor, MT5LikeExecutor):
                handled = await self._gate_engine.route_modification_via_session(
                    trace_prefix=trace_prefix, signal=signal, msg=msg, executor=executor,
                )
                if handled:
                    return

            # Step 11: Execute trade (rate limit + execute + record learning)
            result = await self._step_execute(signal, msg, executor, is_test_mode, is_learnable, trace_prefix)
            if result is None:
                return  # rate limited

            # Step 11: Notify result + register session
            await self._step_notify_result(result, signal, msg, executor, is_test_mode, trace_prefix)

            self.state.current_intent = None

        except Exception as e:
            logger.error(f"Process error: {e}")
            self.state.current_intent = None

    # ------------------------------------------------------------------
    # Legacy step helpers (aligned with pipeline.py Step pattern)
    # ------------------------------------------------------------------

    async def _step_parse_signal(self, msg: Message) -> TradingSignal:
        """Parse message into TradingSignal with history/learning/skills context."""
        context_messages = self.context_engine.build_context(
            self.state.message_history, msg.content, self.settings.context.max_entries,
        )
        learning_context = self.memory_store.build_learning_context() if self.memory_store else ""
        skills_context = ""
        if self.skill_registry:
            matched = self.skill_registry.match_skills(msg.content)
            skills_context = self.skill_registry.build_skills_context(matched)

        signal = await self.parser.parse(
            msg.content, msg.timestamp,
            history=context_messages,
            learning_context=learning_context,
            skills_context=skills_context,
        )
        signal.message_id = msg.message_id or ""
        signal.reply_to_message_id = getattr(msg, "reply_to_message_id", "") or ""
        signal.is_edit = getattr(msg, "is_edit", False)
        if signal.is_modification_signal or signal.is_cancel_signal:
            from ..analyzer.signal_parser import extract_direction_hint
            dh = extract_direction_hint(msg.content)
            if dh:
                signal.direction_hint = dh
        return signal

    def _step_check_signal(
        self, signal: TradingSignal, msg: Message, trace_prefix: str, is_learnable: bool,
    ) -> bool:
        """Record history and check signal validity. Returns True if should skip."""
        self.state.append_history(f"{msg.sender_name}: {msg.content}")
        if not signal.is_valid:
            logger.debug(f"{trace_prefix}Not a signal: {signal.reason}")
            if is_learnable and self.memory_store and signal.reason:
                self.memory_store.add_record(ParseRecord(
                    message=msg.content,
                    predicted_action="none",
                    confidence=signal.confidence,
                    actual_signal_type="none",
                    source=msg.source_type.value,
                ))
            return True
        return False

    def _step_select_executor(
        self, msg: Message, is_learnable: bool,
    ) -> tuple:
        """Select real vs mock executor based on per-collector trading_mode."""
        if not is_learnable:
            return self.executor, False
        for c in self.collectors:
            if getattr(c, 'name', '') == msg.collector_name:
                if getattr(c, 'trading_mode', 'test') == 'test':
                    return self.mock_executor, True
                return self.executor, False
        # Unmatched collector_name → default to mock for safety
        logger.warning(f"Collector '{msg.collector_name}' not found for message, defaulting to mock executor")
        return self.mock_executor, True

    async def _step_execute(
        self, signal: TradingSignal, msg: Message, executor, is_test_mode: bool,
        is_learnable: bool, trace_prefix: str,
    ) -> Optional[OrderResult]:
        """Rate limit check + execute trade + record learning. Returns None if rate limited."""
        now = time.time()
        is_dup, dup_reason = self.rate_limiter.is_duplicate_signal(
            signal.signal_type.value, msg.content, now,
        )
        if is_dup:
            logger.info(f"{trace_prefix}Signal rate limited: {dup_reason}")
            return None

        record_id = ""
        if is_learnable and self.memory_store:
            record_id = self.memory_store.add_record(ParseRecord(
                message=msg.content,
                predicted_action=signal.signal_type.value,
                confidence=signal.confidence,
                actual_signal_type=signal.signal_type.value,
                source=msg.source_type.value,
            ))

        self.state.current_intent = f"{signal.signal_type.value} @ {signal.entry_price}"
        mode_str = "[测试]" if is_test_mode else "[实盘]"
        _symbol = getattr(executor, 'symbol', '?')
        _amount = signal.amount or getattr(executor, 'default_amount', 0.02)
        _trade_detail = f"{_symbol} {_amount}手"
        if signal.entry_price:
            _trade_detail += f" @{signal.entry_price}"
        if signal.stop_loss:
            _trade_detail += f" SL={signal.stop_loss}"
        if signal.take_profit:
            _trade_detail += f" TP={signal.take_profit}"
        logger.info(f"{trace_prefix}📊 执行 {mode_str}: {signal.signal_type.value} {_trade_detail}")
        result = await executor.execute_signal(signal)
        self.state.record_trade(result.success)


        if self.memory_store and record_id:
            self.memory_store.update_by_record_id(
                record_id,
                trade_success=result.success,
                execution_error=result.error or "",
            )
            alerts = self.memory_store.record_learning_outcome(
                action=signal.signal_type.value,
                success=result.success,
                error_reason=result.error or "",
            )
            if alerts:
                logger.warning(f"{trace_prefix}Learning circuit broken: {alerts[0]}")
                try:
                    await self._notifier.send_learning_circuit_alert(trace_prefix, signal, msg, alerts[0])
                except Exception as e:
                    logger.error(f"{trace_prefix}Failed to send learning circuit alert: {e}")

        if result.success:
            ok, limit_reason = self.rate_limiter.record_trade(
                signal.signal_type.value, msg.content, now,
            )
            if not ok:
                logger.warning(f"{trace_prefix}Trade recorded but limit reached: {limit_reason}")

        return result

    async def _step_notify_result(
        self, result: OrderResult, signal: TradingSignal, msg: Message,
        executor, is_test_mode: bool, trace_prefix: str,
    ) -> None:
        """Send trade notification + register session on success."""
        symbol = (
            self.settings.executor.mt5.symbol if self.settings.executor.mt5.enabled
            else self.settings.executor.bifu.default_symbol
        )
        default_amount = getattr(executor, "default_amount", 0.02) if executor else 0.02
        amount = signal.amount if signal.amount else default_amount

        if result.success:
            trade_price = signal.entry_price or getattr(result, "fill_price", None)

            if getattr(result, "is_pending", False):
                # ── Pending order ─────────────────────────────────────
                logger.info(
                    f"{trace_prefix}⏳ 挂单: {signal.signal_type.value} {symbol} {amount}手"
                    f"{' @' + str(trade_price) if trade_price else ''}"
                    f" — {result.message}"
                )
                if not is_test_mode and isinstance(executor, MT5LikeExecutor):
                    self._session_ops.register_session_pending(
                        signal=signal, msg=msg, result=result, symbol=symbol,
                        planned_price=result.fill_price or trade_price or 0.0,
                        ttl_seconds=self.settings.trading.pending_ttl_seconds,
                    )

                await self._notifier.send_trade_notification(
                    signal_type=signal.signal_type.value, symbol=symbol, amount=amount,
                    price=trade_price, success=True,
                    stop_loss=signal.stop_loss, take_profit=signal.take_profit,
                    source=msg.source_name or msg.source_type.value, is_test_mode=is_test_mode,
                    raw_message=f"[挂单-等待触发@{trade_price}] {msg.content}",
                    target_chat_id=None,
                    current_equity=self.settings.trading.initial_balance,
                )
                return  # skip filled-session registration + SSE push

            # ── Filled order ────────────────────────────────────────
            logger.info(f"{trace_prefix}✅ 成交: {signal.signal_type.value} {symbol} {amount}手"
                        f"{' @' + str(trade_price) if trade_price else ''}"
                        f" — {result.message}")
            closed_pos = result.closed_positions if signal.is_close_signal else None

            await self._session_ops.register_session_after_open(
                trace_prefix=trace_prefix, signal=signal, msg=msg,
                result=result, symbol=symbol, is_test_mode=is_test_mode,
                executor=executor if isinstance(executor, MT5LikeExecutor) else None,
            )
            self._session_ops.close_sessions_for_signal(signal, closed_pos)

            current_equity = self.settings.trading.initial_balance
            if not is_test_mode:
                if executor and hasattr(executor, "get_account_equity"):
                    try:
                        eq = await executor.get_account_equity()
                        if eq > 0:
                            current_equity = eq
                    except Exception:
                        logger.warning(f"{trace_prefix}Failed to get account equity, using INITIAL_BALANCE")

            # Lark/Telegram trade notification
            await self._notifier.send_trade_notification(
                signal_type=signal.signal_type.value, symbol=symbol, amount=amount,
                price=trade_price, success=True,
                stop_loss=signal.stop_loss, take_profit=signal.take_profit,
                source=msg.source_name or msg.source_type.value, is_test_mode=is_test_mode,
                raw_message=msg.content,
                target_chat_id=None,
                closed_positions=closed_pos if closed_pos else None,
                current_equity=current_equity,
            )

            # Push trade result to local dashboard via SSE
            if hasattr(self.executor, '_sse_push'):
                from ..notify.lark_notify import LarkNotifier
                body = LarkNotifier.format_trade_message(
                    signal_type=signal.signal_type.value,
                    symbol=symbol, amount=amount,
                    price=trade_price, success=True,
                    stop_loss=signal.stop_loss,
                    take_profit=signal.take_profit,
                    source=msg.source_type.value,
                    is_test_mode=is_test_mode,
                    raw_message=msg.content,
                    closed_positions=closed_pos if closed_pos else None,
                    current_equity=current_equity,
                    initial_balance=self.settings.trading.initial_balance,
                )
                self.executor._sse_push("trade", {
                    "ts": int(time.time()),
                    "trace_id": trace_prefix.strip("[] "),
                    "body": body,
                    "source": msg.source_name or msg.source_type.value,
                    "source_name": msg.source_name or "",
                    "collector_name": msg.collector_name or "",
                    "is_test_mode": is_test_mode,
                    "success": True,
                })
        else:
            if signal.is_close_signal and "No positions to close" in (result.error or ""):
                logger.info(f"{trace_prefix}Close skip (no positions, likely edit re-fire): {result.error}")
                self.state.current_intent = None
                return

            logger.error(f"{trace_prefix}❌ 失败: {signal.signal_type.value} {symbol} {amount}手"
                         f"{' @' + str(signal.entry_price) if signal.entry_price else ''}"
                         f" — {result.error}")
            is_lark_source = msg.source_type == MessageSourceType.LARK

            # Lark/Telegram trade notification
            await self._notifier.send_trade_notification(
                signal_type=signal.signal_type.value, symbol=symbol, amount=amount,
                price=signal.entry_price, success=False,
                error=result.error or "",
                source=msg.source_name or msg.source_type.value, is_test_mode=is_test_mode,
                raw_message=msg.content,
                target_chat_id=None,
            )

            if hasattr(self.executor, '_sse_push'):
                from ..notify.lark_notify import LarkNotifier
                body = LarkNotifier.format_trade_message(
                    signal_type=signal.signal_type.value,
                    symbol=symbol, amount=amount,
                    price=signal.entry_price, success=False,
                    error=result.error or "",
                    source=msg.source_type.value,
                    is_test_mode=is_test_mode,
                    raw_message=msg.content,
                )
                self.executor._sse_push("trade", {
                    "ts": int(time.time()),
                    "trace_id": trace_prefix.strip("[] "),
                    "body": body,
                    "source": msg.source_name or msg.source_type.value,
                    "source_name": msg.source_name or "",
                    "collector_name": msg.collector_name or "",
                    "is_test_mode": is_test_mode,
                    "success": False,
                })

    async def _process_via_pipeline(self, msg: Message, trace_id: str) -> None:
        """通过管线处理消息（实验性）"""
        ctx = await self.pipeline.run(msg, self.state, self.settings, trace_id=trace_id)
        if ctx.aborted:
            logger.debug(f"[{trace_id}] Pipeline aborted: {ctx.abort_reason}")

    async def _execute_from_gateway_signal(self, signal_dict: dict) -> None:
        """Worker 收到 Gateway 广播后的执行入口。

        Worker 侧完整安全管线（与 standalone 一致）：
        PAUSED → signal.is_valid → gate engine → session → rate limiter → execute
        """
        from src.analyzer.base import TradingSignal, SignalType
        from src.collector.base import Message, MessageSourceType
        from datetime import datetime, timezone

        try:
            st_str = signal_dict.get("signal_type", "none")
            st = SignalType(st_str) if st_str != "none" else SignalType.NONE

            if st == SignalType.NONE:
                # Push non-trading messages to Worker local dashboard (trading ones get push at execution)
                if hasattr(self.executor, '_sse_push'):
                    _source = signal_dict.get("source_type", "")
                    _sname = signal_dict.get("source_name", "")
                    _cname = signal_dict.get("collector_name", "")
                    self.executor._sse_push("signal", {
                        "ts": signal_dict.get("ts", int(time.time())),
                        "trace_id": signal_dict.get("trace_id", ""),
                        "source": _source,
                        "source_name": _sname,
                        "collector_name": _cname,
                        "raw": signal_dict.get("raw_message", "")[:200],
                        "signal_type": st_str,
                        "success": False,
                        "error": signal_dict.get("reason", "not a trading instruction"),
                    })
                return
            signal = TradingSignal(
                signal_type=st,
                entry_price=signal_dict.get("entry_price"),
                entry_low=signal_dict.get("entry_low"),
                entry_high=signal_dict.get("entry_high"),
                stop_loss=signal_dict.get("stop_loss"),
                take_profit=signal_dict.get("take_profit"),
                amount=signal_dict.get("amount"),
                raw_message=signal_dict.get("raw_message", ""),
            )
            if signal_dict.get("close_ratio"):
                signal.close_ratio = signal_dict["close_ratio"]
            if signal_dict.get("target_ticket"):
                signal.target_ticket = signal_dict["target_ticket"]
            if signal_dict.get("tag"):
                signal.tag_hint = signal_dict["tag"]

            trace_prefix = f"[Worker:{signal_dict.get('trace_id', '')[:8]}] "

            # --- PAUSED 检查 ---
            if self.state.status == AgentStatus.PAUSED:
                logger.info(f"{trace_prefix}Agent paused, skipping")
                return

            # --- signal.is_valid 检查 ---
            if not signal.is_valid:
                logger.warning(f"{trace_prefix}Invalid signal: {signal.reason}")
                return

            # --- Per-source rules check (Worker local config) ---
            cname = signal_dict.get("collector_name", "")
            source_type_str = signal_dict.get("source_type", "gateway")
            use_mock = True
            if cname:
                rules = getattr(self.settings, 'source_rules', {})
                if cname not in rules:
                    from src.config.settings import WorkerSourceConfig
                    self.settings.source_rules[cname] = WorkerSourceConfig(status="test")
                    logger.info(f"{trace_prefix}New source discovered: {cname} (default: test mode)")
                    self._save_source_rules()
                rule = rules[cname]
                if rule.status == "disabled":
                    logger.info(f"{trace_prefix}Source '{cname}' disabled, skipping")
                    return
                use_mock = (rule.status != "live")

            # --- Build minimal Message for gate engine ---
            msg_source_type = MessageSourceType.LARK if source_type_str == "lark" else MessageSourceType.TELEGRAM
            msg = Message(
                message_id=signal_dict.get("trace_id", str(int(time.time()))),
                source_type=msg_source_type,
                chat_id="",
                sender_id="",
                sender_name=cname or "gateway",
                content=signal_dict.get("raw_message", "")[:200],
                timestamp=datetime.fromtimestamp(signal_dict.get("ts", time.time()), tz=timezone.utc),
            )

            # --- Amount validation ---
            if signal.amount is not None:
                valid, reason = self.validator.validate_amount(signal.amount)
                if not valid:
                    logger.warning(f"{trace_prefix}Amount validation failed: {reason}")
                    return

            # --- Select executor ---
            executor = self.mock_executor if use_mock else self.executor
            if not executor:
                logger.warning(f"{trace_prefix}No executor configured, skipping")
                return

            # --- Gate Engine: cancel signal ---
            if signal.is_cancel_signal:
                await self._gate_engine.handle_cancel_signal(
                    trace_prefix=trace_prefix, signal=signal, msg=msg,
                    executor=executor, is_test_mode=use_mock,
                )
                return

            # --- Gate Engine: open signal (SL/TP guard + position conflict) ---
            if signal.is_open_signal and not use_mock:
                gate_outcome = await self._gate_engine.gate_open_signal(
                    trace_prefix=trace_prefix, signal=signal, msg=msg, executor=executor,
                )
                if gate_outcome == "skipped":
                    return
                if gate_outcome == "pending":
                    return

            # --- Session resolution for partial close (减仓) ---
            if signal.is_close_signal and signal.close_ratio > 0 and not use_mock:
                try:
                    session, reason = self.session_registry.resolve(
                        symbol=self.settings.executor.mt5.symbol,
                        direction_hint=signal.direction_hint or "",
                        tag_hint=signal.tag_hint or "",
                    )
                    if session and session.position_ticket:
                        signal.target_ticket = session.position_ticket
                        logger.info(f"{trace_prefix}Partial close: ticket={session.position_ticket} ratio={signal.close_ratio}")
                except Exception:
                    pass

            # --- Gate Engine: modification routing ---
            if signal.is_modification_signal and not use_mock and isinstance(executor, MT5LikeExecutor):
                handled = await self._gate_engine.route_modification_via_session(
                    trace_prefix=trace_prefix, signal=signal, msg=msg, executor=executor,
                )
                if handled:
                    return

            # --- Rate limit check ---
            is_dup, dup_reason = self.rate_limiter.is_duplicate_signal(
                st_str, signal_dict.get("raw_message", ""), time.time(),
            )
            if is_dup:
                logger.info(f"{trace_prefix}Signal rate limited: {dup_reason}")
                return

            # --- Execute ---
            result = await executor.execute_signal(signal)
            logger.info(f"{trace_prefix}executed: {signal.signal_type.value} → success={result.success}")

            if result.success:
                self.rate_limiter.record_trade(
                    st_str, signal_dict.get("raw_message", ""), time.time(),
                )

            # Computed once, shared by SSE and Lark notifier below
            from ..notify.lark_notify import LarkNotifier
            _default_amount = getattr(executor, 'default_amount', 0.02) if executor else 0.02
            _closed_pos = result.closed_positions if signal.is_close_signal else None
            _equity = 0.0
            if not use_mock and hasattr(executor, 'get_account_equity'):
                try:
                    eq = await executor.get_account_equity()
                    if eq > 0:
                        _equity = eq
                except Exception:
                    logger.warning(f"{trace_prefix}Failed to get account equity, using fallback")

            # SSE push: signal + trade with body (for dashboard display)
            if hasattr(self.executor, '_sse_push'):
                _source = source_type_str
                _sname = signal_dict.get("source_name", "")
                _cname = signal_dict.get("collector_name", "")
                self.executor._sse_push("signal", {
                    "ts": int(time.time()),
                    "trace_id": signal_dict.get("trace_id", ""),
                    "source": _source,
                    "source_name": _sname,
                    "collector_name": _cname,
                    "raw": signal_dict.get("raw_message", "")[:200],
                    "signal_type": signal.signal_type.value,
                    "success": result.success,
                    "error": result.error or "",
                })
                body = LarkNotifier.format_trade_message(
                    signal_type=signal.signal_type.value,
                    symbol=signal_dict.get("symbol", ""),
                    amount=signal.amount or _default_amount,
                    price=signal.entry_price, success=result.success,
                    error=result.error or "",
                    source=source_type_str,
                    is_test_mode=use_mock,
                    raw_message=signal_dict.get("raw_message", ""),
                    closed_positions=_closed_pos,
                    current_equity=_equity,
                    initial_balance=self.settings.trading.initial_balance,
                )
                self.executor._sse_push("trade", {
                    "ts": int(time.time()),
                    "trace_id": signal_dict.get("trace_id", ""),
                    "body": body,
                    "signal_type": signal.signal_type.value,
                    "success": result.success,
                    "order_id": result.order_id or "",
                    "error": result.error or "",
                    "source": _source,
                    "source_name": _sname,
                    "collector_name": _cname,
                    "is_test_mode": use_mock,
                })

            if hasattr(self, '_notifier') and self._notifier:
                try:
                    await self._notifier.send_trade_notification(
                        signal_type=signal.signal_type.value,
                        symbol=signal_dict.get("symbol", ""),
                        amount=signal.amount or _default_amount,
                        price=signal.entry_price,
                        success=result.success,
                        error=result.error or "",
                        source=source_type_str,
                        is_test_mode=use_mock,
                        raw_message=signal_dict.get("raw_message", ""),
                        closed_positions=_closed_pos,
                        current_equity=_equity,
                    )
                except Exception as e:
                    logger.debug(f"{trace_prefix}trade notification failed: {e}")

        except Exception as e:
            logger.error(f"[Worker] _execute_from_gateway_signal error: {e}", exc_info=True)

    def _save_source_rules(self) -> None:
        """Persist source_rules to the runtime config file (only in worker mode).

        Only callers that have just added or mutated an entry should invoke this —
        see ``_execute_from_gateway_signal`` (new-source auto-discovery, guarded by
        ``if cname not in rules:``) and the dashboard toggle route. That caller-side
        guard keeps this a bounded operation rather than a per-signal write.

        Writes are atomic: dump to a temp file beside the config, then ``os.replace``.
        A crash mid-write therefore leaves the original config intact, and concurrent
        writers can't produce a half-written YAML (last writer wins, but the file is
        always complete).
        """
        if self.settings.mode != "worker":
            return
        import os
        import tempfile
        import yaml
        config_path = Path(getattr(self, '_config_path', None) or "configs/config.worker.yaml")
        try:
            if not config_path.exists():
                return
            with open(config_path, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f) or {}
            rules_raw = {}
            for k, v in self.settings.source_rules.items():
                if hasattr(v, 'model_dump'):
                    rules_raw[k] = v.model_dump()
                else:
                    rules_raw[k] = {"status": v.get("status", "test")}
            config["source_rules"] = rules_raw
            fd, tmp_name = tempfile.mkstemp(
                prefix=config_path.name + ".",
                suffix=".tmp",
                dir=str(config_path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    yaml.safe_dump(
                        config, f, allow_unicode=True,
                        default_flow_style=False, sort_keys=False,
                    )
                os.replace(tmp_name, config_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except Exception as e:
            logger.warning(f"Failed to persist source_rules: {e}")

    # ── Gateway SSE (lightweight, no executor needed) ──────────────

    def _gateway_sse_push(self, event: str, data: dict) -> None:
        """Push event to all Gateway SSE subscribers."""
        import json
        payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        for q in self._sse_queues:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _gateway_sse_subscribe(self) -> asyncio.Queue:
        """Subscribe to Gateway SSE events. Returns an async queue."""
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._sse_queues.append(q)
        return q

    def _gateway_sse_unsubscribe(self, q: asyncio.Queue) -> None:
        """Unsubscribe from Gateway SSE events."""
        try:
            self._sse_queues.remove(q)
        except ValueError:
            pass

    def get_state(self) -> dict:
        """获取状态"""
        state = self.state.to_dict()
        state["collectors"] = [c.source_name for c in self.collectors]
        state["parser_strategy"] = self.parser.strategy.value if self.parser else None
        state["executor"] = self.executor.exchange_name if self.executor else None
        return state

    def pause(self) -> bool:
        if self.state.status == AgentStatus.RUNNING:
            self.state.pause()
            return True
        return False

    def resume(self) -> bool:
        if self.state.status == AgentStatus.PAUSED:
            self.state.resume()
            return True
        return False

    @property
    def monitor(self):
        """Expose AgentMonitor for EA push HTTP routes."""
        return self._monitor

    def is_running(self) -> bool:
        """检查 Agent 是否在运行"""
        return self.state.running

    # Webhook处理
    async def handle_lark_webhook(
        self,
        timestamp: str,
        nonce: str,
        signature: str,
        body: str,
        event_data: dict,
    ) -> tuple[bool, Optional[str]]:
        """处理飞书Webhook"""
        for collector in self.collectors:
            if collector.source_type == MessageSourceType.LARK:
                from ..collector.lark import LarkWebhookHandler

                assert isinstance(collector, LarkCollector)
                handler = LarkWebhookHandler(collector)
                return await handler.handle_request(timestamp, nonce, signature, body, event_data)
        return False, None