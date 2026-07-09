@echo off
cd /d "%~dp0"
title Bimodal Attendance (Group 2) - Installer

echo ============================================================
echo   Bimodal Attendance - Group 2
echo   Fingerprint (R503) + Speaker ID (ECAPA-TDNN)
echo   First-time installer
echo ============================================================
echo.
echo This creates a local Python environment and downloads about
echo 1 GB of packages. Expect 10-20 minutes on a first run.
echo.

REM ------------------------------------------------------------
REM  1. Locate Python 3.12 (the only version these pins build on)
REM ------------------------------------------------------------
set "PY="
py -3.12 -c "import sys" >nul 2>&1 && set "PY=py -3.12"
if not defined PY (
    python -c "import sys; sys.exit(0 if sys.version_info[:2]==(3,12) else 1)" >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo [X] Python 3.12 was not found.
    echo.
    echo     Install it from:
    echo       https://www.python.org/downloads/release/python-3120/
    echo     Tick "Add python.exe to PATH" during setup, then reopen
    echo     this window and run install.bat again.
    echo.
    pause
    exit /b 1
)
echo [1/5] Python 3.12 found.

REM ------------------------------------------------------------
REM  2. Virtual environment
REM ------------------------------------------------------------
if not exist "venv\Scripts\python.exe" (
    echo [2/5] Creating virtual environment...
    %PY% -m venv venv
    if errorlevel 1 (
        echo [X] Could not create the virtual environment.
        pause
        exit /b 1
    )
) else (
    echo [2/5] Virtual environment already exists - reusing it.
)
set "VPY=venv\Scripts\python.exe"

"%VPY%" -m pip install --upgrade pip --quiet
if errorlevel 1 (
    echo [X] Could not upgrade pip. Check your internet connection.
    pause
    exit /b 1
)

REM ------------------------------------------------------------
REM  3. PyTorch first, from the CPU wheel index.
REM     Order matters: installing torch before speechbrain stops
REM     pip from pulling the multi-GB CUDA build off PyPI.
REM ------------------------------------------------------------
echo [3/5] Installing PyTorch (CPU build, ~250 MB)...
"%VPY%" -m pip install torch==2.11.0 torchaudio==2.11.0 --index-url https://download.pytorch.org/whl/cpu
if errorlevel 1 (
    echo [X] PyTorch install failed.
    echo     Retry - pip resumes from what it already downloaded.
    pause
    exit /b 1
)

REM ------------------------------------------------------------
REM  4. Everything else
REM ------------------------------------------------------------
echo [4/5] Installing the remaining packages...
"%VPY%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [X] Package install failed.
    pause
    exit /b 1
)

REM ------------------------------------------------------------
REM  5. Verify the imports the server actually performs at boot
REM ------------------------------------------------------------
echo [5/5] Verifying the installation...
"%VPY%" -c "import flask, serial, torch, torchaudio, speechbrain, soundfile, numpy, pandas, openpyxl; print('   all imports OK, torch', torch.__version__)"
if errorlevel 1 (
    echo [X] Verification failed - something did not install cleanly.
    pause
    exit /b 1
)

where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo.
    echo [!] ffmpeg is not on PATH. The web app does not need it, but
    echo     building a voice gallery from .aac/.m4a files does.
    echo     Optional:  winget install Gyan.FFmpeg
)

echo.
echo ============================================================
echo   Setup complete.
echo.
echo   Next:
echo     1) Wire and flash the ESP32-S3 - see
echo        Bimodal_Attendance_Group2.md section 2.
echo     2) Plug the board in, then double-click run_attendance.bat
echo        and open http://127.0.0.1:5000
echo.
echo   The ECAPA-TDNN voice model downloads from HuggingFace the
echo   first time the server starts, so keep internet on for that run.
echo ============================================================
echo.
pause
