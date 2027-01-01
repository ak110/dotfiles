@echo off
rem NOTE: Linux pair -> bin/ssh-keygen-default
rem pyfltr: allow-comment(òAìÆêÊ)
setlocal EnableExtensions

call :detect_default %*
if "%USE_DEFAULT%"=="1" goto :run_default
ssh-keygen %*
exit /b %ERRORLEVEL%

:run_default
ssh-keygen -t ecdsa -b 384 %*
exit /b %ERRORLEVEL%

:detect_default
setlocal EnableDelayedExpansion
set "RES=1"
set "SKIP_NEXT=0"
:scan
if not "%~1"=="" goto :has_arg
if not [%1]==[""] goto :done_scan
:has_arg
set "ARG=%~1"
if "!SKIP_NEXT!"=="1" (
    set "SKIP_NEXT=0"
    shift
    goto :scan
)
if "!ARG!"=="--" goto :done_scan
if "!ARG!"=="--help" (
    set "RES=0"
    goto :done_scan
)
if not "!ARG:~0,1!"=="-" (
    shift
    goto :scan
)
set "OPTS=!ARG:~1!"
:optloop
if "!OPTS!"=="" (
    shift
    goto :scan
)
set "CH=!OPTS:~0,1!"
set "OPTS=!OPTS:~1!"
if "!CH!"=="?" (
    set "RES=0"
    goto :done_scan
)
for %%c in (t b A B D F G H K L M Q R T Y c e i k l p r s u y h) do (
    if "!CH!"=="%%c" (
        set "RES=0"
        goto :done_scan
    )
)
for %%c in (C E I N O P V Z a f m n w z) do (
    if "!CH!"=="%%c" (
        if "!OPTS!"=="" set "SKIP_NEXT=1"
        shift
        goto :scan
    )
)
goto :optloop
:done_scan
endlocal & set "USE_DEFAULT=%RES%"
goto :eof
