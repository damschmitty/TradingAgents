# Investigate why daily_run.ps1 was killed at 21:30 May 13.
# Pull TaskScheduler, Application, and System event logs for the kill window.

$start = Get-Date '2026-05-13 21:29:00'
$end   = Get-Date '2026-05-13 21:40:00'

Write-Output ("`n=== TaskScheduler/Operational events for TradingAgentDailyRun ===")
try {
    $ev = Get-WinEvent -FilterHashtable @{LogName='Microsoft-Windows-TaskScheduler/Operational'; StartTime=$start; EndTime=$end} -ErrorAction Stop
    $ev | Where-Object { $_.Message -match 'TradingAgent' } |
        Sort-Object TimeCreated |
        ForEach-Object {
            $first = ($_.Message -split [Environment]::NewLine)[0]
            "{0} id={1} | {2}" -f $_.TimeCreated.ToString('HH:mm:ss.fff'), $_.Id, $first
        }
} catch {
    "TaskScheduler log read failed: " + $_.Exception.Message
}

Write-Output ("`n=== Application log: Errors/Warnings (any) in window ===")
try {
    Get-WinEvent -FilterHashtable @{LogName='Application'; StartTime=$start; EndTime=$end; Level=2,3} -ErrorAction Stop |
        Sort-Object TimeCreated |
        ForEach-Object {
            $first = ($_.Message -split [Environment]::NewLine)[0]
            "{0} {1} | {2} | {3}" -f $_.TimeCreated.ToString('HH:mm:ss'), $_.LevelDisplayName, $_.ProviderName, $first.Substring(0, [Math]::Min(120, $first.Length))
        }
} catch {
    "App log read failed: " + $_.Exception.Message
}

Write-Output ("`n=== Defender events in window ===")
try {
    Get-WinEvent -FilterHashtable @{LogName='Microsoft-Windows-Windows Defender/Operational'; StartTime=$start; EndTime=$end} -ErrorAction Stop |
        Sort-Object TimeCreated |
        ForEach-Object {
            $first = ($_.Message -split [Environment]::NewLine)[0]
            "{0} id={1} | {2}" -f $_.TimeCreated.ToString('HH:mm:ss'), $_.Id, $first.Substring(0, [Math]::Min(150, $first.Length))
        }
} catch {
    "Defender log read failed: " + $_.Exception.Message
}

Write-Output ("`n=== System log: anything in window ===")
try {
    Get-WinEvent -FilterHashtable @{LogName='System'; StartTime=$start; EndTime=$end} -ErrorAction Stop |
        Sort-Object TimeCreated |
        Select-Object -First 25 |
        ForEach-Object {
            $first = ($_.Message -split [Environment]::NewLine)[0]
            "{0} {1} | {2} | {3}" -f $_.TimeCreated.ToString('HH:mm:ss'), $_.LevelDisplayName, $_.ProviderName, $first.Substring(0, [Math]::Min(120, $first.Length))
        }
} catch {
    "System log read failed: " + $_.Exception.Message
}
