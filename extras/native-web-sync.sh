#!/usr/bin/env bash
# The VPS coordinates snapshots + remote releases under the existing sync lock.
set -Eeuo pipefail
case "$#:${1:-}" in
    0:) exec python3 -B /usr/local/libexec/log-cleanup/native-web-gc.py --apply --wait-lock-seconds 60 ;;
    1:--dry-run) exec python3 -B /usr/local/libexec/log-cleanup/native-web-gc.py --dry-run --wait-lock-seconds 60 ;;
    *) exit 2 ;;
esac
