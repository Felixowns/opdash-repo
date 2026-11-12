@echo off
REM Start opdash. First run: pip install -r requirements.txt
cd /d "%~dp0"
python -m opdash --data-dir "%~dp0..\opdash-data" --open
pause
