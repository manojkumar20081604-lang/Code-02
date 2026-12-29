# Install/remove CODE-02 logon autostart (Phase 6.5, video-inspired:
# Startup-folder .bat -> our proven launcher shortcut instead).
#
#   powershell -File tools\install-autostart.ps1            # install
#   powershell -File tools\install-autostart.ps1 -Remove    # uninstall
#
# Plants "CODE-02 (02).lnk" in the per-user Startup folder pointing at
# tools\launch-02.vbs (engines-up check + HUD). Per-user only — no
# admin rights needed.
param([switch]$Remove)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$startup = [Environment]::GetFolderPath('Startup')
$linkPath = Join-Path $startup 'CODE-02 (02).lnk'
$vbs = Join-Path $root 'tools\launch-02.vbs'

if ($Remove) {
    if (Test-Path $linkPath) {
        Remove-Item $linkPath -Force
        Write-Output "Removed autostart: $linkPath"
    } else {
        Write-Output "Autostart not installed (nothing to remove)."
    }
    exit 0
}

if (-not (Test-Path $vbs)) {
    throw "launcher not found: $vbs"
}

$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut($linkPath)
$lnk.TargetPath = "$env:WINDIR\System32\wscript.exe"
$lnk.Arguments = "`"$vbs`""
$lnk.WorkingDirectory = $root
$lnk.Description = 'CODE-02 (02) autostart'
$avatar = Join-Path $root 'assets\avatar-02.jpg'
if (Test-Path $avatar) { $lnk.IconLocation = "$avatar,0" }
$lnk.Save()

Write-Output "Autostart installed: $linkPath"
Write-Output "02 will open at every logon (engines checked first)."
Write-Output "Remove anytime: powershell -File tools\install-autostart.ps1 -Remove"
