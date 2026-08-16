# MT5 自动启动和登录配置

## 问题

服务器重启后，MT5 客户端不会自动启动，导致 Relay 无法连接交易。

## 解决方案

### 方案一：MT5 记住密码（推荐）

最简单的方式：让 MT5 客户端记住登录信息，开机自启动后自动登录。

#### 步骤

1. **配置 MT5 记住密码**

   - 打开 MT5 客户端
   - 登录账户时勾选 "保存密码" / "记住密码"
   - 文件 → 选项 → 安全 → 勾选 "保存账户信息"

2. **设置 MT5 开机自启动**

   ```powershell
   # 方式 A：注册表启动项
   reg add "HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Run" /v "MT5" /t REG_SZ /d "C:\Program Files\MetaTrader 5\terminal64.exe" /f

   # 方式 B：任务计划（推荐，更可控）
   schtasks /create /tn "MT5" /tr "\"C:\Program Files\MetaTrader 5\terminal64.exe\"" /sc onstart /ru SYSTEM
   ```

3. **设置 Relay 开机自启动（在 MT5 之后）**

   ```powershell
   # 创建延迟启动任务（等待 MT5 先启动）
   schtasks /create /tn "Relay" /tr "C:\relay\scripts\start_background.bat" /sc onstart /ru SYSTEM /delay 0000:30
   ```

---

### 方案二：命令行参数登录

MT5 支持命令行参数直接登录。

#### 参数格式

```
terminal64.exe /login:账号 /password:密码 /server:服务器
```

#### 脚本示例

```batch
@echo off
set MT5_PATH="C:\Program Files\MetaTrader 5\terminal64.exe"
set MT5_LOGIN=12345678
set MT5_PASSWORD=your_password
set MT5_SERVER=Broker-Demo

start "" %MT5_PATH% /login:%MT5_LOGIN% /password:%MT5_PASSWORD% /server:%MT5_SERVER%

REM 等待 MT5 启动后再启动 Relay
timeout /t 30 /nobreak
call C:\relay\scripts\start_background.bat
```

#### 任务计划配置

```powershell
# 创建单一任务，启动 MT5 + Relay
schtasks /create /tn "MT5_Relay" /tr "C:\relay\scripts\start_mt5.bat" /sc onstart /ru SYSTEM
```

---

### 方案三：Python 自动连接

Relay 的 MT5Executor 已经支持自动连接：

```python
# src/executor/mt5.py 中的 connect() 方法
mt5.initialize()  # 会自动启动 MT5 进程
mt5.login(login, password, server)  # 自动登录
```

**但需要满足条件**：
1. MT5 已安装
2. 配置了正确的 login/password/server

#### 配置

在 `.env` 文件中：

```
MT5_LOGIN=12345678
MT5_PASSWORD=your_password
MT5_SERVER=Broker-Demo
```

在 `config.yaml` 中确认：

```yaml
executor:
  mt5:
    enabled: true
    login: ${MT5_LOGIN:0}
    password: "${MT5_PASSWORD:}"
    server: "${MT5_SERVER:}"
    gui_mode: false  # Windows 用 API 模式
```

**注意**：Python `mt5.initialize()` 会尝试启动 MT5，但可能需要 MT5 路径在系统 PATH 中，或手动指定路径。

---

## 推荐配置（完整方案）

### 1. Windows 任务计划配置

```powershell
# 任务 1：启动 MT5（开机时）
schtasks /create /tn "MT5_AutoStart" ^
  /tr "\"C:\Program Files\MetaTrader 5\terminal64.exe\"" ^
  /sc onstart /ru SYSTEM

# 任务 2：启动 Relay（延迟 30 秒）
schtasks /create /tn "Relay_AutoStart" ^
  /tr "C:\relay\scripts\start_background.bat" ^
  /sc onstart /ru SYSTEM /delay 0000:30
```

### 2. MT5 配置

- 登录时勾选 "保存密码"
- 文件 → 选项 → 安全 → 保存账户信息

### 3. 验证

服务器重启后检查：

```powershell
# 查看 MT5 进程
tasklist | findstr terminal

# 查看 Relay 进程
tasklist | findstr python

# 查看 Relay 日志
type C:\relay\logs\relay.log

# 健康检查
curl http://localhost:8080/health
```

---

## MT5 常见安装路径

| 经纪商 | 默认路径 |
|--------|----------|
| MetaQuotes | `C:\Program Files\MetaTrader 5\terminal64.exe` |
| IC Markets | `C:\Program Files\IC Markets - MetaTrader 5\terminal64.exe` |
| XM | `C:\Program Files\XM Global\MetaTrader 5\terminal64.exe` |
| 其他 | 搜索 `terminal64.exe` |

---

## 故障排查

| 问题 | 解决方案 |
|------|----------|
| MT5 未启动 | 检查任务计划、检查路径 |
| MT5 未登录 | 确认勾选"保存密码"，检查账户信息文件 |
| Relay 连接失败 | 检查 .env 配置，等待时间是否足够 |
| 下单失败 | 检查 MT5 账户余额、品种是否可见 |

---

## 配置文件位置

MT5 保存账户信息的文件：

```
C:\Users\<用户名>\AppData\Roaming\MetaQuotes\Terminal\<实例ID>\origin.txt
```

如果手动复制 MT5 配置，可以备份整个 `MetaQuotes\Terminal` 目录。