@echo off
REM Relay 停止脚本

echo Stopping Relay...

REM 通过 API 停止（需要设置 RELAY_ADMIN_TOKEN）
curl -X POST http://localhost:8080/stop -H "Authorization: Bearer %RELAY_ADMIN_TOKEN%" >nul 2>&1

REM 强制杀死进程
taskkill /F /IM python.exe /FI "WINDOWTITLE eq Relay*" >nul 2>&1
taskkill /F /IM pythonw.exe >nul 2>&1

echo Relay stopped
pause