@echo off
rem R-fwd daily recorder. Windows Task Scheduler: every weekday 15:05 Pacific (= 18:05 Eastern).
rem Non-trading days exit automatically.
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
if not exist data\forward\logs mkdir data\forward\logs
".venv\Scripts\python.exe" -m fwd daily >> data\forward\logs\scheduler.log 2>&1
