@echo off
setlocal
cd /d "%~dp0"
title CODE-02 - Qwen 4 35B (Magnitude)

echo [*] Freeing the GPU (stopping llama-server if running)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\llama-server.ps1" stop >nul 2>&1

echo [*] Starting Magnitude service...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\magnitude.ps1" start
if errorlevel 1 (
    echo.
    echo [!] Could not start Magnitude. Press any key to close.
    pause >nul
    exit /b 1
)

echo [*] Launching CODE-02 with Qwen 4...
echo.
py main.py --provider magnitude %*
if errorlevel 1 (
    echo.
    echo [!] CODE-02 exited with an error. Press any key to close.
    pause >nul
)
endlocal
