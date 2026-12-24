#!/usr/bin/env bash
# End-to-end fixture tests for log-cleanup.sh and common.sh. Requires root
# (the script refuses to run otherwise). Every run disables journal, tmpfiles,
# package, npm and Docker steps, so only fixture paths under mktemp are touched.
set -Eeuo pipefail
# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# shellcheck source=../libexec/common.sh
source "$TEST_LIBEXEC/common.sh"

((EUID == 0)) || { printf 'SKIP test-main.sh needs root\n'; exit 0; }
# /var/tmp, not /tmp: the fixture must live on a regular disk-backed filesystem.
ROOT=$(mktemp -d /var/tmp/log-cleanup-main-test.XXXXXXXX)
trap 'if [[ "$ROOT" == /var/tmp/log-cleanup-main-test.* && -d "$ROOT" ]]; then rm -rf -- "$ROOT"; fi' EXIT
chmod 700 "$ROOT"
# Private copy of the helpers without host.d: installed host plugins must never
# run from a test.
FIXTURE_LIBEXEC="$ROOT/libexec"
install -d -m 755 "$FIXTURE_LIBEXEC"
for helper in common images containers cache-budget; do
    install -m 755 "$TEST_LIBEXEC/$helper.sh" "$FIXTURE_LIBEXEC/$helper.sh"
done
PASSED=0
pass() { PASSED=$((PASSED + 1)); printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1" >&2; exit 1; }

write_config() {
    # write_config NAME [extra lines...]
    local file="$ROOT/$1.conf"
    shift
    {
        printf 'STATE_DIR=%q\n' "$ROOT/state"
        printf 'CLOCK_SYNC_REQUIRED=0\nENABLE_JOURNAL_VACUUM=0\nENABLE_TMPFILES_CLEAN=0\n'
        printf 'ENABLE_PACKAGE_CACHE_CLEAN=0\nENABLE_NPM_CACHE_CLEAN=0\nENABLE_PNPM_STORE_PRUNE=0\nENABLE_ORPHAN_PYCACHE_CLEAN=0\nENABLE_DOCKER_CLEAN=0\n'
        printf 'UV_CACHE_DIR_PATH=%q\n' "$ROOT/no-uv"
        printf 'PNPM_STORE_DIR=%q\n' "$ROOT/no-pnpm"
        printf '%s\n' "$@"
    } > "$file"
    chmod 600 "$file"
    printf '%s\n' "$file"
}

run_main() {
    # run_main CONFIG [ARGS...]; prints exit status, output goes to $ROOT/out.
    local config="$1" rc
    shift
    if env LOG_CLEANUP_CONFIG="$config" LOG_CLEANUP_LIBEXEC="$FIXTURE_LIBEXEC" \
        bash "$TEST_MAIN" "$@" > "$ROOT/out" 2>&1; then rc=0; else rc=$?; fi
    printf '%s\n' "$rc"
}

old() { touch -m -d '40 days ago' "$@"; touch -a -d '40 days ago' "$@"; }

build_tree() {
    local t="$ROOT/cache"
    rm -rf -- "$t" "$ROOT/hard-link" "$ROOT/logs"
    mkdir -p "$t/sub" "$t/keepme" "$t/emptyold" "$t/emptynew"
    printf x > "$t/old.bin"; old "$t/old.bin"
    printf x > "$t/sub/old-nested.bin"; old "$t/sub/old-nested.bin"
    printf x > "$t/recent.bin"
    printf x > "$t/old-but-read.bin"; touch -m -d '40 days ago' "$t/old-but-read.bin"
    printf x > "$t/keepme/old.bin"; old "$t/keepme/old.bin"
    printf x > "$t/old.lock"; old "$t/old.lock"
    printf x > "$t/hard.bin"; ln "$t/hard.bin" "$ROOT/hard-link"; old "$t/hard.bin"
    old "$t/emptyold"
    mkdir -p "$ROOT/logs"
    printf x > "$ROOT/logs/app-1.log"; old "$ROOT/logs/app-1.log"
    printf x > "$ROOT/logs/other.txt"; old "$ROOT/logs/other.txt"
    mkdir -p "$ROOT/logs/emptyold"; old "$ROOT/logs/emptyold"
}

RULES="CLEAN_RULES=(
  \"fixture-cache|$ROOT/cache|30|*|1|1|keepme\"
  \"fixture-logs|$ROOT/logs|30|app-*.log|0|0|\"
)"

test_apply() {
    local config rc t="$ROOT/cache"
    build_tree
    config=$(write_config apply "$RULES")
    rc=$(run_main "$config")
    [[ "$rc" == 0 ]] || { cat "$ROOT/out"; fail "apply exit $rc"; }
    [[ ! -e "$t/old.bin" && ! -e "$t/sub/old-nested.bin" ]] || fail 'old files removed'
    [[ -e "$t/recent.bin" ]] || fail 'recent file kept'
    [[ -e "$t/old-but-read.bin" ]] || fail 'recently accessed file kept'
    [[ -e "$t/keepme/old.bin" ]] || fail 'excluded child kept'
    [[ -e "$t/old.lock" && -e "$t/hard.bin" ]] || fail 'lock and hardlinked files kept'
    [[ ! -e "$t/emptyold" && -d "$t/emptynew" && -d "$t/keepme" ]] || fail 'only old empty dirs pruned'
    [[ ! -e "$ROOT/logs/app-1.log" && -e "$ROOT/logs/other.txt" ]] || fail 'log glob respected'
    [[ -d "$ROOT/logs/emptyold" ]] || fail 'prune-empty=0 keeps directory layout'
    jq -e '.version == 4 and .status == "ok" and .failures == 0 and
        (.elapsed_seconds | type) == "number" and .elapsed_seconds >= 0 and
        (.deleted_file_bytes | type) == "number" and .deleted_file_bytes > 0 and
        .clock == "unchecked"' "$ROOT/state/last-run.json" >/dev/null || fail 'last-run status'
    pass apply-respects-age-atime-excludes-locks-hardlinks-globs
}

test_orphan_pycache() {
    local config rc py="$ROOT/pylib"
    rm -rf -- "$py"
    mkdir -p "$py/__pycache__" "$py/pkg/__pycache__" "$py/already_empty/__pycache__"
    printf 'print(1)\n' > "$py/live.py"
    printf '#!/usr/bin/env python3\n' > "$py/dotless-cli"
    printf 'bytecode' > "$py/__pycache__/live.cpython-312.pyc"
    printf 'dotlesslive' > "$py/__pycache__/dotless-clicpython-312.pyc"
    printf 'dotlessgone' > "$py/__pycache__/old-clicpython-312.pyc"
    printf 'orphan1' > "$py/__pycache__/removed.cpython-312.pyc"
    printf 'orphan2' > "$py/pkg/__pycache__/gone.cpython-38.pyc"
    config=$(write_config pycache "$RULES" 'ENABLE_ORPHAN_PYCACHE_CLEAN=1' "ORPHAN_PYCACHE_ROOTS=($(printf '%q' "$py"))")
    rc=$(run_main "$config" --dry-run)
    [[ "$rc" == 0 && -e "$py/__pycache__/removed.cpython-312.pyc" && -d "$py/already_empty/__pycache__" ]] || fail 'pycache dry-run'
    rc=$(run_main "$config")
    [[ "$rc" == 0 ]] || { cat "$ROOT/out"; fail "pycache apply exit $rc"; }
    [[ -e "$py/__pycache__/live.cpython-312.pyc" && -e "$py/__pycache__/dotless-clicpython-312.pyc" ]] || fail 'live pyc kept'
    [[ ! -e "$py/__pycache__/removed.cpython-312.pyc" && ! -e "$py/__pycache__/old-clicpython-312.pyc" && ! -e "$py/pkg/__pycache__" && ! -e "$py/already_empty/__pycache__" ]] || fail 'orphan pyc and empty __pycache__ removed'
    pass orphan-pycache-removes-only-unbacked-bytecode
}

test_dry_run() {
    local config rc
    build_tree
    rm -f -- "$ROOT/state/last-run.json"
    config=$(write_config dry "$RULES")
    rc=$(run_main "$config" --dry-run)
    [[ "$rc" == 0 ]] || { cat "$ROOT/out"; fail "dry-run exit $rc"; }
    [[ -e "$ROOT/cache/old.bin" && -e "$ROOT/logs/app-1.log" ]] || fail 'dry-run deleted files'
    [[ ! -e "$ROOT/state/last-run.json" ]] || fail 'dry-run wrote status'
    grep -q 'CANDIDATES step=fixture-cache .* files=2 ' "$ROOT/out" || { cat "$ROOT/out"; fail 'dry-run inventory'; }
    pass dry-run-reports-without-deleting
}

test_unsafe_rules() {
    local rule config rc
    for rule in "bad|/root|30|*|1|1|" "bad|/etc/ssh|30|*|1|1|" "bad|/var/lib/docker/x|30|*|1|1|" \
        "bad|/var|30|*|1|1|" "bad|relative/path|30|*|1|1|" "bad|$ROOT/../etc|30|*|1|1|" \
        "bad|$ROOT/cache/|30|*|1|1|" "bad|$ROOT/cache|0|*|1|1|" "bad|$ROOT/cache|30|a/b|1|1|" \
        "bad|$ROOT/cache|30|*|2|1|" "bad|$ROOT/cache|30|*|1|1|../x" "Bad|$ROOT/cache|30|*|1|1|" \
        "bad|$ROOT/cache|30|*|1|1||extra" "bad|$ROOT/state/sub|30|*|1|1|" "bad|$ROOT|30|*|1|1|"; do
        build_tree
        config=$(write_config unsafe "CLEAN_RULES=($(printf '%q' "$rule"))")
        rc=$(run_main "$config")
        [[ "$rc" == 2 ]] || { cat "$ROOT/out"; fail "unsafe rule accepted: $rule"; }
        [[ -e "$ROOT/cache/old.bin" ]] || fail "unsafe rule deleted data: $rule"
    done
    config=$(write_config dup "CLEAN_RULES=(\"a|$ROOT/cache|30|*|1|1|\" \"a|$ROOT/logs|30|*|1|1|\")")
    [[ "$(run_main "$config")" == 2 ]] || fail 'duplicate rule names rejected'
    config=$(write_config protected "PROTECTED_TREES=($(printf '%q' "$ROOT/cache/sub"))" "$RULES")
    [[ "$(run_main "$config")" == 2 ]] || fail 'rule containing a protected tree rejected'
    pass unsafe-or-ambiguous-rules-refuse-to-run
}

test_symlink_root() {
    local config rc
    build_tree
    ln -sfn "$ROOT/cache" "$ROOT/link"
    config=$(write_config link "CLEAN_RULES=($(printf '%q' "link|$ROOT/link|30|*|1|1|"))")
    rc=$(run_main "$config")
    [[ "$rc" == 1 && -e "$ROOT/cache/old.bin" ]] || fail 'symlink root not followed'
    grep -q 'symlink_or_non_directory_cleanup_path' "$ROOT/out" || fail 'symlink warning'
    jq -e '.status == "degraded"' "$ROOT/state/last-run.json" >/dev/null || fail 'symlink degraded'
    pass symlink-cleanup-root-is-refused
}

test_unsafe_config() {
    local config
    config=$(write_config writable "$RULES")
    chmod 660 "$config"
    [[ "$(run_main "$config")" == 2 ]] || fail 'group-writable config rejected'
    pass group-writable-config-is-refused
}

test_bad_settings() {
    local setting config
    for setting in CLOCK_SYNC_REQUIRED=2 ENABLE_DOCKER_CLEAN=yes CLOCK_SYNC_WAIT_SECONDS=-1 \
        APP_LOG_RETENTION_DAYS=0 DOCKER_PRUNE_AGE=7d NPM_CACHE_DIR=relative "PROTECTED_TREES=(x)"; do
        config=$(write_config settings "$setting" "$RULES")
        [[ "$(run_main "$config")" == 2 ]] || fail "bad setting accepted: $setting"
    done
    pass invalid-settings-refuse-to-run
}

test_clock_helpers() {
    local bin="$ROOT/fakebin" rc
    mkdir -p "$bin"
    # shellcheck disable=SC2016 # Expanded by the fake command, not here.
    printf '#!/bin/sh\necho "$FAKE_SYNC"\n' > "$bin/timedatectl"
    chmod 755 "$bin/timedatectl"
    PATH="$bin:$PATH" FAKE_SYNC=yes wait_for_clock_sync 0 1 || fail 'synchronized clock accepted'
    if PATH="$bin:$PATH" FAKE_SYNC=no wait_for_clock_sync 0 1; then rc=0; else rc=$?; fi
    [[ "$rc" == 1 ]] || fail 'unsynchronized clock refused'
    if PATH="$bin:$PATH" FAKE_SYNC=garbage wait_for_clock_sync 0 1; then rc=0; else rc=$?; fi
    [[ "$rc" == 2 ]] || fail 'unknown clock state reported'
    # shellcheck disable=SC2016 # Expanded by the fake command, not here.
    printf '#!/bin/sh\nn=$(cat "%s/n" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "%s/n"\n[ $n -ge 3 ] && echo yes || echo no\n' "$bin" "$bin" > "$bin/timedatectl"
    PATH="$bin:$PATH" wait_for_clock_sync 5 1 || fail 'waits until the clock synchronizes'
    pass clock-sync-wait-states
}


test_unknown_clock_blocks_main() {
    local config rc helper="$FIXTURE_LIBEXEC/common.sh"
    build_tree
    cp "$helper" "$ROOT/common-before-clock-test.sh"
    printf '\nwait_for_clock_sync() { return 2; }\n' >> "$helper"
    config=$(write_config clock-unknown 'CLOCK_SYNC_REQUIRED=1' "$RULES")
    rc=$(run_main "$config")
    cp "$ROOT/common-before-clock-test.sh" "$helper"
    [[ "$rc" == 1 && -f "$ROOT/cache/old.bin" && -f "$ROOT/logs/app-1.log" ]] || fail 'unknown clock must not authorize deletion'
    jq -e '.clock == "unknown" and .status == "degraded" and .failures == 1' "$ROOT/state/last-run.json" >/dev/null || fail 'unknown clock is reported as degraded'
    grep -q 'clock_sync_state_unknown; all cleanup skipped' "$ROOT/out" || fail 'unknown clock warning'
    pass unknown-clock-stops-main-before-any-cleanup
}

test_policy_export_is_read_only() {
    local config rc
    build_tree
    config=$(write_config export-policy "$RULES" 'STATE_DIR='"$ROOT/policy-state")
    rc=$(run_main "$config" --print-policy-json)
    [[ "$rc" == 0 ]] || { cat "$ROOT/out"; fail 'policy export failed'; }
    jq -e '.schema == 1 and (.clean_rules|length) == 2 and .docker == 0 and .npm_cache == 0 and .pnpm_store == 0 and
        (.npm_cache_dir | startswith("/")) and (.npm_binary | type == "string") and
        (.pnpm_store_dir | startswith("/")) and (.pnpm_binary | type == "string")' "$ROOT/out" >/dev/null || fail 'effective policy JSON'
    [[ ! -e "$ROOT/policy-state" && -f "$ROOT/cache/old.bin" ]] || fail 'policy export changed state or files'
    pass policy-export-does-not-create-state-or-clean
}

test_local_tree_guard() {
    local table="$ROOT/mountinfo" row
    local base="1 0 8:1 / / rw - ext4 /dev/root rw"
    printf '%s\n' "$base" > "$table"
    cleanup_local_tree "$ROOT/cache" "$table" || fail 'regular local path rejected'
    mkdir -p "$ROOT/CloudDrive2/sample"
    if cleanup_local_tree "$ROOT/CloudDrive2/sample" "$table"; then fail 'cloud directory accepted'; fi
    for row in "2 1 8:1 /hidden $ROOT/cache/a rw - ext4 disk rw" \
        "2 1 8:1 /hidden $ROOT rw - ext4 disk rw" \
        "2 1 0:2 / $ROOT/cache rw - fuse.sshfs cloud rw" \
        "2 1 0:2 / /var rw - nfs4 cloud rw" \
        "2 1 8:1 / /var rw - ext4 disk rw" \
        "malformed"; do
        printf '%s\n' "$base" "$row" > "$table"
        if cleanup_local_tree "$ROOT/cache" "$table"; then fail 'unsafe topology accepted'; fi
    done
    if cleanup_local_tree "$ROOT/cache" /dev/null; then fail 'no mount table accepted'; fi
    if cleanup_local_tree /mnt/cloud/test; then fail 'cloud root accepted'; fi
    ln -s "$ROOT/cache" "$ROOT/redirect"
    if cleanup_local_tree "$ROOT/redirect/sub"; then fail 'ancestor symlink accepted'; fi
    pass reject-mounts-bind-aliases-and-symlink-ancestors
}

test_uv_ci_and_pnpm_store_prune() {
    local config rc stub="$ROOT/stubs" uv_dir="$ROOT/uv-cache" pnpm_dir="$ROOT/pnpm-store"
    rm -rf -- "$stub" "$uv_dir" "$pnpm_dir"
    mkdir -p "$stub" "$uv_dir" "$pnpm_dir"
    cat > "$stub/uv" <<EOF
#!/usr/bin/env bash
printf 'UV:%s\n' "\$*" >> "$ROOT/stub.log"
EOF
    cat > "$stub/pnpm" <<EOF
#!/usr/bin/env bash
printf 'PNPM:%s\n' "\$*" >> "$ROOT/stub.log"
EOF
    chmod 755 "$stub/uv" "$stub/pnpm"
    rm -f "$ROOT/stub.log"
    config=$(write_config pkg-caches 'CLEAN_RULES=()' "PATH=$stub:\$PATH" "UV_CACHE_DIR_PATH=$uv_dir" 'ENABLE_PNPM_STORE_PRUNE=1' "PNPM_STORE_DIR=$pnpm_dir")
    rc=$(run_main "$config")
    [[ "$rc" == 0 ]] || { cat "$ROOT/out"; fail 'uv/pnpm prune failed'; }
    grep -Fq "UV:--no-config --offline cache prune --ci --cache-dir $uv_dir" "$ROOT/stub.log" || fail 'uv must invoke cache prune --ci'
    grep -Fq "PNPM:store prune --store-dir $pnpm_dir" "$ROOT/stub.log" || fail 'pnpm must invoke store prune --store-dir'
    pass uv-ci-and-pnpm-store-prune
}

test_local_tree_guard
test_policy_export_is_read_only
test_uv_ci_and_pnpm_store_prune
test_apply
test_orphan_pycache
test_dry_run
test_unsafe_rules
test_symlink_root
test_unsafe_config
test_bad_settings
test_clock_helpers
test_unknown_clock_blocks_main
printf 'PASS all %d main-script tests (fixtures only)\n' "$PASSED"
