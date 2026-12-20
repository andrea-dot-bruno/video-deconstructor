@echo off
rem Apre l'interfaccia grafica di Video Deconstructor (basta un doppio clic su questo file).
cd /d "%~dp0"
if not exist "venv_lezione\Scripts\pythonw.exe" (
  echo Ambiente Python non trovato in venv_lezione\.
  echo Segui la sezione "Installazione" del README: py -3.12 -m venv venv_lezione e pip install -r requirements.txt
  pause
  exit /b 1
)
start "" "venv_lezione\Scripts\pythonw.exe" "gui_lezione.py"
