@echo off
chcp 65001 >nul
setlocal
title A5 Tecnologia - Agente Serial Balanca 8217 (2400 bps)
set "A5_VPS_URL=https://a5painel.cloud"
set "A5_SERIAL_BAUDRATE=2400"
set "A5_SCALE_MODEL=8217"
cd /d "%~dp0"
:loop
python "%~dp0agente_serial_8217_tv.py"
timeout /t 3 /nobreak >nul
goto loop
