# CompanyKB scheduled task installer -- REQUIRES ELEVATION (SYSTEM tasks).
# ASCII only: Windows PowerShell 5.1 decodes BOM-less .ps1 as cp936 on this host.
#
#   CompanyKB-Start     at startup, SYSTEM -> runhidden.vbs -> start_kb.ps1 -Force
#   CompanyKB-Watchdog  every 15 min, SYSTEM -> start_kb.ps1 (self-throttled)
#   CompanyKB-Backup    daily 22:00 -> backup_kb.ps1 (logged-on user)
#
# Boot and watchdog both read scripts\services.json, so "all services" has one
# definition. The watchdog script also throttles itself to >=14 min, which makes
# the effective cadence 15 min even while an older 5-min trigger is installed.
# Re-registering this file makes the trigger itself 15 min.
#
# CompanyKB-Backup runs as the logged-on user (Interactive, no stored password)
# so it can also write to a mapped network drive / UNC share given via -BackupDest.
# StartWhenAvailable catches a missed run at the next logon.
#
# Elevated usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_tasks.ps1
#   ... -VerifyOnly          show installed tasks and last results
#   ... -DryRun              print what would be registered, change nothing
#   ... -Uninstall           remove the three tasks
#   ... -IntervalMinutes 20  override watchdog cadence
#   ... -BackupDest "\\server\share\kb-backup"   optional, default <root>\backup\snapshots
#   ... -BackupAt "22:00"    optional, default 22:00

param(
    [string]$Root = "",
    [int]$IntervalMinutes = 15,
    [string]$BackupDest = "",
    [string]$BackupAt = "22:00",
    [switch]$VerifyOnly,
    [switch]$DryRun,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
if (-not $Root) { $Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path }

$taskNames = @("CompanyKB-Start", "CompanyKB-Watchdog", "CompanyKB-Backup")
$vbs = Join-Path $Root "scripts\runhidden.vbs"
$startPs1 = Join-Path $Root "scripts\start_kb.ps1"
$backupPs1 = Join-Path $Root "scripts\backup_kb.ps1"
$inventory = Join-Path $Root "scripts\services.json"
$py = Join-Path $Root ".venv\Scripts\python.exe"
$psPrefix = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "
$backupArg = $psPrefix + '"' + $backupPs1 + '"'
if ($BackupDest) { $backupArg = $backupArg + ' -Dest "' + $BackupDest + '"' }

function Test-Elevated {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]$id).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Show-Tasks {
    foreach ($n in $taskNames) {
        try {
            $t = Get-ScheduledTask -TaskName $n -ErrorAction Stop
            $i = Get-ScheduledTaskInfo -TaskName $n -ErrorAction SilentlyContinue
            $rep = ""
            foreach ($g in $t.Triggers) {
                if ($g.Repetition.Interval) { $rep = $g.Repetition.Interval }
            }
            Write-Host ("  " + $n + " | state=" + $t.State + " | user=" + $t.Principal.UserId +
                        " | repeat=" + $rep + " | last=" + $i.LastRunTime +
                        " | result=" + $i.LastTaskResult + " | next=" + $i.NextRunTime)
        } catch {
            Write-Host ("  " + $n + " | NOT VISIBLE (elevation required to read SYSTEM tasks)")
        }
    }
}

if ($VerifyOnly) {
    Write-Host "=== CompanyKB tasks (read-only) ==="
    Show-Tasks
    exit 0
}

foreach ($p in @($vbs, $startPs1, $backupPs1, $inventory, $py)) {
    if (-not (Test-Path $p)) { Write-Host ("[ERROR] missing file: " + $p); exit 2 }
}

# DryRun is read-only, so it must work without elevation.
if ($DryRun) {
    Write-Host ("DRY RUN - no changes. Root=" + $Root + " watchdog interval=" + $IntervalMinutes + " min")
    Write-Host ('  1) CompanyKB-Start    AtStartup  SYSTEM  wscript.exe "' + $vbs + '"')
    Write-Host ('  2) CompanyKB-Watchdog Once+Repeat every ' + $IntervalMinutes + ' min  SYSTEM  powershell.exe ' + $psPrefix + '"' + $startPs1 + '"')
    Write-Host ('  3) CompanyKB-Backup   Daily ' + $BackupAt + '  logged-on user  powershell.exe ' + $backupArg)
    exit 0
}

if (-not (Test-Elevated)) {
    Write-Host "[ERROR] Elevation required to register SYSTEM scheduled tasks."
    Write-Host "        Run scripts\install_tasks_elevated.ps1 (or the .bat shortcut) and accept the UAC prompt."
    Write-Host "        Until then the existing tasks keep running; start_kb.ps1 self-throttles to 15 min."
    exit 5
}

if ($Uninstall) {
    foreach ($n in $taskNames) {
        try {
            Unregister-ScheduledTask -TaskName $n -Confirm:$false -ErrorAction Stop
            Write-Host ("  [OK] removed " + $n)
        } catch { Write-Host ("  [SKIP] " + $n + " : " + $_.Exception.Message) }
    }
    exit 0
}

$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

# Logged-on-user identity for the backup task (needs access to mapped drives / shares).
$currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$userPrincipal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive

# 1) boot: -Force bypasses the watchdog throttle, so every service starts immediately
$t1 = New-ScheduledTaskTrigger -AtStartup
$a1 = New-ScheduledTaskAction -Execute "wscript.exe" -Argument ('"' + $vbs + '"')
Register-ScheduledTask -TaskName "CompanyKB-Start" -Force -Action $a1 -Trigger $t1 `
    -Principal $principal -Settings $settings -Description "CompanyKB: start all services at boot" | Out-Null
Write-Host "  [OK] CompanyKB-Start (AtStartup, SYSTEM)"

# 2) watchdog: repetition; the script also self-throttles for legacy installs
$t2 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration ([TimeSpan]::FromDays(3650))
$a2 = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ($psPrefix + '"' + $startPs1 + '"')
Register-ScheduledTask -TaskName "CompanyKB-Watchdog" -Force -Action $a2 -Trigger $t2 `
    -Principal $principal -Settings $settings `
    -Description ("CompanyKB: watchdog every " + $IntervalMinutes + " min") | Out-Null
Write-Host ("  [OK] CompanyKB-Watchdog (every " + $IntervalMinutes + " min, SYSTEM)")

# 3) daily backup -> local snapshots or -BackupDest share. Runs as the logged-on user
#    so a mapped drive / share is reachable; as SYSTEM those paths are unreachable.
$t3 = New-ScheduledTaskTrigger -Daily -At $BackupAt
$a3 = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $backupArg -WorkingDirectory $Root
Register-ScheduledTask -TaskName "CompanyKB-Backup" -Force -Action $a3 -Trigger $t3 `
    -Principal $userPrincipal -Settings $settings `
    -Description ("CompanyKB: daily backup " + $BackupAt + " (logged-on user)") | Out-Null
Write-Host ("  [OK] CompanyKB-Backup (daily " + $BackupAt + ", user=" + $currentUser + ", Interactive)")

Write-Host ""
Write-Host "=== verification ==="
Show-Tasks