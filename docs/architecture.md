# 架构设计

## 1. 系统架构

### 1.1 四层可扩展架构

```
┌─────────────────────────────────────────────────────────────────────┐
│                          Relay System                               │
├─────────────────────────────────────────────────────────────────────┤
│                                                                     │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                   消息源层 (Collector)                        │   │
│  │  ┌────────────┐  ┌────────────┐                             │   │
│  │  │ Telegram   │  │   Lark     │  ← from_config() 构建       │   │
│  │  │ (线程轮询)  │  │ (长连接)   │                             │   │
│  │  └────────────┘  └────────────┘                             │   │
│  └──────────────────────────┬──────────────────────────────────┘   │
│                             ↓                                       │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                   解析器层 (Parser)                           │   │
│  │  ┌────────────┐  ┌────────────┐                             │   │
│  │  │ LLM        │  │ Rule       │  ← from_config() 构建       │   │
│  │  │ (优先)     │──▶│ (降级)     │                             │   │
│  │  │ + 历史上下文│  │ (正则)     │                             │   │
│  │  └────────────┘  └────────────┘                             │   │
│  └──────────────────────────┬──────────────────────────────────┘   │
│                             ↓                                       │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                   执行器层 (Executor)                         │   │
│  │  ┌────────────┐  ┌────────────┐  ┌────────────┐            │   │
│  │  │ MT5        │  │ Mock       │  │ Bifu       │            │   │
│  │  │ (API)      │  │ (测试)     │  │ (Playwright)│            │   │
│  │  └────────────┘  └────────────┘  └────────────┘            │   │
│  │  ← from_settings() 构建                                      │   │
│  └─────────────────────────────────────────────────────────────┘   │
│                                                                     │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                   通知层 (Notifier)                          │   │
│  │  Lark Webhook / Lark App API                                │   │
│  └─────────────────────────────────────────────────────────────┘   │
│                                                                     │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                   Hook 生命周期                               │   │
│  │  BEFORE_PARSE → AFTER_PARSE → BEFORE_EXECUTE → AFTER_EXEC   │   │
│  └─────────────────────────────────────────────────────────────┘   │
│                                                                     │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                   统一状态 (AppState)                         │   │
│  │  生命周期 + 统计 + 去重 + 消息历史 + 任务管理                  │   │
│  └─────────────────────────────────────────────────────────────┘   │
│                                                                     │
└─────────────────────────────────────────────────────────────────────┘
```

### 1.2 数据流（传统模式）

```
Telegram/Lark ──Message──▶ process_message ──▶ 去重 ──▶ 时间窗口
      │                                              │
      ▼                                              ▼
   通知层 ◀──── 执行 ◀──── 选择执行器 ◀──── 解析器 ◀──── 解析
               │
               ▼
           SL/TP 监控 (30s polling)
```

### 1.3 数据流（Pipeline 模式，实验性）

通过 `agent.experimental_pipeline: true`（YAML 配置）或环境变量 `AGENT_EXPERIMENTAL_PIPELINE=true` 开启。默认 Legacy 模式 **不包含 Hook**。

```
Message ──▶ Pipeline:
  Paused → Dedup → Log → TimeWindow → Parse → Validity → Amount
    → SelectExecutor → RateLimit → Execute → Record → Notify
              │                              │
              └─ BEFORE/ AFTER_PARSE hook ───┘
              └─ BEFORE/ AFTER_EXECUTE hook ─┘
```

## 2. 目录结构

```
signal-relay/
├── main.py                         # FastAPI 入口 (--config 按 mode 挂载路由)
├── configs/
│   ├── config.gateway.yaml         # Gateway 模式配置
│   └── config.worker.yaml          # Worker 模式配置 (source_rules)
├── src/
│   ├── agent/
│   │   ├── core.py                 # Agent 核心 (生命周期、装配、消息分发)
│   │   ├── state.py                # 统一 AppState (生命周期 + 统计 + 去重 + 历史)
│   │   ├── gate.py                 # 风控门控引擎 (开仓/取消/修改路由/对冲/挂单)
│   │   ├── guard.py                # 交易验证器 + 频率限制器
│   │   ├── monitor.py              # 后台监控 (SL/TP 事件、pending 同步、孤儿清理)
│   │   ├── session.py              # TradeSession + SessionRegistry
│   │   ├── session_ops.py          # Session 生命周期操作
│   │   ├── notifications.py        # AgentNotifier (启动/交易/熔断/平仓等通知)
│   │   ├── breakeven.py            # 保本损关键词检测
│   │   ├── learning.py             # 学习记忆 + LearningCircuitBreaker
│   │   ├── context_engine.py       # 上下文引擎
│   │   ├── pipeline.py             # 可组合消息处理管线 (实验性)
│   │   └── utils.py                # 共享工具 (时间窗口检查, BEIJING_TZ)
│   ├── gateway/
│   │   ├── broadcaster.py          # SSE 广播 + Worker 注册表
│   │   └── routes.py               # /worker/stream
│   ├── worker/
│   │   └── gateway_client.py       # Gateway SSE 客户端 (last_seq 持久化 + 断线补发)
│   ├── web/                        # 管理后台 (session 鉴权 + Magic Link)
│   │   ├── auth.py                 # 密码/Session/本机免登/Magic Link
│   │   ├── shared_routes.py        # 改密码等共享 API
│   │   ├── gateway_routes.py / gateway_api.py
│   │   └── worker_routes.py / worker_api.py
│   ├── plugins/
│   │   └── hooks.py                # Hook 生命周期系统
│   ├── collector/                  # 消息源层
│   │   ├── base.py                 # BaseCollector + from_config() + CollectorRegistry
│   │   ├── telegram.py             # Telegram (线程轮询 + Queue)
│   │   └── lark.py                 # Lark (WebSocket 长连接)
│   ├── analyzer/                   # 解析器层
│   │   ├── base.py                 # BaseSignalParser + from_config() + ParserRegistry
│   │   ├── signal_parser.py        # LLMSignalParser
│   │   ├── rule_parser.py          # RuleSignalParser
│   │   └── llm_client.py           # LLMClient (OpenAI 协议兼容)
│   ├── executor/                   # 执行器层
│   │   ├── base.py                 # BaseExecutor + from_settings() + ExecutorRegistry
│   │   ├── _base_mt5.py            # BaseMT5Executor (交易逻辑基类)
│   │   ├── mt5.py                  # MT5Executor (Windows 原生 API)
│   │   ├── mt5_ea.py               # MT5EAExecutor (EA Bridge 文件协议, 跨平台)
│   │   ├── manager_api.py          # ManagerAPIExecutor (mt5-manager-api HTTP, 无终端)
│   │   ├── silicon_mt5.py          # SiliconMT5Executor (Docker 桥, 已边缘化)
│   │   ├── mt5_gui.py              # MT5 GUI 自动化 (deprecated)
│   │   ├── bifu.py / browser.py    # Bifu Playwright (deprecated)
│   │   └── mock.py                 # MockExecutor (测试模式)
│   ├── config/
│   │   └── settings.py             # Settings + 环境变量替换 + WorkerSourceConfig
│   ├── notify/
│   │   └── lark_notify.py          # LarkNotifier (多群逗号分隔)
│   └── utils/
│       └── http_client.py          # 共享 HTTP 客户端工厂
├── mql5/
│   ├── RelayBridge.mq5             # v4 文件协议 EA
│   └── json_helper.mqh
└── docs/                           # 见 docs/index.md
```

## 3. 核心接口

### 3.1 消息收集器

```python
class BaseCollector(ABC):
    @classmethod
    def from_config(cls, config: dict) -> "BaseCollector":
        """从配置字典构建收集器实例"""
        return cls(**config)

    @property
    @abstractmethod
    def source_type(self) -> MessageSourceType: ...

    @property
    @abstractmethod
    def source_name(self) -> str: ...

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    def is_running(self) -> bool: ...

    @abstractmethod
    async def poll_messages(self) -> list[Message]: ...
```

### 3.2 信号解析器

```python
class BaseSignalParser(ABC):
    @classmethod
    def from_config(cls, config: dict) -> "BaseSignalParser":
        """从配置字典构建解析器实例"""
        return cls(**config)

    @property
    @abstractmethod
    def strategy(self) -> ParseStrategy: ...

    @abstractmethod
    async def parse(self, message: str, timestamp=None, **kwargs) -> TradingSignal: ...
```

### 3.3 交易执行器

```python
class BaseExecutor(ABC):
    @classmethod
    def from_settings(cls, settings: Settings) -> Optional["BaseExecutor"]:
        """从完整 Settings 构建执行器实例"""
        return None

    @property
    @abstractmethod
    def exchange_type(self) -> ExchangeType: ...

    @abstractmethod
    async def connect(self) -> bool: ...

    @abstractmethod
    async def execute_signal(self, signal: TradingSignal) -> OrderResult: ...

    async def get_positions(self) -> list[PositionInfo]: ...
    async def get_balance(self) -> list[BalanceInfo]: ...
    async def close_all_positions(self) -> list[OrderResult]: ...
```

## 4. 注册表机制

三层都有注册表，通过装饰器注册：

```python
@CollectorRegistry.register(MessageSourceType.TELEGRAM)
class TelegramCollector(BaseCollector): ...

@ParserRegistry.register(ParseStrategy.LLM)
class LLMSignalParser(BaseSignalParser): ...

@ExecutorRegistry.register(ExchangeType.MT5)
class MT5Executor(BaseExecutor):
    @classmethod
    def from_settings(cls, settings):
        # 每个执行器自包含构建逻辑
        ...
```

## 5. 统一状态 (AppState)

所有运行时状态集中在 `AgentState`，不再散落在 `RelayAgent` 实例变量中：

```python
@dataclass
class AgentState:
    # 生命周期
    status: AgentStatus
    running: bool
    started_at, last_message_at, last_trade_at: datetime

    # 统计
    total_messages, total_trades, successful_trades, failed_trades: int

    # 去重
    processed_message_ids: set[str]
    notified_sl_tp_tickets: set[str]

    # 上下文
    message_history: list[str]
    current_intent: Optional[str]

    # 任务
    tasks: list
```

辅助方法：`is_duplicate_id()`, `add_processed_id()`, `append_history()`, `is_duplicate_ticket()`, `add_sl_tp_ticket()`

## 6. Hook 生命周期

> **注意**：Hook 系统仅在 Pipeline 模式下生效（`agent.experimental_pipeline: true`）。
> 默认 Legacy 模式不包含 Hook。

```python
class HookPoint(Enum):
    BEFORE_PARSE = auto()      # 解析前，可修改消息（return None = 不修改，非否决）
    AFTER_PARSE = auto()       # 解析后，可修改信号（return None = 否决）
    BEFORE_EXECUTE = auto()    # 执行前，return None = 否决交易
    AFTER_EXECUTE = auto()     # 执行后，可后处理（返回值忽略）
    ON_ERROR = auto()          # 错误处理（return True = 抑制日志，无 handler 时返回 False）
```

## 7. Pipeline 管线

每条消息经过一组离散步骤，每个步骤独立可测试：

| 步骤 | 职责 |
|------|------|
| `PausedStep` | 暂停检查 |
| `DedupStep` | 消息去重 |
| `LogStep` | 记录到 state |
| `TimeWindowStep` | 时间窗口检查 |
| `ParseStep` | 调用 parser.parse()（含 BEFORE/AFTER_PARSE Hook） |
| `ValidityStep` | 检查 signal.is_valid |
| `AmountStep` | 金额验证（复用 TradingValidator） |
| `SelectExecutorStep` | 选择 real/mock 执行器 |
| `RateLimitStep` | 频率/去重限制 |
| `ExecuteStep` | 执行交易（含 BEFORE/AFTER_EXECUTE Hook） |
| `RecordStep` | 更新频率限制器 |
| `NotifyStep` | 发送通知 |

通过 `agent.experimental_pipeline: true`（配置项）开启，内部映射为 `RelayAgent._use_pipeline`。

## 8. 扩展开发

### 8.1 添加新消息源

```python
from src.collector.base import BaseCollector, Message, MessageSourceType

@CollectorRegistry.register(MessageSourceType.DISCORD)
class DiscordCollector(BaseCollector):
    @property
    def source_type(self): return MessageSourceType.DISCORD
    @property
    def source_name(self): return "Discord"
    async def start(self): ...
    async def poll_messages(self): return []
    def is_running(self): ...
```

### 8.2 添加新执行器

```python
from src.executor.base import BaseExecutor, OrderResult, ExchangeType

@ExecutorRegistry.register(ExchangeType.BINANCE)
class BinanceExecutor(BaseExecutor):
    @classmethod
    def from_settings(cls, settings):
        cfg = settings.executor.binance
        return cls(api_key=cfg.api_key, secret=cfg.secret)

    @property
    def exchange_type(self): return ExchangeType.BINANCE
    async def connect(self): ...
    async def execute_signal(self, signal): ...
```

### 8.3 添加新 Hook

```python
from src.plugins.hooks import HookRegistry, HookPoint

@HookRegistry.register(HookPoint.BEFORE_EXECUTE)
def check_risk_limits(signal, **kwargs):
    """执行前检查风险限制"""
    if signal.amount and signal.amount > 100:
        return None  # 否决交易
    return signal
```
