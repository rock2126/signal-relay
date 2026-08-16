# macOS 安装部署与使用手册

> **EA Bridge v4 方案：** 通过 MQL5 EA + 共享文件协议，在 macOS 原生 MT5 客户端上实现完整交易跟单。无需 Docker、Colima、HTTP。

## 环境要求

| 组件 | 说明 |
|------|------|
| Python ≥ 3.11 | relay 运行环境 |
| MetaTrader 5（macOS 版） | 从 [MetaQuotes 官网](https://download.mql5.com/cdn/web/6/mt5macsetup.dmg) 下载 |

---

## 架构概览

```
┌──────────────────────────────────────────────────────────┐
│                 relay (Python, FastAPI)                  │
│                                                          │
│  signal → MT5EAExecutor                                   │
│           ↓ 原子写 relay_cmd.json（tmp → rename）        │
│           ↑ 轮询读 relay_result.json / relay_hb.json   │
│           ↑ 按偏移量读 relay_evt.jsonl                   │
└──────────────────────────────────────────────────────────┘
                    ↕ 共享文件目录 (MQL5/Files)
┌──────────────────────────────────────────────────────────┐
│            MT5 macOS 客户端（用户手动开）                  │
│                                                          │
│  MQL5 RelayBridge EA                                    │
│  ├── OnTimer() 每 500ms 轮询 relay_cmd.json             │
│  ├── 读取 → 执行 → 写 relay_result.json → 删 cmd 文件    │
│  ├── 每 5s 覆盖写 relay_hb.json（心跳 + 持仓快照）       │
│  └── OnTrade() 追加 relay_evt.jsonl（平仓事件）          │
└──────────────────────────────────────────────────────────┘
```

**4 个共享文件（位于 `MQL5/Files/`）：**

| 文件 | 写入方 | 说明 |
|------|--------|------|
| `relay_cmd.json` | relay | 待执行命令（原子写） |
| `relay_result.json` | EA | 命令执行结果 |
| `relay_hb.json` | EA | 每 5s 覆盖写：账户/持仓/Tick 快照 |
| `relay_evt.jsonl` | EA | 追加写：平仓事件 |

---

## 1. 安装

```bash
cd /path/to/relay
pip install -e ".[web-ui]"
```

---

## 2. 配置

### 2.1 `.env` — 凭证和密钥

```bash
# MT5
MT5_LOGIN=50009116
MT5_PASSWORD=your_password
MT5_SERVER=Broker-Demo

# Telegram
TELEGRAM_BOT_TOKEN=xxx:xxx
TELEGRAM_CHAT_ID=-100xxxxxxxx

# Lark/飞书
LARK_ENABLED=true
LARK_APP_ID=cli_xxx
LARK_APP_SECRET=xxx
LARK_CHAT_ID=oc_xxx

# LLM
LLM_PROVIDER=custom
LLM_MODEL=qwen/qwen3.6-plus
LLM_API_KEY=sk-or-v1-xxx
LLM_BASE_URL=https://openrouter.ai/api/v1

# 风控
MT5_REAL_TRADING_FOR_TEST=false
INITIAL_BALANCE=500
```

### 2.2 `configs/config.yaml`

```yaml
executor:
  default_exchange: mt5
  mt5:
    enabled: true
    ea_bridge: true           # macOS EA Bridge 模式
    docker_bridge: false
    symbol: XAUUSD
    default_amount: 0.02
    magic: 234000             # 必须与 EA 参数一致
    ea_bridge_dir: ""         # 留空自动检测
```

---

## 3. 安装 MT5 EA

### 3.1 复制文件

```bash
EA_DIR="/path/to/relay/mql5"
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
|------|--------|------|
| TimerMs | 200 | 命令轮询间隔 |
| HeartbeatS | 5 | 心跳间隔 |
| Magic | 234000 | 与 config.yaml 一致 |

4. 图表右上角 **笑脸** = 运行正常

---

## 4. 启动 relay

```bash
cd /path/to/relay
python main.py
```

启动成功日志：

```
INFO - Executor: MT5 (macOS EA Bridge)
INFO - MT5 EA: poll loop started
INFO - Uvicorn running on http://0.0.0.0:8080
```

---

## 5. 使用 Web 管理面板

> ⚠️ 本节已过时：Worker 本地 Web UI（`/admin/dashboard` 等页面）已移除。
> 状态与控制统一走 Cloudflare 管理后台（`gw.relaysignal.dev`，Worker 经
> WS 遥测帧每 30s 上报）；本地仅保留 `/admin/api/*` JSON 接口。

浏览器打开 `http://localhost:8080/admin/dashboard`

本机（127.0.0.1）访问免登录。远程访问需要密码（首次启动生成，见 `configs/admin_initial_password.txt`），或在本机看板生成一次性 Magic Link。

### 5.1 看板（`/admin/dashboard`）

实时显示：

| 区域 | 内容 |
|------|------|
| 状态栏 | MT5 连接状态（绿/红）、账户净值、净值率 |
| 当前持仓 | 品种、方向、手数、开仓价、当前价、SL/TP、浮亏 |
| 今日成交 | 时间、类型、品种、结果 |
| 实时信号日志 | Telegram/飞书喊单 → 解析信号 → 下单结果 |

数据由 CF 管理后台轮询遥测快照展示（5–10s 刷新）。

### 5.2 配置（`/admin/config`）

- 编辑 `config.yaml`，保存后生效
- **EA Bridge 目录**：点「自动检测」填入路径，或手动填写
- **热重载**：修改配置后点「热重载配置」，无需重启 relay

### 5.3 喊单测试（`/admin/chat`）

- 输入模拟喊单文本 →「解析测试」→ 查看结构化的信号字段
- 「Mock 下单」模拟执行
- 下方展示正则规则匹配结果

### 5.4 规则管理（`/admin/rules`）

- 查看/编辑/测试做多、做空、平仓、全平的正则规则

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
|------|------|------|
| `Executor not connected` | EA 未附加或未在运行 | 确认 EA 编译、附加到图表，图表右上角笑脸 |
| Dashboard 显示"MT5 未连接" | EA 心跳文件未更新 | 确认 EA 在运行，检查 `relay_hb.json` 时间戳 |
| `401 Unauthorized` | 未登录或密码错误 | 本机访问免登录；远程访问见 `configs/admin_initial_password.txt` 或重置密码 |
| EA 图标不是笑脸 | EA 运行出错 | 按 Ctrl+E 查看 Experts 面板 |
| `magic` 不匹配 | 配置与 EA 参数不一致 | 两边使用相同值（默认 234000） |
| 找不到数据目录 | Wine 路径不同 | `find ~/Library -name "drive_c" -type d` |
