@echo off
rem NOTE: Linux pair -> bin/ssh-keygen-default
rem pyfltr: allow-comment(˜A“®æ)
ssh-keygen -t ecdsa -b 384 %*
exit /b %ERRORLEVEL%
