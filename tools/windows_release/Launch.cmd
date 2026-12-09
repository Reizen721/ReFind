@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"
set "PIP_NO_INDEX=1"
set "RUNNER=.venv\Scripts\python.exe"
if exist "%RUNNER%" goto check
py -3.12 -c "import sys,struct;sys.exit(not (sys.version_info[:2]==(3,12) and struct.calcsize('P')==8))" >nul 2>&1
if errorlevel 1 goto fallback
py -3.12 -m venv .venv
if errorlevel 1 goto failed
goto check
:fallback
python -c "import sys,struct;sys.exit(not (sys.version_info[:2]==(3,12) and struct.calcsize('P')==8))" >nul 2>&1
if errorlevel 1 goto needpython
python -m venv .venv
if errorlevel 1 goto failed
:check
"%RUNNER%" -m pip install --no-index --find-links=wheels --require-hashes -r requirements-win.lock > install.log 2>&1
if errorlevel 1 goto failed
if not "%~1"=="" goto custom
"%RUNNER%" -m refind --yahboom --camera-rotation 180 --bluetooth QT2595 --ipad
goto done
:custom
"%RUNNER%" -m refind %*
:done
if errorlevel 1 goto failed
exit /b 0
:needpython
echo Install 64-bit Python 3.12 for Windows, then open Launch.cmd again.
goto error
:failed
echo ReFind could not start. Check the message above and install.log in this folder.
:error
if "%~1"=="" pause
exit /b 1
