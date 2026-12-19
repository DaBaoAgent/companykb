@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo CompanyKB - install boot start + 15-minute watchdog
echo A UAC prompt will appear. Please approve it.
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install_tasks_elevated.ps1"
echo.
echo Result log: logs\tasks-install.log
echo Service state: logs\watchdog-state.json
pause
