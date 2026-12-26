@echo off
setlocal
title Network Management - local entry
set "PROJECT_DIR=%~dp0"
set "PYTHON=%PROJECT_DIR%.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo Python virtual environment not found.
  echo Create project\.venv and install requirements first; see project\README.md.
  pause
  exit /b 1
)
"%PYTHON%" "%PROJECT_DIR%deploy\open_dashboard.py" %*
set "launch_code=%errorlevel%"
if not "%launch_code%"=="0" (
  echo.
  echo Launcher failed. Read the message above; press any key to close.
  pause >nul
)
exit /b %launch_code%
