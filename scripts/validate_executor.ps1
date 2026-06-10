# One-shot validation run with ignore_window=true.
# Triggers /run via POST during market hours regardless of the runner's
# ET-window guard. Writes JSON result to logs/validation_run_<ts>.json.
# Used to validate that the new tier-sizing executor works end-to-end.
$ErrorActionPreference = 'Continue'

$projectRoot = 'D:\Claude\Projects\tradingagent'
$envPath = Join-Path $projectRoot '.env'
$logsDir = Join-Path $projectRoot 'logs'
$runLog = Join-Path $logsDir ('validation_run_' + (Get-Date -Format 'yyyy-MM-dd_HH-mm') + '.json')
$healthLog = Join-Path $logsDir ('validation_health_' + (Get-Date -Format 'yyyy-MM-dd_HH-mm') + '.log')

function Write-Step {
    param([string]$Msg)
    "$(Get-Date -Format o) [step] $Msg" | Out-File -FilePath $healthLog -Append -Encoding utf8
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
    $resp.Content | Out-File -FilePath $runLog -Encoding utf8
    Write-Step "/run returned, elapsed $([int]((Get-Date) - $startedAt).TotalSeconds)s, written to $runLog"
    Write-Step "=== validate_executor.ps1 finished cleanly ==="
} catch {
    Write-Step "/run FAILED: $($_.Exception.Message)"
    @{
        error = $_.Exception.Message
        status = $_.Exception.Response.StatusCode
        startedAt = $startedAt
        finishedAt = Get-Date
    } | ConvertTo-Json | Out-File -FilePath $runLog -Encoding utf8
    throw
}
