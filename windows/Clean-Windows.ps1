#Requires -Version 5.1
[CmdletBinding()]
param([switch]$Apply)
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
Import-Module (Join-Path $PSScriptRoot 'AutoCleaner.psm1') -Force
$state = Join-Path $env:ProgramData 'Auto-Cleaner'
if (-not (Test-Path -LiteralPath $state)) { throw 'Run Install-Windows.ps1 as administrator first' }
$lock = $null
try {
    $lock = [IO.File]::Open((Join-Path $state 'run.lock'), [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    if ($Apply) { Assert-AutoCleanerClock }
    $rows = @(Get-AutoCleanerRules | ForEach-Object {
        Invoke-AutoCleanerRule -Root $_.Root -Days $_.Days -Extensions $_.Extensions -Apply:$Apply
    })
    $rows += Invoke-AutoCleanerRule -Root (Join-Path $state 'logs') -Days 60 -Extensions @('.json') -Apply:$Apply
    $report = [ordered]@{ Schema=1; HostName=$env:COMPUTERNAME; FinishedUtc=[DateTime]::UtcNow.ToString('o');
        Apply=[bool]$Apply; Rules=$rows; Partial=(@($rows | Where-Object Partial).Count -gt 0);
        Files=($rows | Measure-Object Eligible -Sum).Sum; Bytes=($rows | Measure-Object Bytes -Sum).Sum }
    $json = $report | ConvertTo-Json -Depth 8
    if ($Apply) {
        $utf8 = New-Object Text.UTF8Encoding($false)
        $log = Join-Path $state ('logs\run-'+[DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfff')+'.json')
        [IO.File]::WriteAllText($log, $json, $utf8)
        $tmp = Join-Path $state 'last-run.json.new'
        [IO.File]::WriteAllText($tmp, $json, $utf8)
        Move-Item -LiteralPath $tmp -Destination (Join-Path $state 'last-run.json') -Force
    }
    $json
    if ($report.Partial) { exit 3 }
} finally { if ($lock) { $lock.Dispose() } }
