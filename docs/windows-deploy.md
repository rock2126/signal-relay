# Relay Windows 部署指南

适用于在 Windows 服务器（如阿里云）上运行 Relay Worker，MT5 执行通道为
**通道 C：Windows 原生 Python API**（`MetaTrader5` 包直连本机终端）。

> Windows 上也可以改用 **通道 B：EA Bridge**（配置 `ea_bridge: true`，
> 见 [mql5/README.md](../mql5/README.md)），本文的启动/自启动/监控部分同样适用。
> 无终端的 **通道 A：Manager API** 见 [manager-api-deploy.md](manager-api-deploy.md)。

## 1. 环境准备

```powershell
# 安装 Python 3.11+
# 下载: https://www.python.org/downloads/

# 安装 uv（推荐，更快）
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"

# 或使用 pip
pip install uv
```

## 2. 项目部署

```powershell
# 克隆代码
git clone https://github.com/rock2126/signal-relay.git
cd signal-relay

# 安装依赖
uv sync --extra mt5-api
```

## 3. 配置

Worker 通过 WebSocket 连接 Cloudflare Gateway 接收信号。**Telegram/飞书
等消息源凭证配置在 Gateway 侧**（wrangler vars/secrets，见
[cloudflare-gateway/README.md](../cloudflare-gateway/README.md)），Worker 侧不需要。

```powershell
# 复制环境变量模板（main.py 按 config 文件名自动加载 configs\.env.worker）
copy .env.example configs\.env.worker

# 编辑 configs\.env.worker，填写：
#
# 必填 —— Gateway 连接：
#   GATEWAY_URL=wss://gw.relaysignal.dev
#   WORKER_API_KEY=服务商发放的 api_key
#   WORKER_ID=客户标识
#
# 通道 C —— MT5 原生 API：
#   MT5_LOGIN=12345678
#   MT5_PASSWORD=your_password
#   MT5_SERVER=Broker-Server
#
# 可选：
#   LARK_WEBHOOK_URL=   （飞书群自定义机器人，交易通知）
#   INITIAL_BALANCE=0   （看板净值率基准，0 = 不显示）
```

在 `configs/config.worker.yaml` 的 `executor.mt5` 下关闭 Manager API 和 EA Bridge，补齐原生 API 的凭证映射，并核对 `symbol` 与终端中的品种名一致。其余配置保留。

```yaml
    manager_api: false
    ea_bridge: false
    login: ${MT5_LOGIN:0}
    password: ${MT5_PASSWORD:}
    server: ${MT5_SERVER:}
```

**交易时段**：默认关闭（`trading.strict_time_window: false`，全天可交易）。
开启后按北京时间 12:00-13:00、16:00-17:00、20:00-21:00 三个时段放行
（`trading_hours: [12, 16, 20]`）。

## 4. MT5 安装

1. 安装 MT5 客户端
2. 登录交易账户
3. 确保 MT5 路径正确（默认自动检测）

## 5. 启动方式

### 方式一：手动启动（调试用）

```powershell
# 在项目根目录执行
uv run --extra mt5-api python main.py --config configs\config.worker.yaml
```

### 方式二：后台启动（推荐）

```powershell
# pythonw 无窗口后台运行
start /b pythonw main.py --config configs\config.worker.yaml > logs\relay_console.log 2>&1
```

### 方式三：Windows 任务计划（开机自启动）

```powershell
# 创建任务计划（直接指向 pythonw，起始于项目根目录）
schtasks /create /tn "Relay" /tr "C:\relay\.venv\Scripts\pythonw.exe C:\relay\main.py --config C:\relay\configs\config.worker.yaml" /sc onstart /ru SYSTEM
```

或通过图形界面：

1. 打开 "任务计划程序" (`taskschd.msc`)
2. 创建基本任务
3. 名称: `Relay Trading Agent`
4. 触发器: `系统启动时`
5. 操作: `启动程序` → `C:\relay\.venv\Scripts\pythonw.exe`，参数 `main.py --config configs\config.worker.yaml`，起始于 `C:\relay`
6. 条件: 取消 "只有在计算机使用交流电源时才启动"
7. 设置: 勾选 "如果任务失败，每隔 1 分钟重新启动"

### 方式四：Windows 服务（最稳定）

使用 NSSM 将程序注册为服务：

```powershell
# 下载 NSSM
# https://nssm.cc/download

# 安装服务
nssm install Relay "C:\Python311\pythonw.exe" "C:\relay\main.py --config C:\relay\configs\config.worker.yaml"
nssm set Relay AppDirectory "C:\relay"
nssm set Relay DisplayName "Relay Trading Agent"
nssm set Relay Start SERVICE_AUTO_START
nssm set Relay AppStdout "C:\relay\logs\stdout.log"
nssm set Relay AppStderr "C:\relay\logs\stderr.log"

# 启动服务
nssm start Relay
```

## 6. 验证运行

```powershell
# 健康检查
curl http://localhost:8080/health

# 查看状态（本机访问免鉴权）
curl http://localhost:8080/state

# 查看日志
type logs\relay.log
```

Worker 本身是无头模式：管理 UI（dashboard / 源管理 / Chat 测试）在
Cloudflare Gateway 管理后台，本机只暴露 `/admin/api/*` 接口（本机免密）。
可用 Chat 测试接口下一笔测试单验证执行通道：

```powershell
curl -X POST http://localhost:8080/admin/api/chat/test -H "Content-Type: application/json" -d "{\"message\": \"现在多\"}"
```

## 7. 监控与维护

```powershell
# 查看进程
tasklist | findstr python

# 停止服务
taskkill /f /im pythonw.exe

# 或通过 API（本机访问免鉴权）
curl -X POST http://localhost:8080/stop
```

## 故障排查

| 问题 | 解决方案 |
| ---- | -------- |
| MT5 连接失败 | 确保 MT5 已登录，检查 MT5_LOGIN/PASSWORD/SERVER |
| 收不到信号 | 检查 relay 日志中 Gateway WS 连接状态；消息源问题去 Gateway 管理后台排查（源状态、白名单） |
| 时间窗口拦截 | 默认关闭；若开启了 strict_time_window，确认系统时区，日志显示北京时间 |
| 下单失败 | 检查 MT5 余额、品种、手数 |

## 时区说明

时间窗口检查按北京时间 (UTC+8) 计算：

- 消息时间自动转换为北京时间
- `trading_hours` 配置的时段为北京时间
- 日志中显示 "Beijing" 标识
