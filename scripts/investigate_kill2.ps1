# Wider net: enable TaskScheduler op log going forward, check what's actually
# in System/App logs in a wider window, list installed AV products.

Write-Output ("=== AV products installed (per WMI SecurityCenter2) ===")
try {
    Get-CimInstance -Namespace 'root/SecurityCenter2' -ClassName AntiVirusProduct -ErrorAction Stop |
        Select-Object displayName, productState, pathToSignedReportingExe |
        Format-List
} catch {
    "AV query failed: " + $_.Exception.Message
}

Write-Output ("`n=== Sample of events in App + System logs around 21:30 May 13 (any level) ===")
$start = Get-Date '2026-05-13 21:28:00'
$end   = Get-Date '2026-05-13 21:35:00'
foreach ($log in @('Application','System')) {
    Write-Output ("--- $log ---")
    try {
        $count = (Get-WinEvent -FilterHashtable @{LogName=$log; StartTime=$start; EndTime=$end} -ErrorAction Stop | Measure-Object).Count
        "  Total events in window: $count"
        Get-WinEvent -FilterHashtable @{LogName=$log; StartTime=$start; EndTime=$end} -ErrorAction SilentlyContinue |
            Sort-Object TimeCreated |
            Where-Object {
                $_.ProviderName -match 'PowerShell|Defender|Antivirus|Norton|McAfee|Kaspersky|Bitdefender|Sophos|Eset|Avast|Avira|Webroot|Crowdstrike|SentinelOne|Carbon|.NET Runtime|Application Error|Process'
            } |
            ForEach-Object {
                $first = ($_.Message -split [Environment]::NewLine)[0]
                "  {0} {1} | {2} | id={3} | {4}" -f $_.TimeCreated.ToString('HH:mm:ss'), $_.LevelDisplayName, $_.ProviderName, $_.Id, $first.Substring(0, [Math]::Min(110, $first.Length))
            }
    } catch {
        "  $log read failed: " + $_.Exception.Message
    }
}

Write-Output ("`n=== Enable TaskScheduler/Operational log so we capture future events ===")
try {
    $log = New-Object System.Diagnostics.Eventing.Reader.EventLogConfiguration 'Microsoft-Windows-TaskScheduler/Operational'
    if (-not $log.IsEnabled) {
        $log.IsEnabled = $true
        $log.SaveChanges()
        "  Enabled (will capture future TaskScheduler events). Note: requires admin; if it errored, run elevated."
    } else {
        "  Already enabled"
    }
} catch {
    "  Enable failed (likely needs admin): " + $_.Exception.Message
}
