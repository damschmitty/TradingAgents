# start_service.ps1 - invoked by Windows Startup folder at user logon.
# Launches uvicorn for the trading service in the background (no console window).
# Idempotent: if the service is already listening on 127.0.0.1:8765, exits silently.

$projectRoot = 'D:\Claude\Projects\tradingagent'
$pythonExe   = Join-Path $projectRoot '.venv\Scripts\python.exe'
$logsDir     = Join-Path $projectRoot 'logs'
New-Item -ItemType Directory -Force -Path $logsDir | Out-Null

$stdoutLog  = Join-Path $logsDir 'service_stdout.log'
$stderrLog  = Join-Path $logsDir 'service_stderr.log'
$startupLog = Join-Path $logsDir ('service_startup_' + (Get-Date -Format 'yyyy-MM-dd') + '.log')

"=== $(Get-Date -Format o) starting ===" | Out-File -FilePath $startupLog -Append -Encoding utf8

function Test-PortListening {
    param([int]$Port)
    $tcp = New-Object System.Net.Sockets.TcpClient
    try {
        $tcp.Connect('127.0.0.1', $Port)
        return $tcp.Connected
    } catch {
        return $false
    } finally {
        $tcp.Close()
    }
}

if (Test-PortListening 8765) {
    "service already listening on 127.0.0.1:8765 (skipping)" | Out-File -FilePath $startupLog -Append -Encoding utf8
    exit 0
}

if (-not (Test-Path $pythonExe)) {
    "ERROR: python interpreter not found at $pythonExe" | Out-File -FilePath $startupLog -Append -Encoding utf8
    exit 1
}

# NOTE: This script is invoked from the Startup folder via TradingAgentService.cmd
# which uses `start "" /b powershell.exe ...` to fully detach the shell. Even
# though Start-Process below leaves the *inner* parent shell hanging waiting
# on uvicorn's handles, that doesn't matter because the cmd-level detachment
# means nobody is waiting on us. DO NOT call this script via `& powershell.exe`
# from another script -- it will hang the caller.
"launching: $pythonExe -m uvicorn service:app --host 127.0.0.1 --port 8765 --workers 1" | Out-File -FilePath $startupLog -Append -Encoding utf8

$proc = Start-Process `
    -FilePath $pythonExe `
    -ArgumentList @('-m', 'uvicorn', 'service:app', '--host', '127.0.0.1', '--port', '8765', '--workers', '1') `
    -WorkingDirectory $projectRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput $stdoutLog `
    -RedirectStandardError $stderrLog `
    -PassThru

"launched uvicorn, PID=$($proc.Id)" | Out-File -FilePath $startupLog -Append -Encoding utf8

# Wait + verify the port is now listening
Start-Sleep -Seconds 6
if (Test-PortListening 8765) {
    "port 8765 confirmed listening" | Out-File -FilePath $startupLog -Append -Encoding utf8
} else {
    "WARNING: port 8765 not listening 6s after launch (see $stderrLog)" | Out-File -FilePath $startupLog -Append -Encoding utf8
}
