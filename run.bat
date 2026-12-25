@echo off
cd /d "%~dp0"
where py >nul 2>nul
if not errorlevel 1 (
    py "%~dp0run.py"
) else (
    python "%~dp0run.py"
)
if errorlevel 1 (
    echo.
    echo Nyx could not start. Check the message above.
    pause
)
