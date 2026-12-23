@echo off
setlocal DisableDelayedExpansion
set "MODOT_PREVIEW_HOME=%LOCALAPPDATA%\Modot\frontend-showcase"
if not defined MODOT_PREVIEW_PORT set "MODOT_PREVIEW_PORT=18802"
call "%~dp0Modot-Preview.bat" %*
exit /b %errorlevel%
