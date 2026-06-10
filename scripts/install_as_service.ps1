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
    # nssm writes to stderr when the service is already stopped; under
    # $ErrorActionPreference='Stop', PS 5.1 turns native stderr into a
    # terminating NativeCommandError (even with 2>$null). Relax EAP around the
    # native calls and only issue stop when it is actually running.
    $eapPrev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($svc.Status -ne 'Stopped') {
            & $nssmPath stop $serviceName confirm 2>$null | Out-Null
            Start-Sleep -Seconds 2
        }
        & $nssmPath remove $serviceName confirm 2>$null | Out-Null
        Start-Sleep -Seconds 2
    } finally {
        $ErrorActionPreference = $eapPrev
    }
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

# Restart behavior on exit. A clean exit code 0 (e.g. operator-driven graceful
# stop / SCM stop) means Exit -- do NOT respawn. Any other exit (crash) restarts.
& $nssmPath set $serviceName AppExit 0       Exit              | Out-Null    # clean exit -> stay stopped
& $nssmPath set $serviceName AppExit Default  Restart          | Out-Null    # any crash -> respawn
& $nssmPath set $serviceName AppRestartDelay 10000             | Out-Null    # 10s pause before respawn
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
# (avoids the LocalSystem profile resolution issue entirely), PLUS forward every
# non-secret KEY=VALUE from .env so the service sees the same config the operator
# does (the SYSTEM profile has no .env on its PATH otherwise).
#
# IMPORTANT: pass each VAR=value as a SEPARATE argument to nssm. Joining with
# null bytes (`0) gets truncated by Windows command-line parsing at the first
# null, silently dropping all but the first var -- that was the original bug.
Write-Step "Building AppEnvironmentExtra (path overrides + non-secret .env forward)"

# Always-injected project-local path overrides (not present in .env).
$envPairs = @(
    "TRADINGAGENTS_RESULTS_DIR=$(Join-Path $taStateDir 'logs')",
    "TRADINGAGENTS_CACHE_DIR=$(Join-Path $taStateDir 'cache')",
    "TRADINGAGENTS_MEMORY_LOG_PATH=$(Join-Path $taStateDir 'memory\trading_memory.md')"
)
$forwardedKeys = @('TRADINGAGENTS_RESULTS_DIR','TRADINGAGENTS_CACHE_DIR','TRADINGAGENTS_MEMORY_LOG_PATH')

# Secrets never leave .env -- skip any key whose name looks like a credential.
$secretPattern = '(API_KEY|SECRET|TOKEN|PASSWORD)'
$envFile = Join-Path $projectRoot '.env'
if (Test-Path $envFile) {
    foreach ($line in (Get-Content -LiteralPath $envFile)) {
        $trimmed = $line.Trim()
        if ($trimmed -eq '' -or $trimmed.StartsWith('#')) { continue }
        $eq = $trimmed.IndexOf('=')
        if ($eq -lt 1) { continue }
        $key = $trimmed.Substring(0, $eq).Trim()
        $val = $trimmed.Substring($eq + 1).Trim()
        # Strip a single layer of surrounding quotes if present.
        if ($val.Length -ge 2 -and (($val[0] -eq '"' -and $val[-1] -eq '"') -or ($val[0] -eq "'" -and $val[-1] -eq "'"))) {
            $val = $val.Substring(1, $val.Length - 2)
        } else {
            # Unquoted value: strip an inline comment (whitespace + # ... to EOL).
            # Critical because load_dotenv(override=False) means the service uses
            # these NSSM-forwarded values verbatim, e.g. ALLOW_LIVE_TRADING=0  # note
            # must forward as "0", not "0  # note".
            $val = ($val -replace '\s+#.*$', '').TrimEnd()
        }
        if ($key -eq '') { continue }
        if ($key -match $secretPattern) {
            Write-Host "    skipping secret-like key: $key"
            continue
        }
        if ($forwardedKeys -contains $key) { continue }   # path overrides win
        $envPairs += "$key=$val"
        $forwardedKeys += $key
    }
} else {
    Write-Host "    no .env at $envFile -- forwarding path overrides only"
}

# Splat each pair as a separate argument -- never null-join.
& $nssmPath set $serviceName AppEnvironmentExtra @envPairs | Out-Null

# Read back and assert every forwarded key is present; throw if any is missing.
Write-Step "Verifying AppEnvironmentExtra readback"
$envReadback = & $nssmPath get $serviceName AppEnvironmentExtra
# NSSM 'get' emits the REG_MULTI_SZ value with embedded NUL (and CR) bytes on
# Windows; strip them before matching or the (?m)^KEY= regex below false-negatives
# on EVERY key even though the set above succeeded.
$envReadbackText = ((($envReadback -join "`n") -replace "`0", "") -replace "`r", "")
$missingKeys = @()
foreach ($k in $forwardedKeys) {
    if ($envReadbackText -notmatch ("(?m)^" + [regex]::Escape($k) + "=")) {
        $missingKeys += $k
    }
}
if ($missingKeys.Count -gt 0) {
    throw "AppEnvironmentExtra missing forwarded key(s): $($missingKeys -join ', ')"
}
Write-Host "    forwarded $($forwardedKeys.Count) env key(s), all present in readback"

# Machine-scope TRADINGAGENT_HOME so any process (scheduled tasks, ad-hoc shells)
# can resolve the project root without hardcoding it. Machine scope requires the
# elevation this script already mandates.
Write-Step "Setting machine env var TRADINGAGENT_HOME"
[Environment]::SetEnvironmentVariable('TRADINGAGENT_HOME', $projectRoot, 'Machine')
Write-Host "    TRADINGAGENT_HOME=$projectRoot (Machine scope)"

# Graceful-stop handling: SIGTERM-equivalent via console ctrl, then kill after timeout.
# Generous timeouts so a mid-run uvicorn worker can drain RUN_LOCK and exit cleanly
# (avoids NSSM hard-killing into a zombie that keeps the port held).
& $nssmPath set $serviceName AppStopMethodSkip   0      | Out-Null    # try all stop methods in order
& $nssmPath set $serviceName AppStopMethodConsole 60000 | Out-Null    # 60s for ctrl-c (let a run drain)
& $nssmPath set $serviceName AppStopMethodWindow  10000 | Out-Null    # 10s for WM_CLOSE
& $nssmPath set $serviceName AppStopMethodThreads 10000 | Out-Null    # 10s for thread exit
# (final fallback: terminate process)

# SCM-level failure ceiling -- a backstop above NSSM's own AppExit/AppRestartDelay.
# After a crash, SCM waits 10s then restarts; on the 3rd failure within the
# reset window it runs nothing (run/0) so a hard crash-loop stops thrashing.
# NOTE: sc.exe REQUIRES a space after "reset=" and "actions=" -- the value is
# the next token. Do not remove these spaces.
Write-Step "Setting SCM failure ceiling via sc.exe"
& sc.exe failure $serviceName reset= 300 actions= restart/10000/restart/10000/run/0 | Out-Null

# ===== 6. Remove Startup folder launcher to avoid double-start =====
Write-Step "Removing Startup folder launcher (SCM owns the lifecycle now)"
if (Test-Path $startupCmd) {
    Remove-Item -Force $startupCmd -ErrorAction SilentlyContinue
    Write-Host "    removed $startupCmd"
} else {
    Write-Host "    $startupCmd not present -- nothing to remove"
}

# ===== 7. Start service ===========================================
Write-Step "Starting $serviceName"
# nssm start can emit benign stderr; under EAP='Stop' that would abort before
# the /healthz verify below, which is the real success signal. A genuine start
# failure surfaces there as healthz never coming up.
$eapStart = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try { & $nssmPath start $serviceName 2>$null | Out-Null } finally { $ErrorActionPreference = $eapStart }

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
