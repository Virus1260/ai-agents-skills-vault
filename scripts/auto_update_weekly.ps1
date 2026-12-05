<#
.SYNOPSIS
  Universal Non-Destructive Weekly Auto-Updater for AI Agents Skills Vault

.DESCRIPTION
  Creates a safety snapshot in backups/pre-update/<timestamp> and delegates to
  the unified live-progress updater in update-skills.ps1.

.EXAMPLE
  .\scripts\auto_update_weekly.ps1
#>

[CmdletBinding()]
param (
    [switch]$NoCommit,
    [string]$TargetUserHome = "$HOME"
)

$ErrorActionPreference = "Continue"

$VaultRoot = Split-Path -Parent $PSScriptRoot
$BackupDir = Join-Path $VaultRoot "backups\pre-update"
$Timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$CurrentBackup = Join-Path $BackupDir $Timestamp

Write-Host "`n[Auto-Updater] Starting Non-Destructive Weekly Sync: $Timestamp" -ForegroundColor Cyan
Write-Host "  Creating safety snapshot in: backups/pre-update/$Timestamp..." -ForegroundColor Yellow

New-Item -ItemType Directory -Path $CurrentBackup -Force | Out-Null
Copy-Item (Join-Path $VaultRoot "SKILLS_CATALOG.md") -Destination $CurrentBackup -ErrorAction SilentlyContinue
Copy-Item (Join-Path $VaultRoot "README.md") -Destination $CurrentBackup -ErrorAction SilentlyContinue
Copy-Item (Join-Path $TargetUserHome ".agents\.skill-lock.json") -Destination (Join-Path $CurrentBackup "local.skill-lock.json") -ErrorAction SilentlyContinue

$UpdaterScript = Join-Path $VaultRoot "update-skills.ps1"
if (-not (Test-Path $UpdaterScript)) {
    Write-Error "CRITICAL: update-skills.ps1 not found at $UpdaterScript"
    exit 1
}

& $UpdaterScript -SkipBackup -NoCommit:$NoCommit -TargetUserHome $TargetUserHome
