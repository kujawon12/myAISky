@echo off
rem Start the myAISky server (creates .venv on first run)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    python -m venv .venv || goto :error
)
".venv\Scripts\python.exe" -c "import fastapi, uvicorn, requests, pydantic" 2>nul || (
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :error
)
echo Dashboard: http://127.0.0.1:8000
".venv\Scripts\python.exe" -m uvicorn backend.main:app --reload --reload-dir backend
goto :eof
:error
echo Setup failed.
pause
