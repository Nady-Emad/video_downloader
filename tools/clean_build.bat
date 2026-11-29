@echo off
REM Removes old build output robustly. Windows Defender, Explorer, a search indexer or a still-running exe can lock
REM files for a few seconds ("PermissionError: [WinError 32]"), so this closes the exe, retries, and only warns.
taskkill /f /im VideoDownloader.exe >nul 2>&1
call :remove "build"
call :remove "dist\VideoDownloader"
exit /b 0

:remove
set TRIES=0
:again
if not exist "%~1" exit /b 0
rmdir /s /q "%~1" >nul 2>&1
if not exist "%~1" exit /b 0
set /a TRIES+=1
if %TRIES% GEQ 6 goto locked
timeout /t 2 /nobreak >nul
goto again
:locked
echo WARNING: could not remove "%~1" (a program is holding a file in it). Close Explorer windows showing it.
exit /b 0
