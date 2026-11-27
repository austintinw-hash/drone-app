@echo off
REM ===================================================================
REM  Build DroneSurvey.exe
REM  Result: dist\DroneSurvey\DroneSurvey.exe
REM  To share the app, zip the whole dist\DroneSurvey folder.
REM ===================================================================
setlocal
cd /d "%~dp0"

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo.
    echo No virtual environment found. Run start_app.bat once first,
    echo or create one with:  python -m venv .venv
    pause
    exit /b 1
)

echo Installing dependencies...
"%PY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt -r requirements-build.txt
if errorlevel 1 (
    echo Dependency install failed. Scroll up for the reason.
    pause
    exit /b 1
)

echo.
echo Building the icon...
"%PY%" tools\make_icon.py
if errorlevel 1 (
    echo Could not draw the icon. The build would still work without it,
    echo but the .exe would have a plain icon. Stopping so you can see why.
    pause
    exit /b 1
)

REM PyInstaller replaces dist\DroneSurvey itself, but on Windows a folder that
REM OneDrive or antivirus is still scanning can refuse to be deleted. Clear it
REM here with a few retries so the build does not fail halfway through.
echo.
echo Clearing the previous build...
set "TRIES=0"
:clean_build
if not exist build goto clean_dist
rmdir /s /q build 2>nul
if not exist build goto clean_dist
set /a TRIES+=1
if %TRIES% GEQ 5 goto locked
timeout /t 2 /nobreak >nul
goto clean_build

:clean_dist
set "TRIES=0"
:clean_dist_retry
if not exist "dist\DroneSurvey" goto build
rmdir /s /q "dist\DroneSurvey" 2>nul
if not exist "dist\DroneSurvey" goto build
set /a TRIES+=1
if %TRIES% GEQ 5 goto locked
timeout /t 2 /nobreak >nul
goto clean_dist_retry

:locked
echo.
echo Could not remove an old build folder - something is still using it.
echo Close any running DroneSurvey.exe (and the black window it opened),
echo pause OneDrive syncing for a minute, then run this again.
pause
exit /b 1

:build
echo.
echo Building the app (this takes a few minutes)...
"%PY%" -m PyInstaller --noconfirm DroneSurvey.spec
if errorlevel 1 (
    echo.
    echo Build failed. The messages above show the missing piece.
    pause
    exit /b 1
)

echo.
echo ===================================================================
echo   Done: dist\DroneSurvey\DroneSurvey.exe
echo.
echo   Double-click that file to run the app.
echo   To give it to someone else, zip the WHOLE dist\DroneSurvey folder
echo   (delete dist\DroneSurvey\.env first if you put your keys in it).
echo   On first run it creates .env next to the .exe - put your keys there.
echo ===================================================================
pause
endlocal
