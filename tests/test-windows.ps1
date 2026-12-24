#Requires -Version 5.1
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
Import-Module (Join-Path $PSScriptRoot '..\windows\AutoCleaner.psm1') -Force
$root=Join-Path $env:TEMP ('autocleaner-fixture-'+[guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $root | Out-Null
function Assert($condition,$message) { if (-not $condition) { throw $message } }
function OldFile($name) {
    $p=Join-Path $root $name
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($p)) | Out-Null
    [IO.File]::WriteAllText($p,'fixture')
    [IO.File]::SetLastWriteTimeUtc($p,[DateTime]::UtcNow.AddDays(-90))
    [IO.File]::SetLastAccessTimeUtc($p,[DateTime]::UtcNow.AddDays(-90))
    $p
}
$locked=$null
try {
    Assert (Test-AutoCleanerTimeValue ([DateTimeOffset]::UtcNow)) 'current clock rejected'
    Assert (-not (Test-AutoCleanerTimeValue ([DateTimeOffset]::UtcNow.AddHours(1)))) 'clock jump accepted'
    $old=OldFile 'old.tmp'
    $unknown=OldFile 'source.py'
    $private=OldFile 'credentials.log'
    $backup=OldFile 'backups\old.tmp'
    $cloud=OldFile 'CloudDrive2\old.tmp'
    $bridge=OldFile 'ExampleBridge\old.tmp'
    $repo=OldFile 'checkout\old.tmp'; New-Item -ItemType Directory -Path (Join-Path $root 'checkout\.git') | Out-Null
    $fresh=OldFile 'fresh.tmp'; [IO.File]::SetLastWriteTimeUtc($fresh,[DateTime]::UtcNow)
    $access=OldFile 'access.tmp'; [IO.File]::SetLastAccessTimeUtc($access,[DateTime]::UtcNow)
    $lockpath=OldFile 'locked.tmp'; $locked=[IO.File]::Open($lockpath,'Open','ReadWrite','None')
    $hard=OldFile 'hard.tmp'; New-Item -ItemType HardLink -Path (Join-Path $root 'other.tmp') -Target $hard | Out-Null
    $outside=Join-Path $root 'outside'; New-Item -ItemType Directory -Path $outside | Out-Null
    $junction=Join-Path $root 'junction'; New-Item -ItemType Junction -Path $junction -Target $outside | Out-Null
    $preview=Invoke-AutoCleanerRule -Root $root
    Assert ($preview.Eligible -eq 1) ('preview count: '+$preview.Eligible+' '+($preview.Examples -join ', '))
    Assert (Test-Path -LiteralPath $old) 'preview deleted a file'
    $future=OldFile 'future.tmp'
    [IO.File]::SetLastWriteTimeUtc($future,[DateTime]::UtcNow.AddDays(-29))
    [IO.File]::SetLastAccessTimeUtc($future,[DateTime]::UtcNow.AddDays(-29))
    Assert ((Invoke-AutoCleanerRule -Root $root -AsOfUtc ([DateTime]::UtcNow.AddDays(2))).Eligible -eq 2) 'next scheduled time was ignored'
    $rejected=$false
    try { Invoke-AutoCleanerRule -Root $root -AsOfUtc ([DateTime]::UtcNow.AddDays(2)) -Apply | Out-Null } catch { $rejected=$true }
    Assert $rejected 'forecast allowed to delete future candidates'
    Assert (Test-Path -LiteralPath $future) 'forecast changed a candidate'
    $clean=Invoke-AutoCleanerRule -Root $root -Apply
    Assert ($clean.Eligible -eq 1) ('apply count: '+$clean.Eligible)
    Assert (-not (Test-Path -LiteralPath $old)) 'old temp not deleted'
    foreach ($p in @($unknown,$private,$backup,$cloud,$bridge,$repo,$fresh,$access,$lockpath,$hard)) {
        Assert (Test-Path -LiteralPath $p) ('protected file removed: '+$p)
    }
    Assert ((Invoke-AutoCleanerRule -Root $junction -Apply).Eligible -eq 0) 'redirected root accepted'
    Assert ((Invoke-AutoCleanerRule -Root $root -MaxEntries 1).Partial) 'entry bound not reported'
    foreach ($source in @(Get-ChildItem (Join-Path $PSScriptRoot '..\windows') -Filter '*.ps*')) {
        $tokens=$null; $errors=$null
        [Management.Automation.Language.Parser]::ParseFile($source.FullName,[ref]$tokens,[ref]$errors) | Out-Null
        Assert ($errors.Count -eq 0) ('parse failed: '+$source.Name)
    }
    'PASS: preview/apply, recent write/access, locked, hardlinks, junctions, project/backup/credentials protection, entry bound, PowerShell parse'
} finally {
    if ($locked) { $locked.Dispose() }
    if (Test-Path -LiteralPath (Join-Path $root 'junction')) { [IO.Directory]::Delete((Join-Path $root 'junction')) }
    Remove-Item -LiteralPath $root -Recurse -Force
}
