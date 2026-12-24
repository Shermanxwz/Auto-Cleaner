#!/usr/bin/env bash
# Destructive policy tests use fixtures and mocked Docker, never the daemon.
set -Eeuo pipefail
# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# shellcheck source=../libexec/images.sh
source "$TEST_LIBEXEC/images.sh"

TEST_ROOT="$(mktemp -d /tmp/log-cleanup-test.XXXXXXXX)"
trap 'if [[ "$TEST_ROOT" == /tmp/log-cleanup-test.* && -d "$TEST_ROOT" ]]; then rm -rf -- "$TEST_ROOT"; fi' EXIT
ID="sha256:$(printf '%064d' 1)"
NOW=1900000000
INVENTORY="$(jq -n --arg id "$ID" '[{id:$id,tags:["demo:old"],logical_bytes:123,keep:false}]')"
EMPTY_STATE='{"schema":1,"images":{}}'
PASSED=0

assert_json() { jq -e "$2" <<< "$1" >/dev/null; }
old_state() {
    jq -n --arg id "$ID" --argjson since "$((NOW - ${1:-31} * 86400))" \
        --argjson seen "$((NOW - ${2:-0} * 86400))" '{schema:1,images:{($id):{
            unused_since:$since,last_seen:$seen,tags:["demo:old"]}}}'
}
plan() { make_image_plan "$INVENTORY" "${1:-[]}" "${2:-$EMPTY_STATE}" "${3:-[]}"; }
run_test() {
    local name="$1"
    shift
    # Each scenario is isolated; set -e remains active inside the subshell.
    ( "$@" )
    ((PASSED += 1))
    printf 'PASS %s\n' "$name"
}

first_observation() { assert_json "$(plan)" '.unused[0].eligible == false and .state.images[].unused_since == 1900000000'; }
retention_boundary() {
    assert_json "$(plan '[]' "$(old_state 29)")" '.unused[0].eligible == false'
    assert_json "$(plan '[]' "$(old_state 30)")" '.unused[0].eligible == true'
}
referenced() { assert_json "$(plan "[\"$ID\"]" "$(old_state)")" '(.state.images | length) == 0 and (.unused | length) == 0'; }
keep_label() {
    INVENTORY="$(jq '.[0].keep = true' <<< "$INVENTORY")"
    assert_json "$(plan '[]' "$(old_state)")" '(.unused | length) == 0'
}
keep_ref() {
    assert_json "$(plan '[]' "$(old_state)" '["demo:old"]')" '(.unused | length) == 0'
    assert_json "$(plan '[]' "$(old_state)" "[\"$ID\"]")" '(.unused | length) == 0'
}
retag_reset() {
    INVENTORY="$(jq '.[0].tags = ["demo:new"]' <<< "$INVENTORY")"
    assert_json "$(plan '[]' "$(old_state)")" '.unused[0].eligible == false and .unused[0].unused_since == 1900000000'
}
observation_gap() { assert_json "$(plan '[]' "$(old_state 40 15)")" '.unused[0].eligible == false'; }
clock_rollback() {
    local future
    future="$(old_state)"
    future="$(jq --arg id "$ID" '.images[$id].last_seen=2000000000' <<< "$future")"
    assert_json "$(plan '[]' "$future")" '.unused[0].eligible == false'
}

commit_sha_build_tag_uses_rollback_window() {
    INVENTORY="$(jq -n --arg id "$ID" '[{id:$id,tags:["fixture-app:custom-2dd81913ff85"],logical_bytes:456,keep:false}]')"
    local st6 st7
    st6="$(jq -n --arg id "$ID" --argjson since "$((NOW - 6 * 86400))" --argjson seen "$NOW" '{schema:1,images:{($id):{unused_since:$since,last_seen:$seen,tags:["fixture-app:custom-2dd81913ff85"]}}}')"
    st7="$(jq -n --arg id "$ID" --argjson since "$((NOW - 7 * 86400))" --argjson seen "$NOW" '{schema:1,images:{($id):{unused_since:$since,last_seen:$seen,tags:["fixture-app:custom-2dd81913ff85"]}}}')"
    assert_json "$(plan '[]' "$st6")" '.unused[0].rollback == true and .unused[0].eligible == false'
    assert_json "$(plan '[]' "$st7")" '.unused[0].rollback == true and .unused[0].eligible == true'
    assert_json "$(plan "[\"$ID\"]" "$st7")" '(.unused | length) == 0'
}
run_test commit-sha-build-tag-uses-rollback-window commit_sha_build_tag_uses_rollback_window

fixture() {
    STATE_DIR="$TEST_ROOT/$1"
    STATE_FILE="$STATE_DIR/images-unused.json"
    KEEP_FILE="$STATE_DIR/keep-images"
    install -d -m 700 "$STATE_DIR"
    NOW="$(date +%s)"
    write_image_state "$(old_state)"
    printf '0\n' > "$STATE_DIR/ref-checks"
    : > "$STATE_DIR/removals"
    SCENARIO=normal
    image_inventory() { printf '%s\n' "$INVENTORY"; }
    container_image_refs() {
        local n
        n="$(< "$STATE_DIR/ref-checks")"
        ((n += 1))
        printf '%s\n' "$n" > "$STATE_DIR/ref-checks"
        if [[ "$SCENARIO" == ref-race && "$n" -ge 2 ]]; then
            printf '["%s"]\n' "$ID"
        else
            printf '[]\n'
        fi
    }
    docker_local() {
        case "$1 $2" in
            'image inspect')
                [[ "$SCENARIO" != inspect-failure ]] || return 1
                local keep=false tag=demo:old
                [[ "$SCENARIO" != keep-race ]] || keep=true
                [[ "$SCENARIO" != tag-race ]] || tag=demo:new
                jq -n --arg tag "$tag" --arg keep "$keep" '[{RepoTags:[$tag],Config:{Labels:{"log-cleanup.keep":$keep}}}]'
                ;;
            'image rm') printf '%s\n' "$*" >> "$STATE_DIR/removals" ;;
            *) printf 'Unexpected Docker command in test\n' >&2; return 1 ;;
        esac
    }
}
dry_run() {
    fixture dry-run
    local before
    before="$(sha256sum "$STATE_FILE")"
    images_main --dry-run > "$STATE_DIR/output"
    [[ "$(sha256sum "$STATE_FILE")" == "$before" && ! -s "$STATE_DIR/removals" ]]
}
record_only() {
    fixture record-only
    images_main --record-only > "$STATE_DIR/output"
    [[ ! -s "$STATE_DIR/removals" ]]
    assert_json "$(< "$STATE_FILE")" '(.images | length) == 1'
}
eligible_removal() {
    fixture eligible
    images_main > "$STATE_DIR/output"
    [[ "$(< "$STATE_DIR/removals")" == 'image rm -- demo:old' ]]
    assert_json "$(< "$STATE_FILE")" '(.images | length) == 0'
}
race() {
    fixture "$1"
    SCENARIO="$1"
    images_main > "$STATE_DIR/output"
    [[ ! -s "$STATE_DIR/removals" ]]
    assert_json "$(< "$STATE_FILE")" '(.images | length) == 0'
}
corrupt_state() {
    fixture corrupt
    printf 'broken JSON\n' > "$STATE_FILE"
    if images_main > "$STATE_DIR/output" 2>&1; then return 1; fi
    [[ ! -s "$STATE_DIR/removals" ]]
}
symlink_state() {
    fixture symlink
    printf 'protected\n' > "$STATE_DIR/victim"
    rm -- "$STATE_FILE"
    ln -s "$STATE_DIR/victim" "$STATE_FILE"
    if images_main > "$STATE_DIR/output" 2>&1; then return 1; fi
    [[ "$(< "$STATE_DIR/victim")" == protected && ! -s "$STATE_DIR/removals" ]]
}
inspect_failure() {
    fixture failure
    SCENARIO=inspect-failure
    if images_main > "$STATE_DIR/output" 2>&1; then return 1; fi
    [[ ! -s "$STATE_DIR/removals" ]]
}
unsafe_keep_file() {
    fixture unsafe-keep
    printf 'demo:old\n' > "$KEEP_FILE"
    chmod 666 "$KEEP_FILE"
    if images_main > "$STATE_DIR/output" 2>&1; then return 1; fi
    [[ ! -s "$STATE_DIR/removals" ]]
}

ROLL_ID="sha256:$(printf '%064d' 2)"
rollback_state() {
    jq -n --arg id "$ROLL_ID" --argjson since "$((NOW - $1 * 86400))" --argjson seen "$NOW" \
        --argjson tags "$2" '{schema:1,images:{($id):{unused_since:$since,last_seen:$seen,tags:$tags}}}'
}
rollback_retention() {
    local inv tags='["demo:before-20261022"]'
    inv="$(jq -n --arg id "$ROLL_ID" --argjson tags "$tags" '[{id:$id,tags:$tags,logical_bytes:1,keep:false}]')"
    assert_json "$(make_image_plan "$inv" '[]' "$(rollback_state 6 "$tags")" '[]')" '.unused[0].eligible == false and .unused[0].rollback == true'
    assert_json "$(make_image_plan "$inv" '[]' "$(rollback_state 7 "$tags")" '[]')" '.unused[0].eligible == true'
}
mixed_tags_normal_retention() {
    local inv tags='["demo:candidate-1","demo:current"]'
    inv="$(jq -n --arg id "$ROLL_ID" --argjson tags "$tags" '[{id:$id,tags:$tags,logical_bytes:1,keep:false}]')"
    assert_json "$(make_image_plan "$inv" '[]' "$(rollback_state 8 "$tags")" '[]')" '.unused[0].eligible == false and .unused[0].rollback == false'
}
rollback_referenced_kept() {
    local inv tags='["demo:before-1"]'
    inv="$(jq -n --arg id "$ROLL_ID" --argjson tags "$tags" '[{id:$id,tags:$tags,logical_bytes:1,keep:false}]')"
    assert_json "$(make_image_plan "$inv" "[\"$ROLL_ID\"]" "$(rollback_state 40 "$tags")" '[]')" '(.unused | length) == 0'
    assert_json "$(make_image_plan "$inv" '[]' "$(rollback_state 40 "$tags")" '["demo:before-1"]')" '(.unused | length) == 0'
}
alias_plan() {
    local inv
    inv="$(jq -n --arg a "$ID" --arg b "$ROLL_ID" '[
        {id:$a,tags:["demo:before-1"],logical_bytes:1,keep:false},
        {id:$b,tags:["demo:candidate-1","demo:current","demo:pre-x"],logical_bytes:1,keep:false},
        {id:"sha256:3",tags:["demo:backup-1","demo:live"],logical_bytes:1,keep:true},
        {id:"sha256:4",tags:["demo:prerelease","demo:previous"],logical_bytes:1,keep:false}]')"
    assert_json "$(make_alias_plan "$inv" '["demo:pre-x"]')" "length == 1 and .[0].tag == \"demo:candidate-1\" and .[0].id == \"$ROLL_ID\" and .[0].live == [\"demo:current\"]"
}
alias_fixture() {
    fixture "$1"
    INVENTORY="$(jq -n --arg id "$ID" '[{id:$id,tags:["demo:candidate-1","demo:current"],logical_bytes:1,keep:false}]')"
    docker_local() {
        case "$1 $2" in
            'image inspect')
                if [[ "$SCENARIO" == alias-race ]]; then
                    jq -n '[{RepoTags:["demo:candidate-1"],Config:{Labels:{}}}]'
                else
                    jq -n '[{RepoTags:["demo:candidate-1","demo:current"],Config:{Labels:{}}}]'
                fi ;;
            'image rm') printf '%s\n' "$*" >> "$STATE_DIR/removals" ;;
            *) printf 'Unexpected Docker command in test\n' >&2; return 1 ;;
        esac
    }
}
alias_untag_apply() {
    alias_fixture alias-apply
    images_main > "$STATE_DIR/output"
    [[ "$(< "$STATE_DIR/removals")" == 'image rm -- demo:candidate-1' ]]
    grep -q 'DONE mode=apply removed=0 aliases_untagged=1' "$STATE_DIR/output"
}
alias_preview_only() {
    alias_fixture alias-preview
    images_main --dry-run > "$STATE_DIR/output"
    [[ ! -s "$STATE_DIR/removals" ]]
    grep -q 'ALIAS id=.* tag=demo:candidate-1 .*mode=dry-run' "$STATE_DIR/output"
}
alias_live_tag_gone_is_kept() {
    alias_fixture alias-race
    SCENARIO=alias-race
    images_main > "$STATE_DIR/output"
    [[ ! -s "$STATE_DIR/removals" ]]
    grep -q 'SKIP alias_changed' "$STATE_DIR/output"
}
run_test first-observation-starts-grace first_observation
run_test exact-30-day-boundary retention_boundary
run_test any-container-reference-resets-grace referenced
run_test keep-label keep_label
run_test exact-tag-and-id-keep-list keep_ref
run_test new-tag-resets-grace retag_reset
run_test interrupted-observation-resets-grace observation_gap
run_test clock-rollback-resets-grace clock_rollback
run_test dry-run-does-not-write-state-or-delete dry_run
run_test record-only-never-deletes record_only
run_test eligible-image-removal-without-force eligible_removal
run_test new-container-reference-before-removal race ref-race
run_test new-keep-label-before-removal race keep-race
run_test new-tag-before-removal race tag-race
run_test corrupt-state-stops-cleanup corrupt_state
run_test symlink-state-protects-target symlink_state
run_test failed-recheck-stops-cleanup inspect_failure
run_test untrusted-keep-list-stops-cleanup unsafe_keep_file
run_test rollback-only-tags-expire-after-7-days rollback_retention
run_test live-tag-keeps-30-day-retention mixed_tags_normal_retention
run_test referenced-or-kept-rollback-never-planned rollback_referenced_kept
run_test alias-plan-only-rollback-tags-beside-live-tags alias_plan
run_test alias-untag-removes-tag-not-image alias_untag_apply
run_test alias-preview-never-untags alias_preview_only
run_test alias-recheck-keeps-tag-without-live-sibling alias_live_tag_gone_is_kept
printf 'PASS all %d image-policy tests (mocked Docker only)\n' "$PASSED"

# shellcheck source=../libexec/containers.sh
source "$TEST_LIBEXEC/containers.sh"
container_row() {
    jq -n --arg finish "$(date -u -d "@$((NOW - $1 * 86400))" +%Y-%m-%dT%H:%M:%S.000000000Z)" '{
        Id:"fixture-id",Name:"/demo",Created:"2020-01-01T00:00:00Z",
        State:{Status:"exited",Running:false,FinishedAt:$finish},
        Config:{Labels:{}}}'
}
recently_stopped_old_container() {
    if container_eligible "$(container_row 1)" "$NOW"; then return 1; fi
}
container_age_boundary() {
    if container_eligible "$(container_row 6)" "$NOW"; then return 1; fi
    container_eligible "$(container_row 7)" "$NOW"
}
running_container() {
    local row
    row="$(container_row 8 | jq '.State.Running=true | .State.Status="running"')"
    if container_eligible "$row" "$NOW"; then return 1; fi
}
protected_container() {
    local row
    row="$(container_row 8 | jq '.Config.Labels["log-cleanup.keep"]="true"')"
    if container_eligible "$row" "$NOW"; then return 1; fi
}
zero_finish() {
    local row
    row="$(container_row 8 | jq '.State.FinishedAt="0001-01-01T00:00:00Z"')"
    if container_eligible "$row" "$NOW"; then return 1; fi
}
container_fixture() {
    STATE_DIR="$TEST_ROOT/container-$1"
    install -d -m 700 "$STATE_DIR"
    : > "$STATE_DIR/removals"
    NOW="$(date +%s)"
    SCENARIO="$1"
    container_docker() {
        case "$1 $2" in
            'container ls') printf 'fixture-id\n' ;;
            'container inspect')
                local row
                row="$(container_row 8)"
                if [[ "$SCENARIO" == restart-race && -e "$STATE_DIR/inspected" ]]; then
                    row="$(jq '.State.Status="running" | .State.Running=true' <<< "$row")"
                fi
                : > "$STATE_DIR/inspected"
                jq -s '.' <<< "$row"
                ;;
            'container rm') printf '%s\n' "$*" >> "$STATE_DIR/removals" ;;
            *) return 1 ;;
        esac
    }
}
container_dry_run() {
    container_fixture dry-run
    containers_main --dry-run > "$STATE_DIR/output"
    [[ ! -s "$STATE_DIR/removals" ]]
}
container_removal() {
    container_fixture removal
    containers_main > "$STATE_DIR/output"
    [[ "$(< "$STATE_DIR/removals")" == 'container rm -- fixture-id' ]]
}
container_restart_race() {
    container_fixture restart-race
    containers_main > "$STATE_DIR/output"
    [[ ! -s "$STATE_DIR/removals" ]]
}
run_test old-creation-but-newly-stopped-is-kept recently_stopped_old_container
run_test seven-days-since-stop-boundary container_age_boundary
run_test running-container-is-kept running_container
run_test container-keep-label protected_container
run_test unknown-stop-time-is-kept zero_finish
run_test container-preview-never-removes container_dry_run
run_test stopped-container-removal-without-force-or-volumes container_removal
run_test container-restart-race-is-kept container_restart_race
printf 'PASS all %d cleanup-policy tests (mocked Docker only)\n' "$PASSED"
