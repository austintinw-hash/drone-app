@echo off
REM ===================================================================
REM  Zip the files that are safe to share (source, UI, docs, harness).
REM  .env, logs, photos, build output and the virtualenv stay behind.
REM  Result: DroneSurvey-share-YYYYMMDD.zip next to this file.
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

"%PY%" tools\make_share_zip.py %*
set "CODE=%ERRORLEVEL%"
echo.
if "%CODE%"=="0" (
    echo Done. Send the zip - it contains no .env and no API keys.
) else (
    echo Nothing was packaged. The reason is printed above.
)
pause
exit /b %CODE%
