@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PY=%PYTHON_EXE%"
if not defined PY set "PY=python"
"%PY%" src\main.py %*
pause
