@echo off
setlocal
for /f "delims=" %%A in ('cd /d "%~dp0.." ^& cd') do set "SCRIPT_DIR=%%A"
set "SCRIPT=%SCRIPT_DIR%\agent_toolkit\atk.py"
rem cmd.exe cuts the arguments at a newline and expands percent signs. batch_arguments.py restores them from this.
setlocal EnableDelayedExpansion
set "AGENT_TOOLKIT_BATCH_COMMAND_LINE=!CMDCMDLINE!"
setlocal DisableDelayedExpansion

set "LAUNCHER=%USERPROFILE%\.local\bin\atk-launcher.exe"
if not exist "%LAUNCHER%" goto portable
"%LAUNCHER%" "%SCRIPT_DIR%" --prepare-if-missing "%SCRIPT%" %*
exit /b %ERRORLEVEL%

:portable
if not defined LOCALAPPDATA set "LOCALAPPDATA=%USERPROFILE%\AppData\Local"
uv run --cache-dir "%LOCALAPPDATA%\agent-toolkit\Cache\launch-uv-cache" --no-config --no-project --python 3.15 python "%SCRIPT_DIR%\scripts\launch.py" --prepare-if-missing "%SCRIPT%" %*
exit /b %ERRORLEVEL%
