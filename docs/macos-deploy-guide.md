# macOS 安装部署与使用手册

> **EA Bridge v4 方案：** 通过 MQL5 EA + 共享文件协议，在 macOS 原生 MT5
> 客户端上实现完整交易跟单。无需 Docker、Colima、HTTP。
> 协议细节与支持的命令见 [mql5/README.md](../mql5/README.md)。

## 环境要求

| 组件 | 说明 |
| ---- | ---- |
| Python ≥ 3.11 | relay 运行环境 |
| MetaTrader 5（macOS 版） | 从 [MetaQuotes 官网](https://download.mql5.com/cdn/web/6/mt5macsetup.dmg) 下载 |

---

## 架构概览

```text
┌──────────────────────────────────────────────────────────┐
│              relay Worker (Python, FastAPI)              │
│                                                          │
│  CF Gateway (WS) → 信号 → MT5EAExecutor                  │
│           ↓ 原子写 relay_cmd.json（tmp → rename）        │
│           ↑ 轮询读 relay_result.json / relay_hb.json     │
│           ↑ 按偏移量读 relay_evt.jsonl                   │
└──────────────────────────────────────────────────────────┘
                    ↕ 共享文件目录 (MQL5/Files)
┌──────────────────────────────────────────────────────────┐
│            MT5 macOS 客户端（用户手动开）                │
│                                                          │
│  MQL5 RelayBridge EA                                     │
│  ├── OnTimer() 每 200ms 轮询 relay_cmd.json              │
│  ├── 读取 → 执行 → 写 relay_result.json → 删 cmd 文件    │
│  ├── 每 5s 覆盖写 relay_hb.json（心跳 + 持仓快照）       │
│  └── OnTrade() 追加 relay_evt.jsonl（平仓事件）          │
└──────────────────────────────────────────────────────────┘
```

**4 个共享文件（位于 `MQL5/Files/`）：**

| 文件 | 写入方 | 说明 |
| ---- | ------ | ---- |
| `relay_cmd.json` | relay | 待执行命令（原子写） |
| `relay_result.json` | EA | 命令执行结果 |
| `relay_hb.json` | EA | 每 5s 覆盖写：账户/持仓/Tick 快照 |
| `relay_evt.jsonl` | EA | 追加写：平仓事件 |

---

## 1. 安装

```bash
cd /path/to/signal-relay
uv sync
```

---

## 2. 配置

Worker 通过 WebSocket 连接 Cloudflare Gateway 接收信号。**Telegram/飞书
等消息源凭证配置在 Gateway 侧**（wrangler vars/secrets，见
[cloudflare-gateway/README.md](../cloudflare-gateway/README.md)），Worker 侧不需要。

### 2.1 `configs/.env.worker` — 凭证

```bash
cp .env.example configs/.env.worker
```

```bash
# 必填 —— Gateway 连接
GATEWAY_URL=wss://gw.relaysignal.dev
WORKER_API_KEY=服务商发放的api_key
WORKER_ID=客户标识

# 可选
LARK_WEBHOOK_URL=   # 飞书群自定义机器人，交易通知
INITIAL_BALANCE=0   # 看板净值率基准，0 = 不显示
```

EA Bridge 通道**不需要** MT5 账号环境变量（登录状态由本机 MT5 终端维持）。

### 2.2 `configs/config.worker.yaml`

```yaml
executor:
  default_exchange: mt5
  mt5:
    enabled: true
    ea_bridge: true           # macOS EA Bridge 模式
    ea_bridge_dir: ""         # 留空自动检测
    symbol: XAUUSD
    default_amount: 0.02
    magic: 234000             # 必须与 EA 参数一致
```

---

## 3. 安装 MT5 EA

### 3.1 复制文件

```bash
EA_DIR="/path/to/signal-relay/mql5"
MT5_EXPERTS="$HOME/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c/Program Files/MetaTrader 5/MQL5/Experts"

mkdir -p "$MT5_EXPERTS"
cp "$EA_DIR/RelayBridge.mq5" "$MT5_EXPERTS/"
cp "$EA_DIR/json_helper.mqh" "$MT5_EXPERTS/"
```

### 3.2 编译 EA

1. 打开 MT5 → **MetaEditor**（Cmd+Shift+M）
2. 导航器 → `Experts` → `RelayBridge.mq5` → 双击打开
3. 按 **F7** 编译
4. 确认 `0 errors, 0 warnings`

### 3.3 附加到图表

1. 打开 XAUUSD 图表
2. 导航器 → **智能交易系统** → `RelayBridge` → 拖到图表
3. EA 参数确认：

| 参数 | 默认值 | 说明 |
| ---- | ------ | ---- |
| TimerMs | 200 | 命令轮询间隔 |
| HeartbeatS | 5 | 心跳间隔 |
| Magic | 234000 | 与 config.worker.yaml 一致 |

4. 图表右上角 **笑脸** = 运行正常

---

## 4. 启动 relay

```bash
cd /path/to/signal-relay
python main.py --config configs/config.worker.yaml
```

启动成功日志：

```text
INFO - Executor: MT5 (macOS EA Bridge)
INFO - MT5 EA: poll loop started
INFO - Uvicorn running on http://0.0.0.0:8080
```

---

## 5. 管理后台

Worker 是无头模式：管理 UI（dashboard / 源管理 / Chat 测试 / 规则管理）
统一在 **Cloudflare Gateway 管理后台**（`gw.relaysignal.dev`，Worker 经
WS 遥测帧每 30s 上报状态）。

本机只暴露 `/admin/api/*` JSON 接口（本机 127.0.0.1 访问免鉴权；远程
访问需要密码，首次启动生成于 `configs/admin_initial_password.txt`）。
可用 Chat 测试接口下一笔测试单验证执行通道：

```bash
curl -X POST http://localhost:8080/admin/api/chat/test \
  -H "Content-Type: application/json" \
  -d '{"message": "现在多"}'
```

---

## 6. 验证连接

```bash
# 健康检查
curl http://localhost:8080/health
# → {"status":"healthy","agent_initialized":true}

# 检查 EA 心跳文件
cat "$HOME/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c/Program Files/MetaTrader 5/MQL5/Files/relay_hb.json"
```

relay 日志出现 `MT5 EA: connected (heartbeat fresh)` = 连接成功。

---

## 7. 运维

```bash
# 停止
Ctrl+C 或 pkill -f "python main.py"

# 查看日志
tail -f logs/relay.log

# 检查 EA 状态
ls "$HOME/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c/Program Files/MetaTrader 5/MQL5/Experts/"
```

---

## 8. 故障排查

| 现象 | 原因 | 解决 |
| ---- | ---- | ---- |
| `Executor not connected` | EA 未附加或未在运行 | 确认 EA 编译、附加到图表，图表右上角笑脸 |
| Gateway 后台显示"MT5 未连接" | EA 心跳文件未更新 | 确认 EA 在运行，检查 `relay_hb.json` 时间戳 |
| 收不到信号 | Gateway WS 未连上 | 检查日志中 WS 连接状态与 `GATEWAY_URL` / `WORKER_API_KEY` |
| `401 Unauthorized` | 远程访问未认证 | 本机访问免鉴权；远程见 `configs/admin_initial_password.txt` |
| EA 图标不是笑脸 | EA 运行出错 | 按 Ctrl+E 查看 Experts 面板 |
| `magic` 不匹配 | 配置与 EA 参数不一致 | 两边使用相同值（默认 234000） |
| 找不到数据目录 | Wine 路径不同 | `find ~/Library -name "drive_c" -type d` |
