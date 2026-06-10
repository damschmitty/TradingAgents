# smoke_test.ps1 - Phase 5 pre-production smoke harness (arch rec #7).
#
# Intended to be wired to a 09:00 scheduled task by the operator, ~12h before
# the 21:30 production run, so a broken paper bot is caught early in the day
# instead of at the live window. It POSTs /run?ignore_window=true against the
# paper service and asserts the run actually did something useful:
#   - status == OK
#   - decisions is non-empty
#   - no decision action is EXECUTION_ERROR or ANALYSIS_ERROR
#   - at least one decision action is not HOLD and not a SKIP_* (catches the
#     silent all-HOLD / all-SKIP failure mode where status is OK but nothing
#     was ever evaluated)
#   - data_warnings_count is within a sane band (warn only) relative to the
#     watchlist size
#
# Each check prints PASS/FAIL; any FAIL makes the script exit non-zero (2) so a
# scheduled task LastResult reflects reality. The data-warnings band is a WARN,
# not a FAIL, so a noisy-data day does not block the production run on its own.
#
# Reads TRADING_SERVICE_TOKEN from .env the same way daily_run.ps1 does.
# DO NOT manage the uvicorn lifecycle here -- the service must already be up.

$ErrorActionPreference = 'Stop'

if ($env:TRADINGAGENT_HOME) { $projectRoot = $env:TRADINGAGENT_HOME } else { $projectRoot = Split-Path -Parent $PSScriptRoot }
$envPath = Join-Path $projectRoot '.env'
$logsDir = Join-Path $projectRoot 'logs'
New-Item -ItemType Directory -Force -Path $logsDir | Out-Null

$smokeLog = Join-Path $logsDir ('smoke_test_' + (Get-Date -Format 'yyyy-MM-dd_HH-mm') + '.json')

# Per-step logging so a future smoke failure can be diagnosed without rerunning.
function Write-Step {
    param([string]$Msg)
    "$(Get-Date -Format o) [smoke] $Msg" | Out-File -FilePath (Join-Path $logsDir ('smoke_test_' + (Get-Date -Format 'yyyy-MM-dd') + '.log')) -Append -Encoding utf8
}

# Check accounting: every check appends here; any FAIL flips the overall result.
$script:Failures = 0
function Assert-Check {
    param([string]$Name, [bool]$Ok, [string]$Detail = '')
    if ($Ok) {
        $msg = "PASS  $Name"
        if ($Detail) { $msg = "$msg -- $Detail" }
        Write-Host $msg
        Write-Step $msg
    } else {
        $script:Failures++
        $msg = "FAIL  $Name"
        if ($Detail) { $msg = "$msg -- $Detail" }
        Write-Host $msg
        Write-Step $msg
    }
}
function Warn-Check {
    param([string]$Name, [bool]$Ok, [string]$Detail = '')
    if ($Ok) {
        $msg = "PASS  $Name"
    } else {
        $msg = "WARN  $Name"
    }
    if ($Detail) { $msg = "$msg -- $Detail" }
    Write-Host $msg
    Write-Step $msg
}

Write-Step "=== smoke_test.ps1 starting (PID $PID) ==="

# Parse TRADING_SERVICE_TOKEN out of .env (strip inline comments and quotes),
# exactly as daily_run.ps1 does.
Write-Step "reading .env"
$line = Get-Content $envPath | Where-Object { $_ -match '^TRADING_SERVICE_TOKEN=' } | Select-Object -First 1
if (-not $line) { throw "TRADING_SERVICE_TOKEN not found in $envPath" }
$token = ($line -split '=', 2)[1] -replace '\s*#.*$', '' -replace "^['""]|['""]$", ''
$token = $token.Trim()
if (-not $token) { throw "TRADING_SERVICE_TOKEN is empty in $envPath" }
Write-Step "token loaded (length=$($token.Length))"

# Derive watchlist size from .env (same convention as experiment_config.py:
# comma-separated symbols, default AAPL => size 1). Used only to scale the
# data-warnings band. Falls back to 1 if WATCHLIST is unset/blank.
$watchlistSize = 1
$wlLine = Get-Content $envPath | Where-Object { $_ -match '^WATCHLIST=' } | Select-Object -First 1
if ($wlLine) {
    $wlRaw = ($wlLine -split '=', 2)[1] -replace '\s*#.*$', '' -replace "^['""]|['""]$", ''
    $symbols = @($wlRaw -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($symbols.Count -gt 0) { $watchlistSize = $symbols.Count }
}
Write-Step "watchlist size = $watchlistSize"

# Fire the run. ignore_window=true so the smoke test can run at 09:00 outside
# the ET trading window; the executor's own paper/clock/calendar gates still
# apply, so this never trades for real.
Write-Step "POSTing /run?ignore_window=true (TimeoutSec=1800)"
$startedAt = Get-Date
try {
    $resp = Invoke-WebRequest `
        -Uri 'http://127.0.0.1:8765/run?ignore_window=true' `
        -Method POST `
        -Headers @{ 'X-Token' = $token } `
        -ContentType 'application/json' `
        -TimeoutSec 1800 `
        -UseBasicParsing
    [System.IO.File]::WriteAllText($smokeLog, $resp.Content, (New-Object System.Text.UTF8Encoding $false))
    Write-Step "/run returned, elapsed $([int]((Get-Date) - $startedAt).TotalSeconds)s, written to $smokeLog"
} catch {
    Write-Step "/run request FAILED -- $($_.Exception.Message)"
    Write-Host "FAIL  run_request -- $($_.Exception.Message)"
    exit 2
}

try {
    $body = $resp.Content | ConvertFrom-Json
} catch {
    Write-Step "response JSON parse FAILED -- $($_.Exception.Message)"
    Write-Host "FAIL  response_json -- could not parse run response as JSON"
    exit 2
}

# --- Assertions ----------------------------------------------------------

# 1. status == OK
$runStatus = $body.status
Assert-Check 'status_ok' ($runStatus -eq 'OK') "status=$runStatus"

# 2. decisions is non-empty
$decisions = @($body.decisions)
Assert-Check 'decisions_non_empty' ($decisions.Count -gt 0) "count=$($decisions.Count)"

# 3. no decision action is EXECUTION_ERROR or ANALYSIS_ERROR
$errorActions = @('EXECUTION_ERROR', 'ANALYSIS_ERROR')
$erroredCount = @($decisions | Where-Object { $errorActions -contains $_.action }).Count
Assert-Check 'no_execution_or_analysis_errors' ($erroredCount -eq 0) "errored=$erroredCount"

# 4. at least one decision action is NOT HOLD and not a SKIP_* (silent all-HOLD
#    / all-SKIP catcher: status can read OK while nothing was actually acted on)
$actionable = @($decisions | Where-Object {
    $_.action -and $_.action -ne 'HOLD' -and ($_.action -notlike 'SKIP_*')
})
Assert-Check 'at_least_one_actionable' ($actionable.Count -gt 0) "actionable=$($actionable.Count) of $($decisions.Count)"

# 5. data_warnings_count within a sane band (WARN only). More than half the
#    watchlist worth of warnings is suspicious but not fatal.
$warnCount = [int]$body.data_warnings_count
$warnBand = [int][math]::Floor($watchlistSize / 2)
Warn-Check 'data_warnings_in_band' ($warnCount -le $warnBand) "count=$warnCount band<=$warnBand watchlist=$watchlistSize"

# --- Result --------------------------------------------------------------

if ($script:Failures -gt 0) {
    Write-Step "=== smoke_test.ps1 FAILED ($($script:Failures) check(s)) ==="
    Write-Host ""
    Write-Host "SMOKE TEST FAILED: $($script:Failures) check(s) failed."
    exit 2
} else {
    Write-Step "=== smoke_test.ps1 PASSED ==="
    Write-Host ""
    Write-Host "SMOKE TEST PASSED."
    exit 0
}
