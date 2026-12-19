# Add the inbound firewall rule so other machines on the LAN can reach CompanyKB.
# Needs elevation. Idempotent: an existing rule with the same name is replaced.
# ASCII only (cp936 codepage breaks non-ASCII PS syntax on some hosts).
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\add_firewall_rule.ps1
#   (or: Start-Process powershell -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','scripts\add_firewall_rule.ps1' -Verb RunAs -Wait)
#
# Profile Any on purpose: laptops often report NetworkCategory=Public on Wi-Fi, and a
# Private-only rule would silently block LAN clients. Tighten to Private once you know
# the office network is classified as Private/Domain.

param(
    [int[]]$Ports = @(8788, 8789),
    [string]$Label = "Company KB"
)

$ErrorActionPreference = "Stop"

foreach ($port in $Ports) {
    $name = "$Label (TCP $port)"
    $existing = Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Output ("replacing existing rule: " + $name)
        $existing | Remove-NetFirewallRule -ErrorAction SilentlyContinue
    }
    New-NetFirewallRule -DisplayName $name -Direction Inbound -Action Allow -Protocol TCP -LocalPort $port -Profile Any | Out-Null
    Write-Output ("added: " + $name)
}

Write-Output ""
Write-Output "current state:"
Get-NetFirewallRule -DisplayName "$Label*" | Format-Table DisplayName, Enabled, Direction, Action, Profile -AutoSize | Out-String | Write-Output