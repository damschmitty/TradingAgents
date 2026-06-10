# One-shot validation run with ignore_window=true.
# Triggers /run via POST during market hours regardless of the runner's
# ET-window guard. Writes JSON result to logs/validation_run_<ts>.json.
# Used to validate that the new tier-sizing executor works end-to-end.
$ErrorActionPreference = 'Stop'

# Any terminating error (thrown below, or a Stop-elevated failure) exits 2 so
# the Task Scheduler LastResult reflects a real failure instead of a clean 0.
trap {
    try { Write-Step "FATAL: $($_.Exception.Message)" } catch { }
    exit 2
}

$projectRoot = 'D:\Claude\Projects\tradingagent'
$envPath = Join-Path $projectRoot '.env'
$logsDir = Join-Path $projectRoot 'logs'
$runLog = Join-Path $logsDir ('validation_run_' + (Get-Date -Format 'yyyy-MM-dd_HH-mm') + '.json')
$healthLog = Join-Path $logsDir ('validation_health_' + (Get-Date -Format 'yyyy-MM-dd_HH-mm') + '.log')

function Write-Step {
    param([string]$Msg)
    "$(Get-Date -Format o) [step] $Msg" | Out-File -FilePath $healthLog -Append -Encoding utf8
}

# Write JSON to a file as UTF-8 WITHOUT BOM (so downstream JSON parsers are happy).
function Write-JsonNoBom {
    param([string]$Path, [string]$Content)
    [System.IO.File]::WriteAllText($Path, $Content, (New-Object System.Text.UTF8Encoding $false))
}

Write-Step "=== validate_executor.ps1 starting (PID $PID) ==="

$line = Get-Content $envPath | Where-Object { $_ -match '^TRADING_SERVICE_TOKEN=' } | Select-Object -First 1
if (-not $line) { Write-Step "TRADING_SERVICE_TOKEN not found"; throw "no token" }
$token = (($line -split '=', 2)[1] -replace '\s*#.*$', '' -replace "^['""]|['""]$", '').Trim()
Write-Step "token loaded (length=$($token.Length))"

try {
    $h = Invoke-WebRequest -Uri 'http://127.0.0.1:8765/healthz' -UseBasicParsing -TimeoutSec 5
    Write-Step "healthz OK: $($h.Content)"
} catch {
    Write-Step "healthz FAILED: $($_.Exception.Message)"
    throw
}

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
    Write-JsonNoBom -Path $runLog -Content $resp.Content
    Write-Step "/run returned, elapsed $([int]((Get-Date) - $startedAt).TotalSeconds)s, written to $runLog"
} catch {
    Write-Step "/run FAILED: $($_.Exception.Message)"
    $errJson = @{
        error = $_.Exception.Message
        status = $_.Exception.Response.StatusCode
        startedAt = $startedAt
        finishedAt = Get-Date
    } | ConvertTo-Json
    Write-JsonNoBom -Path $runLog -Content $errJson
    throw
}

# Parse the run body and decide pass/fail from the real status field, not just
# the HTTP 200. Mirrors daily_run.ps1: FAILED/DEGRADED/HALTED/INFRA_ERROR is a
# hard failure; a SKIPPED is only benign for the calendar reasons below.
$body = $null
try {
    $body = $resp.Content | ConvertFrom-Json
} catch {
    Write-Step "could not parse /run response as JSON: $($_.Exception.Message)"
    throw "Validation /run returned unparseable body"
}

$status = "$($body.status)".ToUpper()
$reason = "$($body.reason)".ToLower()
$benignSkipReasons = @('market_holiday', 'market_closed', 'weekend')

if ($status -in @('FAILED', 'DEGRADED', 'HALTED', 'INFRA_ERROR')) {
    Write-Step "/run reported status=$status (reason=$reason)"
    throw "Validation run status=$status"
}

if ($status -eq 'SKIPPED' -and ($benignSkipReasons -notcontains $reason)) {
    Write-Step "/run reported unexpected SKIPPED (reason=$reason)"
    throw "Validation run unexpectedly SKIPPED (reason=$reason)"
}

Write-Step "validation status=$status (reason=$reason) -- OK"
Write-Step "=== validate_executor.ps1 finished cleanly ==="
exit 0
