@echo off
cd /d "%~dp0"
echo Starting Clipper on http://localhost:8000 ...
echo Press Ctrl+C to stop.
echo.
start "" "http://localhost:8000"
python -m uvicorn app:app --host 127.0.0.1 --port 8000 --no-access-log
pause
