@echo off
rem One-click setup for Windows.
rem   install.bat          normal install
rem   install.bat mirror   use mirrors inside mainland China (pip: Tsinghua, browser: npmmirror)
setlocal
cd /d "%~dp0"

set "PIP_ARGS="
if /i "%~1"=="mirror" goto :use_mirror
if /i "%~1"=="--mirror" goto :use_mirror
goto :find_python
:use_mirror
set "PIP_ARGS=-i https://pypi.tuna.tsinghua.edu.cn/simple"
set "PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright"
echo [*] Using China mirrors

:find_python
set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul && set "PY=py -3"
if defined PY goto :have_python
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul && set "PY=python"
if defined PY goto :have_python
echo [x] Python 3.9 or newer was not found.
echo     Install it from https://www.python.org/downloads/
echo     and tick "Add python.exe to PATH" in the installer, then run install.bat again.
goto :fail

:have_python
echo [*] Using %PY%
if exist ".venv\Scripts\python.exe" goto :have_venv
echo [*] Creating virtual environment .venv
%PY% -m venv .venv || goto :fail
:have_venv
set "VPY=.venv\Scripts\python.exe"

echo [*] Installing Python packages (playwright, pillow)
"%VPY%" -m pip install --upgrade pip %PIP_ARGS% >nul || goto :fail
"%VPY%" -m pip install -r requirements.txt %PIP_ARGS% || goto :fail

echo [*] Checking browser
"%VPY%" check_env.py chrome >nul 2>nul && goto :browser_ok
echo [*] Google Chrome not found, downloading Playwright Chromium (about 150 MB)
"%VPY%" -m playwright install chromium || goto :fail
"%VPY%" check_env.py >nul || goto :browser_fail
goto :done
:browser_ok
echo [*] Found Google Chrome, will use it
goto :done

:browser_fail
echo [x] The browser could not start. Install Google Chrome and try again: https://www.google.com/chrome/
goto :fail

:done
echo.
echo [OK] Setup finished. Double-click start.bat to open the web page (http://127.0.0.1:8765).
pause
exit /b 0

:fail
echo.
echo [x] Setup failed, see the messages above.
pause
exit /b 1
