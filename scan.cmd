@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch.ps1" -Action scan
set "RESULT=%ERRORLEVEL%"
echo.
pause
exit /b %RESULT%
