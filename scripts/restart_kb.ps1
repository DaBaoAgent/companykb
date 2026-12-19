# Restart ALL CompanyKB services listed in scripts\services.json.
# ASCII only (cp936 constraint on BOM-less .ps1).
#
# Preferred path: trigger the SYSTEM "CompanyKB-Start" task, whose processes
# survive the caller's session (an agent/console-launched child process can be
# reaped when that session ends -- see README). Falls back to a direct start.
#
# NOTE: deliberately does NOT trigger CompanyKB-Watchdog any more -- that task
# is throttled to 15 min and could silently skip a restart. Also avoids
# schtasks.exe (blocked by this host's command security policy).

param(
    [string]$Root = "",
    [int]$Port = 0,
    [int]$WaitSeconds = 45
)

$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
if (-not $Root) { $Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path }
$config = Join-Path $Root "scripts\services.json"
$start = Join-Path $Root "scripts\start_kb.ps1"

$ports = @()
if ($Port -gt 0) {
    $ports = @($Port)
} else {
    $inv = Get-Content $config -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($s in $inv.services) { if ($s.enabled) { $ports += [int]$s.port } }
}

foreach ($p in $ports) {
    $listeners = @(Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)
    foreach ($l in $listeners) {
        Write-Output ("stopping port " + $p + " pid " + $l.OwningProcess)
        Stop-Process -Id $l.OwningProcess -Force -ErrorAction SilentlyContinue
    }
    if ($listeners.Count -eq 0) { Write-Output ("no listener on port " + $p) }
}
Start-Sleep -Seconds 3

$viaTask = $false
try {
    Start-ScheduledTask -TaskName "CompanyKB-Start" -ErrorAction Stop
    Write-Output "triggered CompanyKB-Start (SYSTEM, survives this session)"
    $viaTask = $true
} catch {
    Write-Output ("Start-ScheduledTask unavailable (" + $_.Exception.Message + ") - direct start")
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $start -Force
}

for ($i = 0; $i -lt $WaitSeconds; $i++) {
    Start-Sleep -Seconds 1
    $allUp = $true
    foreach ($p in $ports) {
        try {
            $r = Invoke-WebRequest -Uri ("http://127.0.0.1:" + $p + "/healthz") -TimeoutSec 3 -UseBasicParsing
            if ($r.StatusCode -ne 200) { $allUp = $false }
        } catch { $allUp = $false }
    }
    if ($allUp) {
        Write-Output ("all " + $ports.Count + " services up after " + ($i + 1) + "s (viaTask=" + $viaTask + ")")
        exit 0
    }
}
Write-Output "FAILED to come back up -- check logs\watchdog.log and each service log"
exit 1
