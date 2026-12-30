@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run-social.ps1" %*
exit /b %ERRORLEVEL%
