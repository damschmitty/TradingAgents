# cleanup.ps1 - log/state retention prune for TradingAgent (P2).
#
# Wired to a 02:00 scheduled task in Phase 3. Best-effort by design: every
# destructive call is guarded with -ErrorAction SilentlyContinue so a locked or
# in-use file (e.g. a journal the service is appending to) never aborts the run
# or surfaces a noisy error. This script only prunes/compacts on-disk artifacts;
# it never stops the service or touches the live journals' contents.
#
# Retention policy:
#   logs\scheduled_*.log  + logs\scheduled_*.json  : delete older than 30 days
#   logs\runner_*.log                              : delete older than 30 days
#   state\tradingagents\logs\*                      : delete older than 60 days
#   state\orders.jsonl, state\llm_usage.jsonl       : if > 10MB, compress a dated
#       copy with Compress-Archive and LEAVE the live file in place (never
#       truncate a journal the service may still be appending to).
#
# DO NOT call it from another PowerShell session via `& powershell.exe` -- run it
# directly.

$ErrorActionPreference = 'Continue'

# --- Resolve project root ---------------------------------------------------
# Prefer the machine env TRADINGAGENT_HOME (set by install_as_service.ps1);
# fall back to the parent of this script's directory.
$projectRoot = $env:TRADINGAGENT_HOME
if ([string]::IsNullOrWhiteSpace($projectRoot)) {
    $projectRoot = Split-Path -Parent $PSScriptRoot
}

function Write-Step {
    param([string]$Msg)
    Write-Host "$(Get-Date -Format o) [cleanup] $Msg"
}

Write-Step "=== cleanup.ps1 starting (PID $PID) ==="
Write-Step "projectRoot=$projectRoot"

$now = Get-Date

# --- 1. Prune scheduled_* and runner_* logs older than 30 days --------------
$logsDir = Join-Path $projectRoot 'logs'
$logCutoff = $now.AddDays(-30)
if (Test-Path -LiteralPath $logsDir) {
    $logPatterns = @('scheduled_*.log', 'scheduled_*.json', 'runner_*.log')
    foreach ($pattern in $logPatterns) {
        $stale = Get-ChildItem -LiteralPath $logsDir -Filter $pattern -File -ErrorAction SilentlyContinue |
            Where-Object { $_.LastWriteTime -lt $logCutoff }
        foreach ($item in $stale) {
            Write-Step "removing aged log: $($item.Name)"
            Remove-Item -LiteralPath $item.FullName -Force -ErrorAction SilentlyContinue
        }
    }
} else {
    Write-Step "logs dir not found, skipping log prune: $logsDir"
}

# --- 2. Prune state\tradingagents\logs\* older than 60 days -----------------
$taLogsDir = Join-Path $projectRoot 'state\tradingagents\logs'
$taCutoff = $now.AddDays(-60)
if (Test-Path -LiteralPath $taLogsDir) {
    $staleTa = Get-ChildItem -LiteralPath $taLogsDir -File -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt $taCutoff }
    foreach ($item in $staleTa) {
        Write-Step "removing aged tradingagents log: $($item.Name)"
        Remove-Item -LiteralPath $item.FullName -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Step "tradingagents logs dir not found, skipping: $taLogsDir"
}

# --- 3. Compress oversized append-only jsonl journals (> 10MB) --------------
# IMPORTANT: do NOT truncate or delete the live journal -- the service may be
# appending to it. We only snapshot a dated .zip copy alongside it so the live
# file can be rotated/archived out-of-band later if desired.
$tenMB = 10 * 1024 * 1024
$journals = @('state\orders.jsonl', 'state\llm_usage.jsonl')
$stamp = $now.ToString('yyyyMMdd')
foreach ($rel in $journals) {
    $journalPath = Join-Path $projectRoot $rel
    if (-not (Test-Path -LiteralPath $journalPath)) {
        Write-Step "journal not found, skipping: $journalPath"
        continue
    }
    $info = Get-Item -LiteralPath $journalPath -ErrorAction SilentlyContinue
    if (-not $info) {
        continue
    }
    if ($info.Length -gt $tenMB) {
        $zipPath = Join-Path $info.DirectoryName ("$($info.BaseName)_$stamp.zip")
        if (Test-Path -LiteralPath $zipPath) {
            Write-Step "dated archive already exists, skipping compress: $($info.Name) -> $(Split-Path -Leaf $zipPath)"
            continue
        }
        Write-Step "compressing oversized journal ($([math]::Round($info.Length / 1MB, 1))MB): $($info.Name) -> $(Split-Path -Leaf $zipPath)"
        Compress-Archive -LiteralPath $journalPath -DestinationPath $zipPath -ErrorAction SilentlyContinue
    } else {
        Write-Step "journal under threshold, leaving in place: $($info.Name) ($([math]::Round($info.Length / 1MB, 1))MB)"
    }
}

Write-Step "=== cleanup.ps1 finished ==="
exit 0
