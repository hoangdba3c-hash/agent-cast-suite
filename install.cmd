@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch.ps1" -Action install
set "RESULT=%ERRORLEVEL%"
echo.
if "%RESULT%"=="0" (echo Installation and scan completed.) else (echo Exit code: %RESULT%. Please review the messages above.)
pause
exit /b %RESULT%
