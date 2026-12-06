@echo off
chcp 65001 >nul
title Flow Agent
cd /d "%~dp0"

set "PYTHON=%CD%\.venv\Scripts\python.exe"
set "DIR=%CD%\flow-agent-main\flow-agent"

if not exist "%DIR%\main.py" (
  echo O Flow Agent ainda nao esta instalado. Rode INSTALAR_FLOW_AGENT_WINDOWS.bat primeiro.
  pause & exit /b 1
)
if not exist "%PYTHON%" (
  echo Ambiente .venv nao encontrado. Rode INSTALAR_FLOW_AGENT_WINDOWS.bat primeiro.
  pause & exit /b 1
)
if not exist "%DIR%\bin\flow-windows.exe" (
  echo Aviso: bin\flow-windows.exe nao foi encontrado. O antivirus pode ter removido o arquivo.
)

echo Iniciando servidor Flow Agent...
start "Flow Agent - servidor" cmd /k "cd /d "%DIR%" && "%PYTHON%" main.py server"

timeout /t 3 >nul

echo Iniciando bridge com o Chrome...
start "Flow Agent - bridge" cmd /k "cd /d "%DIR%" && bin\flow-windows.exe bridge"

echo Abrindo o Google Flow no Chrome (entre com a sua conta se pedir)...
start "" "https://labs.google/fx/tools/flow"

echo.
echo Pronto. Mantenha as duas janelas pretas abertas e a aba do Flow aberta no Chrome.
echo No app: aba Flow AI, ative o Flow Agent e clique em Testar conexao.
echo Para diagnosticar problemas: abra um terminal em "%DIR%" e rode: bin\flow-windows.exe doctor
pause
