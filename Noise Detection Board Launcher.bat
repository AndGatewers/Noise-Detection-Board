@echo off
setlocal
pushd "%~dp0" || exit /b 1

set "NDB_PYTHON=venv\Scripts\python.exe"
if not exist "%NDB_PYTHON%" set "NDB_PYTHON=.venv\Scripts\python.exe"
if not exist "%NDB_PYTHON%" (
    echo Ambiente virtuale non trovato. Percorsi previsti: venv o .venv.
    pause
    popd
    exit /b 1
)

"%NDB_PYTHON%" main.py
set "NDB_EXIT_CODE=%ERRORLEVEL%"
if not "%NDB_EXIT_CODE%"=="0" pause
popd
exit /b %NDB_EXIT_CODE%
