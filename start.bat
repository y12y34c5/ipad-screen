@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1

rem Pick a usable Python: local venv > py launcher > PATH python
set "PYCMD="
if exist ".venv\Scripts\python.exe" set PYCMD="%CD%\.venv\Scripts\python.exe"
if defined PYCMD goto picked

py -3.14 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3.14"
if defined PYCMD goto picked

py -3.13 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3.13"
if defined PYCMD goto picked

py -3.12 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3.12"
if defined PYCMD goto picked

py -3.11 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3.11"
if defined PYCMD goto picked

py -3.10 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3.10"
if defined PYCMD goto picked

set "PYCMD=python"

:picked
%PYCMD% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 (
    echo [SS01] Python 3.10+ not found.
    echo        Install Python from https://www.python.org/downloads/windows/
    echo        and enable "Add python.exe to PATH".
    pause
    exit /b 1
)

%PYCMD% -c "import numpy, cv2, dxcam, pynput" >nul 2>nul
if errorlevel 1 (
    echo [SS01] Installing Python packages from requirements.txt ...
    %PYCMD% -m pip install -r requirements.txt
    if errorlevel 1 goto fail
)

%PYCMD% server.py %*
if errorlevel 1 pause
exit /b 0

:fail
echo [SS01] pip install failed. Run manually:
echo        %PYCMD% -m pip install -r requirements.txt
echo        If the network is slow, add: -i https://pypi.tuna.tsinghua.edu.cn/simple
pause
exit /b 1
