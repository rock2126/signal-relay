# 架构设计

## 1. 系统架构

### 1.1 Gateway（Cloudflare）/ Worker（本仓库）分工

```text
┌─────────────────────────────────────────────────────────────────┐
│        Cloudflare Gateway（cloudflare-gateway/ 子项目）           │
│                                                                 │
│  Telegram Webhook ─┐                                            │
│  飞书事件订阅 ──────┼─▶ 入口 Worker（FastAPI/Python Workers）     │
│                    │      验签/解密/白名单过滤                    │
│                    ▼                                            │
│         GatewayBroadcasterDO（Durable Object，单实例）           │
│         ├─ Workers AI 解析（LLM 意图 + 正则提参，vendor 同源码）  │
│         ├─ SQLite：seq/信号 backlog/源管理/规则/Prompt/注册表    │
│         └─ WebSocket 直推（hibernation，唯一传输）               │
│                                                                 │
│         React 管理后台（Workers assets，同域根路径）              │
└──────────────────────────┬──────────────────────────────────────┘
                           │ wss://gw.relaysignal.dev（last_seq 补发）
                           ▼
┌─────────────────────────────────────────────────────────────────┐
│                  Relay Worker（本仓库，mode: worker）             │
│                                                                 │
│  GatewayClient（WS 传输、断线重连、trace_id 去重、               │
│                 陈旧回放跳过、last_seq 持久化）                   │
│                           ▼                                     │
│  _execute_from_gateway_signal：Worker 侧完整安全管线             │
│    source_rules 门禁（新源默认 live，可配 test）→ 金额校验 → 风控门控        │
│    → 频率限制 → 执行 → Session 注册 → 通知                       │
│                           ▼                                     │
│  执行器（三通道）: ManagerAPIExecutor（HTTP，无终端）             │
│                   MT5EAExecutor（EA 文件协议）                   │
│                   MT5Executor（Windows 原生 API）                │
│                                                                 │
│  后台任务：SL/TP 监控、pending 同步、孤儿清理、健康重连           │
│  本地接口：/health + /admin/api/*（本机免密 + Magic Link；        │
│            管理 UI 在 Cloudflare Gateway）                       │
└─────────────────────────────────────────────────────────────────┘
```

> VM 版 Gateway（收集器轮询 + 进程内广播）已退役移除；`src/collector/`
> 仍保留（analyzer 依赖其 Message 类型，Worker 的 chat 测试用 parser）。

### 1.2 信号数据流

```text
喊单消息 ──▶ CF Gateway（解析一次）──▶ broadcast(signal_dict)
    seq 持久化 ──▶ WS 直推在线 Worker（毫秒级）
                        │
Worker: 去重(trace_id) → 陈旧检查(>90s 跳过) → source_rules 门禁
    → 金额校验 → 风控门控(gate) → 频率限制 → executor.execute_signal
    → Session 注册 → 通知（Lark webhook）
                        │
              SL/TP 监控（30s 轮询平仓历史）→ 触发通知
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

```text
signal-relay/
├── main.py                         # FastAPI 入口（worker 模式）
├── cloudflare-gateway/             # Gateway 子项目（见其 README）
│   ├── src/                        # 入口 Worker + Broadcaster DO + 解析 vendor
│   └── admin-ui/                   # React + TypeScript 管理后台
├── configs/
│   └── config.worker.yaml          # Worker 配置（+ configs/.env.worker 凭证）
├── src/
│   ├── agent/
│   │   ├── core.py                 # Agent 核心（装配、信号执行管线、生命周期）
│   │   ├── gate.py                 # 风控门控引擎（开仓/取消/修改路由/对冲）
│   │   ├── guard.py                # 交易验证 + 频率限制
│   │   ├── monitor.py              # SL/TP 监控、pending 同步、孤儿清理
│   │   ├── session.py / session_ops.py  # TradeSession 注册与生命周期
│   │   ├── breakeven.py            # 保本损关键词检测
│   │   ├── notifications.py        # 通知（启动/交易/熔断/平仓/挂单成交）
│   │   ├── learning.py             # 学习记忆 + 熔断（种子保护）
│   │   ├── pipeline.py             # 实验性管线（Hook 仅此模式生效）
│   │   └── state.py                # AgentState（生命周期/统计/去重）
│   ├── worker/
│   │   └── gateway_client.py       # Gateway 客户端（WS、补发、去重）
│   ├── analyzer/                   # 解析层（CF Gateway vendor 的同一份源码）
│   ├── collector/                  # 消息源类型定义（analyzer 依赖）
│   ├── executor/
│   │   ├── _base_mt5.py            # MT5 共用交易逻辑基类
│   │   ├── mt5.py                  # Windows 原生 API
│   │   ├── mt5_ea.py               # EA Bridge（文件协议）
│   │   ├── manager_api.py          # Manager API（HTTP，无终端）
│   │   └── mock.py                 # Mock（test 模式）
│   ├── web/                        # Worker 本地 admin API（auth/shared_routes/worker_api）
│   ├── config/settings.py          # 配置 + 环境变量替换
│   └── notify/lark_notify.py       # Lark 通知
└── docs/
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
