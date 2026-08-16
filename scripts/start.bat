@echo off
REM Relay 启动脚本 - 阿里云 Windows

REM 进入 Relay 根目录（scripts 的父目录）
cd /d %~dp0..

echo ========================================
echo Relay Trading Agent
echo ========================================

REM 检查 Python 环境
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found. Please install Python 3.11+
    pause
    exit /b 1
)

REM 检查 uv 工具（推荐）
uv --version >nul 2>&1
if errorlevel 1 (
    echo [INFO] uv not found, using pip...
    pip install -e . >nul 2>&1
) else (
    echo [INFO] Using uv for dependency management...
    uv sync >nul 2>&1
)

REM 检查配置文件
if not exist "configs\config.yaml" (
    echo [ERROR] config.yaml not found!
    pause
    exit /b 1
)

REM 检查环境变量文件
if not exist ".env" (
    echo [WARNING] .env not found, using environment variables
)

REM 创建日志目录
if not exist "logs" mkdir logs

echo [INFO] Starting Relay Agent...
echo [INFO] Trading hours (Beijing): 12:00-13:00, 16:00-17:00, 20:00-21:00
echo.

REM 启动程序
uv run python main.py

REM 如果程序异常退出，等待后重启
if errorlevel 1 (
    echo [ERROR] Relay exited with error
    echo [INFO] Restarting in 10 seconds...
    timeout /t 10 /nobreak
    goto start
)

pause