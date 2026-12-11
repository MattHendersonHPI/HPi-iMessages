@echo off
setlocal
cd /d "%~dp0"

if not exist "%~dp0.venv\Scripts\pythonw.exe" (
    echo Could not find .venv\Scripts\pythonw.exe
    echo.
    echo From this folder, create the environment and install the libraries:
    echo     py -3 -m venv .venv
    echo     .venv\Scripts\python -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

rem pythonw opens the window without leaving a command prompt on screen.
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0export_imessages.py"
exit /b 0
