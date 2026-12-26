@echo off
rem Auto browser export mode - manual run wrapper (shows console output)
setlocal
cd /d "%~dp0"
where python.exe >nul 2>nul
if errorlevel 1 (
  echo Python not found in PATH. Please install Python 3.10+ first.
  exit /b 1
)
python.exe -X utf8 "%~dp0auto_fetch.py" %*
exit /b %ERRORLEVEL%
