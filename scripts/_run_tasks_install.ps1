# Elevated wrapper: runs install_tasks.ps1 and captures ALL output to a log,
# because an elevated child window's stdout does not come back to the caller.
# ASCII only (cp936 constraint on BOM-less .ps1).

param(
    [string]$Root = "",
    [int]$IntervalMinutes = 15,
    [string]$BackupDest = "",
    [string]$BackupAt = "22:00",
    [switch]$VerifyOnly,
    [switch]$DryRun,
    [switch]$Uninstall
)

if (-not $Root) { $Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path }
$logDir = Join-Path $Root "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
$log = Join-Path $logDir "tasks-install.log"
$installer = Join-Path $Root "scripts\install_tasks.ps1"
("=== elevated run at " + (Get-Date -Format o) + " ===") | Out-File $log -Encoding utf8
("  interval=" + $IntervalMinutes + " min  verify=" + [bool]$VerifyOnly +
 "  dryrun=" + [bool]$DryRun + "  uninstall=" + [bool]$Uninstall + "  backupdest=" + $BackupDest) |
    Out-File $log -Append -Encoding utf8

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = ([Security.Principal.WindowsPrincipal]$id).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
("  elevated=" + $isAdmin + "  user=" + $id.Name) | Out-File $log -Append -Encoding utf8

$opts = @{ Root = $Root; IntervalMinutes = $IntervalMinutes }
if ($BackupDest) { $opts.BackupDest = $BackupDest }
if ($BackupAt) { $opts.BackupAt = $BackupAt }
if ($VerifyOnly) { $opts.VerifyOnly = $true }
if ($DryRun) { $opts.DryRun = $true }
if ($Uninstall) { $opts.Uninstall = $true }

try {
    & $installer @opts *>&1 | Out-File $log -Append -Encoding utf8
} catch {
    ("EXCEPTION: " + $_.Exception.Message) | Out-File $log -Append -Encoding utf8
}
("=== finished at " + (Get-Date -Format o) + " ===") | Out-File $log -Append -Encoding utf8