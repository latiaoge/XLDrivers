@echo off
rem ============================================================
rem  XLDrivers - restart service and desktop window
rem  Pure ASCII on purpose: cmd.exe mangles non-ASCII batch text.
rem
rem  Stops the old 7861 service and Electron window, then calls
rem  start-desktop.bat. If the old service was started elevated
rem  by another user or an elevated process, run this
rem  script as administrator or the old process cannot be ended.
rem ============================================================
setlocal
cd /d "%~dp0"
set "ROOT=%~dp0.."
if not defined XLDRIVERS_WEB_PORT set "XLDRIVERS_WEB_PORT=7861"

echo [1/3] Closing desktop window ...
powershell -NoProfile -Command "Get-Process electron -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '*xldrivers*' } | Stop-Process -Force -ErrorAction SilentlyContinue"

echo [2/3] Stopping service on port %XLDRIVERS_WEB_PORT% ...
for /f "tokens=5" %%P in ('netstat -ano ^| findstr ":%XLDRIVERS_WEB_PORT% " ^| findstr "LISTENING"') do (
  taskkill /F /PID %%P >nul 2>&1
)
set /a TRIES=0
:wait_free
netstat -ano | findstr ":%XLDRIVERS_WEB_PORT% " | findstr "LISTENING" >nul
if errorlevel 1 goto start
set /a TRIES+=1
if %TRIES% GEQ 8 goto blocked
timeout /t 1 /nobreak >nul
goto wait_free

:blocked
echo [ERROR] Port %XLDRIVERS_WEB_PORT% is still in use. The old service may be
echo         running as administrator: right-click this script and choose
echo         "Run as administrator".
pause
exit /b 1

:start
echo [3/3] Starting service and desktop window ...
call "%~dp0start-desktop.bat"
