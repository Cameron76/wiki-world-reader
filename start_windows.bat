@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === The Marauder's Map — Wiki World Reader v0.11 (Windows) ===
where python >nul 2>nul
if errorlevel 1 (
  echo python not found. Please install Python 3.10+ from https://www.python.org/
  pause
  exit /b 1
)
if not exist ".venv" (
  echo First-time setup: creating virtual environment...
  python -m venv .venv
)
call .venv\Scripts\activate.bat
python -c "import fastapi, uvicorn, httpx, yaml, mwparserfromhell" >nul 2>nul
if errorlevel 1 (
  echo First-time setup: installing Python dependencies...
  pip install -q --upgrade pip
  pip install -q -r requirements.txt
)
for /f %%i in ('python -c "import socket; print(next((p for p in range(8765,8780) if socket.socket().connect_ex(('127.0.0.1',p))!=0),8765))"') do set PORT=%%i
echo Starting local server at http://127.0.0.1:%PORT%
echo Close this window or press Ctrl+C to stop the game.
start "" "http://127.0.0.1:%PORT%"
uvicorn engine.server:app --host 127.0.0.1 --port %PORT%
pause
