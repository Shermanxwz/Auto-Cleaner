#Requires -Version 5.1
#Requires -RunAsAdministrator
[CmdletBinding()]
param([switch]$NoEnable)
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
$dest = Join-Path $env:ProgramFiles 'Auto-Cleaner'
$state = Join-Path $env:ProgramData 'Auto-Cleaner'
# Reject redirects before privileged writes, including parent directories.
foreach ($target in @($dest,$state)) {
    $p=$target
    while ($p) {
        if ((Test-Path -LiteralPath $p) -and ((Get-Item -LiteralPath $p -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Refusing redirected install path: $p"
        }
        $p=[IO.Path]::GetDirectoryName($p)
    }
    if (Test-Path -LiteralPath $target) {
        $acl=Get-Acl -LiteralPath $target
        foreach ($ace in $acl.Access) {
            $sid=$ace.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
            if ($ace.AccessControlType -eq 'Allow' -and $sid -notin @('S-1-5-18','S-1-5-32-544','S-1-3-0') -and
                (($ace.FileSystemRights -band [Security.AccessControl.FileSystemRights]::Write) -ne 0)) {
                throw "Untrusted writable install path: $target"
            }
        }
    }
}
foreach ($target in @($dest,$state)) {
    New-Item -ItemType Directory -Path $target -Force | Out-Null
    $acl=New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true,$false)
    foreach ($sid in @('S-1-5-18','S-1-5-32-544')) {
        $identity=New-Object Security.Principal.SecurityIdentifier($sid)
        $rule=New-Object Security.AccessControl.FileSystemAccessRule($identity,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
        $acl.AddAccessRule($rule)
    }
    $acl.SetOwner((New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')))
    Set-Acl -LiteralPath $target -AclObject $acl
}
$logs=Join-Path $state 'logs'
if ((Test-Path -LiteralPath $logs) -and ((Get-Item -LiteralPath $logs -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Redirected logs directory' }
New-Item -ItemType Directory -Path $logs -Force | Out-Null
foreach ($name in @('SafeFile.cs','AutoCleaner.psm1','Clean-Windows.ps1','Read-Status.ps1')) {
    $from=Join-Path $PSScriptRoot $name
    if (-not (Test-Path -LiteralPath $from -PathType Leaf)) { throw "Missing payload: $name" }
    $to=Join-Path $dest $name
    if ((Test-Path -LiteralPath $to) -and ((Get-Item -LiteralPath $to -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Redirected payload' }
    Copy-Item -LiteralPath $from -Destination $to -Force
}
Import-Module (Join-Path $dest 'AutoCleaner.psm1') -Force -ErrorAction Stop
$exe=Join-Path $env:windir 'System32\WindowsPowerShell\v1.0\powershell.exe'
$action=New-ScheduledTaskAction -Execute $exe -Argument ('-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "'+(Join-Path $dest 'Clean-Windows.ps1')+'" -Apply')
$trigger=New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At '03:00'
$settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
if (-not $NoEnable) {
    Register-ScheduledTask -TaskName 'Auto-Cleaner' -Action $action -Trigger $trigger -Settings $settings -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
}
$receipt=[ordered]@{Schema=1; InstalledUtc=[DateTime]::UtcNow.ToString('o'); Files=@(Get-ChildItem -LiteralPath $dest -File | ForEach-Object { @{Name=$_.Name; SHA256=(Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash} })}
$receipt | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $state 'installation.json') -Encoding UTF8
Write-Output 'Installed. Weekly Sunday 03:00 local time, missed runs catch up. Preview: Clean-Windows.ps1; apply: Clean-Windows.ps1 -Apply'
