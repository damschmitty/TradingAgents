# daily_run.ps1 - invoked by Windows Task Scheduler at 20:30 BST weekdays.
# Reads TRADING_SERVICE_TOKEN from .env, POSTs /run, writes JSON response to logs/.
#
# DST note: this script assumes system time is BST (UTC+1) and NYSE is at EDT (UTC-4),
# so 20:30 BST = 15:30 ET. The runner enforces an ET window guard internally
# (15:00-15:59 ET), so during the brief DST-mismatch periods (early Nov / late Mar)
# the runner will return SKIPPED if the wall-clock fires outside the ET window.
# Adjust the schtasks /st value twice a year if needed.

$ErrorActionPreference = 'Stop'

$projectRoot = 'D:\Claude\Projects\tradingagent'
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

# Fire the run (single-flight on the server side; max 30 min for full watchlist)
$runLog = Join-Path $logsDir ('scheduled_run_' + (Get-Date -Format 'yyyy-MM-dd_HH-mm') + '.json')
$startedAt = Get-Date
Write-Step "step 4: POSTing /run (TimeoutSec=1800)"

try {
    $resp = Invoke-WebRequest `
        -Uri 'http://127.0.0.1:8765/run' `
        -Method POST `
        -Headers @{ 'X-Token' = $token } `
        -ContentType 'application/json' `
        -TimeoutSec 1800 `
        -UseBasicParsing
    $resp.Content | Out-File -FilePath $runLog -Encoding utf8
    Write-Step "step 4: /run returned, elapsed $([int]((Get-Date) - $startedAt).TotalSeconds)s, written to $runLog"
    Write-Step "=== daily_run.ps1 finished cleanly ==="
} catch {
    Write-Step "step 4: /run FAILED -- $($_.Exception.Message)"
    @{
        error      = $_.Exception.Message
        status     = $_.Exception.Response.StatusCode
        startedAt  = $startedAt
        finishedAt = Get-Date
    } | ConvertTo-Json | Out-File -FilePath $runLog -Encoding utf8
    throw
}
