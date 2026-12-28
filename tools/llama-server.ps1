# Start/stop/status for the local llama.cpp server serving the HF GGUF.
#
#   powershell -File tools\llama-server.ps1 start     # default
#   powershell -File tools\llama-server.ps1 status
#   powershell -File tools\llama-server.ps1 stop
#
# Requires the prebuilt llama.cpp binaries in
# %LOCALAPPDATA%\Programs\llama.cpp and the GGUF in the repo root.
param(
    [ValidateSet('start', 'status', 'stop')]
    [string]$Action = 'start',
    [int]$Port = 8080,
    [int]$Ctx = 8192
)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $env:LOCALAPPDATA 'Programs\llama.cpp\llama-server.exe'
$model = Join-Path $root 'Qwen3.5-9B-Uncensored-HauhauCS-Aggressive-Q4_K_M.gguf'
$alias = 'qwen3.5-9b-uncensored'
$base = "http://127.0.0.1:$Port"
$logDir = Join-Path $root 'data'

function Test-Healthy {
    try {
        $h = Invoke-RestMethod -Uri "$base/health" -TimeoutSec 2
        return $h.status -eq 'ok'
    } catch { return $false }
}

switch ($Action) {
    'status' {
        if (Test-Healthy) {
            $models = (Invoke-RestMethod -Uri "$base/v1/models" -TimeoutSec 3).data.id -join ', '
            Write-Output "llama-server OK at $base (models: $models)"
        } else {
            Write-Output "llama-server not running at $base"
            exit 1
        }
    }
    'stop' {
        Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
        Write-Output 'llama-server stopped.'
    }
    'start' {
        if (Test-Healthy) {
            Write-Output "llama-server already running at $base"
            exit 0
        }
        if (-not (Test-Path $exe)) { throw "llama-server.exe not found at $exe" }
        if (-not (Test-Path $model)) { throw "GGUF not found at $model" }
        New-Item -ItemType Directory -Force -Path $logDir | Out-Null
        $serverArgs = @(
            '-m', "`"$model`"", '--alias', $alias,
            '--host', '127.0.0.1', '--port', "$Port",
            '-ngl', '99', '-c', "$Ctx", '--jinja', '--context-shift'
        )
        $proc = Start-Process -FilePath $exe -ArgumentList $serverArgs `
            -RedirectStandardOutput (Join-Path $logDir 'llama-server.out.log') `
            -RedirectStandardError (Join-Path $logDir 'llama-server.err.log') `
            -WindowStyle Hidden -PassThru
        $ok = $false
        for ($i = 0; $i -lt 60; $i++) {
            Start-Sleep -Seconds 2
            if (Test-Healthy) { $ok = $true; break }
            if ($proc.HasExited) { break }
        }
        if (-not $ok) { throw "llama-server failed to become healthy; see $logDir\llama-server.err.log" }
        Write-Output "llama-server started (pid $($proc.Id)) at $base, model '$alias'"
    }
}
