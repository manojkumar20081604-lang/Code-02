@echo off
setlocal
cd /d "%~dp0"
title CODE-02 - Qwen 3.5 9B (llama.cpp)

echo [*] Freeing memory (stopping Magnitude if running)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\magnitude.ps1" stop >nul 2>&1

echo [*] Starting local Qwen 3.5 9B server (llama.cpp)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\llama-server.ps1" start
if errorlevel 1 (
    echo.
    echo [!] Could not start llama-server. Press any key to close.
    pause >nul
    exit /b 1
)

echo [*] Launching CODE-02...
echo.
py main.py %*
if errorlevel 1 (
    echo.
    echo [!] CODE-02 exited with an error. Press any key to close.
    pause >nul
)
endlocal
