#!/usr/bin/env bash
# Install or upgrade Auto-Cleaner from this checkout. Idempotent; every file it
# replaces is first copied to /var/backups/log-cleanup/<timestamp>-before-install.
set -Eeuo pipefail
umask 022

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX=/usr/local
LIBEXEC="$PREFIX/libexec/log-cleanup"
ETC=/etc/log-cleanup
UNITS=/etc/systemd/system
WITH_GC=0
WITH_NATIVE_SYNC=0
WITH_LOCAL_ARTIFACTS=0
WITH_SAMPLEAPP_CACHE=0
WITH_CWEB_LIFECYCLE=0
WITH_OPERATION_BACKUPS=0
ENABLE=1
RUN_TESTS=1
DRY=0
BACKUP="/var/backups/log-cleanup/$(date +%Y%m%dT%H%M%S)-before-install"

usage() {
    cat <<'EOF'
Usage: sudo ./install.sh [options]

  --with-memorybridge-gc   also install memorybridge-backup-gc (+ daily timer)
  --with-native-web-sync   VPS plugin: retain/GC sync snapshots + remote releases
  --with-local-artifacts   opt-in native caches, idle NPX and verified scratch/worktrees
  --with-sampleapp-cache  isolated sample application npm download cache only
  --with-cweb-lifecycle    (deprecated no-op; moved natively into codex-app-server-web)
  --with-operation-backups AI-selected local backups: fixed seven-day expiry (+ separate timer)
  --no-enable              install files only; do not enable/start timers
  --skip-tests             do not run the fixture test suites after installing
  --dry-run                print what would be done

Installs log-cleanup.sh to /usr/local/bin, helpers to /usr/local/libexec/log-cleanup,
tests to /usr/local/libexec/log-cleanup/tests, a weekly systemd timer, and
/etc/log-cleanup/log-cleanup.conf (only when absent). A root crontab entry for
log-cleanup.sh is removed because the timer replaces it. Nothing is cleaned
during installation; run `log-cleanup.sh --dry-run` to preview.
EOF
}

while (($#)); do
    case "$1" in
        --with-memorybridge-gc) WITH_GC=1 ;;
        --with-native-web-sync) WITH_NATIVE_SYNC=1 ;;
        --with-local-artifacts) WITH_LOCAL_ARTIFACTS=1 ;;
        --with-sampleapp-cache) WITH_SAMPLEAPP_CACHE=1 ;;
        --with-cweb-lifecycle) WITH_CWEB_LIFECYCLE=1 ;;
        --with-operation-backups) WITH_OPERATION_BACKUPS=1 ;;
        --no-enable) ENABLE=0 ;;
        --skip-tests) RUN_TESTS=0 ;;
        --dry-run) DRY=1 ;;
        -h|--help) usage; exit 0 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done
if ((WITH_NATIVE_SYNC)); then
    command -v python3 >/dev/null 2>&1 || { printf 'native-web-sync GC needs python3\n' >&2; exit 2; }
    [[ -f /etc/systemd/system/native-web-sync.service && ( -f /etc/native-web-sync/sender.json || -f /opt/native-web-sync/config.json ) ]] || {
        printf 'native-web-sync coordinator service/configuration not found\n' >&2; exit 2;
    }
fi
((EUID == 0)) || { printf 'install.sh must run as root\n' >&2; exit 2; }
for required in jq flock timeout find stat install systemctl; do
    command -v "$required" >/dev/null 2>&1 || { printf 'Missing required command: %s\n' "$required" >&2; exit 2; }
done
if ((WITH_GC)); then
    for required in python3 rg docker; do
        command -v "$required" >/dev/null 2>&1 || { printf 'memorybridge-backup-gc needs: %s\n' "$required" >&2; exit 2; }
    done
fi
if ((WITH_OPERATION_BACKUPS)); then
    command -v python3 >/dev/null 2>&1 || { printf 'operation-backups needs python3\n' >&2; exit 2; }
fi

say() { printf '[install] %s\n' "$*"; }
run() { if ((DRY)); then say "would run: $*"; else "$@"; fi; }

restore_label() {
    local target="$1" state
    if command -v selinuxenabled >/dev/null 2>&1; then
        if selinuxenabled; then :; else
            state=$?
            ((state == 1)) && return 0
            printf '[install] Unable to determine SELinux state (exit %s)\n' "$state" >&2
            return 1
        fi
    elif command -v getenforce >/dev/null 2>&1; then
        state=$(getenforce) || { printf '[install] Unable to determine SELinux state\n' >&2; return 1; }
        case "$state" in
            Enforcing|Permissive) ;;
            Disabled) return 0 ;;
            *) printf '[install] Unknown SELinux state: %s\n' "$state" >&2; return 1 ;;
        esac
    elif [[ ! -e /sys/fs/selinux/enforce ]]; then
        return 0
    fi
    command -v restorecon >/dev/null 2>&1 || {
        printf '[install] SELinux is enabled but restorecon is missing; install policycoreutils and retry\n' >&2
        return 1
    }
    run restorecon -- "$target" || {
        printf '[install] Could not restore the SELinux label on %s; installation stopped\n' "$target" >&2
        return 1
    }
}

backup() {
    local target="$1"
    [[ -e "$target" || -L "$target" ]] || return 0
    run install -d -m 700 "$BACKUP$(dirname "$target")"
    run cp -a -- "$target" "$BACKUP$target"
}

place() {
    # place MODE SOURCE TARGET
    local mode="$1" source="$2" target="$3"
    if [[ -f "$target" ]] && cmp -s "$source" "$target" &&
        [[ "$(stat -c %a "$target")" == "${mode#0}" ]]; then
        # Content and mode do not reveal a stale label (for example user_tmp_t).
        restore_label "$target"
        return $?
    fi
    backup "$target"
    run install -D -o root -g root -m "$mode" "$source" "$target"
    restore_label "$target" || return 1
    say "$( ((DRY)) && echo "would install" || echo installed) $target"
}

place 0755 "$SRC/bin/log-cleanup.sh" "$PREFIX/bin/log-cleanup.sh"
for helper in common images containers cache-budget; do
    place 0755 "$SRC/libexec/$helper.sh" "$LIBEXEC/$helper.sh"
done
place 0755 "$SRC/libexec/native-web-gc.py" "$LIBEXEC/native-web-gc.py"
place 0755 "$SRC/libexec/local-artifacts.py" "$LIBEXEC/local-artifacts.py"
place 0755 "$SRC/libexec/telemetry.py" "$LIBEXEC/telemetry.py"
for test in lib.sh test-install-labels.sh test-main.sh test-images.sh test-v3.sh test-sampleapp-cache.sh test_backup_gc.py test_transcript_refs.py test_native_web_gc.py test_local_artifacts.py test_telemetry.py test_operation_backups.py run-all.sh; do
    place 0755 "$SRC/tests/$test" "$LIBEXEC/tests/$test"
done
place 0755 "$SRC/extras/retire-transcript-refs.py" "$LIBEXEC/retire-transcript-refs.py"
# Fixture tests read these copies; log-cleanup.sh never executes them.
place 0644 "$SRC/install.sh" "$LIBEXEC/tests/fixtures/install.sh"
place 0644 "$SRC/extras/sampleapp-cache.sh" "$LIBEXEC/tests/fixtures/sampleapp-cache.sh"
run install -d -o root -g root -m 0755 "$LIBEXEC/host.d"
if ((WITH_NATIVE_SYNC)); then
    place 0755 "$SRC/extras/native-web-sync.sh" "$LIBEXEC/host.d/native-web-sync.sh"
    place 0644 "$SRC/systemd/native-web-sync-gc-lock.conf" "$UNITS/native-web-sync.service.d/20-auto-cleaner-lock.conf"
fi
if ((WITH_LOCAL_ARTIFACTS)); then
    place 0755 "$SRC/extras/local-artifacts.sh" "$LIBEXEC/host.d/local-artifacts.sh"
    place 0644 "$SRC/config/local-artifacts-tmpfiles.conf" /etc/tmpfiles.d/log-cleanup-local-artifacts.conf
    if [[ ! -e "$ETC/local-artifacts.json" ]]; then
        place 0600 "$SRC/config/local-artifacts.json.example" "$ETC/local-artifacts.json"
    fi
fi
if ((WITH_SAMPLEAPP_CACHE)); then
    place 0755 "$SRC/extras/sampleapp-cache.sh" "$LIBEXEC/host.d/sampleapp-cache.sh"
fi
if ((WITH_CWEB_LIFECYCLE)); then
    ((DRY)) || say "NOTE: --with-cweb-lifecycle is retired; Codex Web manages its own lifecycle maintenance natively."
fi
if ((WITH_OPERATION_BACKUPS)); then
    place 0755 "$SRC/libexec/operation-backups.py" "$PREFIX/bin/operation-backup"
    place 0644 "$SRC/systemd/operation-backups-gc.service" "$UNITS/operation-backups-gc.service"
    place 0644 "$SRC/systemd/operation-backups-gc.timer" "$UNITS/operation-backups-gc.timer"
fi
place 0644 "$SRC/libexec/operation-backups.py" "$LIBEXEC/tests/fixtures/operation-backups.py"
place 0644 "$SRC/README.md" "$LIBEXEC/README.md"
# Retire legacy plugins and files migrated into upstream applications.
for legacy in \
    "$LIBEXEC/dev-host.sh" \
    "$LIBEXEC/test-images.sh" \
    "$LIBEXEC/test-v3.sh" \
    "$LIBEXEC/cweb-lifecycle-gc.py" \
    "$LIBEXEC/host.d/cweb-lifecycle.sh" \
    "$LIBEXEC/tests/test_cweb_lifecycle_gc.py" \
    "$LIBEXEC/tests/test_cweb_lifecycle_safety.py" \
    "/var/lib/log-cleanup/cweb-lifecycle-gc.json"; do
    if [[ -e "$legacy" ]]; then
        backup "$legacy"
        run rm -f -- "$legacy"
        ((DRY)) || say "removed legacy $legacy (backed up)"
    fi
done

run install -d -o root -g root -m 0755 "$ETC"
place 0644 "$SRC/config/log-cleanup.conf.example" "$ETC/log-cleanup.conf.example"
if [[ ! -e "$ETC/log-cleanup.conf" ]]; then
    place 0644 "$SRC/config/log-cleanup.conf.example" "$ETC/log-cleanup.conf"
    ((DRY)) || say "created $ETC/log-cleanup.conf (all defaults; edit to customise)"
fi

place 0644 "$SRC/systemd/log-cleanup.service" "$UNITS/log-cleanup.service"
place 0644 "$SRC/systemd/log-cleanup.timer" "$UNITS/log-cleanup.timer"
if ((WITH_GC)); then
    place 0755 "$SRC/memorybridge-backup-gc/memorybridge-backup-gc.py" "$PREFIX/sbin/memorybridge-backup-gc.py"
    place 0644 "$SRC/memorybridge-backup-gc/memorybridge-backup-gc.service" "$UNITS/memorybridge-backup-gc.service"
    place 0644 "$SRC/memorybridge-backup-gc/memorybridge-backup-gc.timer" "$UNITS/memorybridge-backup-gc.timer"
fi

# Rotate the run log unless another logrotate rule already covers it.
if ! grep -rqs '/var/log/log-cleanup.log' /etc/logrotate.d; then
    place 0644 "$SRC/config/logrotate-log-cleanup" /etc/logrotate.d/log-cleanup
fi

# The systemd timer replaces a cron schedule (it also catches up after downtime).
if crontab -l 2>/dev/null | grep -q 'log-cleanup\.sh'; then
    if ((DRY)); then
        say 'would remove the log-cleanup.sh line from root crontab'
    else
        install -d -m 700 "$BACKUP"
        crontab -l > "$BACKUP/root.crontab"
        crontab -l | grep -v 'log-cleanup\.sh' | crontab -
        say "removed log-cleanup.sh from root crontab (backup: $BACKUP/root.crontab)"
    fi
fi

run systemctl daemon-reload
if ((ENABLE)); then
    run systemctl enable --now log-cleanup.timer
    if ((WITH_GC)); then
        run systemctl enable --now memorybridge-backup-gc.timer
    fi
    if ((WITH_OPERATION_BACKUPS)); then
        run systemctl enable --now operation-backups-gc.timer
    fi
fi
[[ ! -d "$BACKUP" ]] || say "previous files saved under $BACKUP"

if ((RUN_TESTS && !DRY)); then
    bash "$LIBEXEC/tests/run-all.sh"
fi
say 'done. Preview with: log-cleanup.sh --dry-run'

