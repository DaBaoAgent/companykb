# CompanyKB service supervisor -- ONE entry point for boot start AND watchdog.
# ASCII only: Windows PowerShell 5.1 decodes BOM-less .ps1 as cp936 on this host.
#
# All services come from scripts\services.json. The boot task and the watchdog
# task read the SAME inventory, so they can never disagree on "all services".
#
#   powershell -File start_kb.ps1 -Force      boot: never throttled, start everything
#   powershell -File start_kb.ps1             watchdog: throttled to >=14 min
#   powershell -File start_kb.ps1 -CheckOnly  report health, change nothing
#
# Why throttle: the installed watchdog task still fires every 5 min (it is a
# SYSTEM task and this session cannot re-register it without elevation). The
# 14-min gate turns that into an effective 15-min check, and also stays safe
# after install_tasks.ps1 re-registers the trigger at exactly 15 min (1-min
# tolerance absorbs scheduler jitter). -Force bypasses it for the boot path.
#
# Two host-specific traps handled here:
#   1) localhost resolves ::1 first while the servers bind 0.0.0.0 -> probe 127.0.0.1
#   2) env block has both HTTP_PROXY and http_proxy (case-only duplicates), which
#      makes PS 5.1 Start-Process throw "Item has already been added" -> clear them

param(
    [string]$Root = "",
    [string]$Config = "",
    [switch]$Force,
    [switch]$CheckOnly,
    [int]$MinIntervalMinutes = 14,
    [int]$WaitSeconds = 45
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
if (-not $Root) { $Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path }
if (-not $Config) { $Config = Join-Path $Root "scripts\services.json" }

$logDir = Join-Path $Root "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
$log = Join-Path $logDir "watchdog.log"
$stateFile = Join-Path $logDir "watchdog-state.json"
$python = Join-Path $Root ".venv\Scripts\python.exe"

function Clear-ProxyEnv {
    # KB services are loopback-only; proxies are unnecessary and would break
    # Start-Process when both casings of a name exist in the raw env block.
    foreach ($n in @("http_proxy", "https_proxy", "all_proxy",
                     "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")) {
        [Environment]::SetEnvironmentVariable($n, $null, "Process")
    }
}

function Rotate-Log {
    if (-not (Test-Path $log)) { return }
    try {
        if ((Get-Item $log).Length -lt 2MB) { return }
        for ($i = 2; $i -ge 1; $i--) {
            $src = "$log.$i"
            if (Test-Path $src) { Move-Item $src "$log.$($i + 1)" -Force }
        }
        Move-Item $log "$log.1" -Force
    } catch { }
}

function Write-Log([string]$msg) {
    $line = (Get-Date -Format "yyyy-MM-ddTHH:mm:sszzz") + " " + $msg
    Add-Content -Path $log -Value $line -Encoding UTF8
}

function Read-State {
    if (-not (Test-Path $stateFile)) { return $null }
    try { return (Get-Content $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json) }
    catch { return $null }
}

function Test-Health([int]$Port, [string]$Path) {
    $uri = "http://127.0.0.1:" + $Port + $Path
    try {
        Invoke-WebRequest -Uri $uri -TimeoutSec 5 -UseBasicParsing | Out-Null
        return $true
    } catch {
        # Any HTTP response (401/404/...) proves the socket is alive;
        # only a connection failure means the service is down.
        if ($_.Exception.Response -ne $null) { return $true }
        return $false
    }
}

function Get-ListenerPids([int]$Port) {
    return @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
             Select-Object -ExpandProperty OwningProcess -Unique)
}

function Stop-Stale([int]$Port, [string]$Token) {
    # Only kill a listener whose command line identifies it as OUR service.
    # A foreign process holding the port must be left for a human.
    foreach ($pid_ in (Get-ListenerPids $Port)) {
        $proc = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $pid_) -ErrorAction SilentlyContinue
        $cmd = if ($proc) { [string]$proc.CommandLine } else { "" }
        if ($cmd -like ("*" + $Token + "*")) {
            Write-Log ("port " + $Port + ": killing stale pid " + $pid_ + " (matched " + $Token + ")")
            Stop-Process -Id $pid_ -Force -ErrorAction SilentlyContinue
        } else {
            Write-Log ("port " + $Port + ": held by foreign pid " + $pid_ + " - left untouched")
        }
    }
}

Clear-ProxyEnv
Rotate-Log

# --- throttle (watchdog path only) -------------------------------------------------
if (-not $Force -and -not $CheckOnly -and $MinIntervalMinutes -gt 0) {
    $prev = Read-State
    if ($prev -and $prev.last_check_epoch) {
        $elapsed = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - [int64]$prev.last_check_epoch
        if ($elapsed -lt ($MinIntervalMinutes * 60)) { exit 0 }
    }
}

if (-not (Test-Path $python)) {
    Write-Log ("FATAL: python not found: " + $python)
    exit 2
}
if (-not (Test-Path $Config)) {
    Write-Log ("FATAL: inventory not found: " + $Config)
    exit 2
}

$inventory = Get-Content $Config -Raw -Encoding UTF8 | ConvertFrom-Json
$results = @()
$failures = 0

foreach ($s in $inventory.services) {
    if (-not $s.enabled) {
        Write-Log ($s.name + ": disabled (on-demand only)")
        continue
    }
    $port = [int]$s.port
    $health = if ($s.health) { [string]$s.health } else { "/healthz" }
    $token = if ($s.match) { [string]$s.match } else { $s.name }
    $status = "healthy"
    $detail = ""

    if (Test-Health $port $health) {
        $detail = "already healthy"
    } elseif ($CheckOnly) {
        $status = "down"
        $detail = "down (check-only, no action)"
        $failures++
    } else {
        $listeners = @(Get-ListenerPids $port)
        if ($listeners.Count -gt 0) { Stop-Stale $port $token }

        if (@(Get-ListenerPids $port).Count -gt 0) {
            $status = "blocked"
            $detail = "port still occupied after stale cleanup"
            $failures++
        } else {
            $workdir = Join-Path $Root ([string]$s.workdir)
            $logfile = Join-Path $Root ([string]$s.log)
            $argList = @()
            foreach ($a in $s.args) { $argList += [string]$a }
            Write-Log ($s.name + ": starting on 0.0.0.0:" + $port)
            try {
                Start-Process -FilePath $python -ArgumentList $argList -WorkingDirectory $workdir `
                    -WindowStyle Hidden -RedirectStandardOutput $logfile `
                    -RedirectStandardError ($logfile + ".err")
            } catch {
                $status = "spawn-failed"
                $detail = $_.Exception.Message
                $failures++
            }
            if ($status -ne "spawn-failed") {
                $up = $false
                for ($i = 0; $i -lt $WaitSeconds; $i++) {
                    Start-Sleep -Seconds 1
                    if (Test-Health $port $health) { $up = $true; break }
                }
                if ($up) {
                    $status = "started"
                    $detail = "up after " + ($i + 1) + "s"
                    Write-Log ($s.name + ": " + $detail)
                } else {
                    $status = "failed"
                    $detail = "not healthy in " + $WaitSeconds + "s - see " + $logfile
                    Write-Log ($s.name + ": FAILED - " + $detail)
                    $failures++
                }
            }
        }
    }
    $results += [pscustomobject]@{
        name = [string]$s.name; port = $port; status = $status; detail = $detail
    }
    Write-Log ($s.name + ": " + $status + " - " + $detail)
}

if (-not $CheckOnly) {
    $state = [ordered]@{
        last_check_epoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        last_check = (Get-Date -Format "o")
        mode = if ($Force) { "boot" } else { "watchdog" }
        failures = $failures
        services = $results
    }
    try { ($state | ConvertTo-Json -Depth 5) | Set-Content -Path $stateFile -Encoding UTF8 } catch { }
}

$results | Format-Table -AutoSize | Out-String -Width 200 | Write-Output
Write-Output ("failures=" + $failures)
if ($failures -gt 0) { exit 1 }
exit 0
