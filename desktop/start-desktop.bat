@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
rem ROOT points to the project root (XLDrivers). Use absolute paths so the
rem service can start from any working directory.
set "ROOT=%~dp0.."
rem Add bundled ffmpeg to PATH so server/app.py shutil.which("ffmpeg") works
if exist "%ROOT%\tools\ffmpeg\bin\ffmpeg.exe" set "PATH=%ROOT%\tools\ffmpeg\bin;%PATH%"

echo ============================================
echo  XLDrivers - Desktop Transparent Avatar
echo ============================================
echo.
rem Brain: local WorkBuddy CLI (see server\workbuddy_cli.py and
rem config\config.json -> workbuddy_api). No external master needed.
echo Brain: local WorkBuddy CLI (config\config.json)

rem --- Start the avatar service on 7861 first ---
rem Always restart the 7861 service on desktop launch: an old server process
rem may still be running stale code from before an update (health alone cannot
rem tell old code from new), so stop whatever is listening on 7861 first.
for /f "tokens=5" %%P in ('netstat -ano ^| findstr ":7861 " ^| findstr "LISTENING"') do (
  echo        Stopping old service on 7861 (PID %%P^)
  taskkill /F /PID %%P >nul 2>&1
)
set /a FREE_TRIES=0
:wait_free
netstat -ano | findstr ":7861 " | findstr "LISTENING" >nul
if errorlevel 1 goto start_svc
set /a FREE_TRIES+=1
if %FREE_TRIES% GEQ 8 goto svc_busy
timeout /t 1 /nobreak >nul
goto wait_free
:svc_busy
echo [ERROR] Port 7861 is still in use. Run as administrator if the old service is elevated.
pause
exit /b 1
:start_svc

echo [1/2] Starting service on 7861 ...
start "XLDrivers-Server" /D "%ROOT%" "%ROOT%\.venv\Scripts\python.exe" "%ROOT%\server\app.py"
set /a SVC_TRIES=0
:wait
timeout /t 1 >nul
set /a SVC_TRIES+=1
set "SVC_OK=0"
for /f "delims=" %%H in ('curl -s --max-time 2 http://127.0.0.1:7861/api/health 2^>nul ^| findstr /C:"workbuddy"') do set "SVC_OK=1"
if "%SVC_OK%"=="1" goto svc_ready
if %SVC_TRIES% LSS 30 goto wait
echo [ERROR] Service did not become ready on 7861 (workbuddy health check).
pause
exit /b 1

:svc_ready
echo [1/2] Desktop service 7861 ready

rem --- Critical: clear NODE mode variable, or Electron starts as plain Node ---
set "ELECTRON_RUN_AS_NODE="

echo [2/2] Starting desktop window ...
if not exist "node_modules\electron\dist\electron.exe" (
  echo [ERROR] Electron not found. Run: npm install
  pause
  exit /b 1
)

"node_modules\electron\dist\electron.exe" .

echo.
echo [EXIT] Desktop window closed
endlocal
