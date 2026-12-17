@echo off
rem IBKR PAPER trading. Start IB Gateway and log in on Paper Trading first.
rem Orders are sent only when you press entry/exit keys in the app.
cd /d "%~dp0"
call update-quiet.bat
set /p SYMBOL=Ticker to trade (e.g. F): 
start "Risk Engine" cmd /k ".venv\Scripts\python.exe -m engine.risk.service"
timeout /t 2 /nobreak >nul
start "Trading Assistant engine (PAPER)" cmd /k ".venv\Scripts\python.exe -m engine.main --paper --symbol %SYMBOL%"
timeout /t 5 /nobreak >nul
cd ui
call npm start
