@echo off
rem NOTE: Linux pair -> bin/ssh-keygen-default
rem pyfltr: allow-comment(òAìÆêÊ)
setlocal EnableExtensions

set "USE_DEFAULT=1"
set "SKIP_NEXT=0"
call :scan %*

if "%USE_DEFAULT%"=="1" (
    ssh-keygen -t ecdsa -b 384 %*
) else (
    ssh-keygen %*
)
exit /b %ERRORLEVEL%

:scan
if "%~1"=="" (
    if not [%1]==[""] goto :eof
)
set "ARG=%~1"
if "%SKIP_NEXT%"=="1" (
    set "SKIP_NEXT=0"
    shift
    goto :scan
)
if "%ARG%"=="--" goto :eof
if "%ARG%"=="--help" (
    set "USE_DEFAULT=0"
    goto :eof
)
if not "%ARG:~0,1%"=="-" (
    shift
    goto :scan
)
set "OPTS=%ARG:~1%"
:optloop
if "%OPTS%"=="" (
    shift
    goto :scan
)
set "CH=%OPTS:~0,1%"
set "OPTS=%OPTS:~1%"
for %%c in (t b A B F H K L M Q R T Y c e i k l p r s u y h ?) do (
    if "%CH%"=="%%c" (
        set "USE_DEFAULT=0"
        goto :eof
    )
)
for %%c in (C D G I J N O P S U V W Z a f g m n w z) do (
    if "%CH%"=="%%c" (
        if "%OPTS%"=="" set "SKIP_NEXT=1"
        shift
        goto :scan
    )
)
goto :optloop
