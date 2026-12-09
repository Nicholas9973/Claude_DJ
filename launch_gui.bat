@echo off
rem Start Music DJ: the GUI and the Discord bot, from the project's virtual environment.
rem If it's already running, just open it in the browser. Closing this window stops it.
rem (Port 8765 is the [gui] port in config.toml; change it here too if you change it there.)

cd /d "%~dp0"
title Music DJ

netstat -ano | findstr /r /c:":8765 .*LISTENING" >nul
if %errorlevel%==0 (
    start "" http://127.0.0.1:8765
    exit /b 0
)

if not exist ".venv\Scripts\python.exe" (
    echo The virtual environment is missing. Create it with:
    echo     python -m venv .venv
    echo     .venv\Scripts\python -m pip install -r requirements.txt
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -m music_agent.gui
if errorlevel 1 pause
