@echo off
REM ===================================================================
REM  Stop the PX4 simulator. QGroundControl is left open on purpose.
REM  Double-click me, or run:  stop_sim.bat [remove] [--force]
REM  Closes by itself when finished.
REM ===================================================================
setlocal EnableExtensions
cd /d "%~dp0"

set "DISTRO=Ubuntu-24.04"
set "CONTAINER=px4sitl"

echo ======================================================================
echo   STOP PX4 SIMULATOR
echo ======================================================================

where wsl >nul 2>nul
if errorlevel 1 (
    echo   !! WSL is not installed, or wsl.exe is not on PATH.
    goto fail
)

set "QGC_RUNNING="
tasklist /FI "IMAGENAME eq QGroundControl.exe" 2>nul | %SystemRoot%\System32\findstr.exe /I /C:"QGroundControl.exe" >nul
if not errorlevel 1 set "QGC_RUNNING=1"

if not defined QGC_RUNNING goto proceed
if /I "%~1"=="--force" goto proceed
if /I "%~2"=="--force" goto proceed
if /I "%~3"=="--force" goto proceed

echo.
echo   NOTE: QGroundControl is running.
echo   Stopping PX4 drops the MAVLink link, and QGC 5.1.5 can hang
echo   when that happens - it may need to be closed and reopened.
echo   start_sim.bat starts it again after PX4 is ready.
echo.
set "ANSWER="
set /p "ANSWER=  Stop PX4 anyway? [y/N] "
if /I not "%ANSWER%"=="y" (
    echo.
    echo   Cancelled - the simulator was left running.
    exit /b 0
)

:proceed

if /I "%~1"=="remove" (
    echo   Removing the container ...
    wsl -d %DISTRO% -u root -- podman rm -f %CONTAINER%
    if errorlevel 1 (
        echo   !! Could not remove it - it may already be gone.
        goto fail
    )
    echo         removed - the next start_sim.bat creates it again
) else (
    echo   Stopping the container ...
    wsl -d %DISTRO% -u root -- podman stop %CONTAINER%
    if errorlevel 1 (
        echo   !! Could not stop it - it may already be stopped or gone.
        goto fail
    )
    echo         stopped - the container is kept for the next start
)

echo.
echo   QGroundControl was left open. Close its window when you are done.
echo.
exit /b 0

:fail
echo.
exit /b 1
