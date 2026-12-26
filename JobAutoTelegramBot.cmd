@echo off
REM Starts the JobAuto Telegram link bot + daily auto-draft daemon (no admin needed).
REM Double-click this file if the bot is not running, then send /fill <url> in Telegram.
cd /d "C:/Users/bhave/WorkBuddy AI/2026-12-25-19-42-55/jobautomation"
start "" "C:/Users/bhave/WorkBuddy AI/2026-12-25-19-42-55/jobautomation/.venv/Scripts/pythonw.exe" -m jobautomation.cli bot
