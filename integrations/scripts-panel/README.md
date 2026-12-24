# Audit-panel telemetry

Linux: `python3 -B /usr/local/libexec/log-cleanup/telemetry.py`.
Windows: `& 'C:\Program Files\Auto-Cleaner\Read-Status.ps1'`.
Both print schema-1 JSON and never execute cleanup or update image-retention history.
Linux `log-cleanup.sh --print-policy-json` exports the validated effective policy
without creating locks, status files or cleaner state.

Four fields are shown inside each existing device card: last run, next run,
last amount and next estimate. All displayed times use UTC+8. Linux's existing
last amount is the signed change in filesystem availability, including concurrent
writes; it is labelled as approximate net space change. Windows uses actual
deleted-file lengths. Missing/failed data remains unknown and is never substituted
with zero. Offline devices retain explicitly labelled historical values only.

Estimates apply the device's real retention policy at its **next scheduled time**
to files already present. They respect exclusions, recent access, hardlinks,
reparse points and pinned images. Image logical sizes are an upper estimate,
exclusive layers a lower estimate; BuildKit budget-only eviction has no assumed
guaranteed release. Native package-download caches and enabled npm download
caches are counted when the relevant package manager is idle. The npm estimate
uses the executable found in the cleaner's own configured PATH.
System journals, tmpfiles, host-specific plugins and future new data are not
reliably predictable and are explicitly excluded. Estimates are not promised
free space. Scans have entry/time limits; partial coverage is labelled.

`monitor.py` uses an operator-owned schema-1 config at
`/etc/scripts-panel/auto-cleaner.json`, containing `known_hosts`, an existing
`credential_source`, and a `hosts` list. Each row contains an `id`, and either
`local:true` plus `argv`, or `target`, a fixed `command`, and `identity_file` or
`credential_variable`. No passwords, host-specific configuration or private keys
are stored in this repository. Passwords remain in the existing protected source
and travel only through sshpass's environment, never its command arguments.
Host keys are pinned. Restricted SSH monitors expose only the fixed `autocleaner`
read operation, without granting an arbitrary shell.

Create a root-owned cache directory `/var/lib/scripts-panel/auto-cleaner` (0700).
Run `monitor.py refresh` once when opening or manually refreshing the audit page,
before the `monitor.py row <id>` calls. The request waits for read-only collection
to finish before showing the results. Requests within 15 seconds reuse the
just-completed result, and a collection lock prevents duplicate concurrent scans.
Failed hosts preserve explicitly historical values with a fresh failure status.
There is no background polling, startup collector, or panel refresh timer/service.
Disable any previously installed `auto-cleaner-panel-refresh.timer` and remove
its retired timer/service units. This does not change `log-cleanup.timer`, which
still runs the actual scheduled cleanup. Back up existing panel files privately;
host-specific panel sources and credentials do not belong in this repository.
