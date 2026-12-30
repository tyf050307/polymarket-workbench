@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0scripts\launch.ps1"
set "code=%errorlevel%"
if not "%code%"=="0" (
  echo.
  echo Startup stopped. See the message above or use Docker from the README.
  pause
)
exit /b %code%
