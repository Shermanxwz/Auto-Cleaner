#Requires -Version 5.1
# Read-only telemetry; does not run cleanup, write logs, or advance observations.
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
[Console]::OutputEncoding=New-Object Text.UTF8Encoding($false)
Import-Module (Join-Path $PSScriptRoot 'AutoCleaner.psm1') -Force
function UnixTime([DateTime]$value) { [DateTimeOffset]::new($value.ToUniversalTime()).ToUnixTimeSeconds() }
try {
    $task=Get-ScheduledTask -TaskName 'Auto-Cleaner'
    $info=Get-ScheduledTaskInfo -TaskName 'Auto-Cleaner'
    $state=Join-Path $env:ProgramData 'Auto-Cleaner'
    $lastPath=Join-Path $state 'last-run.json'
    $last=if (Test-Path -LiteralPath $lastPath) { Get-Content -LiteralPath $lastPath -Raw | ConvertFrom-Json } else { $null }
    $active=([string]$task.State -ne 'Disabled')
    $next=if ($active -and $info.NextRunTime.Year -ge 2020) { UnixTime $info.NextRunTime } else { $null }
    $ran=if ($info.LastRunTime.Year -ge 2020) { UnixTime $info.LastRunTime } else { $null }
    $lastAt=$ran; $bytes=$null; $status='never'
    if ($last) {
        $recordAt=UnixTime ([DateTime]::Parse($last.FinishedUtc,[Globalization.CultureInfo]::InvariantCulture))
        if ($null -eq $ran -or $ran -le $recordAt) {
            $lastAt=$recordAt; $bytes=[int64]$last.Bytes; $status=if ($last.Partial) { 'partial' } else { 'ok' }
        } else { $status='failed' }
    } elseif ($ran) { $status='unknown' }
    if ($info.LastTaskResult -ne 0 -and $info.LastTaskResult -ne 267009) { $status='failed'; $bytes=$null }
    $prediction=[ordered]@{status='unknown';lower_bytes=$null;upper_bytes=$null;generated_at=(UnixTime ([DateTime]::UtcNow));notes=@('没有下次运行计划')}
    if ($next) {
        $asof=$info.NextRunTime.ToUniversalTime()
        $rows=@(Get-AutoCleanerRules | ForEach-Object { Invoke-AutoCleanerRule -Root $_.Root -Days $_.Days -Extensions $_.Extensions -AsOfUtc $asof })
        $rows+=Invoke-AutoCleanerRule -Root (Join-Path $state 'logs') -Days 60 -Extensions @('.json') -AsOfUtc $asof
        $total=[int64](($rows | Measure-Object Bytes -Sum).Sum)
        $partial=@($rows | Where-Object Partial).Count -gt 0
        $prediction=[ordered]@{status=$(if ($partial) {'partial'} else {'ok'});lower_bytes=$total;upper_bytes=$total;
            generated_at=(UnixTime ([DateTime]::UtcNow));as_of=$next;counted_files=(($rows | Measure-Object Eligible -Sum).Sum);
            notes=@('基于当前已有的临时文件和缓存日志，按下次计划时间判断保留期；不包含未来新增数据')}
    }
    $json=[ordered]@{schema=1;platform='windows';sampled_at=(UnixTime ([DateTime]::UtcNow));last_run_at=$lastAt;
        last_status=$status;last_bytes=$bytes;last_bytes_basis='deleted_file_bytes';next_run_at=$next;schedule_active=$active;estimate=$prediction} | ConvertTo-Json -Depth 6 -Compress
    # Legacy Windows SSH shells may transcode stdout. ASCII JSON survives them.
    [regex]::Replace($json,'[^\x00-\x7f]',{param($m) '\u'+([int][char]$m.Value).ToString('x4')})
} catch {
    '{"schema":1,"error":"cleaner_status_collection_failed"}'
    exit 1
}
