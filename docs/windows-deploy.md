# Relay Windows 部署指南

## 阿里云 Windows 服务器部署

### 1. 环境准备

```powershell
# 安装 Python 3.11+
# 下载: https://www.python.org/downloads/

# 安装 uv（推荐，更快）
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"

# 或使用 pip
pip install uv
```

### 2. 项目部署

```powershell
# 克隆代码
git clone https://github.com/decodeex-crypto/signal-relay.git
cd relay

# 安装依赖
uv sync
```

### 3. 配置

```powershell
# 复制环境变量模板
copy .env.example .env

# 编辑 .env 文件，填写：
# - TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TELEGRAM_TEST_CHAT_ID
# - TELEGRAM_USER_IDS
# - MT5_LOGIN, MT5_PASSWORD, MT5_SERVER
# - MT5_REAL_TRADING_FOR_TEST=false (测试群走 Mock，true=走真实MT5)
# - LLM_PROVIDER, LLM_MODEL, LLM_API_KEY, LLM_BASE_URL
# - LARK_WEBHOOK_URL (可选，用于通知)
```

**交易时段已配置为北京时间**：

- 12:00 - 13:00
- 16:00 - 17:00
- 20:00 - 21:00

### 4. MT5 安装

1. 安装 MT5 客户端
2. 登录交易账户
3. 确保 MT5 路径正确（默认自动检测）

### 5. 启动方式

#### 方式一：手动启动（调试用）

```powershell
cd relay
.venv\Scripts\activate
python main.py --config configs\config.worker.yaml
```

#### 方式二：后台启动（推荐）

```powershell
# pythonw 无窗口后台运行
start /b pythonw main.py --config configs\config.worker.yaml > logs\relay_console.log 2>&1
```

#### 方式三：Windows 任务计划（开机自启动）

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

#### 方式四：Windows 服务（最稳定）

使用 NSSM 将程序注册为服务：

```powershell
# 下载 NSSM
# https://nssm.cc/download

# 安装服务
nssm install Relay "C:\Python311\pythonw.exe" "C:\relay\main.py"
nssm set Relay AppDirectory "C:\relay"
nssm set Relay DisplayName "Relay Trading Agent"
nssm set Relay Start SERVICE_AUTO_START
nssm set Relay AppStdout "C:\relay\logs\stdout.log"
nssm set Relay AppStderr "C:\relay\logs\stderr.log"

# 启动服务
nssm start Relay
```

### 6. 验证运行

```powershell
# 健康检查
curl http://localhost:8080/health

# 查看状态（本机访问免鉴权）
curl http://localhost:8080/state

# 查看日志
type logs\relay.log
```

### 7. 监控与维护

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
|------|----------|
| MT5 连接失败 | 确保 MT5 已登录，检查账户配置 |
| Telegram 无消息 | 检查 bot_token, chat_id, user_ids |
| 时间窗口不匹配 | 确认系统时区，日志显示北京时间 |
| 下单失败 | 检查 MT5 余额、品种、手数 |

## 时区说明

系统已配置为北京时间 (UTC+8)：

- 消息时间自动转换为北京时间
- trading_hours 配置的时段为北京时间
- 日志中显示 "Beijing time" 标识
