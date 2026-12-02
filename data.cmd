@echo off
setlocal
if exist "%~dp0.venv\Scripts\python.exe" (
  "%~dp0.venv\Scripts\python.exe" -B "%~dp0data.py" %*
) else (
  py -3.12 -B "%~dp0data.py" %*
)
exit /b %errorlevel%
