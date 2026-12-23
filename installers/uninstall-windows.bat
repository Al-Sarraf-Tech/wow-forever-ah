@echo off
REM Forever AH uninstaller for Windows (double-click me, or run from cmd).
REM Removes the ForeverAHScanner addon, its saved prices, and companion.json.
REM Does not delete WoW, the repo source, or any other addon.
REM
REM Usage: installers\uninstall-windows.bat [options]
REM   --wow "PATH"     WoW Forever folder (the _forever_ folder, or the WoW folder containing it)
REM   --keep-config    leave companion.json in place
REM   -y, --yes        never prompt and do not pause
setlocal EnableExtensions
cd /d "%~dp0\.."
set "ROOT=%CD%"
set "CONFIG=%ROOT%\companion.json"

set "WOW_ARG="
set "KEEP_CONFIG=0"
set "ASSUME_YES=0"

:parse
if "%~1"=="" goto parsed
if /i "%~1"=="--wow" (
  set "WOW_ARG=%~2"
  shift
  shift
  goto parse
)
if /i "%~1"=="--keep-config" (
  set "KEEP_CONFIG=1"
  shift
  goto parse
)
if /i "%~1"=="-y" (
  set "ASSUME_YES=1"
  shift
  goto parse
)
if /i "%~1"=="--yes" (
  set "ASSUME_YES=1"
  shift
  goto parse
)
if /i "%~1"=="-h" goto help
if /i "%~1"=="--help" goto help
echo Unknown option: %~1
echo Run with --help for usage.
exit /b 2

:help
echo Removes the ForeverAHScanner addon, its saved prices, and companion.json.
echo Does not delete WoW or the repo source.
echo.
echo Usage: installers\uninstall-windows.bat [options]
echo   --wow "PATH"     WoW Forever folder
echo   --keep-config    leave companion.json in place
echo   -y, --yes        never prompt and do not pause
exit /b 0

:parsed
echo.
echo Forever AH uninstaller ^(Windows^)
echo ==================================

set "FOREVER="
if defined WOW_ARG call :normalize "%WOW_ARG%"
if defined WOW_ARG if not defined FOREVER (
  echo Not a WoW Forever folder: %WOW_ARG%
  call :finish 1
  exit /b 1
)
if not defined WOW_ARG if "%ASSUME_YES%"=="0" (
  set /p "WOW_ARG=WoW Forever folder (leave empty to skip the addon): "
  if defined WOW_ARG call :normalize "%WOW_ARG%"
  if defined WOW_ARG if not defined FOREVER (
    echo Not a WoW Forever folder: %WOW_ARG%
    call :finish 1
    exit /b 1
  )
)

if not defined FOREVER goto skip_addon
set "DEST=%FOREVER%\Interface\AddOns\ForeverAHScanner"
if exist "%DEST%\" (
  rmdir /s /q "%DEST%"
  if exist "%DEST%\" (
    echo Could not remove "%DEST%". Try running this uninstaller as administrator.
    call :finish 1
    exit /b 1
  )
  echo Removed addon: %DEST%
) else (
  echo Addon was not installed at %DEST%
)
if exist "%FOREVER%\WTF\" (
  for /f "delims=" %%F in ('dir /s /b "%FOREVER%\WTF\ForeverAHScanner.lua" 2^>nul') do (
    del /f /q "%%F"
    echo Removed saved prices: %%F
  )
)
goto config

:skip_addon
echo Addon not removed: no WoW Forever folder given. Pass --wow "PATH".

:config
if "%KEEP_CONFIG%"=="1" (
  echo Left companion.json in place ^(--keep-config^).
  goto done
)
if exist "%CONFIG%" (
  del /f /q "%CONFIG%"
  if exist "%CONFIG%" (
    echo Could not remove "%CONFIG%"
    call :finish 1
    exit /b 1
  )
  echo Removed %CONFIG%
) else (
  echo No companion.json at %CONFIG%
)

:done
echo Forever AH has been uninstalled from this copy.
call :finish 0
exit /b 0

:finish
if "%ASSUME_YES%"=="0" pause
exit /b %~1

:normalize
set "P=%~1"
if "%P%"=="" exit /b 0
if "%P:~-1%"=="\" set "P=%P:~0,-1%"
for %%I in ("%P%") do set "LEAF=%%~nxI"
if /i "%LEAF%"=="_forever_" if exist "%P%\" set "FOREVER=%P%"
if not defined FOREVER if exist "%P%\_forever_\" set "FOREVER=%P%\_forever_"
if not defined FOREVER if exist "%P%\Interface\" set "FOREVER=%P%"
if not defined FOREVER if exist "%P%\WTF\" set "FOREVER=%P%"
exit /b 0
