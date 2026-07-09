@echo off
cd /d "%~dp0"
title Bimodal Attendance - Group 2   (close this window to stop)

if not exist "venv\Scripts\python.exe" (
    echo Run install.bat first - there is no virtual environment yet.
    pause
    exit /b 1
)

echo.
echo   Bimodal Attendance - Group 2
echo   Starting server... the browser will open in a few seconds.
echo   URL: http://127.0.0.1:5000     (close this window to stop)
echo.
start "" /min powershell -NoProfile -Command "Start-Sleep 8; Start-Process 'http://127.0.0.1:5000'"
"venv\Scripts\python.exe" "attendance_server.py"
pause
