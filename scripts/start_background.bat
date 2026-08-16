@echo off
REM Relay Worker 后台启动脚本 - Windows VPS 部署
REM 开机自启通过 Windows 任务计划程序调用此脚本

cd /d %~dp0..

REM ========================================
REM 1. Python 路径检测
REM ========================================
set PYTHON_PATH=
if exist "C:\Users\Administrator\AppData\Local\Programs\Python\Python311\python.exe" set PYTHON_PATH=C:\Users\Administrator\AppData\Local\Programs\Python\Python311\python.exe
if "%PYTHON_PATH%"=="" if exist "C:\Python311\python.exe" set PYTHON_PATH=C:\Python311\python.exe
if "%PYTHON_PATH%"=="" if exist "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe" set PYTHON_PATH=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe
if "%PYTHON_PATH%"=="" if exist "C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe" set PYTHON_PATH=C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe
if "%PYTHON_PATH%"=="" where python 2>nul >nul && for /f "tokens=*" %%i in ('where python 2^>nul') do set PYTHON_PATH=%%i
if "%PYTHON_PATH%"=="" where py 2>nul >nul && set PYTHON_PATH=py

if "%PYTHON_PATH%"=="" (
    echo ERROR: Python not found
    pause
    exit /b 1
)
echo Using Python: %PYTHON_PATH%

REM ========================================
REM 2. 配置检测
REM ========================================
if not exist "configs\.env.worker" (
    echo WARNING: configs\.env.worker not found! Create it with your credentials.
)
if not exist "configs\config.worker.yaml" (
    echo WARNING: configs\config.worker.yaml not found! Copy configs\config.worker.yaml.example.
)

REM ========================================
REM 3. 目录准备
REM ========================================
if not exist "logs" mkdir logs
if not exist "%USERPROFILE%\.relay" mkdir "%USERPROFILE%\.relay"

REM ========================================
REM 4. 启动 Worker
REM ========================================
set PYTHONUNBUFFERED=1
set PYTHONUTF8=1
start /B "" "%PYTHON_PATH%" main.py --config configs/config.worker.yaml > logs\relay_console.log 2>&1

echo Relay Worker started
echo Web UI: http://localhost:8080/admin/dashboard
echo To stop: taskkill /f /im python.exe
