@echo off
setlocal
pushd "%SystemDrive%\"
if errorlevel 1 exit /b 1
uv run --cache-dir "%LOCALAPPDATA%\agent-toolkit\atk-hook-uv-cache" --no-config --no-project --python 3.15 python "%~dp0atk-hook" %*
set "result=%ERRORLEVEL%"
if not "%result%"=="0" set "result=1"
popd
exit /b %result%
