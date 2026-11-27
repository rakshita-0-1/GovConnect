@echo off
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8000,8001,8002,8003 -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }"
echo All Civic Interoperability Bridge servers stopped.
timeout /t 2 >nul
