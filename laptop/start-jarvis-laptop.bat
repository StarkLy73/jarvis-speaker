@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Сначала установите: powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -m jarvis_laptop
