# 学习层熔断 + 种子保护

## 核心原则

**系统永远在线，只熔断错误的学习知识。**

- **种子 baseline** = 人工审核的底线能力，永久保留，不可被自主学习覆盖
- **学习层** = 自主积累的经验，错误模式熔断，正确模式继续
- **熔断不暂停 Agent** — 仅停止注入失败模式的学习上下文，LLM 退回种子 baseline 继续交易

## 架构图

```
                    正常流程
  ┌──────────────────────────────────────────────────┐
  │                                                  │
  │  消息 → 解析(LLM + 种子baseline + 学习上下文) → 执行 → 记录  │
  │                                    │              │
  │                                    ▼              │
  │                           ┌────────────────┐     │
  │                           │ record_learning │     │
  │                           │  _outcome()     │     │
  │                           └───────┬────────┘     │
  │                                   │               │
  │                    ┌──────────────┴──────────────┤│
  │                    │                             ││
  │              ✅ 成功                      ❌ 失败  │
  │           on_success()               on_failure()  │
  │         重置计数，解冻                streak += 1    │
  │                                       streak < 2    │
  │                                        继续学习 ✅   │
  │                                       streak >= 2   │
  │                                        熔断该模式 🔒 │
  │                                        通知用户 📢   │
  │                                                     │
  └──────────────────────────────────────────────────┘


                    熔断后的学习上下文注入
  ┌─────────────────────────────────────────────────────────┐
  │                                                         │
  │  build_learning_context()                                │
  │                                                         │
  │  ✅ 种子经验（人工 baseline）  → 始终注入，永不删除        │
  │  ✅ 成功模式（自主积累）      → 始终注入，记住正确知识     │
  │  ❌ 已熔断的失败模式        → 跳过，不再注入 LLM         │
  │  ⚠️ 未熔断的失败模式        → 正常注入，提醒避免误判      │
  │                                                         │
  └─────────────────────────────────────────────────────────┘


                    熔断 vs 不熔断 对比
  ┌─────────────────────────────────────────────────────────────┐
  │                                                             │
  │  之前（系统级熔断）：                                         │
  │    连续失败 5 次 → state.pause() → 系统停止 → 需人工 resume   │
  │                                                             │
  │  现在（学习层熔断）：                                         │
  │    同模式失败 2 次 → 仅该学习模式不注入 → 系统继续运行 ✅       │
  │    成功后自动解冻 → 恢复正常学习                               │
  │                                                             │
  └─────────────────────────────────────────────────────────────┘
```

## 核心组件

### 1. LearningCircuitBreaker

**位置**：`src/agent/learning.py`

按 `(action, error_pattern)` 组合进行细粒度熔断。

| 方法 | 说明 |
|------|------|
| `on_success(action, error_pattern)` | 交易成功，重置该模式失败计数并解冻 |
| `on_failure(action, error_reason)` | 交易失败，连续 2 次同模式返回告警列表 |
| `is_frozen(action, error_pattern)` | 查询某模式是否已熔断 |

**key 规则**：`f"{action}:{error_reason[:50]}"` — 相同动作 + 相同错误原因才视为同模式。

### 2. TradeMemoryStore 集成

`learning_cb` 作为 TradeMemoryStore 的属性存在：

```python
self.learning_cb = LearningCircuitBreaker(max_consecutive=max_consecutive_failures)
```

`build_learning_context()` 自动跳过已熔断的失败模式：

```python
for f in failures:
    if not self.learning_cb.is_frozen(f.predicted_action, f.execution_error):
        # 注入失败模式到 LLM
```

`record_learning_outcome()` 交易完成后调用：

```python
alerts = store.record_learning_outcome(
    action='open_long',
    success=False,
    error_reason='MT5 not connected',
)
if alerts:
    # 发送学习熔断通知
```

### 3. 种子保护

种子记录 `record_id` 以 `seed_` 为前缀，在 `trim_file()` 时永久保留：

```python
seed_records = [r for r in records if r.record_id.startswith("seed_")]
normal_records = [r for r in records if not r.record_id.startswith("seed_")]
to_keep = seed_records + normal_records[:self.max_records]
```

**种子不可被自主学习覆盖**。有错误时人工修改 `learning_seeds.json`。

## 配置

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `learning.max_consecutive_failures` | `2` | 学习模式连续失败 N 次即熔断该模式 |
| `learning.memory_file` | `~/.relay/trade_memory.jsonl` | 学习记录存储路径 |
| `learning.max_records` | `500` | 最大记录数（种子不计入） |

环境变量：`LEARNING_MAX_CONSECUTIVE_FAILURES`

## 工作流程

### 场景 1：正常学习

```
用户: "现在多"
→ LLM 解析为 open_long
→ Mock 执行成功
→ record_learning_outcome(open_long, True)
→ on_success() 重置计数
→ 下次学习上下文注入："现在多" → open_long ✅
```

### 场景 2：学习熔断

```
用户: "现在多" → 失败 (error A)
→ streak = 1，继续

用户: "现在多" → 失败 (error A)
→ streak = 2 >= 2，熔断 "open_long:error A"
→ 通知：🧠 学习模式已熔断，系统继续运行

用户: "现在多"
→ LLM 解析正常（种子 baseline 兜底）
→ 执行正常
→ 但学习上下文不再注入该失败模式
```

### 场景 3：自动解冻

```
熔断后，某次 open_long 成功
→ on_success('open_long')
→ 解冻该 action 所有模式
→ 恢复正常学习
```

## 代码变更清单

| 文件 | 变更 |
|------|------|
| `src/agent/learning.py` | 新增 `LearningCircuitBreaker`，修改 `build_learning_context` 过滤已熔断模式，`trim_file` 保护种子，新增 `record_learning_outcome` |
| `src/agent/pipeline.py` | `CircuitBreakerStep` → `LearningCircuitBreakerStep`（不 abort，只通知） |
| `src/agent/core.py` | 删除旧 `CircuitBreaker`，Legacy 路径改用 `record_learning_outcome` |
| `src/config/settings.py` | 删除 `TradingConfig.max_consecutive_failures`，新增 `LearningConfig.max_consecutive_failures=2` |
| `configs/config.yaml` | learning 新增 `max_consecutive_failures: 2` |
| `.env.example` | 新增 `LEARNING_MAX_CONSECUTIVE_FAILURES=2` |
