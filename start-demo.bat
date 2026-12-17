@echo off
rem Demo: fake prices and a simulated broker. Nothing reaches IBKR.
cd /d "%~dp0"
call update-quiet.bat
start "Trading Assistant engine (DEMO)" cmd /k ".venv\Scripts\python.exe -m engine.main --demo"
timeout /t 3 /nobreak >nul
cd ui
call npm start
