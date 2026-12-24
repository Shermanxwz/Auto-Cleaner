#!/usr/bin/env bash
# Runs under the existing weekly host cleanup; no additional daemon or timer.
set -Eeuo pipefail
case "$#:${1:-}" in
    0:) exec python3 -B /usr/local/libexec/log-cleanup/local-artifacts.py ;;
    1:--dry-run) exec python3 -B /usr/local/libexec/log-cleanup/local-artifacts.py --dry-run ;;
    *) exit 2 ;;
esac
