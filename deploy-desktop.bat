@echo off
rem ============================================================
rem  XLDrivers - one-click deploy and run (Windows)
rem  Pure ASCII on purpose: cmd.exe mangles non-ASCII batch text
rem  and the script will look like it "flashes" and exits.
rem
rem  Usage:
rem    deploy-desktop.bat          deploy, then run
rem    deploy-desktop.bat mirror   deploy via Tsinghua PyPI mirror
rem    deploy-desktop.bat check    health check only, no changes
rem ============================================================
setlocal
cd /d "%~dp0"
set "ROOT=%~dp0"
set "MODE=install"
set "PIP_INDEX="

if /i "%~1"=="mirror" set "PIP_INDEX=--index-url https://pypi.tuna.tsinghua.edu.cn/simple"
if /i "%~1"=="check" set "MODE=check"

echo ============================================
echo  XLDrivers - Deploy
echo ============================================
echo.

rem ---------- 1. Python 3.11 ----------
echo [1/5] Checking Python 3.11 ...
py -3.11 -c "import sys; sys.exit(0 if sys.version_info[:2]==(3,11) else 1)" >nul 2>nul
if not errorlevel 1 (
  set "PY=py -3.11"
  goto :py_ok
)
python -c "import sys; sys.exit(0 if sys.version_info[:2]==(3,11) else 1)" >nul 2>nul
if not errorlevel 1 (
  set "PY=python"
  goto :py_ok
)
echo [ERROR] Python 3.11 (64-bit) not found.
echo         Install from https://www.python.org/downloads/release/python-3119/
echo         Then re-run this script.
pause
exit /b 1
:py_ok
echo        Python 3.11 OK

rem ---------- 2. virtual env ----------
echo [2/5] Preparing Python virtual env ...
if not exist ".venv\Scripts\python.exe" (
  if /i "%MODE%"=="check" (
    echo        MISSING: .venv ^(run without "check" to create it^)
    pause
    exit /b 1
  )
  echo        Creating .venv ...
  %PY% -m venv .venv
  if errorlevel 1 goto :fail
)

if /i "%MODE%"=="check" goto :skip_install
echo        Upgrading pip ...
".venv\Scripts\python.exe" -m pip install --upgrade pip %PIP_INDEX%
if errorlevel 1 goto :fail
echo        Installing Python packages from requirements.txt ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt %PIP_INDEX%
if errorlevel 1 goto :fail
:skip_install

echo        Verifying imports ...
".venv\Scripts\python.exe" -c "import flask, requests, aiohttp, edge_tts, onnxruntime, funasr_onnx, faster_whisper, numpy, google.protobuf; print('       imports OK')"
if errorlevel 1 (
  echo [ERROR] Python packages incomplete. Re-run without "check".
  pause
  exit /b 1
)

rem ---------- 3. Node.js / npm ----------
echo [3/5] Checking Node.js and npm ...
where node >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Node.js not found. Install Node.js 18+ LTS and re-run.
  pause
  exit /b 1
)
where npm >nul 2>nul
if errorlevel 1 (
  echo [ERROR] npm not found. Reinstall Node.js with npm included.
  pause
  exit /b 1
)

if /i "%MODE%"=="check" goto :skip_npm
echo        Installing Electron (this may take a while) ...
cd /d "%ROOT%desktop"
call npm install
if errorlevel 1 goto :fail
cd /d "%ROOT%"
:skip_npm

if not exist "desktop\node_modules\electron\dist\electron.exe" (
  echo [ERROR] Electron not installed. Run without "check" to install it.
  pause
  exit /b 1
)
echo        Node.js / Electron OK

rem ---------- 4. required files ----------
echo [4/5] Checking required files ...
set "MISSING=0"
call :need "client\index.html"
call :need "client\app.js"
call :need "server\app.py"
call :need "models\live_hubert.onnx"
call :need "models\model010-1080-short.onnx"
call :need "models\faster-whisper-small\model.bin"
call :need "assets\model010-1080-short\meta.json"
call :need "assets\model010-1080-short\loop-green.mp4"
call :need "requirements.txt"
call :need "desktop\main.js"
call :need "desktop\preload.js"
call :need "desktop\renderer\index.html"
call :need "desktop\renderer\host.js"
call :need "desktop\renderer\host.css"
call :need "desktop\bar\index.html"
call :need "desktop\bar\bar.css"
call :need "desktop\bar\bar.js"
call :need "desktop\start-desktop.bat"
call :need "server\key.py"
call :need "server\workbuddy_cli.py"
call :need "server\speech_text.py"
call :need "server\local_llm.py"
call :need "server\brain_router.py"
call :need "server\app_catalog.py"
call :need "server\hotkey.py"
call :need "server\screen.py"
call :need "server\desktop_actions.py"
call :need "server\desktop_exec.py"
call :need "server\computer_use.py"
call :need "server\ui_candidates.py"
call :need "config\config.json"
if "%MISSING%"=="1" (
  echo [ERROR] Some required files are missing.
  pause
  exit /b 1
)
goto :after_need
:need
if not exist "%~1" (
  echo        MISSING: %~1
  set "MISSING=1"
) else (
  echo        OK: %~1
)
exit /b 0
:after_need

rem ---------- 5. ffmpeg (optional, microphone only) ----------
echo [5/5] Checking ffmpeg (microphone only) ...
if exist "%ROOT%tools\ffmpeg\bin\ffmpeg.exe" (
  set "PATH=%ROOT%tools\ffmpeg\bin;%PATH%"
  echo        Bundled ffmpeg found
) else (
  where ffmpeg >nul 2>nul
  if not errorlevel 1 (
    echo        ffmpeg found in PATH
  ) else (
    echo        WARNING: ffmpeg not found.
    echo                 Typing chat works; microphone needs ffmpeg.
  )
)

if /i "%MODE%"=="check" (
  echo.
  echo [DONE] Health check finished.
  pause
  exit /b 0
)

echo.
echo ============================================
echo  Deploy finished. Starting desktop avatar ...
echo ============================================
call "%ROOT%desktop\start-desktop.bat"
exit /b 0

:fail
echo [ERROR] Deployment failed at the step above.
pause
exit /b 1
