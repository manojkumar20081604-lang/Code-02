# Start/stop/status for the local Qdrant semantic-memory server.
#
#   powershell -File tools\qdrant.ps1 start     # default
#   powershell -File tools\qdrant.ps1 status
#   powershell -File tools\qdrant.ps1 stop
#
# Binary: tools\qdrant\qdrant.exe (v1.21.0, ~31 MB zip).
# Data:   data\qdrant\storage (+ snapshots in data\qdrant\snapshots).
# CODE-02 degrades gracefully to SQLite when Qdrant is stopped.
param(
    [ValidateSet('start', 'status', 'stop')]
    [string]$Action = 'start',
    [int]$Port = 6333
)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $root 'tools\qdrant\qdrant.exe'
$storage = Join-Path $root 'data\qdrant\storage'
$snapshots = Join-Path $root 'data\qdrant\snapshots'
$logDir = Join-Path $root 'data\qdrant'
$base = "http://127.0.0.1:$Port"

function Test-Healthy {
    try {
        $h = Invoke-RestMethod -Uri "$base/" -TimeoutSec 2
        return [string]$h.version -ne ''
    } catch { return $false }
}

switch ($Action) {
    'status' {
        if (Test-Healthy) {
            $collections = (Invoke-RestMethod -Uri "$base/collections" -TimeoutSec 3).result.collections.count
            Write-Output "Qdrant OK at $base (collections: $collections)"
            Write-Output "  CODE-02 semantic recall: enabled"
        } else {
            Write-Output "Qdrant not running at $base (CODE-02 falls back to SQLite keyword memory)"
            exit 1
        }
    }
    'stop' {
        $procs = Get-CimInstance Win32_Process |
            Where-Object { $_.Name -eq 'qdrant.exe' }
        if (-not $procs) {
            Write-Output 'Qdrant not running.'
            exit 0
        }
        foreach ($p in $procs) {
            & taskkill.exe /PID $p.ProcessId /T /F 2>$null | Out-Null
        }
        Write-Output 'Qdrant stopped (SQLite memory still works).'
    }
    'start' {
        if (Test-Healthy) {
            Write-Output "Qdrant already running at $base"
            exit 0
        }
        if (-not (Test-Path $exe)) {
            throw "qdrant.exe not found at $exe — download https://github.com/qdrant/qdrant/releases (qdrant-x86_64-pc-windows-msvc.zip) into tools\qdrant\"
        }
        New-Item -ItemType Directory -Force -Path $storage, $snapshots, $logDir | Out-Null
        $env:QDRANT__STORAGE__STORAGE_PATH = $storage
        $env:QDRANT__STORAGE__SNAPSHOTS_PATH = $snapshots
        $proc = Start-Process -FilePath $exe `
            -RedirectStandardOutput (Join-Path $logDir 'qdrant.out.log') `
            -RedirectStandardError (Join-Path $logDir 'qdrant.err.log') `
            -WindowStyle Hidden -PassThru
        $ok = $false
        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Seconds 1
            if (Test-Healthy) { $ok = $true; break }
            if ($proc.HasExited) { break }
        }
        if (-not $ok) {
            throw "Qdrant failed to become healthy; see $logDir\qdrant.err.log"
        }
        Write-Output "Qdrant started (pid $($proc.Id)) at $base — storage: $storage"
    }
}
