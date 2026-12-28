@echo off
REM Starts the JobAuto Telegram link bot + daily auto-draft daemon (no admin needed).
REM Double-click this file if the bot is not running, then send /fill <url> in Telegram.
cd /d "C:/Users/bhave/WorkBuddy AI/2026-12-25-19-42-55/jobautomation"
REM Never inherit IDE/agent node hooks into the daemon: the Playwright driver is a plain node
REM script and a --require shim tied to a dead session makes it exit with
REM "Connection closed while reading from the driver".
set "NODE_OPTIONS="
set "NODE_PATH="
set "CODEBUDDY_SESSION_ID="
set "CLAUDE_SESSION_ID="
set "CODEBUDDY_SAFE_DELETE_ENABLED="
set "CODEBUDDY_SAFE_DELETE_SANDBOX="
set "CODEBUDDY_BROKERED_FS_HOOK_ENABLED="
set "PYTHONPATH="
set "PYTHONSTARTUP="
set "PYTHONHOME="
set "PYTHONEXECUTABLE="
start "" "C:/Users/bhave/WorkBuddy AI/2026-12-25-19-42-55/jobautomation/.venv/Scripts/pythonw.exe" -m jobautomation.cli bot
