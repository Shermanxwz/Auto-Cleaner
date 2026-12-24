#!/usr/bin/env bash
# Run every fixture suite. Needs root; nothing outside mktemp fixtures is touched.
set -Eeuo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bash "$here/test-install-labels.sh"
bash "$here/test-main.sh"
bash "$here/test-images.sh"
bash "$here/test-v3.sh"
bash "$here/test-sampleapp-cache.sh"
if [[ -f "$here/../memorybridge-backup-gc/memorybridge-backup-gc.py" || -f /usr/local/sbin/memorybridge-backup-gc.py ]]; then
    python3 -B "$here/test_backup_gc.py"
else
    printf 'SKIP test_backup_gc.py (memorybridge-backup-gc not installed)\n'
fi
python3 -B "$here/test_transcript_refs.py"
python3 -B "$here/test_native_web_gc.py"
python3 -B "$here/test_local_artifacts.py"
python3 -B "$here/test_telemetry.py"
python3 -B "$here/test_operation_backups.py"
if [[ -f "$here/../integrations/scripts-panel/monitor.py" ]]; then
    python3 -B "$here/test_panel_monitor.py"
fi
printf 'ALL TEST SUITES PASSED\n'

