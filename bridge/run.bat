@echo off
setlocal
if not exist .venv\Scripts\python.exe (
  echo Missing virtual environment. Run install.bat first.
  pause
  exit /b 1
)
if not exist .env (
  echo Missing .env. Copy .env.example to .env and configure API keys.
  pause
  exit /b 1
)
.venv\Scripts\python.exe -m uvicorn bridge:app --host 127.0.0.1 --port 8787
