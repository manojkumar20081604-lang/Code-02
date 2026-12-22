# Start/stop/status for the local Magnitude service that serves
# Qwen4 35B-A3B Uncensored from Hugging Face.
#
#   powershell -File tools\magnitude.ps1 start     # default
#   powershell -File tools\magnitude.ps1 status
#   powershell -File tools\magnitude.ps1 stop
#
# Requires the Magnitude CLI installed per-user (https://docs.magnitude.dev).
param(
    [ValidateSet('start', 'status', 'stop')]
    [string]$Action = 'start',
    [int]$Port = 10100
)
$ErrorActionPreference = 'Stop'

$base = "http://127.0.0.1:$Port"
$mag = Join-Path $env:LOCALAPPDATA 'Programs\Magnitude CLI\magnitude.exe'
$logDir = Join-Path $env:USERPROFILE '.magnitude\logs'

function Test-Healthy {
    try {
        $r = Invoke-WebRequest -Uri "$base/health" -TimeoutSec 2 -UseBasicParsing
        return $r.StatusCode -eq 200
    } catch { return $false }
}

switch ($Action) {
    'status' {
        if (Test-Healthy) {
            $models = ''
            try {
                $list = Invoke-RestMethod -Uri "$base/inference/v1/models" -TimeoutSec 3
                $models = ($list.data | ForEach-Object { $_.id }) -join ', '
            } catch {}
            Write-Output "Magnitude OK at $base (models: $models)"
        } else {
            Write-Output "Magnitude not running at $base"
            exit 1
        }
    }
    'stop' {
        $procs = Get-CimInstance Win32_Process |
            Where-Object { $_.Name -eq 'magnitude.exe' -and $_.CommandLine -match '\bserve\b' }
        if (-not $procs) {
            Write-Output 'Magnitude not running.'
            exit 0
        }
        foreach ($p in $procs) {
            # Only kill the outer wrapper; the service tree shuts down with it.
            & taskkill.exe /PID $p.ProcessId /T /F 2>$null | Out-Null
        }
        Write-Output 'Magnitude stopped.'
    }
    'start' {
        if (Test-Healthy) {
            Write-Output "Magnitude already running at $base"
            exit 0
        }
        if (-not (Test-Path $mag)) { throw "Magnitude CLI not found at $mag" }
        New-Item -ItemType Directory -Force -Path $logDir | Out-Null
        $proc = Start-Process -FilePath $mag -ArgumentList 'serve' `
            -RedirectStandardOutput (Join-Path $logDir 'serve.out.log') `
            -RedirectStandardError (Join-Path $logDir 'serve.err.log') `
            -WindowStyle Hidden -PassThru
        $ok = $false
        for ($i = 0; $i -lt 60; $i++) {
            Start-Sleep -Seconds 1
            if (Test-Healthy) { $ok = $true; break }
            if ($proc.HasExited) { break }
        }
        if (-not $ok) { throw "Magnitude failed to become healthy; see $logDir\serve.err.log" }
        Write-Output "Magnitude started (pid $($proc.Id)) at $base"
    }
}
