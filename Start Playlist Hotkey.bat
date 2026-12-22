@echo off
title Playlist Hotkey
cd /d "%~dp0"
if exist ".venv\ready.txt" goto run

set "PY=py -3"
%PY% -c "import sys, tkinter; sys.exit(sys.version_info < (3, 9))" >nul 2>nul
if not errorlevel 1 goto install
set "PY=python"
%PY% -c "import sys, tkinter; sys.exit(sys.version_info < (3, 9))" >nul 2>nul
if not errorlevel 1 goto install
echo Python 3.9 or newer is needed. Get it from https://www.python.org/downloads/
echo Then run this file again.
pause
exit /b 1

:install
echo First run: setting things up. This takes about a minute...
%PY% -m venv .venv
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check customtkinter==5.2.2 pillow
if errorlevel 1 goto failed
echo ok> ".venv\ready.txt"

:run
start "" ".venv\Scripts\pythonw.exe" playlist_hotkey.py
exit /b 0

:failed
echo.
echo Setup didn't finish. Check your internet connection and run this file again.
pause
exit /b 1
