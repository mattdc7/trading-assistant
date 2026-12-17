@echo off
rem Pull the latest version from GitHub and reinstall packages.
cd /d "%~dp0"
git pull
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
cd ui
call npm ci
call npm run build
echo Updated.
pause
