# Company KB -- daily backup (local snapshots by default; pass -Dest for a share).
#
# ASCII only: Windows PowerShell 5.1 decodes a BOM-less .ps1 as cp936.
#
# Where: -Dest <dir> (default: <root>\backup\snapshots). For a network share pass a UNC
# path, e.g. -Dest "\\server\share\kb-backup" -- UNC is used instead of a mapped drive
# letter because a mapped drive only exists inside the session that mapped it.
#
# Why date-stamped dirs and no /MIR: a /MIR mirror deletes the backup when the source
# is emptied by accident, and it would also mirror data\.versions. One copy that
# self-heals an error is not a backup.
#
# Databases go through scripts\backup_db.py (SQLite Connection.backup: a consistent
# snapshot taken while the service is running). robocopy must never touch *.sqlite*,
# otherwise it would copy a mid-write database over that snapshot.
#
# Runs as the logged-on user (Interactive logon type, no stored password) so a share
# is reachable; StartWhenAvailable catches a missed run at the next logon.

param(
    [string]$Root = "",
    [string]$Dest = "",
    [int]$Keep = 7
)

$ErrorActionPreference = "Continue"
if (-not $Root) { $Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path }
if (-not $Dest) { $Dest = Join-Path $Root "backup\snapshots" }

$logDir = Join-Path $Root "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
$log = Join-Path $logDir "backup.log"
$data = Join-Path $Root "data"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$python = Join-Path $Root ".venv\Scripts\python.exe"

function Write-Log([string]$msg) {
    Add-Content -Path $log -Value ((Get-Date -Format "yyyy-MM-ddTHH:mm:sszzz") + " " + $msg) -Encoding UTF8
}

# --- 0) target must exist (create the default local folder on first run); never
#        "succeed" silently against a dead share
if (-not (Test-Path -LiteralPath $Dest)) {
    try {
        New-Item -ItemType Directory -Force -Path $Dest -ErrorAction Stop | Out-Null
    } catch {
        Write-Log ("FATAL: backup target unreachable: " + $Dest + " - " + $_.Exception.Message + "; nothing saved")
        exit 2
    }
}

$dayDest = Join-Path $Dest $stamp
try {
    New-Item -ItemType Directory -Force -Path $dayDest -ErrorAction Stop | Out-Null
} catch {
    Write-Log ("FATAL: cannot create " + $dayDest + " -> " + $_.Exception.Message)
    exit 2
}
Write-Log ("snapshot start -> " + $dayDest)

# --- 1) databases: consistent online snapshot
if (Test-Path $python) {
    & $python (Join-Path $Root "scripts\backup_db.py") --dest $dayDest 2>&1 |
        ForEach-Object { Write-Log ("  " + $_) }
} else {
    Write-Log ("WARN python not found at " + $python + " - databases not snapshotted")
}

# --- 2) remaining state under data\:
# /XD skips version snapshots (change on every re-ingest, would eat the Keep budget),
#     __pycache__, and .issued (plaintext tokens: a backup is not a place to duplicate
#     credentials -- clients.json holds the hashes, tokens can be reissued).
# /XF skips intermediates that recovery never needs, *.token / *.env, and the sqlite
#     files (already snapshotted consistently by backup_db.py above).
# NOTE: the exclude list must be joined with + -- a nested array inside @(...) would be
# splatted as a single argument (stringified to System.Object[]) and robocopy would fail.
$excludeFiles = @(
    "*.tmp", "*.bak-*", "*.token", "*.env",
    "*.sqlite", "*.sqlite-wal", "*.sqlite-shm"
)
$robArgs = @($data, $dayDest, "/E", "/XD", ".versions", ".issued", "__pycache__", "/XF") + $excludeFiles + @("/R:1", "/W:2", "/NFL", "/NDL", "/NJH", "/NJS", "/NP")
& robocopy @robArgs | Out-Null
$rc = $LASTEXITCODE
$nfiles = (Get-ChildItem -LiteralPath $dayDest -Recurse -File -ErrorAction SilentlyContinue).Count
$mb = [math]::Round((Get-ChildItem -LiteralPath $dayDest -Recurse -File -ErrorAction SilentlyContinue |
    Measure-Object Length -Sum).Sum / 1MB, 0)

# rc >= 8 means files genuinely failed to copy (share dropped, permissions, path too
# long). Without this the log would say "success" every night and you find out later.
if ($rc -ge 8) {
    Write-Log ("ROBOCOPY FAILED rc=" + $rc + " files=" + $nfiles + " - backup incomplete, investigate now")
} else {
    Write-Log ("snapshot ok rc=" + $rc + " files=" + $nfiles + " size=" + $mb + "MB")
}

# --- 3) retention: keep the newest Keep date-stamped dirs only.
# A folder created by this failed run (rc>=8) is kept as well, so the partial copy is
# visible rather than silently rotated away.
#
# Remove-Item -Recurse over SMB is not reliable: empty subdirectories come back as
# "The directory is not empty" / "The handle is invalid" because the server still holds
# handles on them. So: try Remove-Item, then mirror an empty dir over the target with
# robocopy (which deletes bottom-up), then retry the delete a few times with a pause.
function Remove-SnapshotDir([string]$Path) {
    $empty = Join-Path $env:TEMP ("kb-empty-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $empty | Out-Null
    try {
        for ($i = 0; $i -lt 4; $i++) {
            if (-not (Test-Path -LiteralPath $Path)) { return $true }
            try { Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop } catch { }
            if (-not (Test-Path -LiteralPath $Path)) { return $true }
            & robocopy $empty $Path /MIR /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
            if (-not (Test-Path -LiteralPath $Path)) { return $true }
            Start-Sleep -Seconds 2
        }
        return (-not (Test-Path -LiteralPath $Path))
    } finally {
        Remove-Item -LiteralPath $empty -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Get-ChildItem -LiteralPath $Dest -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^\d{8}-\d{6}$' } |
    Sort-Object Name -Descending |
    Select-Object -Skip $Keep |
    ForEach-Object {
        if (Remove-SnapshotDir $_.FullName) {
            Write-Log ("pruned " + $_.Name)
        } else {
            Write-Log ("prune failed " + $_.Name + " -> still present after robocopy mirror + retries")
        }
    }

if ($rc -ge 8) { exit 1 }
exit 0