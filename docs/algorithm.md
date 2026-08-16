# 算法逻辑

> 信号解析（第 1 节）运行在 Cloudflare Gateway（与本仓库 `src/analyzer/`
> 同一份源码，vendor 同步）；MT5 执行与监控（第 2 节起）运行在 Worker。


## 1. 信号解析

### 1.1 解析策略

| 策略 | 算法 | 特点 |
|------|------|------|
| LLM (默认) | 意图识别 + 正则提取参数 | 支持自然语言、历史上下文 |
| Rule | 正则匹配 | 快速、免费、确定性强 |

当前采用 **LLM 优先 + Rule 降级** 策略：

```
LLMSignalParser.parse(message, history)
    │
    ├── 调用 LLM 意图识别
    │       ├── 成功 → 返回信号 (action + confidence)
    │       └── 失败 (网络/API 错误) → ▼
    │
    └── if fallback_parser (RuleSignalParser):
            return await fallback_parser.parse(message, ...)
        else:
            return Signal(NONE)
```

### 1.2 可识别的意图类型

| LLM action | SignalType | 说明 | 示例 |
|-----------|-----------|------|------|
| open_long | OPEN_LONG | 开多仓 | 现在多、买入、做多 |
| open_short | OPEN_SHORT | 开空仓 | 现在空、卖出、做空 |
| close_long | CLOSE_LONG | 平多仓 | 关多 4750-4745（带区间） |
| close_short | CLOSE_SHORT | 平空仓 | 关空 185-180（带区间） |
| close_all | CLOSE_ALL | 全部平仓 | 全部平仓、一键平仓、现在平仓 |
| set_stop_loss | SET_STOP_LOSS | 设/改止损 | 止损4766、SL 4652、设一个4769的止损 |
| set_take_profit | SET_TAKE_PROFIT | 设/改止盈 | 止盈4769、TP 4700、止盈调到X |
| none | NONE | 非交易指令 | 讨论、复盘、闲聊 |

### 1.3 历史上下文

Agent 维护滚动消息缓冲区（`_message_history`，最多 10 条），每次解析时传入 LLM：

```
最近消息历史：
[1] 张三: 现在多 黄金 4500
[2] 李四: 止损调到 4480

当前消息: "止损调到 4766"
```

| 场景 | 历史 | 当前消息 | 识别结果 |
|------|------|---------|---------|
| 修改止损 | `张三: 现在多 黄金` | `止损调到 2000` | `set_stop_loss` |
| 加仓 | `张三: 开多 比特币 95000` | `加仓` | `open_long` |
| 设止盈 | `张三: 开空 原油 72` | `止盈放 68` | `set_take_profit` |
| 讨论 | `张三: 现在多 黄金` | `今天行情怎么样` | `none` |

### 1.4 参数提取（正则层）

LLM 判断意图后，用正则从原文提取价格参数（不依赖 LLM）：

| 参数 | 正则模式 | 示例 |
|------|---------|------|
| 止损 | `止损(?:价\|调到\|改为\|到\|放)?\s*(\d+)` | 止损4766 → 4766 |
| 止损 | `sl\s*(\d+)` | SL 4652 → 4652 |
| 止损 | `设(?:置\|放\|一个)?\s*(\d+)\s*的止损` | 设一个4769的止损 → 4769 |
| 止盈 | `止盈(?:价\|调到\|改为\|到)?\s*(\d+)` | 止盈4769 → 4769 |
| 止盈 | `tp\s*(\d+)` | TP 4700 → 4700 |
| 入场价 | `现在多\|做多\|开多\|买入.*?(\d+)` | 现在多 4768 → 4768 |
| 价格区间 | `(\d+)\s*[-~]\s*(\d+)` | 关仓 4500-4505 → 4500, 4505 |

## 2. MT5 交易执行

### 2.1 开仓流程

```
execute_signal(signal)
    │
    ▼
获取品种信息 (symbol_info)
    │
    ▼
获取当前价格 (tick.ask / tick.bid)
    │
    ▼
检测 broker 成交模式 (_get_filling_mode)
    └── FOK → IOC → RETURN (按 broker 支持情况选择)
    │
    ▼
校验 SL/TP (_validate_sl_tp)
    ├── 方向校验: 做多 SL 必须 < 现价，做空 SL 必须 > 现价
    ├── 距离校验: SL/TP 距现价 >= stopsLevel * point
    └── 不满足距离时自动移除 SL/TP (warn 日志，不崩溃)
    │
    ▼
构建订单请求
    ├── sl=0.0 / tp=0.0 (不设时传 float 0)
    ├── deviation=20
    ├── magic=234000
    └── type_filling=动态检测
    │
    ▼
发送订单 (mt5.order_send)
    │
    ├── result is None:
    │   ├── 错误消息含 "Invalid sl/tp" → 直接返回 (不重连)
    │   └── 其他 (连接问题) → 重连后刷新价格重试
    │
    ├── retcode != DONE → 返回失败 + comment
    │
    └── retcode == DONE → 返回成功 + order_id
```

### 2.2 平仓流程

```
_close_positions(signal)
    │
    ├── positions_get(symbol=XAUUSD)
    ├── 根据信号类型过滤:
    │   ├── CLOSE_LONG → 只平 BUY 方向
    │   ├── CLOSE_SHORT → 只平 SELL 方向
    │   └── CLOSE_ALL → 平所有方向
    │
    └── 逐笔平仓 (order_send)
        ├── result is None → 跳过
        └── retcode == DONE → 计数 +1
```

### 2.3 修改止损止盈

```
_modify_position(sl=None, tp=None)
    │
    ├── positions_get(symbol=XAUUSD)
    └── 逐笔修改:
        ├── sl=None → 保持原止损值
        ├── tp=None → 保持原止盈值
        └── 发送 TRADE_ACTION_SLTP 请求
```

### 2.4 错误处理策略

| 错误类型 | 错误消息示例 | 处理 |
|----------|-------------|------|
| 参数错误 | `Invalid "sl" argument` | 直接返回失败，不重连 |
| 连接问题 | 网络超时 | 重连后刷新价格重试一次 |
| 服务器拒绝 | retcode 10013 (Invalid price) | 返回失败 + comment |
| 无持仓 | No positions to close | 返回失败，仍发通知 |

## 3. SL/TP 监控算法

### 3.1 平仓历史查询

```
get_closed_deals(from_time, to_time)
    │
    ├── time_window = [from_time - 120, to_time]  # 向前扩展 120s 防漏单
    ├── history_select(dt_from, dt_to)  # 加载历史数据
    ├── history_deals_get(from_ts, to_ts)  # 获取成交记录
    │
    └── 对每条 deal 过滤:
        ├── entry == DEAL_ENTRY_OUT (必须是平仓交易)
        ├── reason == DEAL_REASON_SL 或 DEAL_REASON_TP
        ├── symbol 匹配配置品种 (XAUUSD / XAUUSD.m / XAUUSD#)
        │
        └── 返回:
            ticket, symbol, direction, volume, price, profit, reason, time
```

### 3.2 平仓方向判断

对于 `DEAL_ENTRY_OUT`（平仓成交）：

| deal.type | 含义 | 平仓方向 |
|-----------|------|---------|
| DEAL_TYPE_SELL | 卖出 | 平多仓 → `close_long` |
| DEAL_TYPE_BUY | 买入 | 平空仓 → `close_short` |

### 3.3 品种匹配

```
_deal_symbol_matches_config(deal_symbol)
    ├── 直接匹配: deal_symbol == config_symbol
    └── 后缀匹配: XAUUSD == XAUUSD.m == XAUUSD# (去掉 . 和 # 后比较)
```

### 3.4 去重策略

```
_notified_sl_tp_tickets: Set[str]  (已通知的 deal ticket)
    │
    ├── 新 deal → ticket in set? → 已通知: 跳过
    │                            → 未通知: 发送通知 + 加入集合
    │
    └── 集合超限 (500 条) → 保留最新 250 条
```

## 4. 交易频率限制

### 4.1 每日上限

```
max_trades_per_day: 50
    │
    ├── _trade_timestamps: 当日成功交易的时间戳列表
    ├── 新交易 → 清理过期 (非今天的)
    ├── 数量 >= 上限 → 拒绝
    └── 数量 < 上限 → 记录时间戳
```

### 4.2 去重检查

```
is_duplicate_signal(signal_type, raw_message, now)
    │
    ├── 相同信号检查:
    │   signal_key = "{type}:{content[:30]}"
    │   if signal_key == last_signal_key and now - last_time < 300s:
    │       → 重复，拒绝
    │
    └── 不同信号 → 允许执行
```

## 5. 时间窗口算法

```
if not strict_mode:
    return (True, "禁用时间窗口检查")

hour = datetime.hour
for trading_hour in trading_hours:
    if trading_hour <= hour < trading_hour + window_duration:
        return (True, f"在交易时段 {trading_hour}:00-{trading_hour+1}:00")

return (False, f"不在交易时段")
```

当前配置: `trading_hours = [12, 16, 20]`, `window_duration = 1`，即 12:00-13:00、16:00-17:00、20:00-21:00 为交易时段。

## 6. 金额验证

```
if amount is None:
    return (True, "信号未指定金额")

if amount > max_amount_per_trade:
    return (False, f"金额{amount}超过上限{max_amount_per_trade}")

return (True, "OK")
```

下单金额优先级：信号指定 > 配置默认 > 系统默认 (0.05 for MT5)

## 7. Hook 生命周期算法

> **注意**：Hook 系统仅在 Pipeline 模式（`agent.experimental_pipeline: true`）下生效。
> 默认 Legacy 模式不包含 Hook。

### 7.1 Hook 执行顺序

```
消息进入 → BEFORE_PARSE → 解析 → AFTER_PARSE → 有效性检查
    → BEFORE_EXECUTE → 执行 → AFTER_EXECUTE
    → (异常时) ON_ERROR
```

### 7.2 Hook 行为

| Hook 点 | 输入 | 输出 | 特殊行为 |
|---------|------|------|---------|
| BEFORE_PARSE | message_content, history | 修改后的 message | 返回 None = 不修改原消息（非否决）；无 handler 时返回原消息 |
| AFTER_PARSE | signal, message | signal / None | return None = 否决信号 |
| BEFORE_EXECUTE | signal | signal / None | return None = 否决交易 |
| AFTER_EXECUTE | signal, result | 无 | 可用于后处理（如额外通知），返回值忽略 |
| ON_ERROR | phase, exception | bool | return True = 抑制错误日志；无 handler 时返回 False。**必须显式返回 True/False** |

> **Pipeline vs Legacy 行为差异**：Pipeline 模式下 PausedStep 在 DedupStep 之前（暂停时不登记 message_id），Legacy 模式先去重再判断 PAUSED（暂停时仍登记 message_id）。功能等价，仅去重集合写入时机不同。

### 7.3 Hook 注册

```python
from src.plugins.hooks import HookRegistry, HookPoint

@HookRegistry.register(HookPoint.BEFORE_EXECUTE)
def check_risk(signal, **kwargs):
    if signal.amount and signal.amount > 100:
        return None  # 否决交易
    return signal
```

## 8. Pipeline 管线算法（实验性）

### 8.1 管线步骤

```
Message ──▶ PipelineContext
    │
    ├── PausedStep:       state.status == PAUSED → ctx.aborted
    ├── DedupStep:        state.is_duplicate_id()? → ctx.aborted
    ├── LogStep:          state.record_message()
    ├── TimeWindowStep:   不在交易时段 → ctx.aborted
    ├── ParseStep:        BEFORE_PARSE → parser.parse() → AFTER_PARSE → ctx.signal
    ├── ValidityStep:     !signal.is_valid → ctx.aborted
    ├── AmountStep:       validator.validate_amount() → 不通过 → ctx.aborted
    ├── SelectExecutorStep: 选择 real/mock → ctx.executor
    ├── RateLimitStep:    rate_limiter.is_duplicate_signal() → 重复 → ctx.aborted
    ├── ExecuteStep:      BEFORE_EXECUTE → executor.execute_signal() → AFTER_EXECUTE → ctx.result
    ├── RecordStep:       rate_limiter.record_trade()
    └── NotifyStep:       发送交易通知
```

### 8.2 管线特性

- 每个步骤是独立的 `PipelineStep` 类，独立可测试
- 步骤间通过 `PipelineContext` 传递数据
- 任何步骤设置 `ctx.aborted = True` 即终止管线
- 通过 `agent.experimental_pipeline: true`（配置项）开启
- **Hook 系统仅在此模式下生效**
