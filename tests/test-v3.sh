#!/usr/bin/env bash
# Fixture-only tests. All removals, native commands and state stay under mktemp.
set -Eeuo pipefail
# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# shellcheck source=../libexec/cache-budget.sh
source "$TEST_LIBEXEC/cache-budget.sh"
TEST_V3_ROOT=$(mktemp -d /tmp/log-cleanup-v3-test.XXXXXXXX)
trap 'if [[ "$TEST_V3_ROOT" == /tmp/log-cleanup-v3-test.* && -d "$TEST_V3_ROOT" ]]; then rm -rf -- "$TEST_V3_ROOT"; fi' EXIT
V3_PASSED=0
v3_test() { local name="$1"; shift; ( "$@" ); ((V3_PASSED += 1)); printf 'PASS %s\n' "$name"; }
cache_fixture() {
    STATE_DIR="$TEST_V3_ROOT/cache-$1"
    install -d -m 700 "$STATE_DIR"
    CACHE_NOW=$(date +%s)
    CACHE_BUDGET=2GB; CACHE_IDLE=48h; CACHE_DRY_RUN=0
    jq -n --argjson now "$CACHE_NOW" '[
        {id:"oldprivate",bytes:500000000,in_use:false,shared:false,used_epoch:($now-200000)},
        {id:"oldshared",bytes:2500000000,in_use:false,shared:true,used_epoch:($now-180000)},
        {id:"recent",bytes:900000000,in_use:false,shared:false,used_epoch:($now-3600)},
        {id:"active",bytes:700000000,in_use:true,shared:false,used_epoch:($now-300000)}]' > "$STATE_DIR/inventory"
    : > "$STATE_DIR/removals"
    cache_inventory() { jq . "$STATE_DIR/inventory"; }
    cache_prune_id() {
        printf '%s\n' "$1" >> "$STATE_DIR/removals"
        local updated
        updated=$(jq --arg id "$1" 'map(select(.id != $id))' "$STATE_DIR/inventory")
        printf '%s\n' "$updated" > "$STATE_DIR/inventory"
    }
}
cache_shared_lru() {
    cache_fixture lru
    cache_main > "$STATE_DIR/output"
    [[ "$(< "$STATE_DIR/removals")" == $'oldprivate\noldshared' ]]
    jq -e '.status == "ok" and .before_bytes == 4600000000 and .after_bytes == 1600000000' "$STATE_DIR/cache-budget.json" >/dev/null
    jq -e 'length == 2 and all(.[]; .id == "active" or .id == "recent")' "$STATE_DIR/inventory" >/dev/null
}
cache_small_kept() {
    cache_fixture small
    printf '[{"id":"old", "bytes":1000, "in_use":false,"shared":true,"used_epoch":0}]\n' > "$STATE_DIR/inventory"
    cache_main > "$STATE_DIR/output"
    [[ ! -s "$STATE_DIR/removals" ]]
}
cache_protected_over_cap() {
    cache_fixture protected
    jq 'map(select(.in_use or .id == "recent")) | map(.bytes=2500000000)' "$STATE_DIR/inventory" > "$STATE_DIR/new"
    mv "$STATE_DIR/new" "$STATE_DIR/inventory"
    cache_main > "$STATE_DIR/output"
    [[ ! -s "$STATE_DIR/removals" ]]
    jq -e '.status == "deferred" and .after_bytes == 5000000000' "$STATE_DIR/cache-budget.json" >/dev/null
}
cache_preview_only() {
    cache_fixture preview
    local before
    before=$(sha256sum "$STATE_DIR/inventory")
    cache_main --dry-run > "$STATE_DIR/output"
    [[ ! -e "$STATE_DIR/cache-budget.json" && ! -s "$STATE_DIR/removals" ]]
    [[ "$(sha256sum "$STATE_DIR/inventory")" == "$before" ]]
}
cache_reused_race() {
    cache_fixture race
    printf '0\n' > "$STATE_DIR/checks"
    cache_inventory() {
        local n
        n=$(< "$STATE_DIR/checks"); ((n += 1)); printf '%s\n' "$n" > "$STATE_DIR/checks"
        if ((n > 1)); then jq --argjson now "$CACHE_NOW" 'map(.used_epoch=$now)' "$STATE_DIR/inventory"; else jq . "$STATE_DIR/inventory"; fi
    }
    cache_main > "$STATE_DIR/output"
    [[ ! -s "$STATE_DIR/removals" ]]
    jq -e '.status == "deferred"' "$STATE_DIR/cache-budget.json" >/dev/null
}
cache_failed_inventory() {
    cache_fixture failure
    cache_inventory() { return 1; }
    if cache_main > "$STATE_DIR/output"; then return 1; fi
    [[ ! -s "$STATE_DIR/removals" && ! -e "$STATE_DIR/cache-budget.json" ]]
}
cache_failed_prune() {
    cache_fixture prune-failure
    cache_prune_id() { return 1; }
    if cache_main > "$STATE_DIR/output"; then return 1; fi
    [[ ! -e "$STATE_DIR/cache-budget.json" ]]
}
cache_bad_settings() {
    if cache_bytes '../root'; then return 1; fi
    if cache_idle_seconds 0h; then return 1; fi
    [[ "$(cache_bytes 2GB)" == 2000000000 ]]
}
cache_state_symlink() {
    cache_fixture symlink
    printf 'keep\n' > "$STATE_DIR/victim"
    ln -s "$STATE_DIR/victim" "$STATE_DIR/cache.lock"
    if cache_main > "$STATE_DIR/output"; then return 1; fi
    [[ "$(< "$STATE_DIR/victim")" == keep && ! -s "$STATE_DIR/removals" ]]
}
cache_exact_native_command() {
    CACHE_IDLE=48h
    timeout() { printf '%s\n' "$*"; }
    local result
    result=$(cache_prune_id fixture)
    [[ "$result" == *'docker --host unix:///var/run/docker.sock buildx prune --builder default -a -f --filter id=fixture --filter until=48h' ]]
    [[ "$result" != *'--max-used-space'* && "$result" != *'image rm'* && "$result" != *'volume'* ]]
}
cache_within_budget_skips_loop() {
    cache_fixture within
    printf '0\n' > "$STATE_DIR/checks"
    jq -n --argjson now "$CACHE_NOW" '[{id:"old",bytes:1000,in_use:false,shared:false,used_epoch:($now-300000)},
        {id:"old2",bytes:2000,in_use:false,shared:false,used_epoch:($now-300000)}]' > "$STATE_DIR/inventory"
    cache_inventory() {
        local n
        n=$(< "$STATE_DIR/checks"); ((n += 1)); printf '%s\n' "$n" > "$STATE_DIR/checks"
        jq . "$STATE_DIR/inventory"
    }
    cache_main > "$STATE_DIR/output" 2> "$STATE_DIR/stderr"
    [[ ! -s "$STATE_DIR/removals" && ! -s "$STATE_DIR/stderr" ]]
    [[ "$(< "$STATE_DIR/checks")" == 1 ]]
    grep -q 'attempted=0 (within budget)' "$STATE_DIR/output"
    jq -e '.status == "ok" and .attempted_records == 0' "$STATE_DIR/cache-budget.json" >/dev/null
}
cache_no_progress_stops() {
    cache_fixture stall
    jq -n --argjson now "$CACHE_NOW" '[range(6) | {id:"parent\(.)",bytes:1000000000,in_use:false,shared:false,used_epoch:($now-300000-.)}]' > "$STATE_DIR/inventory"
    # The engine accepts each prune but frees nothing (dependency records).
    cache_prune_id() { printf '%s\n' "$1" >> "$STATE_DIR/removals"; }
    cache_main > "$STATE_DIR/output"
    [[ "$(wc -l < "$STATE_DIR/removals")" == 3 ]]
    grep -q 'STOP no_progress consecutive=3' "$STATE_DIR/output"
    jq -e '.status == "deferred" and .attempted_records == 3' "$STATE_DIR/cache-budget.json" >/dev/null
}
v3_test shared-cache-counted-and-LRU-budget cache_shared_lru
v3_test within-budget-skips-eviction-loop cache_within_budget_skips_loop
v3_test no-progress-prunes-stop-early cache_no_progress_stops
v3_test below-budget-does-not-prune cache_small_kept
v3_test recent-and-active-over-budget-is-reported cache_protected_over_cap
v3_test cache-preview-no-state-or-delete cache_preview_only
v3_test cache-reuse-race-is-protected cache_reused_race
v3_test inventory-error-no-delete cache_failed_inventory
v3_test prune-error-no-false-success cache_failed_prune
v3_test invalid-budget-and-age-rejected cache_bad_settings
v3_test cache-lock-symlink-rejected cache_state_symlink
v3_test cache-exact-id-local-builder-and-age-filter cache_exact_native_command

cache_parent_dag_and_pinned_shared() {
    cache_fixture dag
    CACHE_BUDGET=1GB
    jq -n --argjson now "$CACHE_NOW" '[
        {id:"root_shared_pinned",bytes:1500000000,in_use:false,shared:true,parents:[],used_epoch:($now-400000)},
        {id:"parent_unshared",bytes:600000000,in_use:false,shared:false,parents:["root_shared_pinned"],used_epoch:($now-300000)},
        {id:"leaf_unshared",bytes:800000000,in_use:false,shared:false,parents:["parent_unshared"],used_epoch:($now-250000)}]' > "$STATE_DIR/inventory"
    cache_prune_id() {
        printf '%s\n' "$1" >> "$STATE_DIR/removals"
        if [[ "$1" == "root_shared_pinned" ]]; then
            return 0
        fi
        local updated
        updated=$(jq --arg id "$1" 'map(select(.id != $id))' "$STATE_DIR/inventory")
        printf '%s\n' "$updated" > "$STATE_DIR/inventory"
    }
    cache_main --max-used-space 1GB > "$STATE_DIR/output"
    [[ "$(head -n 2 "$STATE_DIR/removals")" == $'leaf_unshared\nparent_unshared' ]]
    jq -e '.before_bytes == 2900000000 and .after_bytes == 1500000000 and .status == "deferred"' "$STATE_DIR/cache-budget.json" >/dev/null
}
v3_test buildkit-parent-dag-leaf-first-and-pinned-shared cache_parent_dag_and_pinned_shared
cache_parent_timestamp_bump_peels_chain() {
    cache_fixture bump
    CACHE_BUDGET=1500MB
    jq -n --argjson now "$CACHE_NOW" '[
        {id:"recent_parent",bytes:1200000000,in_use:false,shared:true,parents:[],used_epoch:($now-3600)},
        {id:"old_child_of_recent",bytes:300000000,in_use:false,shared:false,parents:["recent_parent"],used_epoch:($now-350000)},
        {id:"root_stale",bytes:1500000000,in_use:false,shared:true,parents:[],used_epoch:($now-400000)},
        {id:"mid_stale",bytes:1500000000,in_use:false,shared:false,parents:["root_stale"],used_epoch:($now-300000)},
        {id:"leaf_zero_byte",bytes:0,in_use:false,shared:false,parents:["mid_stale"],used_epoch:($now-250000)}]' > "$STATE_DIR/inventory"
    cache_prune_id() {
        local id="$1" exposed="${2:-0}" idle_sec updated
        idle_sec=$(cache_idle_seconds "$CACHE_IDLE")
        printf '%s:%s\n' "$id" "$exposed" >> "$STATE_DIR/removals"
        # Simulate BuildKit's --filter until= enforcement and parent LastUsedAt bump.
        updated=$(jq --arg id "$id" --argjson exposed "$exposed" --argjson now "$CACHE_NOW" --argjson idle "$idle_sec" '
            (first(.[] | select(.id == $id)) // null) as $target |
            if $target == null then .
            elif ($exposed == 0 and $target.used_epoch > ($now - $idle)) then .
            else
                ($target.parents // []) as $bumped_parents |
                map(select(.id != $id) |
                    if (.id as $cid | ($bumped_parents | index($cid)) != null)
                    then .used_epoch = $now
                    else .
                    end)
            end' "$STATE_DIR/inventory")
        printf '%s\n' "$updated" > "$STATE_DIR/inventory"
    }
    cache_main --max-used-space 1500MB > "$STATE_DIR/output"
    [[ "$(< "$STATE_DIR/removals")" == $'old_child_of_recent:0\nleaf_zero_byte:0\nmid_stale:1\nroot_stale:1' ]]
    jq -e '.status == "ok" and .before_bytes == 4500000000 and .after_bytes == 1200000000 and .attempted_records == 4' "$STATE_DIR/cache-budget.json" >/dev/null
    jq -e 'length == 1 and .[0].id == "recent_parent"' "$STATE_DIR/inventory" >/dev/null
    grep -q 'PRUNE exact_id=mid_stale age_filter=exposed_parent' "$STATE_DIR/output"
}
cache_exposed_parent_command() {
    CACHE_IDLE=48h
    timeout() { printf '%s\n' "$*"; }
    local result
    result=$(cache_prune_id fixture 1)
    [[ "$result" == *'docker --host unix:///var/run/docker.sock buildx prune --builder default -a -f --filter id=fixture' ]]
    [[ "$result" != *'--filter until='* && "$result" != *'--max-used-space'* && "$result" != *'image rm'* && "$result" != *'volume'* ]]
}
v3_test buildkit-parent-timestamp-bump-peels-chain cache_parent_timestamp_bump_peels_chain
v3_test cache-exposed-parent-exact-id-without-until cache_exposed_parent_command
printf 'PASS all %s v3 tests (fixtures and mocked cleanup only)\n' "$V3_PASSED"
