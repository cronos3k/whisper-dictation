@echo off
REM Whisper Dictation - Windows Run Script

echo ========================================
echo Starting Whisper Dictation Server
echo ========================================
echo.

REM Check if venv exists
if not exist venv (
    echo ERROR: Virtual environment not found
    echo Please run setup.bat first
    pause
    exit /b 1
)

REM Activate venv and run server
call venv\Scripts\activate.bat

echo Starting server on http://localhost:8080
echo Press Ctrl+C to stop
echo.

python server.py
