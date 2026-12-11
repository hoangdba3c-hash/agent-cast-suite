@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch.ps1" -Action ui
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" (
  echo.
  pause
)
exit /b %RESULT%
