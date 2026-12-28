@echo off
setlocal

REM Run from this script's directory so relative paths always work.
cd /d "%~dp0"

set "VENV_PY=.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [INFO] .venv not found. Creating virtual environment...
    where py >nul 2>nul
    if %ERRORLEVEL% EQU 0 (
        py -m venv .venv
    ) else (
        where python >nul 2>nul
        if errorlevel 1 (
            echo [ERROR] Python 3 was not found. Install Python and try again.
            exit /b 1
        )
        python -m venv .venv
    )

    if errorlevel 1 (
        echo [ERROR] Failed to create .venv.
        exit /b 1
    )
)

echo [INFO] Upgrading pip...
"%VENV_PY%" -m pip install --upgrade pip
if errorlevel 1 (
    echo [ERROR] pip upgrade failed.
    exit /b 1
)

if not exist "requirements.txt" (
    echo [ERROR] requirements.txt was not found.
    exit /b 1
)

echo [INFO] Installing dependencies from requirements.txt...
"%VENV_PY%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Dependency installation failed.
    exit /b 1
)

if not exist "config_local.json" (
    if not exist "config_default.json" (
        echo [ERROR] config_default.json was not found.
        exit /b 1
    )
    echo [INFO] Creating local config file from the default...
    copy /y "config_default.json" "config_local.json" >nul
    if errorlevel 1 (
        echo [ERROR] Failed to create config_local.json.
        exit /b 1
    )
)

echo.
echo Setup complete.
<<<<<<< Updated upstream
echo You can run the app with:
echo     run_gui.bat
=======
echo Run the application with:
echo     run_gui.bat

exit /b 0
>>>>>>> Stashed changes
