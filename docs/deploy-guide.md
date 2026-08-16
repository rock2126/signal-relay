# Relay 部署指南

Relay 支持两种运行模式：Gateway + Worker。

| 模式 | 说明 | 适用场景 |
|------|------|----------|
| `gateway` | 云端部署，只收信号+解析，广播给 Workers | 多客户共享信号源 |
| `worker` | 客户机器部署，只连 Gateway + 执行本地 MT5 | 客户独立交易 |

---

## 一、云端部署（Gateway 模式）

适合服务商统一部署，多个客户共享一个信号源。

### 1. 云服务器准备

以阿里云 / AWS Ubuntu 22.04 为例：

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3.11 python3.11-venv python3-pip git

mkdir -p ~/relay && cd ~/relay
git clone https://github.com/decodeex-crypto/signal-relay.git .
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[web-ui]"
```

### 2. 配置

编辑 `configs/config.gateway.yaml`：

```yaml
mode: gateway

gateway:
  broadcast_secret: "changeme123"  # ← Worker 用此密钥连接，务必修改
  signal_backlog: 200

message_sources:
  telegram:
    - name: "Orion學院主群"
      enabled: true
      bot_token: 你的BotToken
      chat_id: -100xxx
  lark:
    - name: "交易信号群"
      enabled: true
      app_id: cli_xxx
      app_secret: xxx
      chat_id: oc_xxx

# Gateway 不需要执行器
executor:
  mt5:
    enabled: false
```

### 3. 安全组

在云控制台放行：
- **8080** — Relay API（Worker 连接 + 管理面板）
- **22** — SSH

**安全建议**：8080 不要对 `0.0.0.0/0` 开放，只允许 Worker 服务器 IP。

### 4. 启动

```bash
# 前台测试
source .venv/bin/activate
python main.py --config configs/config.gateway.yaml
```

确认日志：
```
Gateway mode: broadcaster initialized, /worker/stream mounted
Relay Agent started
```

### 5. 后台运行（systemd）

```bash
sudo tee /etc/systemd/system/relay-gateway.service << 'EOF'
[Unit]
Description=Relay Gateway Server
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/relay
ExecStart=/home/ubuntu/relay/.venv/bin/python main.py --config /home/ubuntu/relay/configs/config.gateway.yaml
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable relay-gateway
sudo systemctl start relay-gateway
```

### 6. 管理接口

```bash
# 查看在线 Worker
curl "http://localhost:8080/admin/api/worker/status?api_key=changeme123"

# 查看日志
journalctl -u relay-gateway -f
```

---

## 二、客户部署（Worker 模式）

客户在自己的机器上运行，连接 Gateway 接收信号，在本地 MT5 执行交易。

### 1. 安装

```bash
# macOS
git clone https://github.com/decodeex-crypto/signal-relay.git
cd relay
python -m venv .venv && source .venv/bin/activate
pip install -e ".[web-ui]"

# Windows
git clone https://github.com/decodeex-crypto/signal-relay.git
cd relay
python -m venv .venv && .venv\Scripts\activate
pip install -e ".[web-ui]"
```

### 2. 配置

编辑 `configs/config.worker.yaml`：

```yaml
mode: worker

worker:
  gateway_url: "http://你的Gateway公网IP:8080"
  api_key: "changeme123"  # 与 Gateway 的 broadcast_secret 一致
  worker_id: "客户张三"

# 本地 MT5 执行器
executor:
  mt5:
    enabled: true
    login: 客户的MT5账号
    password: 客户的密码
    server: 客户的服务器名称
    symbol: XAUUSD
    ea_bridge: false

# Worker 不需要收信号源
message_sources:
  telegram:
    - name: ""
      enabled: false
```

### 3. 启动

```bash
python main.py --config configs/config.worker.yaml
```

确认日志：
```
Worker mode: connecting to http://GatewayIP:8080
Gateway SSE connected
```

### 4. 开机自启

**macOS 开机自启**（LaunchAgent）：
```bash
# 按 docs 模板手动创建 ~/Library/LaunchAgents/com.relay.agent.plist（指向 .venv/bin/python main.py）
launchctl load ~/Library/LaunchAgents/com.relay.agent.plist
```

**Windows 开机自启**：
任务计划程序创建任务，操作指向 `pythonw main.py --config configs\config.worker.yaml`（起始于项目根目录）。

---

## 三、两种模式对比

| 特性 | gateway | worker |
|------|:-------:|:------:|
| 收信号（TG/Lark） | ✅ | ❌ |
| LLM 解析 | ✅ | ❌ |
| 信号广播 | ✅ | ❌ |
| MT5 执行 | ❌ | ✅ |
| 管理面板 Dashboard | ✅ | ✅ |
| 适合场景 | 服务商部署 | 客户交易 |

---

## 四、常见问题

### 1. Worker 连不上 Gateway

- 检查 Gateway 服务器 8080 端口是否放行
- `worker.gateway_url` 是否填写正确的公网 IP
- `worker.api_key` 与 Gateway 的 `broadcast_secret` 是否一致
- Gateway 日志 `journalctl -u relay-gateway -f` 查看状态

### 2. 交易没执行

- Dashboard 状态栏是否显示 "MT5 已连接"
- 日志搜索 "MT5" 查看连接状态
- 确认 `trading_mode: live`（`test` 模式不执行真实交易）

### 3. 通知没收到

检查 `.env.local` 中的 Webhook URL 是否正确，日志中搜索 "Lark notification sent"。

### 4. TG 消息没有转发到 Lark

确认配置文件中 `lark_mirror_webhook` 字段存在且 `.env.local` 中 `TG_MIRROR_WEBHOOK_URL` 已填写。
