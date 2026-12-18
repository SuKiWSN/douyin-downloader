@echo off
rem Start the web page. Extra arguments go to server.py, e.g.  start.bat --port 9000
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" goto :run
echo [x] Not installed yet. Double-click install.bat first.
pause
exit /b 1
:run
set "PYTHONUTF8=1"
".venv\Scripts\python.exe" server.py %*
pause
