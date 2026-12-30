@echo off
rem Launcher for cmd: runs the script beside it with the py launcher, else python.
setlocal disabledelayedexpansion
where /q $PATH:py.exe
if errorlevel 1 goto python
py.exe -3 "%~dp0cairn" %*
exit /b %errorlevel%
:python
python "%~dp0cairn" %*
exit /b %errorlevel%
