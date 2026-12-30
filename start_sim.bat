@echo off
REM ===================================================================
REM  PX4 simulator + QGroundControl - start both and wait until ready.
REM  Double-click me, or run:  start_sim.bat [--no-pause]
REM  Closes by itself when ready; QGroundControl stays open.
REM ===================================================================
setlocal EnableExtensions
cd /d "%~dp0"

set "DISTRO=Ubuntu-24.04"
set "CONTAINER=px4sitl"
set "IMAGE=docker.io/px4io/px4-sitl:latest"
set "QGC=C:\Program Files\QGroundControl\bin\QGroundControl.exe"

set "PAUSE_AT_END=1"
if /I "%~1"=="--no-pause" set "PAUSE_AT_END="
if /I "%~2"=="--no-pause" set "PAUSE_AT_END="

echo ======================================================================
echo   PX4 SIMULATOR + QGROUNDCONTROL
echo ======================================================================

where wsl >nul 2>nul
if errorlevel 1 (
    echo   !! WSL is not installed, or wsl.exe is not on PATH.
    goto fail
)

echo   [1/3] PX4 container
wsl -d %DISTRO% -u root -- podman start %CONTAINER% >nul 2>nul
if errorlevel 1 (
    wsl -d %DISTRO% -u root -- podman ps --format "{{.Names}}" 2>nul | %SystemRoot%\System32\findstr.exe /I /C:"%CONTAINER%" >nul
    if errorlevel 1 (
        echo         no container yet - creating it once
        wsl -d %DISTRO% -u root -- podman run -d --name %CONTAINER% --network=host --add-host=host.docker.internal:127.0.0.1 %IMAGE%
        if errorlevel 1 (
            echo   !! podman could not create the container.
            goto fail
        )
    ) else (
        echo         already running
    )
) else (
    echo         started
)

echo   [2/3] waiting for PX4 on port 18570
set "PX4_READY="
for /L %%i in (1,1,45) do (
    if not defined PX4_READY (
        wsl -d %DISTRO% -u root -- ss -lun 2>nul | %SystemRoot%\System32\findstr.exe /C:":18570" >nul
        if not errorlevel 1 (
            set "PX4_READY=1"
        ) else (
            >nul %SystemRoot%\System32\ping.exe -n 3 127.0.0.1
        )
    )
)
if not defined PX4_READY (
    echo   !! PX4 did not open port 18570 within 90 seconds.
    echo      Check the container:  wsl -d %DISTRO% -u root -- podman ps
    goto fail
)
echo         listening

echo   [3/3] QGroundControl
REM tools\start_qgc.ps1 leaves a QGC that has a window alone. A QGC process
REM that is still there without a window is closed first: it holds the
REM single-instance lock, and the next start then says "a second instance is
REM already running" and opens nothing. The script starts QGC outside this
REM console too, so closing this window leaves QGC open.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_qgc.ps1" -Exe "%QGC%"
if errorlevel 2 (
    echo   !! The old QGroundControl process would not close.
    echo      End QGroundControl in Task Manager, then run this file again.
    goto fail
)
if errorlevel 1 (
    echo   !! QGroundControl could not be started automatically.
    echo      Install it, or open it from the Start menu, then try again.
    goto fail
)

set "QGC_READY="
for /L %%i in (1,1,25) do (
    if not defined QGC_READY (
        netstat -ano 2>nul | %SystemRoot%\System32\findstr.exe /C:":14550" >nul
        if not errorlevel 1 (
            set "QGC_READY=1"
        ) else (
            >nul %SystemRoot%\System32\ping.exe -n 3 127.0.0.1
        )
    )
)
if not defined QGC_READY (
    echo   !! QGC is open but not listening on UDP 14550 after 50 seconds.
    echo      In QGC add the UDP link by hand: Application Settings ^>
    echo      Comm Links ^> Add, port 14550, then Connect.
    goto fail
)
echo         listening

echo.
echo   Ready:
echo     PX4             port 18570 listening
echo     QGroundControl  UDP 14550 listening
echo.
echo   The vehicle should show Ready / Hold in QGC within a few seconds.
echo   Stop PX4 with stop_sim.bat. QGroundControl stays open.
echo.
exit /b 0

:fail
echo.
echo   Something did not start. See "If something does not work" in
echo   commands.txt section 5.
echo.
if defined PAUSE_AT_END pause
exit /b 1
