@echo off
setlocal

if exist "%~dp0sws-bridge-1bcp308\backend\main.py" (
    cd /d "%~dp0sws-bridge-1bcp308\backend"
) else if exist "%~dp0backend\main.py" (
    cd /d "%~dp0backend"
) else (
    echo [ERROR] Could not locate backend\main.py next to Launch_Project.bat.
    pause
    exit /b 1
)

if not exist "venv\Scripts\python.exe" (
    echo [SETUP] First-time setup: creating virtual environment and installing dependencies...
    where py >nul 2>&1 && (py -m venv venv) || (python -m venv venv)
    if errorlevel 1 (
        echo [ERROR] Python is not installed or not in PATH.
        pause
        exit /b 1
    )
    call venv\Scripts\activate.bat
    python -m pip install --upgrade pip
    pip install "fastapi[standard]" httpx
)

echo Starting Civic Interoperability Bridge (SWS-1BCP308)...

start "BRIDGE-8000" cmd /c "call venv\Scripts\activate.bat && python -m uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1"
start "KSPCB-8001" cmd /c "call venv\Scripts\activate.bat && set DEPT_MODE=KSPCB&& python -m uvicorn mock_portals:app --host 127.0.0.1 --port 8001"
start "BESCOM-8002" cmd /c "call venv\Scripts\activate.bat && set DEPT_MODE=BESCOM&& python -m uvicorn mock_portals:app --host 127.0.0.1 --port 8002"
start "FACTORIES-8003" cmd /c "call venv\Scripts\activate.bat && set DEPT_MODE=FACTORIES&& python -m uvicorn mock_portals:app --host 127.0.0.1 --port 8003"

timeout /t 5 /nobreak >nul
start "" "http://127.0.0.1:8000/ui/"

endlocal
