@echo off
setlocal
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
pushd "%~dp0"
if errorlevel 1 exit /b 1
where py >nul 2>nul
if errorlevel 1 (
    where python >nul 2>nul
    if errorlevel 1 (
        echo Python 3.10 or newer is required. Install Python from python.org.
        echo Enable the Python launcher or add Python to PATH.
        pause
        popd
        exit /b 1
    )
    python bootstrap.py setup %*
) else (
    py -3 bootstrap.py setup %*
)
set "DAYAN_EXIT_CODE=%errorlevel%"
if "%DAYAN_EXIT_CODE%"=="0" (
    echo.
    echo Setup complete. Double-click launch.bat to start DayanSyncMonitor.
)
pause
popd
exit /b %DAYAN_EXIT_CODE%
