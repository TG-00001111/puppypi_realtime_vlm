@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0.."
echo [PuppyPi] starting PC realtime YOLO stack...

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_pc_realtime_yolo_stack.ps1"

if errorlevel 1 (
  echo.
  echo [ERROR] startup failed.
  pause
)
