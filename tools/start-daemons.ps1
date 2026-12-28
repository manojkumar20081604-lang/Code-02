# CODE-02 daemon lifecycle (Phase 6): start/stop/status for Rust daemons.
#
#   powershell -File tools\start-daemons.ps1 start    # Rust daemons (default)
#   powershell -File tools\start-daemons.ps1 status
#   powershell -File tools\start-daemons.ps1 stop
#   powershell -File tools\start-daemons.ps1 start -Python   # Python fallback daemons
#
# Binaries: daemons\target\release\zt-*.exe (build: cargo +stable-x86_64-pc-windows-gnu build --release
# with tools\mingw\extracted\mingw64\bin on PATH).
# Ports: sys_control 7701, fs_ops 7702, net_ops 7703, memory_engine 7704.
# Logs/PIDs: data\logs\daemons\.
# Watchdog: optional -Watchdog restarts crashed daemons with backoff.
param(
    [ValidateSet('start', 'status', 'stop')]
    [string]$Action = 'start',
    [switch]$Python,
    [switch]$Watchdog,
    [int]$WatchdogMinutes = 0
)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$binDir = Join-Path $root 'daemons\target\release'
$py = Join-Path $env:USERPROFILE 'Documents\Projects\02\.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }
$logDir = Join-Path $root 'data\logs\daemons'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$daemons = @(
    @{ Name = 'sys_control';    Port = 7701; Exe = 'zt-sys-control.exe' },
    @{ Name = 'fs_ops';         Port = 7702; Exe = 'zt-fs-ops.exe' },
    @{ Name = 'net_ops';        Port = 7703; Exe = 'zt-net-ops.exe' },
    @{ Name = 'memory_engine';  Port = 7704; Exe = 'zt-memory-engine.exe' }
)

function Test-Port($Port) {
    $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    return $null -ne $c
}

function Test-DaemonPing($Port) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $client.Connect('127.0.0.1', $Port)
        $stream = $client.GetStream()
        $writer = New-Object System.IO.StreamWriter($stream)
        $reader = New-Object System.IO.StreamReader($stream)
        # NOTE: caller sets $script:PingDaemon per-daemon (frame must
        # target the daemon being probed or Rust rejects unknown_daemon).
        $target = if ($script:PingDaemon) { $script:PingDaemon } else { 'fs_ops' }
        $frame = "{`"id`":`"wd-ping`",`"target_daemon`":`"$target`",`"action`":`"ping`",`"timestamp`":0,`"payload`":{},`"auth`":`"`"}"
        $writer.WriteLine($frame); $writer.Flush()
        $task = $reader.ReadLineAsync()
        if (-not $task.Wait(3000)) { $client.Close(); return $false }
        $line = $task.Result
        $client.Close()
        return $line -match '"ok":true'
    } catch { return $false }
}

switch ($Action) {
    'status' {
        foreach ($d in $daemons) {
            $script:PingDaemon = $d.Name
            $up = Test-Port $d.Port
            $ping = if ($up) { Test-DaemonPing $d.Port } else { $false }
            Write-Output "$($d.Name) :$($d.Port) $(if ($ping) { 'OK (ping)' } elseif ($up) { 'listening (no ping reply)' } else { 'DOWN' })"
        }
    }
    'stop' {
        foreach ($d in $daemons) {
            $procs = Get-CimInstance Win32_Process | Where-Object { $_.Name -eq $d.Exe -or ($_.Name -eq 'python.exe' -and $_.CommandLine -match 'daemons\.server') }
            foreach ($p in $procs) {
                & taskkill.exe /PID $p.ProcessId /T /F 2>$null | Out-Null
                Write-Output "stopped $($d.Name) pid $($p.ProcessId)"
            }
        }
        Write-Output 'daemons stopped.'
    }
    'start' {
        foreach ($d in $daemons) {
            if (Test-Port $d.Port) {
                Write-Output "$($d.Name) already listening on :$($d.Port)"
                continue
            }
            if ($Python) {
                $proc = Start-Process -FilePath $py -ArgumentList @('-m', 'code02.daemons.server', '--daemon', $d.Name) `
                    -WorkingDirectory $root -WindowStyle Hidden -PassThru `
                    -RedirectStandardOutput (Join-Path $logDir "$($d.Name).out.log") `
                    -RedirectStandardError (Join-Path $logDir "$($d.Name).err.log")
                Write-Output "$($d.Name) (python) pid $($proc.Id) :$($d.Port)"
            } else {
                $exe = Join-Path $binDir $d.Exe
                if (-not (Test-Path $exe)) {
                    throw "missing $exe - build first: cargo +stable-x86_64-pc-windows-gnu build --release (in daemons\, MinGW bin on PATH). Or run with -Python for the Python daemons."
                }
                $proc = Start-Process -FilePath $exe -WorkingDirectory $root -WindowStyle Hidden -PassThru `
                    -RedirectStandardOutput (Join-Path $logDir "$($d.Name).out.log") `
                    -RedirectStandardError (Join-Path $logDir "$($d.Name).err.log")
                Write-Output "$($d.Name) (rust) pid $($proc.Id) :$($d.Port)"
            }
        }
        Start-Sleep -Seconds 2
        foreach ($d in $daemons) {
            $script:PingDaemon = $d.Name
            $ping = Test-DaemonPing $d.Port
            Write-Output "$($d.Name): $(if ($ping) { 'OK' } else { 'NOT responding yet - see data/logs/daemons' })"
        }
        if ($Watchdog) {
            Write-Output 'Watchdog: restarting crashed daemons with backoff (Ctrl+C to stop)...'
            $backoff = @{}
            $deadline = if ($WatchdogMinutes -gt 0) { (Get-Date).AddMinutes($WatchdogMinutes) } else { $null }
            while ($true) {
                if ($deadline -and (Get-Date) -gt $deadline) { break }
                foreach ($d in $daemons) {
                    $script:PingDaemon = $d.Name
                    if (-not (Test-DaemonPing $d.Port)) {
                        $n = 1
                        if ($backoff.ContainsKey($d.Name)) { $n = $backoff[$d.Name] + 1 }
                        $backoff[$d.Name] = $n
                        $wait = [Math]::Min(60, [Math]::Pow(2, [Math]::Min($n, 6)))
                        Write-Output "[watchdog] $($d.Name) down - restart #$n in ${wait}s"
                        Start-Sleep -Seconds $wait
                        & $PSCommandPath start -Python:$Python | Out-Null
                    } else {
                        $backoff[$d.Name] = 0
                    }
                }
                Start-Sleep -Seconds 15
            }
        }
    }
}
