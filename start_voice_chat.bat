@echo off
rem Voice chat prototype launcher (Windows). Window stays open even on error.
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [setup] Creating local venv .venv ...
  py -3 -m venv .venv || python -m venv .venv
  echo [setup] Installing faster-whisper (local speech-to-text) and sounddevice (microphone recording) ...
  ".venv\Scripts\python.exe" -m pip install --upgrade pip
  ".venv\Scripts\python.exe" -m pip install faster-whisper sounddevice
)

if not exist ".venv\Scripts\python.exe" (
  echo [error] Python venv could not be created. Is Python 3 installed?
  goto :end
)

".venv\Scripts\python.exe" voice_chat.py %*
echo.
echo [exit code: %ERRORLEVEL%]

:end
pause
