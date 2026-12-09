@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
if exist ".venv\Scripts\python.exe" goto local
if exist "..\work\venv\Scripts\python.exe" goto workspace
python -m venv .venv
if errorlevel 1 goto failed
:local
set "RUNNER=.venv\Scripts\python.exe"
goto check
:workspace
set "RUNNER=..\work\venv\Scripts\python.exe"
:check
if /i "%~1"=="--demo" goto check_core
"%RUNNER%" -c "import serial" >nul 2>&1
if errorlevel 1 goto install
:check_core
"%RUNNER%" -c "import fastapi,uvicorn,cv2,httpx,PIL,multipart" >nul 2>&1
if not errorlevel 1 goto start
:install
"%RUNNER%" -m pip install -r requirements.txt
if errorlevel 1 goto failed
:start
"%RUNNER%" -m refind %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo ReFind could not start. See the error above.
pause
exit /b 1
