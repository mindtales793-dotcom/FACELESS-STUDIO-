@echo off
chcp 65001 >nul
title Flow Agent

set "PYTHON=%CD%\.venv\Scripts\python.exe"
set "DIR=%CD%\flow-agent-main\flow-agent"

echo Iniciando servidor Flow Agent...
start cmd /k "cd /d "%DIR%" && "%PYTHON%" main.py server"

timeout /t 3 >nul

echo Iniciando bridge Chrome...
start cmd /k "cd /d "%DIR%" && bin\flow-windows.exe bridge"

echo.
echo Pronto. Mantenha as duas janelas abertas.
pause
