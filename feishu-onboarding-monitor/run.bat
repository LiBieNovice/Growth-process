@echo off
rem Feishu onboarding monitor - manual run wrapper (shows console output)
setlocal
cd /d "%~dp0"
where python.exe >nul 2>nul
if errorlevel 1 (
  echo Python not found in PATH. Please install Python 3.9+ first.
  exit /b 1
)
python.exe -X utf8 "%~dp0monitor.py" %*
exit /b %ERRORLEVEL%
