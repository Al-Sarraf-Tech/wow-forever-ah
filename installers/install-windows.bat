@echo off
REM Forever AH one-click installer for Windows (double-click me).
REM Installs the ForeverAHScanner addon into WoW Forever, creates companion.json
REM on first run, then starts the companion uploader.
REM
REM Options:
REM   --wow "PATH"     WoW Forever folder (the _forever_ folder, or the WoW folder containing it)
REM   --name NAME      contributor name saved in companion.json
REM   --server URL     server URL saved in companion.json (default https://forever-ah.appnest.cc)
REM   --token KEY      optional ingest API key saved in companion.json
REM   --skip-addon     do not install the addon
REM   --no-launch      install and configure only, do not start the companion
REM   --yes            never prompt; use detected values and defaults
setlocal EnableExtensions EnableDelayedExpansion
title Forever AH Installer
cd /d "%~dp0\.."
set "ROOT=%CD%"
set "ADDON_SRC=%ROOT%\addon\ForeverAHScanner"
set "CONFIG=%ROOT%\companion.json"
set "DEFAULT_SERVER=https://forever-ah.appnest.cc"
set "WOW_ARG="
set "NAME_ARG="
set "SERVER_ARG="
set "TOKEN_ARG="
set "HAVE_TOKEN=0"
set "SKIP_ADDON=0"
set "NO_LAUNCH=0"
set "ASSUME_YES=0"

:parse
if "%~1"=="" goto parsed
if /i "%~1"=="--wow" goto opt_wow
if /i "%~1"=="--name" goto opt_name
if /i "%~1"=="--server" goto opt_server
if /i "%~1"=="--token" goto opt_token
if /i "%~1"=="--skip-addon" set "SKIP_ADDON=1"
if /i "%~1"=="--no-launch" set "NO_LAUNCH=1"
if /i "%~1"=="--yes" set "ASSUME_YES=1"
if /i "%~1"=="-y" set "ASSUME_YES=1"
shift
goto parse
:opt_wow
set "WOW_ARG=%~2"
shift
shift
goto parse
:opt_name
set "NAME_ARG=%~2"
shift
shift
goto parse
:opt_server
set "SERVER_ARG=%~2"
shift
shift
goto parse
:opt_token
set "TOKEN_ARG=%~2"
set "HAVE_TOKEN=1"
shift
shift
goto parse
:parsed

echo.
echo Forever AH installer ^(Windows^)
echo ==============================

REM ------------------------------------------------------------- Python
set "PYEXE="
set "PYPRE="
where py >nul 2>nul && py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul && set "PYEXE=py" && set "PYPRE=-3"
if not defined PYEXE where python >nul 2>nul && python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul && set "PYEXE=python"
if defined PYEXE goto have_python
echo Python 3.9 or newer is required for the companion uploader and was not found.
echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
echo Then run this installer again.
pause
exit /b 1
:have_python

REM ------------------------------------------------------------- WoW folder
set "FOREVER="
if defined WOW_ARG call :normalize "%WOW_ARG%"
if defined WOW_ARG if not defined FOREVER echo The --wow path is not a WoW Forever folder.
if not defined WOW_ARG if "%SKIP_ADDON%"=="0" call :detect

if "%SKIP_ADDON%"=="1" goto addon_skip
if defined FOREVER goto addon_install
if "%ASSUME_YES%"=="1" goto addon_missing
echo.
echo Could not find WoW Forever automatically.
echo Enter the path to your _forever_ folder, for example:
echo   C:\Program Files ^(x86^)\World of Warcraft\_forever_
set "ANS="
set /p "ANS=WoW Forever folder (leave empty to skip the addon): "
if not defined ANS goto addon_missing
call :normalize "!ANS!"
if defined FOREVER goto addon_install
echo That folder does not look like WoW Forever.
goto addon_missing

:addon_skip
echo Skipping addon install ^(--skip-addon^).
goto config

:addon_missing
echo Addon not installed: no WoW Forever folder selected.
echo Copy addon\ForeverAHScanner into ^<WoW^>\_forever_\Interface\AddOns\ yourself,
echo or rerun with --wow "PATH".
goto config

:addon_install
set "DEST=%FOREVER%\Interface\AddOns"
if not exist "%ADDON_SRC%\" goto addon_src_missing
if not exist "%DEST%\" mkdir "%DEST%"
if exist "%DEST%\ForeverAHScanner\" rmdir /s /q "%DEST%\ForeverAHScanner"
REM Python copy handles paths containing parentheses, which break xcopy quoting
set "FAH_I_SRC=%ADDON_SRC%"
set "FAH_I_DST=%DEST%\ForeverAHScanner"
"%PYEXE%" %PYPRE% -c "import os,shutil; shutil.copytree(os.environ['FAH_I_SRC'], os.environ['FAH_I_DST'], dirs_exist_ok=True)"
if not exist "%DEST%\ForeverAHScanner\ForeverAHScanner.toc" goto addon_copy_failed
goto addon_copied
:addon_copied
echo Addon installed: %DEST%\ForeverAHScanner
goto config
:addon_copy_failed
echo Could not copy the addon to "%DEST%". Try running this installer as administrator.
goto config
:addon_src_missing
echo Addon source not found at "%ADDON_SRC%".
exit /b 1

REM ------------------------------------------------------------- config
:config
if not exist "%CONFIG%" goto config_new
echo Keeping existing companion.json
goto launch
:config_new
echo.
echo Companion setup ^(saved to companion.json; delete that file to be asked again^)
set "NAME=%NAME_ARG%"
if not defined NAME if "%ASSUME_YES%"=="0" set /p "NAME=Contributor name for the leaderboard (optional): "
set "SERVER=%SERVER_ARG%"
if not defined SERVER if "%ASSUME_YES%"=="0" set /p "SERVER=Server URL [%DEFAULT_SERVER%]: "
if not defined SERVER set "SERVER=%DEFAULT_SERVER%"
set "TOKEN=%TOKEN_ARG%"
if "%HAVE_TOKEN%"=="0" if "%ASSUME_YES%"=="0" set /p "TOKEN=API key (optional, press Enter to skip): "

set "FAH_I_SERVER=%SERVER%"
set "FAH_I_TOKEN=%TOKEN%"
set "FAH_I_NAME=%NAME%"
set "FAH_I_CONFIG=%CONFIG%"
"%PYEXE%" %PYPRE% -c "import json,os; s=os.environ.get('FAH_I_SERVER','').strip().rstrip('/'); s=s if s.startswith(('http://','https://')) else 'https://forever-ah.appnest.cc'; c={'server':s,'token':os.environ.get('FAH_I_TOKEN','').strip()}; n=os.environ.get('FAH_I_NAME','').strip(); c.update({'contributor':n} if n else {}); c.update({'interval':15,'paths':[]}); open(os.environ['FAH_I_CONFIG'],'w',encoding='utf-8').write(json.dumps(c,indent=2)+'\n'); print('Saved companion.json (server: '+s+')')"
set "WRITE_RC=%ERRORLEVEL%"
set "FAH_I_TOKEN="
if "%WRITE_RC%"=="0" goto launch
echo Could not write companion.json.
pause
exit /b 1

REM ------------------------------------------------------------- launch
:launch
echo.
echo Next: start WoW Forever, enable ForeverAHScanner on the character screen ^(AddOns^),
echo open the Auction House and run /fah scan. Type /reload after scanning so WoW
echo writes the prices to disk for the companion to upload.
if "%NO_LAUNCH%"=="0" goto do_launch
echo Companion not started ^(--no-launch^). Start it later with: %PYEXE% %PYPRE% -m companion.uploader
exit /b 0
:do_launch
echo.
echo Starting the companion uploader. Leave this window open while you play. Ctrl+C stops it.
"%PYEXE%" %PYPRE% -m companion.uploader
set "RC=%ERRORLEVEL%"
echo.
echo Uploader exited with code %RC%.
pause
exit /b %RC%

REM ------------------------------------------------------------- helpers
:normalize
REM Sets FOREVER if %1 is a _forever_ folder or a WoW folder containing one.
set "P=%~1"
if "%P%"=="" exit /b 0
if "%P:~-1%"=="\" set "P=%P:~0,-1%"
for %%I in ("%P%") do set "LEAF=%%~nxI"
if /i "%LEAF%"=="_forever_" if exist "%P%\" set "FOREVER=%P%"
if not defined FOREVER if exist "%P%\_forever_\" set "FOREVER=%P%\_forever_"
if not defined FOREVER if exist "%P%\Interface\" set "FOREVER=%P%"
exit /b 0

:detect
set "COUNT=0"
call :consider "%ProgramFiles(x86)%\World of Warcraft\_forever_"
call :consider "%ProgramFiles%\World of Warcraft\_forever_"
call :consider "%ProgramW6432%\World of Warcraft\_forever_"
call :consider "C:\Program Files (x86)\World of Warcraft\_forever_"
call :consider "C:\Program Files\World of Warcraft\_forever_"
call :consider "C:\World of Warcraft\_forever_"
call :consider "D:\World of Warcraft\_forever_"
call :consider "D:\Program Files (x86)\World of Warcraft\_forever_"
call :consider "D:\Games\World of Warcraft\_forever_"
call :consider "E:\World of Warcraft\_forever_"
call :consider "E:\Games\World of Warcraft\_forever_"
call :consider "%USERPROFILE%\World of Warcraft\_forever_"
if "%COUNT%"=="0" exit /b 0
if not "%COUNT%"=="1" goto detect_many
if "%ASSUME_YES%"=="1" goto detect_first
echo Found WoW Forever at: !CAND1!
set "ANS=y"
set /p "ANS=Use this folder? (y/n) [y]: "
if /i "!ANS!"=="n" exit /b 0
set "FOREVER=!CAND1!"
exit /b 0
:detect_first
set "FOREVER=!CAND1!"
exit /b 0
:detect_many
echo Found several WoW Forever folders:
for /l %%N in (1,1,%COUNT%) do echo   %%N^) !CAND%%N!
if "%ASSUME_YES%"=="1" goto detect_first_multi
set "ANS=1"
set /p "ANS=Pick a number [1]: "
if not defined ANS set "ANS=1"
for /l %%N in (1,1,%COUNT%) do if "%%N"=="!ANS!" set "FOREVER=!CAND%%N!"
if not defined FOREVER set "FOREVER=!CAND1!"
exit /b 0
:detect_first_multi
set "FOREVER=!CAND1!"
echo Using the first one. Use --wow "PATH" to choose another.
exit /b 0

:consider
set "D=%~1"
if not exist "%D%\" exit /b 0
for /l %%N in (1,1,%COUNT%) do if /i "!CAND%%N!"=="%D%" exit /b 0
set /a COUNT+=1
set "CAND%COUNT%=%D%"
exit /b 0
