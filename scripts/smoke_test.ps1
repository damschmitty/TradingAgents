# smoke_test.ps1 - daily trade-free health canary (arch rec #7, revised).
#
# Runs ~12h before the 21:30 production run to catch a broken/halted/stale
# service early. TRADE-FREE by design: it probes /healthz only and NEVER POSTs
# /run, so it is safe to schedule at any hour (including when the market is
# closed) and never places an order. For a full market-hours /run validation,
# use validate_executor.ps1 instead.
#
# Hard FAIL (exit 2) on: service unreachable, ok != true, last_run_status in
#   FAILED/HALTED/INFRA_ERROR, breaker_halted, or disk_free_gb < 2.
# Soft WARN on: a stale last run (gaps are normal across weekends/holidays).
# On any hard FAIL it writes a Windows Event Log entry (source TradingAgent)
# and, if TRADING_NOTIFY_WEBHOOK is set, POSTs an alert.

$ErrorActionPreference = 'Stop'

if ($env:TRADINGAGENT_HOME) { $projectRoot = $env:TRADINGAGENT_HOME } else { $projectRoot = Split-Path -Parent $PSScriptRoot }
$logsDir = Join-Path $projectRoot 'logs'
New-Item -ItemType Directory -Force -Path $logsDir | Out-Null
$logFile = Join-Path $logsDir ('smoke_test_' + (Get-Date -Format 'yyyy-MM-dd') + '.log')

function Write-Step { param([string]$Msg) "$(Get-Date -Format o) [smoke] $Msg" | Out-File -FilePath $logFile -Append -Encoding utf8 }

$script:Failures = 0
$script:FailMsgs = @()
function Assert-Check {
    param([string]$Name, [bool]$Ok, [string]$Detail = '')
    if ($Ok) {
        $m = "PASS  $Name"; if ($Detail) { $m = "$m -- $Detail" }
    } else {
        $script:Failures++; $m = "FAIL  $Name"; if ($Detail) { $m = "$m -- $Detail" }; $script:FailMsgs += $m
    }
    Write-Host $m; Write-Step $m
}
function Warn-Check {
    param([string]$Name, [bool]$Ok, [string]$Detail = '')
    if ($Ok) { $m = "PASS  $Name" } else { $m = "WARN  $Name" }
    if ($Detail) { $m = "$m -- $Detail" }
    Write-Host $m; Write-Step $m
}

Write-Step "=== smoke_test.ps1 starting (PID $PID) ==="

# Probe /healthz (unauthenticated; service binds 127.0.0.1 only).
$h = $null
try {
    $resp = Invoke-WebRequest -Uri 'http://127.0.0.1:8765/healthz' -UseBasicParsing -TimeoutSec 10
    $h = $resp.Content | ConvertFrom-Json
    Assert-Check 'service_reachable' $true "git_sha=$($h.git_sha)"
} catch {
    Assert-Check 'service_reachable' $false $_.Exception.Message
}

if ($h) {
    Assert-Check 'ok_flag' ([bool]$h.ok) "ok=$($h.ok) mode=$($h.mode)"

    $lrs = "$($h.last_run_status)"
    $badStatus = @('FAILED', 'HALTED', 'INFRA_ERROR')
    Assert-Check 'last_run_not_failed' (-not ($badStatus -contains $lrs)) "last_run_status=$lrs"

    Assert-Check 'breaker_not_halted' (-not [bool]$h.breaker_halted) "halted=$($h.breaker_halted) reason=$($h.breaker_reason)"

    $disk = [double]$h.disk_free_gb
    Assert-Check 'disk_free_ok' ($disk -ge 2) "disk_free_gb=$disk"

    # Staleness: WARN only (weekend/holiday gaps are normal, not failures).
    if ($h.last_run_finished_at) {
        try {
            $fin = [datetimeoffset]::Parse([string]$h.last_run_finished_at)
            $ageH = [math]::Round(([datetimeoffset]::Now - $fin).TotalHours, 1)
            Warn-Check 'last_run_recent' ($ageH -le 30) "age=${ageH}h (gaps normal across weekends/holidays)"
        } catch {
            Warn-Check 'last_run_recent' $false "unparseable last_run_finished_at=$($h.last_run_finished_at)"
        }
    } else {
        Warn-Check 'last_run_recent' $false "no last_run_finished_at"
    }
}

# Result + alerting on hard failures.
if ($script:Failures -gt 0) {
    $summary = "smoke_test: $($script:Failures) hard check(s) failed -- " + ($script:FailMsgs -join ' | ')
    Write-Step "=== FAILED: $summary ==="
    try { Write-EventLog -LogName Application -Source 'TradingAgent' -EntryType Error -EventId 1001 -Message $summary -ErrorAction SilentlyContinue } catch {}
    if ($env:TRADING_NOTIFY_WEBHOOK) {
        try {
            Invoke-RestMethod -Uri $env:TRADING_NOTIFY_WEBHOOK -Method Post -Body (@{ severity = 'CRITICAL'; title = 'smoke_test failed'; body = $summary } | ConvertTo-Json) -ContentType 'application/json' -TimeoutSec 5 -ErrorAction SilentlyContinue
        } catch {}
    }
    Write-Host ""
    Write-Host "SMOKE TEST FAILED: $($script:Failures) check(s)."
    exit 2
} else {
    Write-Step "=== PASSED ==="
    Write-Host ""
    Write-Host "SMOKE TEST PASSED."
    exit 0
}
