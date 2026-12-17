@echo off
rem ============================================================
rem  XLDrivers - standalone avatar server launcher
rem  (desktop daily entry is desktop\start-desktop.bat)
rem  Pure ASCII on purpose: cmd.exe mangles non-ASCII batch text.
rem ============================================================
setlocal
cd /d "%~dp0"

rem Bundled ffmpeg first in PATH: server\app.py uses shutil.which("ffmpeg")
set "PATH=%~dp0tools\ffmpeg\bin;%PATH%"

if not defined XLDRIVERS_WEB_PORT set "XLDRIVERS_WEB_PORT=7861"
if not defined XLDRIVERS_WEB_HOST set "XLDRIVERS_WEB_HOST=0.0.0.0"
if not defined XLDRIVERS_AVATAR set "XLDRIVERS_AVATAR=model010-1080-short"
if not defined XLDRIVERS_VISUAL set "XLDRIVERS_VISUAL=model010-1080-short"

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] .venv not found. Run deploy-desktop.bat first.
  pause
  exit /b 1
)

netstat -ano | findstr ":%XLDRIVERS_WEB_PORT% " | findstr "LISTENING" >nul
if not errorlevel 1 (
  echo [INFO] Port %XLDRIVERS_WEB_PORT% is already listening. Open http://127.0.0.1:%XLDRIVERS_WEB_PORT%/ in a browser.
  pause
  exit /b 0
)

echo ============================================
echo  XLDrivers - Avatar server
echo  Local : http://127.0.0.1:%XLDRIVERS_WEB_PORT%/
echo  Embed : http://127.0.0.1:%XLDRIVERS_WEB_PORT%/?embed=1
echo  Stop  : Ctrl + C
echo ============================================
echo.

".venv\Scripts\python.exe" "server\app.py"

echo.
echo [XLDrivers] server stopped.
pause >nul
