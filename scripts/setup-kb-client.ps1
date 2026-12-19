# setup-kb-client.ps1 -- one-shot onboarding of a machine onto the CompanyKB MCP server.
#
# Behavior:
#   1. probe which clients are installed (Hermes / OpenClaw / CodeBuddy / Codex / Claude Code)
#   2. register the "company_kb" MCP server in each installed client
#   3. set NO_PROXY (and COMPANY_KB_TOKEN, which Codex/OpenClaw read from the environment)
#   4. run each client's own "list"-style command and print a result table
#   5. write a report to <Root>\logs\setup-<host>-<timestamp>.log   (token masked)
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\setup-kb-client.ps1 -Token <token>
#   ... -Url http://<server-ip>:8788/mcp      (default http://127.0.0.1:8788/mcp)
#   ... -DryRun                 probe + print the exact commands, write nothing
#   ... -VerifyOnly             skip registration, only run the verify commands
#   ... -Only hermes,codex      restrict to some clients
#   ... -Token ... -Unset       remove company_kb from every installed client
#
# Token handling: the report and console never show the token in clear (masked to first 6 chars).
# NOTE on where the token lands: Hermes, Claude Code and CodeBuddy store it in their own config
# files in clear -- that is their mechanism, not a choice here. Codex and OpenClaw are wired to
# read it from COMPANY_KB_TOKEN instead. Rotate with tools/admin.py issue when someone leaves.

param(
    [string]$Token = $env:COMPANY_KB_TOKEN,
    [string]$Url = "http://127.0.0.1:8788/mcp",
    [string]$Name = "company_kb",
    [string[]]$Only = @(),
    [switch]$DryRun,
    [switch]$VerifyOnly,
    [switch]$Unset,
    [switch]$SkipVerify,
    [string]$Root = ""
)

$ErrorActionPreference = "Continue"
if (-not $Root) { $Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path }

$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$machine = $env:COMPUTERNAME
$logDir = Join-Path $Root "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
$logPath = Join-Path $logDir ("setup-" + $machine + "-" + $stamp + ".log")

$script:Report = New-Object System.Collections.ArrayList
$script:Results = New-Object System.Collections.ArrayList

function Say([string]$msg) {
    [void]$script:Report.Add($msg)
    Write-Host $msg
}

function Mask([string]$s) {
    if (-not $s) { return "(none)" }
    if ($s.Length -le 6) { return "***" }
    return $s.Substring(0, 6) + "***(" + $s.Length + " chars)"
}

function CmdLine([string]$exe, [string[]]$argv) {
    $quoted = $argv | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }
    return ($exe + " " + ($quoted -join " "))
}

function MaskedCmdLine([string]$exe, [string[]]$argv, [string]$token) {
    if (-not $token) { return (CmdLine $exe $argv) }
    $safe = $argv | ForEach-Object { $_.Replace($token, (Mask $token)) }
    return (CmdLine $exe $safe)
}

# ---------------------------------------------------------------- client table
$Clients = @(
    @{ id = "hermes";    exe = "hermes";   label = "Hermes" },
    @{ id = "openclaw";  exe = "openclaw"; label = "OpenClaw" },
    @{ id = "codebuddy"; exe = "cbc";      label = "WorkBuddy / CodeBuddy" },
    @{ id = "codex";     exe = "codex";    label = "Codex" },
    @{ id = "claude";    exe = "claude";   label = "Claude Code" }
)

function Get-ConnectArgs([string]$id, [string]$url, [string]$token, [string]$name) {
    switch ($id) {
        "hermes" {
            return @(
                @("config", "set", ("mcp_servers." + $name + ".url"), $url),
                @("config", "set", ("mcp_servers." + $name + ".headers.Authorization"), ("Bearer " + $token)),
                @("config", "set", ("mcp_servers." + $name + ".timeout"), "180"),
                @("config", "set", ("mcp_servers." + $name + ".connect_timeout"), "30")
            )
        }
        "openclaw" {
            # key is mcp.servers (NOT mcpServers); the CLI writes it for us
            return @(@("mcp", "add", $name, "--url", $url, "--transport", "streamable-http"))
        }
        "codebuddy" {
            return @(@("mcp", "add", $name, $url))
        }
        "codex" {
            # streamable HTTP rejects a literal bearer_token -> must use the env var
            return @(@("mcp", "add", $name, "--url", $url, "--bearer-token-env-var", "COMPANY_KB_TOKEN"))
        }
        "claude" {
            return @(@("mcp", "add", "--transport", "http", $name, $url, "--header",
                       ("Authorization: Bearer " + $token), "--scope", "user"))
        }
    }
    return @()
}

function Get-UnsetArgs([string]$id, [string]$name) {
    switch ($id) {
        "hermes"    { return @(@("config", "unset", ("mcp_servers." + $name))) }
        "openclaw"  { return @(@("mcp", "remove", $name)) }
        "codebuddy" { return @(@("mcp", "remove", $name)) }
        "codex"     { return @(@("mcp", "remove", $name)) }
        "claude"    { return @(@("mcp", "remove", $name, "--scope", "user")) }
    }
    return @()
}

function Get-VerifyArgs([string]$id, [string]$name) {
    switch ($id) {
        "hermes"    { return @(@("mcp", "test", $name)) }
        "openclaw"  { return @(@("mcp", "doctor", $name, "--probe")) }
        "codebuddy" { return @(@("mcp", "list")) }
        "codex"     { return @(@("mcp", "list")) }
        "claude"    { return @(@("mcp", "list")) }
    }
    return @()
}

# ---------------------------------------------------------------- header
Say ("== company KB client setup ==")
Say ("host      : " + $machine)
Say ("url       : " + $Url)
Say ("server    : " + $Name)
Say ("token     : " + (Mask $Token))
Say ("mode      : " + $(if ($Unset) { "UNSET" } elseif ($VerifyOnly) { "verify-only" } elseif ($DryRun) { "dry-run" } else { "register" }))
Say ("report    : " + $logPath)
Say ("time      : " + (Get-Date -Format "yyyy-MM-ddTHH:mm:sszzz"))
Say ""

if (-not $Token -and -not $Unset -and -not $VerifyOnly) {
    Say "[FATAL] no token. Pass -Token <token> or set COMPANY_KB_TOKEN."
    Say ("        issue one with: python """ + (Join-Path $Root "tools\admin.py") + """ issue --role writer --name ""<name>-<client>""")
    [System.IO.File]::WriteAllLines($logPath, $script:Report, (New-Object System.Text.UTF8Encoding $false))
    exit 2
}

# ---------------------------------------------------------------- reachability first
if (-not $VerifyOnly) {
    $base = $Url -replace "/mcp$", ""
    try {
        $r = Invoke-WebRequest -Uri ($base + "/healthz") -TimeoutSec 8 -UseBasicParsing
        Say ("[health] " + $r.StatusCode + " " + $r.Content)
        if ($r.Content -notmatch '"ok"\s*:\s*true') {
            Say "[WARN] healthz did not report ok=true -- registering anyway, but verify will likely fail."
        }
    } catch {
        Say ("[WARN] healthz unreachable at " + $base + "/healthz : " + $_.Exception.Message)
        Say "        (off-LAN or wrong URL? registration continues, verify will show the truth)"
    }
    Say ""
}

# ---------------------------------------------------------------- env vars
if (($Token -and -not $DryRun -and -not $VerifyOnly) -or $Unset) {
    $serverHost = ([uri]$Url).Host
    $noProxy = $serverHost + ",localhost,127.0.0.1"
    if ($env:NO_PROXY) { $noProxy = $noProxy + "," + $env:NO_PROXY }
    if ($Unset) {
        Say "[env] leaving NO_PROXY / COMPANY_KB_TOKEN alone (unset mode)"
    } else {
        try {
            setx NO_PROXY $noProxy | Out-Null
            Say ("[env] NO_PROXY = " + $noProxy + "   (takes effect in NEW shells)")
        } catch {
            Say ("[env][WARN] could not set NO_PROXY: " + $_.Exception.Message)
        }
        try {
            setx COMPANY_KB_TOKEN $Token | Out-Null
            Say "[env] COMPANY_KB_TOKEN set (used by Codex / OpenClaw; value masked)"
        } catch {
            Say ("[env][WARN] could not set COMPANY_KB_TOKEN: " + $_.Exception.Message)
        }
    }
    Say ""
}

# ---------------------------------------------------------------- per client
foreach ($c in $Clients) {
    if ($Only.Count -gt 0 -and ($Only -notcontains $c.id)) { continue }

    $found = Get-Command $c.exe -ErrorAction SilentlyContinue
    if (-not $found) {
        Say ("[SKIP] " + $c.label.PadRight(22) + " not installed (" + $c.exe + " not on PATH)")
        [void]$script:Results.Add([pscustomobject]@{ Client = $c.label; Installed = "no"; Action = "skipped"; Verify = "-" })
        continue
    }

    $exePath = $found.Source
    Say ("[FOUND] " + $c.label.PadRight(22) + " " + $exePath)

    $actions = @()
    if ($VerifyOnly) {
        $actions = @()
        Say "        (verify-only: registration skipped)"
    } elseif ($Unset) {
        $actions = Get-UnsetArgs $c.id $Name
    } else {
        $actions = Get-ConnectArgs $c.id $Url $Token $Name
    }

    if ($actions.Count -eq 0 -and -not $VerifyOnly) {
        Say "        [WARN] no command recipe for this client id -- nothing done"
    }

    $actionState = "ok"
    if ($VerifyOnly) { $actionState = "verify-only" }
    foreach ($argv in $actions) {
        $safe = MaskedCmdLine $c.exe $argv $Token
        if ($DryRun) {
            Say ("        WOULD RUN: " + $safe)
            $actionState = "dry-run"
            continue
        }
        Say ("        RUN: " + $safe)
        try {
            $out = & $c.exe @argv 2>&1 | Out-String
            if ($LASTEXITCODE -ne 0) {
                Say ("        [FAIL] exit " + $LASTEXITCODE + " : " + ($out.Trim() -split "`n" | Select-Object -First 3 | Out-String).Trim())
                $actionState = "failed"
            } elseif ($out.Trim()) {
                $first = ($out.Trim() -split "`n" | Select-Object -First 2) -join " | "
                Say ("        ok: " + $first)
            } else {
                Say "        ok"
            }
        } catch {
            Say ("        [FAIL] " + $_.Exception.Message)
            $actionState = "failed"
        }
    }

    # ---- verify
    $verifyState = "-"
    if ($SkipVerify -or $DryRun) {
        $verifyState = "skipped"
    } else {
        $vargs = Get-VerifyArgs $c.id $Name
        if ($vargs.Count -eq 0) {
            $verifyState = "no recipe"
        } else {
            $cmdline = CmdLine $c.exe $vargs
            Say ("        VERIFY: " + $cmdline)
            try {
                $vout = & $c.exe @($vargs) 2>&1 | Out-String
                $hit = ($vout -match [regex]::Escape($Name))
                # 只看"服务器名出现"太弱：能连上但工具没注册也会打印名字。
                # Hermes 会给出 "Tools discovered: N"，拿它当第二判据。
                $toolCount = $null
                $m = [regex]::Match($vout, "Tools discovered:\s*(\d+)")
                if ($m.Success) { $toolCount = [int]$m.Groups[1].Value }
                if ($hit) {
                    $extra = ""
                    if ($null -ne $toolCount) { $extra = "  (tools discovered: " + $toolCount + ")" }
                    Say ("        [PASS] " + $Name + " present" + $extra)
                    $verifyState = "PASS"
                    if ($null -ne $toolCount -and $toolCount -lt 5) {
                        Say ("        [WARN] only " + $toolCount + " tools visible -- expected >= 5 kb_* tools")
                        $verifyState = "CHECK"
                    }
                } else {
                    Say ("        [CHECK] " + $Name + " not seen in output:")
                    ($vout.Trim() -split "`n" | Select-Object -First 6) | ForEach-Object { Say ("            " + $_) }
                    $verifyState = "CHECK"
                }
            } catch {
                Say ("        [FAIL] verify threw: " + $_.Exception.Message)
                $verifyState = "FAIL"
            }
        }
    }

    [void]$script:Results.Add([pscustomobject]@{
        Client = $c.label; Installed = "yes"; Action = $actionState; Verify = $verifyState
    })
    Say ""
}

# ---------------------------------------------------------------- summary
Say "== summary =="
$script:Results | Format-Table -AutoSize | Out-String | ForEach-Object { Say $_.TrimEnd() }

Say ""
Say "reminders:"
Say "  - Some clients have NO hot reload for MCP servers: restart the agent, then verify again."
Say "  - OpenClaw / Claude Code usually register live; Codex reads COMPANY_KB_TOKEN from the env."
Say "  - Business-level proof (not just 'server listed'): ask the same question in two clients and"
Say "    compare the returned doc_id -- identical doc_id == really sharing one knowledge base."

[System.IO.File]::WriteAllLines($logPath, $script:Report, (New-Object System.Text.UTF8Encoding $false))
Write-Host ""
Write-Host ("report written: " + $logPath)

$failed = @($script:Results | Where-Object { $_.Action -eq "failed" -or $_.Verify -eq "FAIL" })
if ($failed.Count -gt 0) { exit 1 }
exit 0
