@echo off
cd /d "%~dp0"
echo Starting Twiggy Genie at http://127.0.0.1:8000/
echo Keep this window open while using Genie. To stop, press Ctrl+C.
python run_local.py
pause
