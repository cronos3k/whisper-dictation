#!/bin/bash
# Whisper Dictation - Linux/Mac Run Script

echo "========================================"
echo "Starting Whisper Dictation Server"
echo "========================================"
echo ""

# Check if venv exists
if [ ! -d "venv" ]; then
    echo "ERROR: Virtual environment not found"
    echo "Please run ./setup.sh first"
    exit 1
fi

# Activate venv and run server
source venv/bin/activate

echo "Starting server on http://localhost:8080"
echo "Press Ctrl+C to stop"
echo ""

python server.py
