@echo off
setlocal

REM Run from this script's directory so relative paths always work.
cd /d "%~dp0"

set "VENV_PY=.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [INFO] .venv not found. Running setup.bat...
    call "%~dp0setup.bat"
    if errorlevel 1 (
        echo [ERROR] Setup failed.
        exit /b 1
    )
)

REM Optional one-shot dependency install/update.
REM Usage: run_gui.bat --setup
if /I "%~1"=="--setup" (
    shift
    call "%~dp0setup.bat"
    if errorlevel 1 (
        echo [ERROR] Setup failed.
        exit /b 1
    )
)

if not exist "reactor_plotter.py" (
    echo [ERROR] gui.py was not found.
    exit /b 1
)

REM Useful runtime defaults.
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

echo [INFO] Launching Reactor Pressure Data Analyzer...
"%VENV_PY%" "reactor_plotter.py" %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo [ERROR] Program exited with code %EXIT_CODE%.
)

exit /b %EXIT_CODE%
