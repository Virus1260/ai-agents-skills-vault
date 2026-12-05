# ==============================================================================
# AI AGENTS SKILLS VAULT - 1-CLICK UPSTREAM TRACKER & AUTO-SYNC SCRIPT
# ==============================================================================
# 1. Creates a pre-update safety snapshot under backups/pre-update/ (gitignored)
# 2. Updates Impeccable design engine from $TargetUserHome (no repo pollution)
# 3. Upgrades companion global CLIs (rea-agents, heretic-llm) if installed
# 4. Syncs upstream GitHub skills, git-cloned skills, and local agent dirs
#    with live network speed, package size, elapsed time, and ETA
# 5. Syncs agent configs (.skill-lock.json, rules, mcp_config) & rebuilds catalog
# 6. Commits local changes to Git (never pushes automatically)
# ==============================================================================

[CmdletBinding(SupportsShouldProcess)]
param (
    [switch]$NoCommit,
    [switch]$SkipBackup,
    [switch]$NoDiscover,
    [string]$TargetUserHome = "$HOME"
)

$ErrorActionPreference = "Continue"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$vaultConfigsDir = Join-Path $scriptDir "agent-configs"
$syncScript = Join-Path $scriptDir "scripts\sync_upstream_skills.py"
$catalogScript = Join-Path $scriptDir "scripts\build_catalog.py"
$overallSw = [System.Diagnostics.Stopwatch]::StartNew()

function Format-Elapsed([System.Diagnostics.Stopwatch]$sw) {
    $ts = $sw.Elapsed
    if ($ts.TotalHours -ge 1) {
        return $ts.ToString("hh\:mm\:ss")
    }
    return $ts.ToString("mm\:ss")
}

Write-Host "`n========================================================" -ForegroundColor Cyan
Write-Host " [AI AGENTS SKILLS VAULT] 1-CLICK UPSTREAM SYNC" -ForegroundColor Green
Write-Host "========================================================`n" -ForegroundColor Cyan

# Step 1: Safety snapshot
if (-not $SkipBackup) {
    $timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $backupPath = Join-Path $scriptDir "backups\pre-update\$timestamp"
    Write-Host "[1/6] Creating safety snapshot in backups/pre-update/$timestamp... [elapsed $(Format-Elapsed $overallSw)]" -ForegroundColor Yellow
    New-Item -ItemType Directory -Path $backupPath -Force | Out-Null
    Copy-Item (Join-Path $scriptDir "SKILLS_CATALOG.md") -Destination $backupPath -ErrorAction SilentlyContinue
    Copy-Item (Join-Path $scriptDir "README.md") -Destination $backupPath -ErrorAction SilentlyContinue
    Copy-Item (Join-Path $TargetUserHome ".agents\.skill-lock.json") -Destination (Join-Path $backupPath "local.skill-lock.json") -ErrorAction SilentlyContinue
    Write-Host "  [OK] Safety snapshot ready." -ForegroundColor Green
} else {
    Write-Host "[1/6] Safety snapshot already created by caller. [elapsed $(Format-Elapsed $overallSw)]" -ForegroundColor Gray
}

# Step 2: Update Impeccable from TargetUserHome so it does not write project .gemini/ in vault
Write-Host "`n[2/6] Checking Impeccable design engine updates... [elapsed $(Format-Elapsed $overallSw)]" -ForegroundColor Yellow
if (Get-Command "npx" -ErrorAction SilentlyContinue) {
    Push-Location $TargetUserHome
    try {
        & cmd /c "npx --yes impeccable update -y --user 2>&1"
    } catch {
        Write-Warning "  Impeccable update skipped or failed: $_"
    } finally {
        Pop-Location
    }
} else {
    Write-Host "  npx not found, skipping Impeccable." -ForegroundColor Gray
}

# Step 3: Companion global CLI tools (rea-agents & heretic-llm)
Write-Host "`n[3/6] Checking companion skill CLIs (rea-agents, heretic-llm)... [elapsed $(Format-Elapsed $overallSw)]" -ForegroundColor Yellow
if (Get-Command "npm" -ErrorAction SilentlyContinue) {
    $reaInstalled = & npm list -g rea-agents --depth=0 2>$null
    if ($LASTEXITCODE -eq 0 -and $reaInstalled) {
        $reaOutdated = & npm outdated -g rea-agents --parseable 2>$null
        if ($reaOutdated) {
            $reaRunning = Get-CimInstance Win32_Process -Filter "Name='node.exe'" -ErrorAction SilentlyContinue |
                Where-Object { $_.CommandLine -match 'rea\.mjs' }
            if ($reaRunning) {
                Write-Host "  [SKIP] rea-agents update deferred (active 'rea.mjs mcp' process locks Windows binary; close IDE to upgrade CLI)." -ForegroundColor Yellow
            } else {
                Write-Host "  Updating global rea-agents..." -ForegroundColor Cyan
                & npm install -g rea-agents@latest
                if (Get-Command "rea" -ErrorAction SilentlyContinue) {
                    & rea setup --yes --skill --all-detected 2>$null
                }
            }
        } else {
            Write-Host "  [OK] rea-agents is up to date." -ForegroundColor Green
        }
    }
}
if (Get-Command "uv" -ErrorAction SilentlyContinue) {
    $uvList = & uv tool list 2>$null | Out-String
    if ($uvList -match "heretic-llm") {
        Write-Host "  Checking heretic-llm via uv..." -ForegroundColor Cyan
        & uv tool upgrade heretic-llm
    }
}

# Step 4: Fast live-progress upstream GitHub, git-skill, and local/vault sync
Write-Host "`n[4/6] Syncing upstream GitHub skills & local agent directories... [elapsed $(Format-Elapsed $overallSw)]" -ForegroundColor Yellow
if (Test-Path $syncScript) {
    $syncArgs = @("-u", $syncScript, "--vault-root", $scriptDir, "--target-home", $TargetUserHome)
    if ($NoDiscover) { $syncArgs += "--no-discover" }
    & python @syncArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "  sync_upstream_skills.py exited with code $LASTEXITCODE"
    }
} else {
    Write-Warning "  Missing $syncScript"
}

# Step 5: Sync agent configs & rebuild catalog
Write-Host "`n[5/6] Syncing agent configs & rebuilding SKILLS_CATALOG.md... [elapsed $(Format-Elapsed $overallSw)]" -ForegroundColor Yellow
if (-not (Test-Path $vaultConfigsDir)) {
    New-Item -ItemType Directory -Path $vaultConfigsDir -Force | Out-Null
}
$lockFile = Join-Path $TargetUserHome ".agents\.skill-lock.json"
if (Test-Path $lockFile) {
    Copy-Item -Path $lockFile -Destination (Join-Path $vaultConfigsDir ".skill-lock.json") -Force
    Write-Host "  [OK] Synced agent-configs/.skill-lock.json" -ForegroundColor Green
}

$localRulesDir = Join-Path $TargetUserHome ".gemini\config\rules"
$vaultRulesDir = Join-Path $vaultConfigsDir "gemini-rules"
if (Test-Path $localRulesDir) {
    if (-not (Test-Path $vaultRulesDir)) { New-Item -ItemType Directory -Path $vaultRulesDir -Force | Out-Null }
    Copy-Item -Path (Join-Path $localRulesDir "*") -Destination $vaultRulesDir -Recurse -Force
    Write-Host "  [OK] Synced agent-configs/gemini-rules/" -ForegroundColor Green
}

$localMcpConfig = Join-Path $TargetUserHome ".gemini\config\mcp_config.json"
if (Test-Path $localMcpConfig) {
    Copy-Item -Path $localMcpConfig -Destination (Join-Path $vaultConfigsDir "gemini-mcp_config.json") -Force
    Write-Host "  [OK] Synced agent-configs/gemini-mcp_config.json" -ForegroundColor Green
}

if (Test-Path $catalogScript) {
    & python -u $catalogScript
} else {
    Write-Host "  Catalog script not found, skipping." -ForegroundColor Gray
}

# Step 6: Local Git commit only (respects git_push_policy.md: never auto-push)
Write-Host "`n[6/6] Tracking local Git changes... [elapsed $(Format-Elapsed $overallSw)]" -ForegroundColor Yellow
Push-Location $scriptDir
try {
    & git add -A 2>&1 | Out-Null
    $changes = & git status --porcelain
    if ($changes) {
        $commitTime = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
        $commitMsg = "Auto-sync skills vault: $commitTime"
        if (-not $NoCommit) {
            & git commit -m "$commitMsg" 2>&1 | ForEach-Object { "$_" }
            if ($LASTEXITCODE -eq 0) {
                Write-Host "  [OK] Committed changes locally: $commitMsg" -ForegroundColor Green
            } else {
                Write-Warning "  git commit exited with code $LASTEXITCODE"
                exit $LASTEXITCODE
            }
        } else {
            Write-Host "  Changes staged (--NoCommit specified)." -ForegroundColor Gray
        }
    } else {
        Write-Host "  [OK] Everything is up-to-date. No changes detected." -ForegroundColor Green
    }
} finally {
    Pop-Location
}

Write-Host "`n========================================================" -ForegroundColor Green
Write-Host " SYNC & UPDATE COMPLETE! (total elapsed $(Format-Elapsed $overallSw))" -ForegroundColor Green
Write-Host "========================================================`n" -ForegroundColor Green
exit 0
