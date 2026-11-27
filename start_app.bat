@echo off
REM ===================================================================
REM  Drone Survey - double-click me to open the app in your browser.
REM  Close the black window (or press Ctrl+C) to stop the server.
REM ===================================================================
setlocal
cd /d "%~dp0"

set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo.
    echo No virtual environment found. Creating one now ^(one time only^)...
    where py >nul 2>nul && (py -m venv .venv) || (python -m venv .venv)
    if not exist "%PY%" (
        echo.
        echo Could not create .venv. Install Python 3.10+ from python.org,
        echo tick "Add python.exe to PATH", then run this file again.
        pause
        exit /b 1
    )
)

echo Checking dependencies ^(this can take a minute the first time^)...
"%PY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo.
    echo Dependency install failed. Scroll up for the reason.
    pause
    exit /b 1
)

"%PY%" webapp.py %*

if errorlevel 1 (
    echo.
    echo The app stopped with an error. The message above explains why.
    pause
)
endlocal
