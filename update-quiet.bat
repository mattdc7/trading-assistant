@echo off
rem Called by the launchers: get the latest version from GitHub before starting.
cd /d "%~dp0"
for /f %%i in ('git rev-parse HEAD') do set BEFORE=%%i
git pull --ff-only -q
if errorlevel 1 (
  echo Could not download the update; starting the version already installed.
  exit /b 0
)
for /f %%i in ('git rev-parse HEAD') do set AFTER=%%i
if "%BEFORE%"=="%AFTER%" exit /b 0
echo Installing the new version...
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
pushd ui
call npm ci --no-audit --no-fund
call npm run build
popd
exit /b 0
