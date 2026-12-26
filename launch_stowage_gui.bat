@echo off
set "ROOT_DIR=%~dp0"
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
cd /d "%ROOT_DIR%"
where pythonw >nul 2>&1
if %errorlevel% equ 0 (
    start "" pythonw -m stowage_assistant gui --monster 2 --round 1
) else (
    start "" python -m stowage_assistant gui --monster 2 --round 1
)
exit /b
