@echo off
title FPL Alpha Pro Server
cd /d C:\fpl-alpha-pro
start "" cmd /k "python main.py"
timeout /t 4 /nobreak >nul
start http://127.0.0.1:8000