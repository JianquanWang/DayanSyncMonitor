@echo off
setlocal
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
pushd "%~dp0"
if errorlevel 1 exit /b 1
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" bootstrap.py run %*
) else (
    where py >nul 2>nul
    if errorlevel 1 (
        where python >nul 2>nul
        if errorlevel 1 (
            echo Python 3.10 or newer is required. Install Python from python.org.
            echo Enable the Python launcher or add Python to PATH, then run setup.bat.
            pause
            popd
            exit /b 1
        )
        python bootstrap.py run %*
    ) else (
        py -3 bootstrap.py run %*
    )
)
set "DAYAN_EXIT_CODE=%errorlevel%"
if not "%DAYAN_EXIT_CODE%"=="0" (
    echo.
    echo DayanSyncMonitor stopped with an error. See the message above.
    pause
)
popd
exit /b %DAYAN_EXIT_CODE%
