@echo off
REM Start regular Google Chrome with a dedicated jobautomation profile + remote debugging (CDP) port.
REM Double-click once, then log into LinkedIn, Workday and Google inside the window that opens.
REM Keep this Chrome window open while using /fill, /refer and /ref-sync: the bot attaches via
REM AUTOFILL_CDP_URL=http://127.0.0.1:9222 and reuses every login (no fresh sandboxed browser).
REM Inside Chrome open chrome://settings/onStartup and choose "Continue where you left off".
start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="%~dp0data\browser_profile" --no-first-run --no-default-browser-check
