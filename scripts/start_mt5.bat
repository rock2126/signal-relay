@echo off
REM MT5 自动启动脚本
REM 服务器启动后自动打开 MT5 并登录

REM 进入 Relay 根目录（scripts 的父目录）
cd /d %~dp0..

echo ========================================
echo MT5 Auto Start
echo ========================================

REM 配置 MT5 路径（根据实际安装路径修改）
set MT5_PATH="C:\Program Files\MetaTrader 5\terminal64.exe"

REM 检查 MT5 是否已安装
if not exist %MT5_PATH% (
    echo [ERROR] MT5 not found at %MT5_PATH%
    echo [INFO] Please modify MT5_PATH in this script
    pause
    exit /b 1
)

REM 从环境变量读取登录信息
REM 或直接设置在这里（不推荐，建议用 .env 文件）
REM set MT5_LOGIN=12345678
REM set MT5_PASSWORD=your_password
REM set MT5_SERVER=Broker-Demo

REM 启动 MT5（带登录参数）
REM MT5 支持命令行参数登录: /login:账号 /password:密码 /server:服务器
if defined MT5_LOGIN (
    echo [INFO] Starting MT5 with auto-login...
    start "" %MT5_PATH% /login:%MT5_LOGIN% /password:%MT5_PASSWORD% /server:%MT5_SERVER%
) else (
    echo [INFO] Starting MT5 (using saved credentials)...
    start "" %MT5_PATH%
)

REM 等待 MT5 启动
timeout /t 10 /nobreak >nul

echo [INFO] MT5 started
echo [INFO] Waiting for MT5 to fully load...
timeout /t 20 /nobreak >nul

REM 检查 MT5 进程
tasklist | findstr "terminal64" >nul
if errorlevel 1 (
    echo [ERROR] MT5 process not found
    pause
    exit /b 1
)

echo [INFO] MT5 is running

REM 现在启动 Relay
echo [INFO] Starting Relay...
call start_background.bat

pause