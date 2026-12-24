# Auto-Cleaner

**Inspect what will be removed before scheduling a cleanup.** Auto-Cleaner applies
explicit retention rules on Linux and Windows. Each platform also has a read-only
reporting path for an audit dashboard. MIT licensed.

| Platform | What is eligible | How to inspect it |
| --- | --- | --- |
| Linux | Selected logs, caches, old unreferenced container images and eligible BuildKit cache entries | `log-cleanup.sh --dry-run` and `--print-policy-json` |
| Windows | Old temp files with approved extensions, npm log files and expired run reports | `Clean-Windows.ps1` without `-Apply` |
| Optional [MemoryBridge](https://github.com/Shermanxwz/MemoryBridge) integration | Local backup staging residue and verified superseded snapshots | `memorybridge-backup-gc.py --dry-run` |

## Linux with systemd

Start in a reviewed checkout on a host with Bash, systemd, GNU coreutils, jq,
util-linux, ripgrep, lsof, Git and Python 3. Install Docker only for container
rules and backup GC. Preview the installer first.

```sh
sudo ./install.sh --dry-run
sudo ./install.sh --no-enable
sudo log-cleanup.sh --print-policy-json
sudo log-cleanup.sh --dry-run
```

Installation writes helpers under `/usr/local`, preserves an existing
`/etc/log-cleanup/log-cleanup.conf` and retires an old matching cron entry.
Review the [example policy](config/log-cleanup.conf.example). Add important
directories to `PROTECTED_TREES` before enabling
`sudo systemctl enable --now log-cleanup.timer`. The weekly Linux timer runs
Sunday at 03:00 local time with up to ten minutes of jitter and catches up after downtime.

The cleaner checks mount boundaries, links and file age. Container image retention
uses continuous observation of unused images. A new reference or a clock anomaly
can reset that observation. Review results with `journalctl -u log-cleanup.service`.
Stop scheduling with `sudo systemctl disable --now log-cleanup.timer`.

### Optional jobs and reporting

- `--with-memorybridge-gc` installs a separate daily timer. Verify the collection
  mapping, backup receipts and protected baseline before enabling it. Missing
  evidence keeps snapshots in place. This job never deletes cloud objects.
- `--with-operation-backups` installs `operation-backup` and a separate GC timer.
  Registered local rollback artifacts expire seven days after creation. Completion
  does not reset the clock. Use `operation-backup gc --dry-run` to inspect candidates.
- [Audit integration](integrations/scripts-panel/README.md) exports schema-1 JSON
  for last run, next scheduled run, reclaimed bytes and a bounded forecast.
  Unknown or partial measurements stay distinguishable from zero.

## Windows with PowerShell 5.1

Use an administrator shell for installation. Preview first in a reviewed checkout.

```powershell
.\windows\Install-Windows.ps1 -NoEnable
& 'C:\Program Files\Auto-Cleaner\Clean-Windows.ps1'
& 'C:\Program Files\Auto-Cleaner\Read-Status.ps1'
```

Run the installer without `-NoEnable` to schedule the weekly SYSTEM task.
Both last access and last write must be old enough. Junctions, hardlinks,
locked files, protected names and repository markers are excluded.
Read the [Windows guide](windows/README.md) for limits and uninstall commands.

## Tests

On a disposable Linux test host, run `sudo bash tests/run-all.sh`. The suites use
temporary fixtures and mocked cleanup operations. Run
`powershell.exe -NoProfile -File tests\test-windows.ps1` on Windows.

## 中文速览

Auto-Cleaner 用白名单管理 Linux 与 Windows 的临时文件、缓存和日志。
Linux 先用 `sudo ./install.sh --dry-run` 核对安装计划，再用 `--no-enable`
安装并检查策略。确认保护目录和 `log-cleanup.sh --dry-run` 结果后再启用定时器。
Windows 直接使用系统 PowerShell，预览时不传 `-Apply`，不需要 Python 或常驻服务。

可选的 MemoryBridge 备份回收只处理本地候选项，缺少备份成功凭据或基线时保留快照。
[只读审计接口](integrations/scripts-panel/README.md) 分开报告历史结果与下次预估，
离线、未知或扫描未完成时不会把估算伪装成已释放的空间。
