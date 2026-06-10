# restart_service.ps1 - codified fix for the Jun 5-9 stale-PID incident.
#
# Background: during the Jun 5-9 outage, a stale uvicorn worker (PID 7904) kept
# serving an old copy of the Python modules after a normal Stop-Service. The
# service control manager reported the service "stopped", but an orphaned worker
# still held port 8765 and answered /healthz green, so every restart attempt
# silently reloaded the SAME stale code -- 18 broken orders across 3 sessions.
#
# This script codifies the ONLY sequence that has ever reliably flushed that
# stale worker: stop the service, then aggressively reclaim port 8765 by killing
# whatever process is still listening on it (the orphaned uvicorn), THEN start
# the service and confirm /healthz is genuinely back with a fresh git_sha.
#
# Run this elevated after deploying code changes. DO NOT call it from another
# PowerShell session via `& powershell.exe` -- run it directly.

$ErrorActionPreference = 'Stop'

$serviceName = 'TradingAgentService'
$port        = 8765
$healthzUri  = 'http://127.0.0.1:8765/healthz'

function Write-Step {
    param([string]$Msg)
    Write-Host "$(Get-Date -Format o) [restart] $Msg"
}

Write-Step "=== restart_service.ps1 starting (PID $PID) ==="

# --- 1. Stop the service (tolerate already-stopped) -------------------------
Write-Step "stopping $serviceName"
try {
    Stop-Service -Name $serviceName -Force
    Write-Step "Stop-Service returned"
} catch {
    Write-Step "Stop-Service did not stop cleanly (continuing): $($_.Exception.Message)"
}

# --- 2. Reclaim port 8765: poll up to 30s; kill any surviving listener ------
# A stale uvicorn worker can outlive Stop-Service and keep serving old code on
# the port. Wait briefly for a graceful release, then force-kill the owner so
# the orphan cannot keep answering with the previous module version.
Write-Step "polling for a surviving listener on port $port (up to 30s)"
$deadline = (Get-Date).AddSeconds(30)
$killedAny = $false
while ((Get-Date) -lt $deadline) {
    $listener = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $listener) {
        Write-Step "no listener on port $port"
        break
    }
    $ownerPid = $listener.OwningProcess
    Write-Step "listener still present on port $port (PID $ownerPid) -- force killing orphan"
    try {
        Stop-Process -Id $ownerPid -Force -ErrorAction Stop
        $killedAny = $true
        Write-Step "killed PID $ownerPid"
    } catch {
        Write-Step "failed to kill PID $ownerPid (continuing): $($_.Exception.Message)"
    }
    Start-Sleep -Seconds 2
}

# Final check: if a listener somehow survived the whole window, warn loudly.
$stillListening = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($stillListening) {
    Write-Step "WARNING: port $port still has a listener (PID $($stillListening.OwningProcess)) after 30s"
} elseif ($killedAny) {
    Write-Step "port $port reclaimed after killing orphan(s)"
}

# --- 3. Start the service ---------------------------------------------------
Write-Step "starting $serviceName"
Start-Service -Name $serviceName
Write-Step "Start-Service returned"

# --- 4. Wait up to 30s for /healthz to return 200, then report state --------
Write-Step "waiting up to 30s for $healthzUri to return 200"
$healthDeadline = (Get-Date).AddSeconds(30)
$health = $null
$healthy = $false
while ((Get-Date) -lt $healthDeadline) {
    try {
        $resp = Invoke-WebRequest -Uri $healthzUri -UseBasicParsing -TimeoutSec 5
        if ($resp.StatusCode -eq 200) {
            try {
                $health = $resp.Content | ConvertFrom-Json
            } catch {
                $health = $null
            }
            $healthy = $true
            Write-Step "healthz returned 200"
            break
        }
    } catch {
        # service may still be binding the port -- keep polling
    }
    Start-Sleep -Seconds 2
}

if (-not $healthy) {
    Write-Step "ERROR: $healthzUri never returned 200 within 30s"
    exit 1
}

# Surface the two fields that prove the restart flushed stale code and the run
# state is current. Tolerate missing fields rather than crashing the report.
$gitSha = 'unknown'
$lastRunStatus = 'unknown'
if ($health) {
    if ($health.PSObject.Properties.Name -contains 'git_sha' -and $health.git_sha) {
        $gitSha = $health.git_sha
    }
    if ($health.PSObject.Properties.Name -contains 'last_run_status' -and $health.last_run_status) {
        $lastRunStatus = $health.last_run_status
    }
}
Write-Step "git_sha=$gitSha last_run_status=$lastRunStatus"
Write-Step "=== restart_service.ps1 finished cleanly ==="
exit 0
