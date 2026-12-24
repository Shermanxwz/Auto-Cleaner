#!/usr/bin/env bash
set -Eeuo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$here/lib.sh"
fixture="$TEST_DIR/../extras/sampleapp-cache.sh"
[[ -f "$fixture" ]] || fixture="$TEST_DIR/fixtures/sampleapp-cache.sh"
# shellcheck source=../extras/sampleapp-cache.sh
source "$fixture"
task_dir=$(mktemp -d /var/tmp/sampleapp-cache-test-XXXXXXXX)
trap 'rm -r -- "$task_dir"' EXIT
SAMPLEAPP_CACHE="$task_dir/cache"
SAMPLEAPP_NODE="$task_dir/node"
SAMPLEAPP_NPM="$task_dir/npm-cli.js"
mkdir "$SAMPLEAPP_CACHE"
printf '#!/bin/sh\nprintf "%%s\\n" "$*" > "%s/args"\n' "$task_dir" > "$SAMPLEAPP_NODE"
chmod 755 "$SAMPLEAPP_NODE"
touch "$SAMPLEAPP_NPM"
sampleapp_cache_busy() { return 1; }
sampleapp_cache_main --dry-run
[[ ! -e "$task_dir/args" ]]
sampleapp_cache_main
grep -q "cache clean --force --cache $SAMPLEAPP_CACHE" "$task_dir/args"
rm -- "$task_dir/args"
sampleapp_cache_busy() { return 0; }
sampleapp_cache_main
[[ ! -e "$task_dir/args" ]]
sampleapp_cache_busy() { return 1; }
chmod 777 "$SAMPLEAPP_CACHE"
if sampleapp_cache_main; then echo 'FAIL unsafe cache accepted'; exit 1; fi
chmod 755 "$SAMPLEAPP_CACHE"
chown 65534 "$SAMPLEAPP_CACHE"
if sampleapp_cache_main; then echo 'FAIL unrelated cache owner accepted'; exit 1; fi
chown 0 "$SAMPLEAPP_CACHE"
ln -s "$task_dir" "$SAMPLEAPP_CACHE/_cacache"
if sampleapp_cache_main; then echo 'FAIL symlinked content cache accepted'; exit 1; fi
rm -- "$SAMPLEAPP_CACHE/_cacache"
SAMPLEAPP_CACHE="$task_dir/absent"
sampleapp_cache_main
[[ ! -e "$task_dir/args" ]]
echo 'PASS sample application native cache: preview, exact command, busy, permissions, owner, symlink, absent'
