@echo off
title Guitar Monitor
cd /d "%~dp0"

rem Find Python 3.9 or newer: the "py" launcher from python.org first, then "python" on PATH.
set "PY="
py -3 -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1 && set "PY=python"
if not defined PY goto nopython

rem First run only: install the libraries it needs (sound, plus ffmpeg for the optional camera).
%PY% -c "import sounddevice, numpy, imageio_ffmpeg" >nul 2>&1 || %PY% -m pip install --user --disable-pip-version-check --no-warn-script-location -r requirements.txt

%PY% guitar_web.py %*
if errorlevel 1 pause
exit /b

:nopython
echo.
echo  Guitar Monitor needs Python 3.9 or newer.
echo  Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH" while installing.
echo.
pause
