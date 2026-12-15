@echo off
py -3 "%~dp0roteador.py" --abrir-orca --workspace "%~dp0."
if errorlevel 1 pause
