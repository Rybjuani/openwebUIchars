@echo off
setlocal
py -3.12 -m venv .venv
if errorlevel 1 (
  echo Failed to create Python 3.12 virtual environment.
  pause
  exit /b 1
)
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\pip.exe install -r requirements.txt
if not exist .env (
  copy .env.example .env >nul
  echo Created .env from .env.example. Edit .env and add your keys before running run.bat.
)
echo Done.
pause
