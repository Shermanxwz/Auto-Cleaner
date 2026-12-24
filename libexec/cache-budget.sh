#!/usr/bin/env bash
# BuildKit's size cap ignores shared records. Enforce a total-record budget
# using the local engine's byte inventory and native, exact-ID leaf LRU pruning.
set -Eeuo pipefail
umask 077
STATE_DIR="${LOG_CLEANUP_STATE_DIR:-/var/lib/log-cleanup}"
DOCKER_SOCKET=unix:///var/run/docker.sock
CACHE_BUDGET=2GB
CACHE_IDLE=48h
CACHE_MAX_STALLED=3
CACHE_DRY_RUN=0
CACHE_NOW=0

cache_log() { printf '%s [log-cleanup-cache] %s\n' "$(date --iso-8601=seconds)" "$*"; }
cache_bytes() {
    local number unit
    [[ "$1" =~ ^([1-9][0-9]{0,8})(B|MB|GB)$ ]] || return 2
    number=$((10#${BASH_REMATCH[1]})); unit=${BASH_REMATCH[2]}
    case "$unit" in B) printf '%s\n' "$number";; MB) printf '%s\n' "$((number * 1000000))";; GB) printf '%s\n' "$((number * 1000000000))";; esac
}
cache_idle_seconds() {
    local number unit
    [[ "$1" =~ ^([1-9][0-9]{0,7})(h|m|s)$ ]] || return 2
    number=$((10#${BASH_REMATCH[1]})); unit=${BASH_REMATCH[2]}
    case "$unit" in h) printf '%s\n' "$((number * 3600))";; m) printf '%s\n' "$((number * 60))";; s) printf '%s\n' "$number";; esac
}
cache_inventory() {
    curl --fail --silent --show-error --max-time 30 --unix-socket /var/run/docker.sock \
        http://localhost/system/df | jq -e '
        (.BuildCache // []) | select(type == "array") |
        select(all(.[]; (.ID | type) == "string" and
            (.ID | test("^[a-zA-Z0-9_-]{1,128}$")) and
            (.Size | type) == "number" and .Size >= 0 and
            (.InUse | type) == "boolean" and (.Shared | type) == "boolean")) |
        map({id:.ID, bytes:.Size, in_use:.InUse, shared:.Shared,
            parents: ((.Parents // .[" Parents"] // (if ((.Parent // "") | type) == "string" and (.Parent // "") != "" then [.Parent] else [] end))
                | if type == "array" then map(select(type == "string" and length > 0)) else [] end),
            used_epoch: (try ((.LastUsedAt // .CreatedAt) |
                sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601) catch null)})'
}
cache_plan() {
    local skipped="${2:-[]}" exposed="${3:-[]}" floor="${4:-0}"
    jq --argjson now "$CACHE_NOW" --argjson idle "$(cache_idle_seconds "$CACHE_IDLE")" \
        --argjson skip "$skipped" --argjson exposed "$exposed" --argjson floor "$floor" '
        ([.[].parents[]?] | unique) as $parent_ids |
        {total_bytes:(map(.bytes) | add // 0),
         shared_bytes:(map(select(.shared) | .bytes) | add // 0),
         eligible:[.[] |
             select(.in_use == false and .used_epoch != null and .used_epoch >= 0 and
                 ((.id as $id | ($parent_ids | index($id))) == null) and
                 ((.id as $id | ($skip | index($id))) == null)) |
             (.id as $id | (($exposed | index($id)) != null and
                 .used_epoch > ($now - $idle) and .used_epoch >= $floor)) as $bumped |
             select(.used_epoch <= ($now - $idle) or $bumped) |
             . + {exposed: $bumped}]
             | sort_by((if .shared then 1 else 0 end), .used_epoch, .id)}' <<< "$1"
}
cache_prune_id() {
    if [[ "${2:-0}" == "1" ]]; then
        timeout --foreground --kill-after=5s 60s docker --host "$DOCKER_SOCKET" \
            buildx prune --builder default -a -f --filter "id=$1"
    else
        timeout --foreground --kill-after=5s 60s docker --host "$DOCKER_SOCKET" \
            buildx prune --builder default -a -f --filter "id=$1" --filter "until=$CACHE_IDLE"
    fi
}
cache_status() {
    local status="$1" before="$2" after="$3" count="$4" temporary
    temporary=$(mktemp "$STATE_DIR/.cache-budget.XXXXXX")
    if jq -n --arg status "$status" --argjson checked "$CACHE_NOW" \
        --argjson before "$before" --argjson after "$after" --argjson target "$(cache_bytes "$CACHE_BUDGET")" \
        --arg idle "$CACHE_IDLE" --argjson attempted "$count" \
        '{status:$status,checked_at:$checked,before_bytes:$before,after_bytes:$after,
          target_bytes:$target,min_idle:$idle,attempted_records:$attempted}' > "$temporary"; then
        chmod 600 "$temporary"
        mv -T -- "$temporary" "$STATE_DIR/cache-budget.json"
    else
        rm -- "$temporary"
        return 1
    fi
}
cache_main() {
    local inventory plan budget before after id current count=0 status=ok
    local previous stalled=0 skipped_json="[]" initial_idle_json="[]" exposed_parents_json="[]"
    local prune_floor=0 exposed=0 parents_json="[]" age_note=""
    while (($#)); do
        case "$1" in
            --dry-run) CACHE_DRY_RUN=1;;
            --max-used-space) [[ $# -ge 2 ]] || return 2; CACHE_BUDGET="$2"; shift;;
            --min-idle) [[ $# -ge 2 ]] || return 2; CACHE_IDLE="$2"; shift;;
            *) return 2;;
        esac
        shift
    done
    ((EUID == 0)) || return 2
    budget=$(cache_bytes "$CACHE_BUDGET") || return 2
    cache_idle_seconds "$CACHE_IDLE" >/dev/null || return 2
    CACHE_NOW=$(date +%s)
    prune_floor=$CACHE_NOW
    if ((CACHE_DRY_RUN == 0)); then
        if [[ -L "$STATE_DIR" ]] || { [[ -e "$STATE_DIR" ]] &&
            { [[ ! -d "$STATE_DIR" || "$(stat -c %u "$STATE_DIR")" != 0 ]] ||
              (( (8#$(stat -c %a "$STATE_DIR") & 8#077) != 0 )); }; }; then return 1; fi
        install -d -m 700 "$STATE_DIR"
        if [[ -L "$STATE_DIR/cache.lock" ]] || { [[ -e "$STATE_DIR/cache.lock" ]] &&
            { [[ "$(stat -c %u "$STATE_DIR/cache.lock")" != 0 ]] ||
              (( (8#$(stat -c %a "$STATE_DIR/cache.lock") & 8#022) != 0 )); }; }; then return 1; fi
        exec 7>"$STATE_DIR/cache.lock"
        flock -n 7 || { cache_log 'SKIP another cache budget run is active'; return 0; }
    fi
    inventory=$(cache_inventory) || return 1
    initial_idle_json=$(jq -c --argjson now "$CACHE_NOW" --argjson idle "$(cache_idle_seconds "$CACHE_IDLE")" \
        '[.[] | select(.in_use == false and .used_epoch != null and .used_epoch >= 0 and
            .used_epoch <= ($now - $idle)) | .id] | unique' <<< "$inventory") || return 1
    plan=$(cache_plan "$inventory" "$skipped_json" "$exposed_parents_json" "$prune_floor") || return 1
    before=$(jq '.total_bytes' <<< "$plan"); after=$before
    cache_log "PLAN total_record_bytes=$before shared_record_bytes=$(jq '.shared_bytes' <<< "$plan") target_bytes=$budget min_idle=$CACHE_IDLE eligible=$(jq '.eligible | length' <<< "$plan") dry_run=$CACHE_DRY_RUN"
    if ((CACHE_DRY_RUN)); then
        if ((before > budget)); then
            jq -r '.eligible[] | "CANDIDATE id=\(.id) bytes=\(.bytes) shared=\(.shared)"' <<< "$plan"
        fi
        return 0
    fi
    if ((before <= budget)); then
        cache_status "$status" "$before" "$after" "$count"
        cache_log "DONE status=$status before_record_bytes=$before after_record_bytes=$after attempted=0 (within budget)"
        return 0
    fi
    while ((after > budget)); do
        inventory=$(cache_inventory) || return 1
        current=$(cache_plan "$inventory" "$skipped_json" "$exposed_parents_json" "$prune_floor") || return 1
        after=$(jq '.total_bytes' <<< "$current")
        ((after > budget)) || break
        id=$(jq -r '.eligible[0].id // empty' <<< "$current")
        [[ -n "$id" ]] || break
        exposed=$(jq -r 'if .eligible[0].exposed then 1 else 0 end' <<< "$current")
        parents_json=$(jq -c '.eligible[0].parents // []' <<< "$current")
        age_note="$CACHE_IDLE"
        if ((exposed)); then age_note="exposed_parent"; fi
        cache_log "PRUNE exact_id=$id age_filter=$age_note"
        cache_prune_id "$id" "$exposed" || return 1
        ((count += 1))
        previous=$after
        inventory=$(cache_inventory) || return 1
        after=$(jq 'map(.bytes) | add // 0' <<< "$inventory")
        if ((after < previous)) || jq -e --arg id "$id" 'all(.[]; .id != $id)' <<< "$inventory" >/dev/null; then
            stalled=0
            # BuildKit bumps a parent's LastUsedAt when its child is pruned; track
            # parents that were already idle at run start so stale chains peel in one run.
            exposed_parents_json=$(jq -cn \
                --argjson exposed "$exposed_parents_json" \
                --argjson parents "$parents_json" \
                --argjson initial "$initial_idle_json" \
                '($exposed + [$parents[] | select(. as $p | ($initial | index($p)) != null)]) | unique') || return 1
        else
            skipped_json=$(jq -c --arg id "$id" '. + [$id]' <<< "$skipped_json")
            ((stalled += 1))
            # A private leaf can also be pinned by BuildKit. Stop after the
            # bounded no-progress streak regardless of the shared flag.
            if ((stalled >= CACHE_MAX_STALLED)); then
                cache_log "STOP no_progress consecutive=$stalled remaining_record_bytes=$after"
                break
            fi
        fi
    done
    if ((after > budget)); then
        status=deferred
        cache_log "WARN target_not_met remaining_record_bytes=$after target_bytes=$budget; recent/in-use/dependency records are never forced"
    fi
    cache_status "$status" "$before" "$after" "$count"
    cache_log "DONE status=$status before_record_bytes=$before after_record_bytes=$after attempted=$count (record bytes are not physical freed bytes)"
}
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then cache_main "$@"; fi
