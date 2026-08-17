# 核心流程

## 1. Worker 启动流程

```text
main.py --config configs/config.worker.yaml
    │
    ▼
load_settings()
    ├── 加载 config.worker.yaml
    ├── 自动加载 configs/.env.worker（同名 env 文件）
    ├── 替换环境变量（${VAR} / ${VAR:default}）
    └── mode 校验（仅 worker；gateway 已迁移 cloudflare-gateway/）
    │
    ▼
RelayAgent(settings)
    ├── _init_parser()         # 本地 chat 测试用（信号解析在 CF Gateway 完成）
    ├── _init_executor()       # 按 executor.mt5 选通道:
    │       manager_api → ManagerAPIExecutor（HTTP 直连 MT5 服务器，无终端）
    │       docker_bridge → SiliconMT5Executor
    │       ea_bridge   → MT5EAExecutor（共享文件协议）
    │       gui_mode    → MT5GUIExecutor
    │       其他         → MT5Executor（Windows 原生 API）
    ├── GateEngine / SessionOps / AgentMonitor / 学习层 / 通知器
    └── GatewayClient          # 连接 CF Gateway
            gateway_url（wss://，仅 WebSocket 传输）
            last_seq 从 configs/.worker_gateway_state_<id>.json 恢复
    │
    ▼
agent.start()
    ├── executor.connect()
    ├── SL/TP 监控任务（30s 轮询平仓历史）
    ├── executor 健康重连任务（60s）
    └── gateway_client.start() → "Gateway WebSocket connected"
```

## 2. 信号接收与执行（_execute_from_gateway_signal）

```text
CF Gateway 推送 entry {seq, ts, signal}
    │
    ▼
GatewayClient
    ├── trace_id 去重（LRU 500）
    ├── 陈旧检查：signal.ts 距今 > 90s → 只推进 last_seq，不执行（防重启重放）
    └── on_signal(signal_dict)
    │
    ▼
_execute_from_gateway_signal（Worker 侧完整安全管线）
    ├── Step 1: source_rules 门禁
    │       新源自动注册（默认 live；worker.default_source_status 可改 test）并持久化
    │       disabled → 丢弃；live → 真实执行器
    ├── Step 2: signal_dict → TradingSignal 重建（含 entry_low/high 区间）
    ├── Step 3: 无效信号（is_valid=false）只进看板日志，不执行
    ├── Step 4: 金额校验（max_amount_per_trade）
    ├── Step 5: 风控门控 GateEngine
    │       取消拦截 / 开仓门禁（冲突策略、SL/TP 守卫、价格区间→挂单）
    │       修改类信号经 Session 路由到目标持仓
    ├── Step 6: 频率限制（每日上限 + 相同信号 5 分钟去重）
    ├── Step 7: executor.execute_signal()
    ├── Step 8: Session 注册（message_id ↔ 持仓/挂单绑定）
    ├── Step 9: 通知（Lark webhook，区分 🧪 test / 🔴 live）
    └── Step 10: last_seq 持久化（执行完成后才落盘，崩溃不丢信号）
```

## 3. 消息解析（发生在 CF Gateway）

解析逻辑与本仓库 `src/analyzer/` 同一份源码（cloudflare-gateway 通过
`sync_vendor.sh` 同步）：LLM 意图识别（Workers AI）+ 正则提参，失败降级纯规则。
详见 [算法逻辑](algorithm.md) 与 [cloudflare-gateway/README.md](../cloudflare-gateway/README.md)。

Worker 本地的 Chat 测试接口（`POST /admin/api/chat/test`）走同一 parser，
便于离线调试规则；页面版 Chat 在 Gateway 管理后台。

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

## 6. 消息接入（发生在 CF Gateway）

Telegram（官方 setWebhook 推送）与飞书（事件订阅，支持 text/post 富文本、
AES-256-CBC 解密、签名校验）的接入均由 cloudflare-gateway 承接，
含群/人白名单过滤与事件去重。Worker 不再暴露任何 /webhook 端点。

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

| 事件 | 通知方式 |
|------|----------|
| 交易执行 / SL/TP 触发 / 熔断告警 | Worker → Lark Webhook（`LARK_WEBHOOK_URL`，飞书群自定义机器人） |
