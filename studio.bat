@echo off
rem Xenia360 Patch Studio (Windows). Sets itself up on first run, then opens.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo First run: setting up Patch Studio ^(a few minutes, needs internet once^)...
  py -3 -m venv .venv || python -m venv .venv
  .venv\Scripts\python -m pip install --quiet --upgrade pip
)
.venv\Scripts\python -m pip install --quiet -r tools\requirements.txt
if not exist tools\bin\x360dump.exe (
  echo Downloading the game unpacker ^(x360dump^)...
  if not exist tools\bin mkdir tools\bin
  powershell -NoProfile -Command "Invoke-WebRequest -UseBasicParsing -OutFile tools\bin\x360dump.exe https://github.com/xenia-360/xenia360-patches/releases/download/x360dump-v1.0.0/x360dump-windows-x86_64.exe"
)
start "" .venv\Scripts\pythonw.exe tools\studio.py
