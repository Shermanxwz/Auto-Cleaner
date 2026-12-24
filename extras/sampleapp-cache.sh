#!/usr/bin/env bash
# Optional host plugin: only the isolated sample application npm download cache.
set -Eeuo pipefail
SAMPLEAPP_CACHE=/var/cache/sampleapp/npm
SAMPLEAPP_NODE=/opt/sampleapp/runtime/bin/node
SAMPLEAPP_NPM=/opt/sampleapp/runtime/lib/node_modules/npm/bin/npm-cli.js

sampleapp_cache_busy() {
    ps -eo args= | awk '/(^|[ /])n[p]m([ ]|$)|(^|[ /])n[p]x([ ]|$)|[n]pm-cli[.]js/ {busy=1} END {exit !busy}'
}

sampleapp_cache_main() {
    local dry=0 path cache_uid service_uid
    case "$#:${1:-}" in 0:) ;; 1:--dry-run) dry=1 ;; *) return 2 ;; esac
    ((EUID == 0)) || return 2
    [[ -d "$SAMPLEAPP_CACHE" && -f "$SAMPLEAPP_NODE" && -f "$SAMPLEAPP_NPM" ]] || {
        echo 'SKIP sample application cache/runtime absent'; return 0;
    }
    for path in "$SAMPLEAPP_NODE" "$SAMPLEAPP_NPM"; do
        if [[ -L "$path" || "$(realpath -e -- "$path")" != "$path" || "$(stat -c %u "$path")" != 0 ]] ||
            (( (8#$(stat -c %a "$path") & 8#022) != 0 )); then
            echo 'ERROR unsafe sample application cache/runtime path' >&2; return 1
        fi
    done
    cache_uid="$(stat -c %u "$SAMPLEAPP_CACHE")"
    service_uid="$(id -u sampleapp 2>/dev/null || printf '0')"
    if [[ -L "$SAMPLEAPP_CACHE" || "$(realpath -e -- "$SAMPLEAPP_CACHE")" != "$SAMPLEAPP_CACHE" ]] ||
        [[ "$cache_uid" != 0 && "$cache_uid" != "$service_uid" ]] ||
        (( (8#$(stat -c %a "$SAMPLEAPP_CACHE") & 8#022) != 0 )); then
        echo 'ERROR unsafe sample application cache directory' >&2; return 1
    fi
    [[ ! -L "$SAMPLEAPP_CACHE/_cacache" ]] || { echo 'ERROR symlinked npm content cache' >&2; return 1; }
    if sampleapp_cache_busy; then echo 'SKIP sample application npm cache: package manager busy'; return 0; fi
    if ((dry)); then echo 'DRY-RUN sample application npm native cache clean (no app/data/key files)'; return 0; fi
    if [[ "$cache_uid" == 0 ]]; then
        "$SAMPLEAPP_NODE" "$SAMPLEAPP_NPM" cache clean --force --cache "$SAMPLEAPP_CACHE" --userconfig=/dev/null
    else
        runuser -u sampleapp -- "$SAMPLEAPP_NODE" "$SAMPLEAPP_NPM" cache clean --force --cache "$SAMPLEAPP_CACHE" --userconfig=/dev/null
    fi
    echo 'OK sample application npm native cache cleaned'
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then sampleapp_cache_main "$@"; fi
