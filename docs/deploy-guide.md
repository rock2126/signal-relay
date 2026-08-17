# Relay Worker 部署指南

> Gateway 侧（收信号 + 解析 + 广播）运行在 Cloudflare Workers，部署运维见
> [cloudflare-gateway/README.md](../cloudflare-gateway/README.md)。
> 本文只覆盖**客户机器上的 Worker**（接收信号 + 本地执行）。

## 一、准备

| 前提 | 说明 |
|------|------|
| Python 3.11+ | macOS `brew install python@3.12`；Windows 官网安装并勾选 Add to PATH |
| 连接凭证 | 服务商发放的 `api_key`（Gateway 管理后台 Worker 注册表生成） |
| MT5 通道 | 三选一：Manager API（无终端，见[专篇](manager-api-deploy.md)）/ EA Bridge（[macOS 指南](macos-deploy-guide.md)）/ Windows 原生 API（[指南](windows-deploy.md)） |

## 二、安装

```bash
git clone https://github.com/jokerr9/signal-relay.git
cd signal-relay
uv sync   # 或: python3 -m venv .venv && source .venv/bin/activate && pip install -e .
```

## 三、配置

**凭证** `configs/.env.worker`（随 config.worker.yaml 自动加载）：

```bash
GATEWAY_URL=wss://gw.relaysignal.dev
WORKER_API_KEY=服务商发放的api_key
WORKER_ID=客户标识
# 交易通知（可选，飞书群自定义机器人的 webhook）
LARK_WEBHOOK_URL=https://open.larksuite.com/open-apis/bot/v2/hook/xxx
# Manager API 模式需要：
# MANAGER_API_URL=http://mt-manager-api:8080
# MANAGER_API_TOKEN=xxx
# MT5_LOGIN=12345678
```

**执行器** `configs/config.worker.yaml` 的 `executor.mt5` 选通道：

```yaml
executor:
  default_exchange: mt5
  mt5:
    enabled: true
    symbol: XAUUSD
    default_amount: 0.01
    magic: 234000
    ea_bridge: true        # macOS/Windows 终端 + EA 文件协议
    # manager_api: true    # 或：无终端直连自家 MT5 服务器（开启后忽略 ea_bridge）
    # login/password/server + ea_bridge: false = Windows 原生 API
```

## 四、启动

```bash
python main.py --config configs/config.worker.yaml
```

确认日志：

```text
Gateway WebSocket connected
```

Worker 是无头模式：看板、源管理等 UI 在 **Cloudflare Gateway 管理后台**
（`gw.relaysignal.dev`），本机只暴露 `/health`、`/admin/api/*` 等 JSON
接口（本机免密）。

**新信号源默认 live（真实执行）**：Gateway 推来的新源自动注册并立即真实下单；
如需保守模式，`config.worker.yaml` 设 `worker.default_source_status: test`（Mock 执行，
Gateway 看板确认后再切 live）。已注册源可随时在 Gateway 看板或 `source_rules` 中切换。

## 五、开机自启

**macOS**（LaunchAgent）— 创建 `~/Library/LaunchAgents/com.relay.agent.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
 "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.relay.agent</string>
    <key>ProgramArguments</key>
    <array>
        <string>/path/to/signal-relay/.venv/bin/python</string>
        <string>/path/to/signal-relay/main.py</string>
        <string>--config</string>
        <string>configs/config.worker.yaml</string>
    </array>
    <key>WorkingDirectory</key><string>/path/to/signal-relay</string>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
</dict>
</plist>
```

```bash
launchctl load ~/Library/LaunchAgents/com.relay.agent.plist
```

**Windows** — 任务计划程序指向 `pythonw`（详见 [Windows 部署](windows-deploy.md)）：

```powershell
schtasks /create /tn "Relay" /tr "C:\signal-relay\.venv\Scripts\pythonw.exe C:\signal-relay\main.py --config C:\signal-relay\configs\config.worker.yaml" /sc onstart /ru SYSTEM
```

**Linux**（systemd，Manager API 模式常用）：

```ini
[Unit]
Description=Relay Worker
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/signal-relay
ExecStart=/home/ubuntu/signal-relay/.venv/bin/python main.py --config configs/config.worker.yaml
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

## 六、常见问题

| 问题 | 排查 |
|------|------|
| 连不上 Gateway | `GATEWAY_URL` 是否 `wss://gw.relaysignal.dev`；`WORKER_API_KEY` 是否有效（注册表停用即拒连） |
| 收到信号但没执行 | 看板确认该源状态（test=Mock/disabled=丢弃）；MT5 是否连接 |
| 重启后重复下单？ | 不会——`last_seq` 持久化 + 超过 90 秒的回放信号只推进游标不执行 |
| 通知没收到 | `LARK_WEBHOOK_URL` 是否配置；日志搜 "Lark notification" |
| MT5 未连接 | EA Bridge：EA 是否附加、Algo Trading 是否绿色；Manager API：服务是否可达 |
