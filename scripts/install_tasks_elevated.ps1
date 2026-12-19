# One-click elevation launcher for install_tasks.ps1. A UAC prompt appears;
# approve it, then read logs\tasks-install.log for the result.
# ASCII only (cp936 constraint on BOM-less .ps1).

param(
    [string]$Root = "",
    [int]$IntervalMinutes = 0,
    [string]$BackupDest = "",
    [string]$BackupAt = "",
    [switch]$VerifyOnly,
    [switch]$DryRun,
    [switch]$Uninstall
)

if (-not $Root) { $Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path }
$inner = Join-Path $Root "scripts\_run_tasks_install.ps1"
if (-not (Test-Path $inner)) { Write-Host ("[ERROR] missing " + $inner); exit 2 }

$argLine = '-NoProfile -ExecutionPolicy Bypass -File "' + $inner + '" -Root "' + $Root + '"'
if ($IntervalMinutes -gt 0) { $argLine += ' -IntervalMinutes ' + $IntervalMinutes }
if ($BackupDest) { $argLine += ' -BackupDest "' + $BackupDest + '"' }
if ($BackupAt) { $argLine += ' -BackupAt "' + $BackupAt + '"' }
if ($VerifyOnly) { $argLine += ' -VerifyOnly' }
if ($DryRun) { $argLine += ' -DryRun' }
if ($Uninstall) { $argLine += ' -Uninstall' }

try {
    Start-Process -FilePath "powershell.exe" -ArgumentList $argLine -Verb RunAs -ErrorAction Stop
    Write-Host "Elevated installer launched. Approve the UAC prompt, then check logs\tasks-install.log."
} catch {
    Write-Host ("[ERROR] could not elevate: " + $_.Exception.Message)
    exit 1
}