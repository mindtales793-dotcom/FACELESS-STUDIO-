@echo off
chcp 65001 >nul
title Instalar Flow Agent
cd /d "%~dp0"

rem Versao fixa do projeto de terceiros https://github.com/kodelyx/flow-agent (conferida em 05/12/2026).
set "COMMIT=7d7abdd4da1a43954e49603dc2b9214229d891c6"
set "URL=https://github.com/kodelyx/flow-agent/archive/%COMMIT%.zip"

echo AVISO: o Flow Agent e um programa de terceiros que usa a SUA sessao do Google Flow.
echo Ele inclui um executavel (bin\flow-windows.exe) que o Faceless Studio nao controla.
echo Se possivel, use uma conta Google separada.
echo.
choice /c SN /m "Deseja continuar"
if errorlevel 2 exit /b 0

if exist "flow-agent-main\flow-agent\main.py" (
  echo O Flow Agent ja esta instalado em flow-agent-main.
  goto deps
)
if exist "flow-agent-main" (
  echo A pasta flow-agent-main existe mas esta incompleta. Apague-a e rode de novo.
  pause & exit /b 1
)

echo Baixando...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; Invoke-WebRequest -UseBasicParsing '%URL%' -OutFile 'flow-agent.zip'; Expand-Archive 'flow-agent.zip' -DestinationPath '.' -Force; Rename-Item 'flow-agent-%COMMIT%' 'flow-agent-main'; Remove-Item 'flow-agent.zip'"
if errorlevel 1 (
  echo Falha ao baixar ou extrair. Verifique a internet e tente novamente.
  pause & exit /b 1
)

:deps
if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv || python -m venv .venv
)
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt fastapi uvicorn pydantic httpx python-multipart
if errorlevel 1 (
  echo Falha ao instalar as dependencias.
  pause & exit /b 1
)

echo.
echo Instalado. Agora:
echo  1. Abra chrome://extensions, ligue o "Modo do desenvolvedor".
echo  2. "Carregar sem compactacao" e escolha: %CD%\flow-agent-main\flow-extension
echo  3. Abra https://labs.google/fx/tools/flow e faca login.
echo  4. Rode iniciar_flow_agent.bat e deixe as duas janelas abertas.
echo  5. No painel: aba Flow AI, ative o Flow Agent e clique em Testar conexao.
pause
