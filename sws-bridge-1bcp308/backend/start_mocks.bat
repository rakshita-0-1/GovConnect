@echo off
setlocal
cd /d "%~dp0"

if not exist "venv\Scripts\activate.bat" (
    echo [ERROR] venv not found in %CD%
    echo Create it first:
    echo     python -m venv venv
    echo     venv\Scripts\activate
    echo     pip install "fastapi[standard]" httpx
    pause
    exit /b 1
)

echo Starting mock legacy department servers...

start "KSPCB mock :8001" /min cmd /k "call venv\Scripts\activate.bat && set DEPT_MODE=KSPCB&& python -m uvicorn mock_portals:app --host 127.0.0.1 --port 8001"
start "BESCOM mock :8002" /min cmd /k "call venv\Scripts\activate.bat && set DEPT_MODE=BESCOM&& python -m uvicorn mock_portals:app --host 127.0.0.1 --port 8002"
start "FACTORIES mock :8003" /min cmd /k "call venv\Scripts\activate.bat && set DEPT_MODE=FACTORIES&& python -m uvicorn mock_portals:app --host 127.0.0.1 --port 8003"

echo.
echo   KSPCB     http://127.0.0.1:8001/docs   (kspcb.db)
echo   BESCOM    http://127.0.0.1:8002/docs   (bescom.db)
echo   FACTORIES http://127.0.0.1:8003/docs   (factories.db)
echo.

timeout /t 4 >nul
start "" http://127.0.0.1:8001/docs
start "" http://127.0.0.1:8002/docs
start "" http://127.0.0.1:8003/docs

endlocal