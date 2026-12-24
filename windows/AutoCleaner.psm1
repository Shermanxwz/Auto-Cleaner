# Windows PowerShell 5.1; no third-party runtime. Importing does not clean anything.
Set-StrictMode -Version Latest
if (-not ('AutoCleaner.SafeFile' -as [type])) {
    Add-Type -Path (Join-Path $PSScriptRoot 'SafeFile.cs') -ErrorAction Stop
}

function Invoke-AutoCleanerRule {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root,
          [ValidateRange(7,365)][int]$Days = 30,
          [ValidateSet('.tmp','.log','.dmp','.wer','.json')][string[]]$Extensions = @('.tmp','.log','.dmp'),
          [switch]$Apply,
          [DateTime]$AsOfUtc,
          [ValidateRange(1,100000)][int]$MaxEntries = 50000)
    if ($Apply -and $PSBoundParameters.ContainsKey('AsOfUtc')) { throw 'Forecast time is read-only; it cannot be used with Apply' }
    $when = if ($PSBoundParameters.ContainsKey('AsOfUtc')) { $AsOfUtc.ToUniversalTime() } else { [DateTime]::UtcNow }
    $result = [ordered]@{ Root=$Root; Days=$Days; Apply=[bool]$Apply; Scanned=0;
        Eligible=0; Bytes=0L; Skipped=0; Partial=$false; Examples=@() }
    if (-not [IO.Path]::IsPathRooted($Root) -or $Root.StartsWith('\\')) { throw 'Local absolute root required' }
    $Root = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    if ($Root.Length -lt 7 -or $Root -match '(^[A-Z]:\\$|[.][.]\\)') { throw 'Unsafe root' }
    if (-not [IO.Directory]::Exists($Root)) { return [pscustomobject]$result }
    $pending = New-Object 'System.Collections.Generic.Stack[string]'
    $pending.Push($Root)
    $cutoff = $when.AddDays(-$Days).ToFileTimeUtc()
    $deadline = [DateTime]::UtcNow.AddMinutes(10)
    while ($pending.Count -gt 0) {
        if ($result.Scanned -ge $MaxEntries -or [DateTime]::UtcNow -ge $deadline) { $result.Partial=$true; break }
        $dir = $pending.Pop()
        try {
            if (([IO.File]::GetAttributes($dir) -band [IO.FileAttributes]::ReparsePoint) -ne 0) { $result.Skipped++; continue }
            # A temporary checkout or application state is still unique source/data.
            $markers = @('.git','.hg','.svn','package.json','pyproject.toml','Cargo.toml','go.mod',
                '.env','accounts.json','credentials.json','auth.json','master.key')
            if (@($markers | Where-Object { Test-Path -LiteralPath (Join-Path $dir $_) }).Count -gt 0) {
                $result.Skipped++; continue
            }
            foreach ($entry in [IO.Directory]::EnumerateFileSystemEntries($dir)) {
                $result.Scanned++
                if ($result.Scanned -gt $MaxEntries) { $result.Partial=$true; break }
                $name = [IO.Path]::GetFileName($entry)
                $attributes = [IO.File]::GetAttributes($entry)
                if (($attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { $result.Skipped++; continue }
                if (($attributes -band [IO.FileAttributes]::Directory) -ne 0) {
                    if ($name -notmatch '^\.|^(node_modules|venv|env|backup[s]?|projects?|source|repos?|.*Bridge|CloudDrive.*|OneDrive)$') {
                        $pending.Push($entry)
                    } else { $result.Skipped++ }
                    continue
                }
                if ($name -match '(?i)password|credential|account|secret|token|backup|recovery|auth|\.lock$' -or
                    $Extensions -notcontains [IO.Path]::GetExtension($entry).ToLowerInvariant()) { continue }
                # Avoid opening a recent file: opening it may change last-access accounting.
                if ([IO.File]::GetLastWriteTimeUtc($entry) -ge [DateTime]::FromFileTimeUtc($cutoff) -or
                    [IO.File]::GetLastAccessTimeUtc($entry) -ge [DateTime]::FromFileTimeUtc($cutoff)) { continue }
                $bytes = [AutoCleaner.SafeFile]::Visit($entry, $cutoff, [bool]$Apply)
                if ($bytes -ge 0) {
                    $result.Eligible++; $result.Bytes += $bytes
                    if ($result.Examples.Count -lt 12) { $result.Examples += $entry }
                } else { $result.Skipped++ }
            }
        } catch [IO.IOException] { $result.Skipped++ }
          catch [UnauthorizedAccessException] { $result.Skipped++ }
    }
    [pscustomobject]$result
}

function Get-AutoCleanerRules {
    @([pscustomobject]@{Root=(Join-Path $env:windir 'Temp'); Days=30; Extensions=@('.tmp','.log','.dmp','.wer')})
    if ($env:ProgramData -and $env:ProgramData -match '^[A-Z]:\\') {
        [pscustomobject]@{Root=(Join-Path $env:ProgramData 'Microsoft\Windows\WER\ReportArchive'); Days=30; Extensions=@('.wer','.tmp','.log','.dmp')}
        [pscustomobject]@{Root=(Join-Path $env:ProgramData 'Microsoft\Windows\WER\ReportQueue'); Days=30; Extensions=@('.wer','.tmp','.log','.dmp')}
    }
    # Profile paths come from Windows, not user-controlled environment variables or arbitrary roots.
    foreach ($profile in @(Get-CimInstance Win32_UserProfile -ErrorAction Stop | Where-Object { -not $_.Special })) {
        if ($profile.LocalPath -and $profile.LocalPath -match '^[A-Z]:\\Users\\[^\\]+$') {
            [pscustomobject]@{Root=(Join-Path $profile.LocalPath 'AppData\Local\Temp'); Days=30; Extensions=@('.tmp','.log','.dmp','.wer')}
            [pscustomobject]@{Root=(Join-Path $profile.LocalPath 'AppData\Local\npm-cache\_logs'); Days=30; Extensions=@('.log')}
            [pscustomobject]@{Root=(Join-Path $profile.LocalPath 'AppData\Local\Microsoft\Edge\User Data\Crashpad\reports'); Days=30; Extensions=@('.dmp','.tmp','.log')}
        }
    }
}

function Test-AutoCleanerTimeValue {
    param([DateTimeOffset]$ServerTime)
    [Math]::Abs(($ServerTime.UtcDateTime - [DateTime]::UtcNow).TotalMinutes) -le 15
}

function Assert-AutoCleanerClock {
    # Authenticated HTTPS dates work even when a cloud desktop cannot reach UDP NTP.
    # TLS validation stays enabled. Fail closed when offline or time differs >15 min.
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    foreach ($url in @('https://www.microsoft.com/','https://api.github.com/')) {
        $response=$null
        try {
            $request=[Net.HttpWebRequest]::Create($url)
            $request.Method='HEAD'; $request.Timeout=10000; $request.ReadWriteTimeout=10000
            $request.AllowAutoRedirect=$false; $request.UserAgent='Auto-Cleaner-clock/1'
            $response=$request.GetResponse()
            $date=[DateTimeOffset]::Parse($response.Headers['Date'],[Globalization.CultureInfo]::InvariantCulture)
            if (Test-AutoCleanerTimeValue $date) { return }
        } catch [Net.WebException] { }
          catch [FormatException] { }
        finally { if ($response) { $response.Close() } }
    }
    throw 'Clock not verified: no cleanup performed (HTTPS unavailable or clock differs by more than 15 minutes)'
}
Export-ModuleMember -Function Invoke-AutoCleanerRule,Get-AutoCleanerRules,Test-AutoCleanerTimeValue,Assert-AutoCleanerClock
