@echo off
setlocal
title Qwen 4 35B - Magnitude

rem Standalone daily-use launcher for Qwen 4 via Magnitude (not CODE-02).
rem Frees the GPU from llama-server, starts the Magnitude service, then
rem opens the Magnitude chat app in the default browser.

echo [*] Freeing the GPU (stopping llama-server if running)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\llama-server.ps1" stop >nul 2>&1

echo [*] Starting Magnitude...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\magnitude.ps1" start
if errorlevel 1 (
    echo.
    echo [!] Could not start Magnitude. Press any key to close.
    pause >nul
    exit /b 1
)

echo [*] Opening Magnitude...
start "" "http://127.0.0.1:10100"
endlocal
