# write_brief.ps1 - produce the compact Trading section for Link's (OpenClaw)
# morning briefing and PUSH it into the OpenClaw workspace.
#
# Why push (not let Link pull): the trading service binds 127.0.0.1 on Windows,
# which Link (running in WSL, separate network namespace) cannot reach reliably.
# So Windows curls the local service and writes a plain-markdown file into the
# WSL workspace (filesystem crosses cleanly via \\wsl.localhost\...). Link's
# 09:00 CEST daily-briefing cron just `cat`s the file - no cross-namespace
# networking, always fresh.
#
# Schedule ~08:50 CEST (10 min before the briefing). Trade-free / read-only.
# ASCII-only body so the .ps1 parses on PS 5.1 and the markdown stays portable.

$ErrorActionPreference = 'Continue'

if ($env:TRADINGAGENT_HOME) { $projectRoot = $env:TRADINGAGENT_HOME } else { $projectRoot = Split-Path -Parent $PSScriptRoot }
$envPath = Join-Path $projectRoot '.env'
$logDir  = Join-Path $projectRoot 'logs'
$outWsl  = '\\wsl.localhost\Ubuntu\home\edison\.openclaw\workspace\trading-brief.md'
$nowIso  = (Get-Date).ToString('yyyy-MM-ddTHH:mm:sszzz')

function Save-Brief([string]$body) {
    # LF endings, UTF-8 no BOM (clean markdown for the WSL/Telegram consumer).
    $text = ($body -replace "`r`n", "`n")
    $enc  = New-Object System.Text.UTF8Encoding $false
    try {
        [IO.File]::WriteAllText($outWsl, $text, $enc)
    } catch {
        # WSL/workspace unreachable - keep a local copy so the data is not lost.
        try { [IO.File]::WriteAllText((Join-Path $logDir 'trading-brief.md'), $text, $enc) } catch {}
    }
}

# Token from .env (strip inline comment + surrounding quotes).
$line = Get-Content $envPath | Where-Object { $_ -match '^TRADING_SERVICE_TOKEN=' } | Select-Object -First 1
$tok  = (($line -split '=', 2)[1] -replace '\s*#.*$', '' -replace "^['""]|['""]$", '').Trim()

try {
    $st = Invoke-RestMethod -Uri 'http://127.0.0.1:8765/status'  -Headers @{ 'X-Token' = $tok } -TimeoutSec 30
    $hz = Invoke-RestMethod -Uri 'http://127.0.0.1:8765/healthz' -TimeoutSec 15
} catch {
    Save-Brief "generated: $nowIso`n- ALERT: trading service unreachable on 127.0.0.1:8765 ($($_.Exception.Message))"
    exit 0
}

$pv    = [math]::Round([double]$st.account.portfolio_value)
$day   = [math]::Round([double]$st.account.day_pnl)
$incep = $pv - 100000
$lr    = $st.last_run

$acted = @($lr.decisions |
    Where-Object { $_.action -and $_.action -ne 'HOLD' -and ($_.action -notlike 'SKIP_*') } |
    ForEach-Object { "$($_.ticker) $($_.action)" })
$didStr = if ($acted.Count) { ($acted -join ', ') } else { 'no trades (all HOLD/at-target)' }

$alerts = @()
if ($hz.breaker_halted) { $alerts += "CIRCUIT BREAKER HALTED - $($hz.breaker_reason)" }
if ($lr.status -in @('FAILED', 'INFRA_ERROR')) { $alerts += "last run $($lr.status)" }
elseif ($lr.status -eq 'DEGRADED') { $alerts += 'last run degraded' }
if ([int]$lr.data_warnings_count -ge 3) { $alerts += "$($lr.data_warnings_count) data warnings" }
if ([double]$hz.disk_free_gb -lt 5) { $alerts += "low disk $($hz.disk_free_gb)GB" }
$alertStr = if ($alerts.Count) { ($alerts -join '; ') } else { 'none' }

# Body = the lines that appear UNDER the TRADING header in the briefing.
# The leading "generated:" line is a staleness marker Link checks but does NOT print.
$body = @"
generated: $nowIso
- Portfolio USD $pv | day P&L USD $day | vs 100k start USD $incep
- Last run $($lr.date): $($lr.status) | $($lr.executed_count) acted / $($lr.error_count) err | run P&L USD $($lr.pnl)
- Did: $didStr
- Alerts: $alertStr
"@

Save-Brief $body
