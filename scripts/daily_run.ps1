# daily_run.ps1 - invoked by Windows Task Scheduler at 20:30 BST weekdays.
# Reads TRADING_SERVICE_TOKEN from .env, POSTs /run, writes JSON response to logs/.
#
# DST note: this script assumes system time is BST (UTC+1) and NYSE is at EDT (UTC-4),
# so 20:30 BST = 15:30 ET. The runner enforces an ET window guard internally
# (15:00-15:59 ET), so during the brief DST-mismatch periods (early Nov / late Mar)
# the runner will return SKIPPED if the wall-clock fires outside the ET window.
# Adjust the schtasks /st value twice a year if needed.

$ErrorActionPreference = 'Stop'

if ($env:TRADINGAGENT_HOME) { $projectRoot = $env:TRADINGAGENT_HOME } else { $projectRoot = Split-Path -Parent $PSScriptRoot }
$envPath     = Join-Path $projectRoot '.env'
$logsDir     = Join-Path $projectRoot 'logs'
New-Item -ItemType Directory -Force -Path $logsDir | Out-Null

$healthLog = Join-Path $logsDir ('scheduled_health_' + (Get-Date -Format 'yyyy-MM-dd_HH-mm') + '.log')

# Per-step verbose logging so future hangs can be pinpointed exactly.
function Write-Step {
    param([string]$Msg)
    "$(Get-Date -Format o) [step] $Msg" | Out-File -FilePath $healthLog -Append -Encoding utf8
}
Write-Step "=== daily_run.ps1 starting (PID $PID) ==="

# Parse TRADING_SERVICE_TOKEN out of .env (strip inline comments and quotes)
Write-Step "reading .env"
$line  = Get-Content $envPath | Where-Object { $_ -match '^TRADING_SERVICE_TOKEN=' } | Select-Object -First 1
if (-not $line) { throw "TRADING_SERVICE_TOKEN not found in $envPath" }
$token = ($line -split '=', 2)[1] -replace '\s*#.*$', '' -replace "^['""]|['""]$", ''
$token = $token.Trim()
if (-not $token) { throw "TRADING_SERVICE_TOKEN is empty in $envPath" }
Write-Step "token loaded (length=$($token.Length))"

# Verify uvicorn is up. We deliberately do NOT manage uvicorn lifecycle from
# this script -- every previous attempt to do so via Start-Process / cmd start /b
# hung indefinitely due to handle inheritance issues between PowerShell, cmd.exe,
# and the long-running uvicorn child. uvicorn lifecycle is owned exclusively by
# the Startup folder launcher (TradingAgentService.cmd -> start_service.ps1).
# If uvicorn is unhealthy, this script aborts loudly -- operator restart required.
Write-Step "checking /healthz on existing uvicorn"
try {
    $h = Invoke-WebRequest -Uri 'http://127.0.0.1:8765/healthz' -UseBasicParsing -TimeoutSec 5
    Write-Step "healthz OK: $($h.Content)"
} catch {
    Write-Step "healthz FAILED: $($_.Exception.Message)"
    throw "Trading service /healthz failed. Restart manually with: bash D:/Claude/Projects/tradingagent/scripts/start_service.ps1 (or log out and back in to trigger Startup launcher)."
}

# Inspect the /healthz business probe: a halted circuit breaker means capital
# may be exposed -- abort loudly rather than firing another run on top of it.
try {
    $health = $h.Content | ConvertFrom-Json
} catch {
    $health = $null
    Write-Step "healthz JSON parse failed: $($_.Exception.Message)"
}
if ($health -and $health.breaker_halted) {
    $breakerReason = $health.breaker_reason
    if (-not $breakerReason) { $breakerReason = 'unknown' }
    Write-Step "healthz reports breaker_halted: $breakerReason"
    throw "Trading service circuit breaker is HALTED (reason: $breakerReason). Aborting run."
}

# Fire the run (single-flight on the server side; max 30 min for full watchlist)
$runLog = Join-Path $logsDir ('scheduled_run_' + (Get-Date -Format 'yyyy-MM-dd_HH-mm') + '.json')
$startedAt = Get-Date
Write-Step "step 4: POSTing /run (TimeoutSec=1800)"

# Outcome status, decided after parsing the run response. Drives the final exit code.
$runStatus = $null
$benignSkip = $false

try {
    $resp = Invoke-WebRequest `
        -Uri 'http://127.0.0.1:8765/run?ignore_window=true' `
        -Method POST `
        -Headers @{ 'X-Token' = $token } `
        -ContentType 'application/json' `
        -TimeoutSec 1800 `
        -UseBasicParsing
    [System.IO.File]::WriteAllText($runLog, $resp.Content, (New-Object System.Text.UTF8Encoding $false))
    Write-Step "step 4: /run returned, elapsed $([int]((Get-Date) - $startedAt).TotalSeconds)s, written to $runLog"

    # Parse the body so a 200 with a FAILED/DEGRADED/HALTED/INFRA_ERROR status is
    # treated as a failure instead of "finished cleanly on any 200".
    $body = $resp.Content | ConvertFrom-Json
    $runStatus = $body.status
    $runReason = $body.reason
    Write-Step "step 4: parsed status=$runStatus reason=$runReason"

    if ($runStatus -in @('FAILED', 'DEGRADED', 'HALTED', 'INFRA_ERROR')) {
        throw "Daily run reported status=$runStatus (reason: $runReason)"
    }
    if ($runStatus -eq 'SKIPPED') {
        if ($runReason -in @('market_holiday', 'market_closed', 'weekend')) {
            $benignSkip = $true
            Write-Step "step 4: benign SKIPPED ($runReason)"
        } else {
            throw "Daily run SKIPPED for unexpected reason: $runReason"
        }
    }
    Write-Step "=== daily_run.ps1 finished cleanly (status=$runStatus) ==="
} catch {
    Write-Step "step 4: /run FAILED -- $($_.Exception.Message)"
    $errBody = @{
        error      = $_.Exception.Message
        status     = $_.Exception.Response.StatusCode
        startedAt  = $startedAt
        finishedAt = Get-Date
    } | ConvertTo-Json
    [System.IO.File]::WriteAllText($runLog, $errBody, (New-Object System.Text.UTF8Encoding $false))

    # Best-effort outbound alert. A dead/unset webhook must never disturb the
    # exit path, so swallow all errors and never pass secrets in the body.
    if ($env:TRADING_NOTIFY_WEBHOOK) {
        $payload = @{
            severity = 'FAILED'
            title    = 'daily_run.ps1 failed'
            body     = $_.Exception.Message
        } | ConvertTo-Json
        Invoke-RestMethod -Uri $env:TRADING_NOTIFY_WEBHOOK `
            -Method Post `
            -Body $payload `
            -ContentType 'application/json' `
            -TimeoutSec 5 `
            -ErrorAction SilentlyContinue | Out-Null
    }
    throw
}

# Truthful exit code so schtasks LastResult reflects reality: 0 only for a clean
# OK or a benign SKIPPED, otherwise 2.
if ($runStatus -eq 'OK' -or $benignSkip) {
    exit 0
} else {
    exit 2
}
