@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "ARGOS_PY=python"
if exist "local\phase451-env\Scripts\python.exe" set "ARGOS_PY=local\phase451-env\Scripts\python.exe"
if exist ".venv\Scripts\python.exe" set "ARGOS_PY=.venv\Scripts\python.exe"
"%ARGOS_PY%" -B tools\run_intraday.py --menu
set "ARGOS_RESULT=%ERRORLEVEL%"
popd
pause
exit /b %ARGOS_RESULT%
