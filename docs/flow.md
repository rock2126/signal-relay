# 核心流程

## 1. 启动流程

```
main.py
    │
    ▼
load_settings()
    │
    ├── 加载 config.yaml
    ├── 替换环境变量（${VAR} / ${VAR:default}）
    └── 返回 Settings 对象
    │
    ▼
RelayAgent(settings)
    │
    ├── _init_collectors()     # 初始化消息源
    │   ├── TelegramCollector  (bot_token, chat_id, test_chat_id, user_ids)
    │   └── LarkCollector      (app_id, app_secret, chat_id, websocket 模式)
    │
    ├── _init_parser()         # 初始化解析器
    │   ├── LLMSignalParser    (strategy=llm，默认)
    │   │   └── fallback_parser=RuleSignalParser  (LLM 失败时降级)
    │   └── RuleSignalParser   (strategy=rule)
    │
    ├── _init_executor()       # 初始化执行器
    │   ├── MT5Executor        (default_exchange=mt5, from_settings 构建)
    │   │   └── 开仓前校验 SL/TP 方向 + stopsLevel 距离
    │   └── MockExecutor       (Lark / TG 测试群默认使用, from_settings 构建)
    │
    ├── _init_notifier()       # 初始化 Lark 通知器
    │   └── Webhook 或 Lark App API
    │
    └── TradeRateLimiter       # 每日 50 单上限
```

## 2. Agent 启动时序

```
agent.start()
    │
    ├── 启动所有 Collector
    │       collector.start()
    │       ├── Telegram: 启动后台线程轮询 (daemon thread)
    │       └── Lark: 建立 WebSocket 长连接 (lark-oapi SDK)
    │
    ├── 连接执行器
    │       executor.connect()
    │
    ├── 发送启动通知 → Lark Webhook
    │
    ├── 启动轮询任务 (asyncio.create_task)
    │       每个 collector 一个任务
    │       任务列表记录在 state.tasks
    │
    └── 启动 SL/TP 监控任务 (仅 MT5)
            asyncio.create_task(_sl_tp_monitor_loop())
            每 30 秒检查平仓历史
```

## 3. 消息处理流程

### 3.1 传统模式（默认）

```
_poll_loop(collector)
    │
    └── while state.running:
            messages = await collector.poll_messages()
            for msg in messages:
                await process_message(msg)
```

### 3.2 process_message 详细流程

```
Message (Telegram / Lark)
    │
    ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 1: 去重检查                                                  │
│   state.is_duplicate_id(msg_id)? → return                       │
│   state.add_processed_id(msg_id)                                 │
└─────────────────────────────────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 2: 状态检查                                                 │
│   if status == PAUSED: return                                   │
│   state.record_message()                                        │
└─────────────────────────────────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 3: 时间窗口                                                  │
│   time_checker.is_in_trading_window(msg.timestamp)              │
│   不在窗口 → return                                             │
└─────────────────────────────────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 4: 信号解析                                                  │
│   history = state.message_history[:10]                          │
│   signal = await parser.parse(msg, history=history)             │
│   state.append_history(f"{sender}: {content}")                  │
│   if not signal.is_valid: return                                │
└─────────────────────────────────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 5: 金额校验                                                  │
│   if signal.amount > max_amount_per_trade: return               │
└─────────────────────────────────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 6: 选择执行器（按消息源独立控制）                              │
│   trading_mode = telegram.trading_mode 或 lark.trading_mode      │
│   if trading_mode == "test": → mock executor                    │
│   if trading_mode == "live": → real MT5 executor                │
└─────────────────────────────────────────────────────────────────┘
└─────────────────────────────────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 7: 频率检查                                                  │
│   相同信号类型 + 内容 5 分钟内不重复                               │
└─────────────────────────────────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 8: 执行交易                                                  │
│   result = await executor.execute_signal(signal)                │
│   MT5: 开仓前校验 SL/TP 方向 + stopsLevel 距离                    │
│        动态检测 broker 成交模式 (FOK/IOC/RETURN)                  │
│   state.record_trade(result.success)                            │
└─────────────────────────────────────────────────────────────────┘
    │
    ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 9: 发送交易通知                                              │
│   成功 → 模拟交易 / MT5实盘 + 操作详情                           │
│   失败 → 错误信息（含 No positions to close 也通知）              │
│   来源: Lark → 发回 Lark 群; TG → 走 Webhook 到 Lark 通知群      │
└─────────────────────────────────────────────────────────────────┘
```

### 3.3 Pipeline 模式（实验性）

通过 `agent.experimental_pipeline: true`（配置项，内部映射为 `_use_pipeline`）开启，将上述流程替换为管线：

```
Message ──▶ Pipeline:
  Paused → Dedup → Log → TimeWindow → Parse → Validity → Amount
    → SelectExecutor → RateLimit → Execute → Record → Notify
```

每个步骤是独立的 `PipelineStep` 类，独立可测试。

**注意**：Pipeline 模式下 Hook 系统（BEFORE_PARSE/AFTER_PARSE/BEFORE_EXECUTE/AFTER_EXECUTE）才会生效；默认 Legacy 模式不包含 Hook。

## 4. 统一状态 (AppState)

所有运行时状态集中在 `state` 对象：

```
state (AgentState)
    │
    ├── 生命周期: status, running, started_at
    ├── 统计: total_messages, total_trades, successful_trades
    ├── 去重: processed_message_ids, notified_sl_tp_tickets
    ├── 上下文: message_history (max 10), current_intent
    └── 任务: tasks (asyncio.Task 列表)
```

辅助方法：
- `is_duplicate_id()` / `add_processed_id()` — 消息去重
- `is_duplicate_ticket()` / `add_sl_tp_ticket()` — SL/TP 去重
- `append_history()` — 滚动消息历史
- `start()` / `pause()` / `resume()` / `stop()` — 生命周期

## 5. Hook 生命周期

在关键节点提供扩展能力：

```
消息进入
    │
    ▼ BEFORE_PARSE   # 可修改消息内容
    ▼
解析器.parse()
    │
    ▼ AFTER_PARSE    # 可修改信号
    ▼
信号有效性检查
    │
    ▼ BEFORE_EXECUTE # return None = 否决交易
    ▼
executor.execute_signal()
    │
    ▼ AFTER_EXECUTE  # 执行后处理
    │
    ▼ ON_ERROR       # 异常处理
```

注册方式：
```python
from src.plugins.hooks import HookRegistry, HookPoint

@HookRegistry.register(HookPoint.BEFORE_EXECUTE)
def check_risk(signal, **kwargs):
    if signal.amount and signal.amount > 100:
        return None  # 否决
    return signal
```

## 6. Telegram 收集流程

```
Telegram Bot API (Long Polling)
    │
    ▼
独立后台线程 (_poll_loop_thread)
    │
    ├── 每 3 秒调用 getUpdates (timeout=3)
    ├── offset 递增避免重复消费
    ├── 过滤: chat_id in {正式群, 测试群}
    ├── 过滤: user_id in user_ids (如果配置)
    ├── 过滤: msg_ts >= 服务启动时间 (不处理历史)
    │
    ▼
Queue.put(Message)
    │
    ▼
async poll_messages() → Queue.get_nowait() → 返回消息列表
```

### 6.1 消息分类

| 消息来源 | chat_id | 执行器 | 通知标签 |
|----------|---------|--------|----------|
| 正式交易群/频道 | `TELEGRAM_CHAT_ID` | MT5Executor | 🔴 [MT5实盘] |
| 测试群 | `TELEGRAM_TEST_CHAT_ID` | MockExecutor (默认) | 🧪 [模拟交易] |
| 测试群 + `MT5_REAL_TRADING_FOR_TEST=true` | `TELEGRAM_TEST_CHAT_ID` | MT5Executor | 🔴 [MT5实盘] |
| Lark 群 | `LARK_CHAT_ID` | MockExecutor (默认) | 🧪 [模拟交易] |

## 7. SL/TP 监控流程

```
_sl_tp_monitor_loop (后台 asyncio 任务)
    │
    ├── 每 30 秒执行一次
    ├── last_check = 上次检查时间戳
    ├── now = 当前时间戳
    │
    ▼
get_closed_deals(from_time=last_check - 120, to_time=now)
    │
    ├── history_select(dt_from, dt_to)  # 加载历史数据
    ├── history_deals_get(from_ts, to_ts)  # 获取成交记录
    ├── 过滤: DEAL_ENTRY_OUT (平仓交易)
    ├── 过滤: DEAL_REASON_SL / DEAL_REASON_TP (止损/止盈触发)
    ├── 过滤: symbol 匹配配置品种 (XAUUSD / XAUUSD.m / XAUUSD#)
    │
    ▼
对每条 deal:
    ├── state.is_duplicate_ticket(ticket)? → 跳过
    ├── state.add_sl_tp_ticket(ticket)
    ├── 发送通知 → Lark Webhook
    │   格式: 📊 Relay 止损触发 / 止盈触发
    │         🔴 [MT5实盘]
    │         📋 操作: close_long/close_short
    │         📉 品种: XAUUSD
    │         🔢 手数 / 💰 平仓价 / 📈 盈亏
    │
    ▼
去重集合限制: 最多 500 条，超限时保留最新 250 条
```

## 8. 通知流程

### 8.1 交易结果通知

```
executor.execute_signal(signal)
    │
    ├── 成功 → _send_trade_notification(success=True)
    │           格式: ⏰ 时间 / ✅ 状态 / 📋 操作 / 📉 品种
    │                 🔴 [MT5实盘] 或 🧪 [模拟交易]
    │                 🔢 数量 / 💬 原文 / 💰 价格 / 🛑 止损 / 🎯 止盈
    │
    └── 失败 → _send_trade_notification(success=False, error=...)
                格式: ⏰ 时间 / ❌ 状态 / 📋 操作 / ⚠️ 错误
                注: "No positions to close" 也发通知
```

### 8.2 启动通知

```
🚀 Relay 启动报告
📊 MT5 状态: 已连接 (服务器名) / 未连接
📱 Telegram: 已启用 / 未启用
🧠 解析策略: llm / rule
⏱️ 交易时段: 12:00, 16:00, 20:00
✅ 系统就绪，开始监听信号
```

### 8.3 送达路径

| 消息来源 | 通知方式 |
|----------|----------|
| TG (正式群/测试群) | 全局 Lark Webhook (`LARK_WEBHOOK_URL`) |
| Lark 群 | 使用消息源自身 App 发回当前群
