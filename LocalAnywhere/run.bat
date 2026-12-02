@echo off
rem LocalAnywhere launcher - uses the portable Python 3.11 from your tools folder.
rem Put this whole folder inside E:\ST_PORTABLE_TOOLS (next to ffmpeg, ollama, xampp ...)
setlocal
cd /d "%~dp0"
set "TOOLS=%~dp0.."
set "PY=%TOOLS%\python\PythonPortable\python.exe"
if not exist "%PY%" set "PY=%TOOLS%\python\python.exe"
if not exist "%PY%" (
  echo Portable Python not found. Edit run.bat and set PY to your python.exe
  pause
  exit /b 1
)
echo Using %PY%
"%PY%" server.py
pause
