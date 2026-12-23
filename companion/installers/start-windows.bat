@echo off
REM Forever AH Companion - Windows launcher (double-click me)
setlocal EnableExtensions
title Forever AH Companion Uploader
cd /d "%~dp0\..\.."

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY if exist "%~dp0forever-ah-companion.exe" set "PY=%~dp0forever-ah-companion.exe"
if not defined PY if exist "%~dp0dist\forever-ah-companion.exe" set "PY=%~dp0dist\forever-ah-companion.exe"

if not defined PY (
  echo.
  echo   Python 3.9 or newer was not found.
  echo   Install it from https://www.python.org/downloads/  ^(tick "Add python.exe to PATH"^)
  echo   or use the standalone forever-ah-companion.exe.
  echo.
  pause
  exit /b 1
)

if not exist "companion.json" (
  echo First run: let's set up your server.
  %PY% -m companion.uploader --setup %*
) else (
  %PY% -m companion.uploader %*
)
set "RC=%ERRORLEVEL%"
echo.
echo Uploader exited with code %RC%.
pause
exit /b %RC%

