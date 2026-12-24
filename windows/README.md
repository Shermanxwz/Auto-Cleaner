# Windows 10/11 and Windows Server

Run from an administrator PowerShell, in a verified checkout of this repository:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\windows\Install-Windows.ps1
& 'C:\Program Files\Auto-Cleaner\Clean-Windows.ps1'         # preview
& 'C:\Program Files\Auto-Cleaner\Clean-Windows.ps1' -Apply  # apply
```

No Python, WSL, Docker, external PowerShell modules or extra daemon is required.
`Read-Status.ps1` returns read-only JSON for audit panels, including the actual
scheduled next run and a forecast at that time. `-AsOfUtc` on the module's rule
helper is restricted to previews and is rejected whenever `-Apply` is supplied.
The `Auto-Cleaner` SYSTEM scheduled task runs weekly, Sunday 03:00 in the device's
local timezone, and catches up after downtime. Reinstallation updates the same
task; it does not create another schedule. `-NoEnable` installs without registering
a task. Disable with `Disable-ScheduledTask -TaskName Auto-Cleaner`; uninstall the
task with `Unregister-ScheduledTask -TaskName Auto-Cleaner -Confirm:$false`.

The allowlist covers `Windows\Temp` and real Windows user profiles' local `Temp`
files ending in `.tmp`, `.log`, `.dmp`, plus npm `_logs/*.log`. Last-write **and**
last-access must both be older than 30 days. Own JSON run logs expire after 60 days.
Directories themselves are never removed. Nothing scans Downloads, Documents,
Desktop, browser profiles, cloud drives, developer workspaces, software installers,
certificate stores, Windows Update or the recycle bin. Repository/state markers,
private filenames and backup directories protect even temporary checkouts.

Reparse points/junctions, hardlinks, read-only/offline files and files held open
are skipped. Every parent is pinned and checked without following links, and
eligibility and deletion use the same exclusive native file handle. No recursive
`Remove-Item` operates on cleanup candidates. Each root is bounded to 50,000 entries
and 10 minutes; reaching a bound is reported with `Partial=true`, exit code 3.

Apply verifies the current time against a TLS-validated HTTPS Date response from
Microsoft or GitHub (15-minute tolerance). When time cannot be verified, cleanup
fails closed. Preview and fixture tests work offline. No files are uploaded.

Program Files code and ProgramData state allow only Administrators and SYSTEM to
write. The last successful applied report is `C:\ProgramData\Auto-Cleaner\last-run.json`;
per-run reports are in `logs`. Dry runs do not overwrite success history. Check
task exit status with `Get-ScheduledTaskInfo -TaskName Auto-Cleaner`; 0 is success,
3 is a bounded partial scan, and a nonzero PowerShell error means cleanup failed.
Normal skipped locked/inaccessible files are counted separately.

Test with `powershell.exe -NoProfile -File tests\test-windows.ps1`.
