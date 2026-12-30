@echo off
setlocal
cd /d "%~dp0.."
if errorlevel 1 (
  echo.
  echo Project folder not found: %~dp0..
  pause
  exit /b 1
)
".venv\Scripts\python.exe" "scripts\launch.py"
if errorlevel 1 (
  echo.
  echo Launch failed. See messages above.
  pause
)
endlocal
