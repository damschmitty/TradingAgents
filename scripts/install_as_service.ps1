#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Install TradingAgentService as a Windows Service via NSSM.

.DESCRIPTION
    Wraps uvicorn in NSSM so Windows manages the lifecycle:
      - Auto-start on boot (SERVICE_AUTO_START)
      - Auto-restart on failure (no external watchdog needed)
      - Log rotation: append + daily + 10MB cap
      - Runs as LocalSystem (no Windows password to set)
      - Project-local TradingAgents state dir, injected via NSSM
        AppEnvironmentExtra so the SYSTEM profile is irrelevant

    Idempotent -- safe to re-run. Existing service is stopped + reinstalled.
    Existing Startup folder launcher is disabled (kept as .disabled for
    rollback). Existing user-home TradingAgents state is migrated into
    the project state dir on first install.

.NOTES
    Must run elevated (UAC). ASCII-only by convention -- PowerShell 5.1
    on Windows reads .ps1 files as Windows-1252 unless they carry a UTF-8
    BOM, so non-ASCII characters break the parser.
#>

$ErrorActionPreference = 'Stop'

# ===== Transcript =================================================
# Capture everything (including elevated-context output we wouldn't otherwise
# see from the launching session) to a log file. Started before any work so
# even early failures get logged.
$_installLogDir = 'D:\Claude\Projects\tradingagent\logs'
if (-not (Test-Path $_installLogDir)) { New-Item -ItemType Directory -Force -Path $_installLogDir | Out-Null }
$_installLog = Join-Path $_installLogDir 'install_service.log'
try { Stop-Transcript -ErrorAction SilentlyContinue | Out-Null } catch {}
Start-Transcript -Path $_installLog -Force -ErrorAction SilentlyContinue | Out-Null
Write-Host "Transcript started: $_installLog"
Write-Host "Running as: $env:USERNAME (elevated: $((New-Object System.Security.Principal.WindowsPrincipal([System.Security.Principal.WindowsIdentity]::GetCurrent())).IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)))"

# ===== Paths ======================================================
$projectRoot = 'D:\Claude\Projects\tradingagent'
$serviceName = 'TradingAgentService'
$displayName = 'Trading Agent Service'
$pythonExe   = Join-Path $projectRoot '.venv\Scripts\python.exe'
$logsDir     = Join-Path $projectRoot 'logs'
$toolsDir    = Join-Path $projectRoot 'tools'
$nssmPath    = Join-Path $toolsDir 'nssm.exe'
$stateDir    = Join-Path $projectRoot 'state'
$taStateDir  = Join-Path $stateDir 'tradingagents'  # project-local TradingAgents home

# User-home TradingAgents dir we may need to migrate from (one-time).
# Even when elevated, $env:USERPROFILE on UAC-consent elevation stays as
# the operator's profile (same user, elevated token), so this resolves
# correctly to C:\Users\<operator>\.tradingagents.
$userHomeTA = Join-Path $env:USERPROFILE '.tradingagents'

$startupCmd = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\TradingAgentService.cmd'

function Write-Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

# ===== Pre-flight =================================================
Write-Step "Pre-flight checks"
if (-not (Test-Path $pythonExe)) { throw "python not found at $pythonExe" }
if (-not (Test-Path (Join-Path $projectRoot 'service.py'))) { throw "service.py not found in $projectRoot" }
New-Item -ItemType Directory -Force -Path $toolsDir, $logsDir, $taStateDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $taStateDir 'logs'),
                                          (Join-Path $taStateDir 'cache'),
                                          (Join-Path $taStateDir 'memory') | Out-Null

# ===== 1. Download NSSM if needed =================================
if (-not (Test-Path $nssmPath)) {
    Write-Step "Downloading NSSM 2.24"
    $tmpZip = Join-Path $env:TEMP 'nssm-2.24.zip'
    $tmpDir = Join-Path $env:TEMP 'nssm-2.24-extract'
    if (Test-Path $tmpDir) { Remove-Item -Recurse -Force $tmpDir }
    Invoke-WebRequest -Uri 'https://nssm.cc/release/nssm-2.24.zip' -OutFile $tmpZip -UseBasicParsing
    Expand-Archive -Path $tmpZip -DestinationPath $tmpDir -Force
    $arch = if ([Environment]::Is64BitOperatingSystem) { 'win64' } else { 'win32' }
    Copy-Item -Path (Join-Path $tmpDir "nssm-2.24\$arch\nssm.exe") -Destination $nssmPath
    Remove-Item -Recurse -Force $tmpDir
    Remove-Item $tmpZip
    Write-Host "    NSSM installed at $nssmPath"
} else {
    Write-Host "    NSSM already present at $nssmPath"
}

# ===== 2. Stop existing standalone uvicorn if running =============
# IMPORTANT: must run BEFORE migration so file locks don't block robocopy
# (running uvicorn holds trading_memory.md open between runs).
Write-Step "Stopping any existing standalone uvicorn on 8765"
$conn = Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue
if ($conn) {
    $listener_pid = $conn.OwningProcess
    $proc = Get-Process -Id $listener_pid -ErrorAction SilentlyContinue
    Write-Host "    listener PID=$listener_pid ($($proc.ProcessName)) -- stopping"
    Stop-Process -Id $listener_pid -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
} else {
    Write-Host "    no listener on 8765"
}

# ===== 3. Migrate user-home TradingAgents state -> project state ==
# Only copy what's missing; never overwrite. Idempotent on re-run.
# Uses Copy-Item rather than robocopy because robocopy's exit codes
# are flaky on cross-drive copies with held files.
Write-Step "Migrating TradingAgents state (~/.tradingagents -> project state)"
foreach ($sub in @('logs','cache','memory')) {
    $src = Join-Path $userHomeTA $sub
    $dst = Join-Path $taStateDir $sub
    if (-not (Test-Path $src)) {
        Write-Host "    $src does not exist -- skipping"
        continue
    }
    if (-not (Test-Path $dst)) { New-Item -ItemType Directory -Path $dst -Force | Out-Null }
    $files = Get-ChildItem -Path $src -Recurse -File -ErrorAction SilentlyContinue
    $copied = 0; $skipped = 0; $errors = 0
    foreach ($f in $files) {
        $rel = $f.FullName.Substring($src.Length).TrimStart('\')
        $dstFile = Join-Path $dst $rel
        $dstParent = Split-Path -Parent $dstFile
        if (-not (Test-Path $dstParent)) { New-Item -ItemType Directory -Path $dstParent -Force | Out-Null }
        if (Test-Path $dstFile) { $skipped++; continue }
        try { Copy-Item -LiteralPath $f.FullName -Destination $dstFile -ErrorAction Stop; $copied++ }
        catch { $errors++ }
    }
    Write-Host "    $sub`: copied=$copied skipped=$skipped errors=$errors"
}

# ===== 4. Remove existing service if present (idempotent reinstall) =
Write-Step "Removing any existing $serviceName"
$svc = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
if ($svc) {
    Write-Host "    stopping + removing existing service"
    & $nssmPath stop $serviceName confirm 2>$null | Out-Null
    Start-Sleep -Seconds 2
    & $nssmPath remove $serviceName confirm | Out-Null
    Start-Sleep -Seconds 2
} else {
    Write-Host "    no existing $serviceName"
}

# ===== 5. Install + configure the service =========================
Write-Step "Installing $serviceName via NSSM"
& $nssmPath install $serviceName $pythonExe '-m' 'uvicorn' 'service:app' '--host' '127.0.0.1' '--port' '8765' '--workers' '1' | Out-Null

Write-Step "Configuring $serviceName"
& $nssmPath set $serviceName DisplayName  $displayName | Out-Null
& $nssmPath set $serviceName Description  'TradingAgents FastAPI paper-trading service. Auto-restart on failure.' | Out-Null
& $nssmPath set $serviceName AppDirectory $projectRoot | Out-Null
& $nssmPath set $serviceName Start        'SERVICE_AUTO_START' | Out-Null

# Restart behavior on any exit (clean or crash)
& $nssmPath set $serviceName AppExit         Default Restart  | Out-Null
& $nssmPath set $serviceName AppRestartDelay 5000             | Out-Null    # 5s pause before respawn
& $nssmPath set $serviceName AppThrottle     10000            | Out-Null    # if process dies <10s after start, throttle

# Logging: append (don't truncate), rotate daily and at 10 MB
& $nssmPath set $serviceName AppStdout                       (Join-Path $logsDir 'service_stdout.log') | Out-Null
& $nssmPath set $serviceName AppStderr                       (Join-Path $logsDir 'service_stderr.log') | Out-Null
& $nssmPath set $serviceName AppStdoutCreationDisposition    4              | Out-Null    # OPEN_ALWAYS = append
& $nssmPath set $serviceName AppStderrCreationDisposition    4              | Out-Null
& $nssmPath set $serviceName AppRotateFiles                  1              | Out-Null    # enable rotation
& $nssmPath set $serviceName AppRotateOnline                 1              | Out-Null    # rotate without restarting
& $nssmPath set $serviceName AppRotateSeconds                86400          | Out-Null    # 24h
& $nssmPath set $serviceName AppRotateBytes                  10485760       | Out-Null    # 10 MB

# Inject TradingAgents path overrides so state lives in the project, not ~/.tradingagents/
# (avoids the LocalSystem profile resolution issue entirely).
# IMPORTANT: pass each VAR=value as a separate argument to nssm. Joining
# with null bytes (`0) gets truncated by Windows command-line parsing
# at the first null, silently dropping all but the first var.
& $nssmPath set $serviceName AppEnvironmentExtra `
    "TRADINGAGENTS_RESULTS_DIR=$(Join-Path $taStateDir 'logs')" `
    "TRADINGAGENTS_CACHE_DIR=$(Join-Path $taStateDir 'cache')" `
    "TRADINGAGENTS_MEMORY_LOG_PATH=$(Join-Path $taStateDir 'memory\trading_memory.md')" | Out-Null

# Graceful-stop handling: SIGTERM-equivalent via console ctrl, then kill after timeout
& $nssmPath set $serviceName AppStopMethodSkip   0     | Out-Null    # try all stop methods in order
& $nssmPath set $serviceName AppStopMethodConsole 1500 | Out-Null    # 1.5s for ctrl-c
& $nssmPath set $serviceName AppStopMethodWindow  1500 | Out-Null    # 1.5s for WM_CLOSE
& $nssmPath set $serviceName AppStopMethodThreads 1500 | Out-Null    # 1.5s for thread exit
# (final fallback: terminate process)

# ===== 6. Disable Startup folder launcher to avoid double-start ===
Write-Step "Disabling Startup folder launcher (kept as .disabled for rollback)"
if (Test-Path $startupCmd) {
    $disabled = "$startupCmd.disabled"
    if (Test-Path $disabled) { Remove-Item -Force $disabled }
    Move-Item -Path $startupCmd -Destination $disabled -Force
    Write-Host "    $startupCmd -> $disabled"
} else {
    Write-Host "    $startupCmd not present -- nothing to disable"
}

# ===== 7. Start service ===========================================
Write-Step "Starting $serviceName"
& $nssmPath start $serviceName | Out-Null

# ===== 8. Verify ==================================================
Write-Step "Verifying"
Start-Sleep -Seconds 4
$svc = Get-Service -Name $serviceName
Write-Host "    service status: $($svc.Status)"

$start = Get-Date
$healthy = $false
$resp = $null
while ((Get-Date) - $start -lt [TimeSpan]::FromSeconds(30)) {
    try {
        $resp = Invoke-WebRequest -Uri 'http://127.0.0.1:8765/healthz' -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        if ($resp.StatusCode -eq 200) { $healthy = $true; break }
    } catch {}
    Start-Sleep -Milliseconds 1000
}
if ($healthy) {
    Write-Host "    healthz OK after $([math]::Round(((Get-Date) - $start).TotalSeconds, 1))s: $($resp.Content)" -ForegroundColor Green
} else {
    Write-Warning "    healthz did not respond within 30s -- check $logsDir\service_stderr.log"
}

Write-Host ""
Write-Host "Done. Service is installed and managed by Windows SCM." -ForegroundColor Green
Write-Host "Useful commands:" -ForegroundColor Gray
Write-Host "  Get-Service $serviceName                                    # status" -ForegroundColor Gray
Write-Host "  Restart-Service $serviceName                                # manual restart" -ForegroundColor Gray
Write-Host "  & '$nssmPath' edit $serviceName                             # GUI config" -ForegroundColor Gray
Write-Host "  Get-Content $logsDir\service_stderr.log -Tail 50 -Wait      # live logs" -ForegroundColor Gray

Stop-Transcript -ErrorAction SilentlyContinue | Out-Null
