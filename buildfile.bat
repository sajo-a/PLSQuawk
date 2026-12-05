@echo off
rem PLSQuawk - The PL/SQL to English Translator: one-step setup.
rem Creates a private Python environment in .venv, installs PLSQuawk into it and adds a
rem "PLSQuawk" shortcut to your Desktop and Start menu. Run it again at any time to repair or update.
setlocal
cd /d "%~dp0"

echo.
echo PLSQuawk setup
echo ==============
echo.

rem --- find Python 3.11 or newer (the py launcher first, then python on PATH)
set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1 && set "PY=py -3"
if not defined PY (
    python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo Python 3.11 or newer was not found.
    echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH",
    echo then run buildfile.bat again.
    goto :fail
)
echo Using: %PY%

rem --- the private environment
if not exist ".venv\Scripts\python.exe" (
    echo Creating the Python environment in .venv ...
    %PY% -m venv .venv || goto :fail
)

rem --- install PLSQuawk and its libraries into it (downloads them from PyPI)
echo Installing PLSQuawk and its libraries ...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --quiet . || goto :fail
".venv\Scripts\python.exe" -m plsql_translator.cli --version || goto :fail

rem --- the shortcut
echo Adding the PLSQuawk shortcut ...
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install_shortcut.ps1" || goto :fail

echo.
echo Done. Double-click PLSQuawk on your Desktop or in the Start menu to begin.
echo From PowerShell you can also run: .venv\Scripts\plsql-translator --help
goto :end

:fail
echo.
echo Setup did not finish. Read the message above, fix it and run buildfile.bat again.
endlocal
pause
exit /b 1

:end
endlocal
pause
exit /b 0
