@echo off
rem Launcher for cmd and PowerShell: runs the script beside it with the py launcher, else python.
where /q py
if errorlevel 1 goto python
py -3 "%~dp0cairn" %*
exit /b %errorlevel%
:python
python "%~dp0cairn" %*
exit /b %errorlevel%
