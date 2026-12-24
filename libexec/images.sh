#!/usr/bin/env bash
# Track observed unused time rather than Docker's image build/creation date.
set -Eeuo pipefail
umask 077

STATE_DIR="${LOG_CLEANUP_STATE_DIR:-/var/lib/log-cleanup}"
STATE_FILE="$STATE_DIR/images-unused.json"
KEEP_FILE=/etc/log-cleanup/keep-images
RETENTION_DAYS=30
# Deploys leave dated snapshot tags behind (app:before-20261022,
# app:candidate-20261023). An image whose every tag is such a snapshot is a
# superseded rollback point and expires sooner. The same tag on an image that
# also carries a live tag is only an alias of that image and is untagged; the
# image itself is never removed by the alias pass.
ROLLBACK_RETENTION_DAYS=7
ROLLBACK_TAG_RE='^[^:]+:((before|backup|rollback|candidate|previous|pre)[-_.]|(custom|cloudfs|accounts|build|sha|git)-[0-9a-f]{7,64}$)'
MAX_OBSERVATION_GAP_DAYS=14
MODE=apply
NOW=0
DOCKER_SOCKET=unix:///var/run/docker.sock
STATE_TEMP=

image_log() {
    printf '%s [log-cleanup-images] %s\n' "$(date --iso-8601=seconds)" "$*"
}

docker_local() {
    timeout --foreground --kill-after=5s 30s docker --host "$DOCKER_SOCKET" "$@"
}

secure_file() {
    [[ ! -L "$1" && -f "$1" && "$(stat -c %u "$1")" == 0 ]] &&
        (( (8#$(stat -c %a "$1") & 8#022) == 0 ))
}

container_image_refs() {
    local ids
    local -a list=()
    ids="$(docker_local container ls -aq --no-trunc)" || return 1
    if [[ -z "$ids" ]]; then
        printf '[]\n'
        return 0
    fi
    mapfile -t list <<< "$ids"
    docker_local container inspect --format '{{.Image}}' "${list[@]}" |
        jq -Rsc 'split("\n") | map(select(length > 0)) | unique'
}

image_inventory() {
    local ids
    local -a list=()
    ids="$(docker_local image ls -aq --no-trunc | sort -u)" || return 1
    if [[ -z "$ids" ]]; then
        printf '[]\n'
        return 0
    fi
    mapfile -t list <<< "$ids"
    docker_local image inspect "${list[@]}" | jq '[.[] | {
        id: .Id, tags: ((.RepoTags // []) | sort), logical_bytes: .Size,
        keep: ((.Config.Labels["log-cleanup.keep"] // "false") == "true")
    }]'
}

read_keep_refs() {
    if [[ ! -e "$KEEP_FILE" && ! -L "$KEEP_FILE" ]]; then
        printf '[]\n'
        return 0
    fi
    secure_file "$KEEP_FILE" || {
        image_log "ERROR unsafe keep-images file: $KEEP_FILE" >&2
        return 1
    }
    jq -Rsc 'split("\n") | map(gsub("^\\s+|\\s+$"; "")) |
        map(select(length > 0 and (startswith("#") | not))) | unique' "$KEEP_FILE"
}

read_image_state() {
    if [[ ! -e "$STATE_FILE" && ! -L "$STATE_FILE" ]]; then
        printf '{"schema":1,"images":{}}\n'
        return 0
    fi
    secure_file "$STATE_FILE" || {
        image_log "ERROR unsafe image state file: $STATE_FILE" >&2
        return 1
    }
    # A damaged state never authorizes deletion. Stop instead of guessing ages.
    jq -e 'select(.schema == 1 and (.images | type) == "object") |
        select(all(.images | to_entries[];
            (.key | test("^sha256:[a-f0-9]{64}$")) and
            (.value.unused_since | type) == "number" and
            (.value.last_seen | type) == "number" and
            (.value.tags | type) == "array" and
            all(.value.tags[]; type == "string") and
            .value.unused_since >= 0 and
            .value.last_seen >= .value.unused_since))' "$STATE_FILE"
}

# Rollback-pattern tags on images that also carry a live (non-rollback) tag.
# Tags named in the keep list are never aliases.
make_alias_plan() {
    local inventory="$1" keep_refs="$2"
    jq -n --argjson inventory "$inventory" --argjson keep_refs "$keep_refs" \
        --arg rollback_re "$ROLLBACK_TAG_RE" '
        [$inventory[] | . as $image |
            select(.keep | not) |
            [$image.tags[] | select(test($rollback_re) | not)] as $live |
            select(($live | length) > 0) |
            $image.tags[] | select(test($rollback_re)) |
            select(. as $tag | ($keep_refs | index($tag)) == null) |
            {id: $image.id, tag: ., live: $live}]'
}

make_image_plan() {
    local inventory="$1" refs="$2" previous="$3" keep_refs="$4"
    jq -n --argjson inventory "$inventory" --argjson refs "$refs" \
        --argjson previous "$previous" --argjson keep_refs "$keep_refs" \
        --argjson now "$NOW" --argjson retention "$((RETENTION_DAYS * 86400))" \
        --argjson rollback_retention "$((ROLLBACK_RETENTION_DAYS * 86400))" \
        --arg rollback_re "$ROLLBACK_TAG_RE" \
        --argjson max_gap "$((MAX_OBSERVATION_GAP_DAYS * 86400))" '
        [$inventory[] |
            . as $image |
            select(($refs | index($image.id)) == null) |
            select(.keep | not) |
            select(($keep_refs | index($image.id)) == null) |
            select(all($image.tags[]; . as $tag | ($keep_refs | index($tag)) == null)) |
            ($previous.images[$image.id] // {}) as $old |
            (($image.tags | length) > 0 and all($image.tags[]; test($rollback_re))) as $rollback |
            (if $rollback then $rollback_retention else $retention end) as $limit |
            (if $old.tags == $image.tags and
                    ($old.unused_since | type) == "number" and
                    ($old.last_seen | type) == "number" and
                    $old.unused_since <= $now and $old.last_seen <= $now and
                    ($now - $old.last_seen) <= $max_gap
                then $old.unused_since else $now end) as $since |
            . + {unused_since: $since, last_seen: $now, rollback: $rollback,
                eligible: (($now - $since) >= $limit)}] as $unused |
        {unused: $unused, state: {schema: 1, updated_at: $now,
            images: ($unused | map({key: .id, value: {
                unused_since: .unused_since, last_seen: .last_seen, tags: .tags
            }}) | from_entries)}}'
}

write_image_state() {
    local content="$1"
    STATE_TEMP="$(mktemp "$STATE_DIR/.images-unused.XXXXXX")"
    printf '%s\n' "$content" > "$STATE_TEMP"
    chmod 600 "$STATE_TEMP"
    mv -T -- "$STATE_TEMP" "$STATE_FILE"
    STATE_TEMP=
}

cleanup_image_temp() {
    if [[ -n "$STATE_TEMP" && "$STATE_TEMP" == "$STATE_DIR"/.images-unused.* && -f "$STATE_TEMP" ]]; then
        rm -- "$STATE_TEMP"
    fi
}

# Untag rollback aliases. Returns the number untagged via ALIAS_UNTAGGED and
# counts failures in ALIAS_FAILURES; never removes image data.
untag_aliases() {
    local aliases="$1" row id tag current
    ALIAS_UNTAGGED=0
    ALIAS_FAILURES=0
    while IFS= read -r row; do
        [[ -n "$row" ]] || continue
        id="$(jq -r '.id' <<< "$row")"; tag="$(jq -r '.tag' <<< "$row")"
        image_log "ALIAS id=$id tag=$tag live=$(jq -c '.live' <<< "$row") mode=$MODE"
        [[ "$MODE" == apply ]] || continue
        # Recheck: the tag still names this image and a live tag still remains,
        # so removing the tag cannot delete the image.
        current="$(docker_local image inspect "$id")" || return 1
        if ! jq -e --arg tag "$tag" --arg re "$ROLLBACK_TAG_RE" '
            (.[0].RepoTags // []) as $tags |
            ($tags | index($tag)) != null and
            any($tags[]; test($re) | not) and
            (.[0].Config.Labels["log-cleanup.keep"] // "false") != "true"' <<< "$current" >/dev/null; then
            image_log "SKIP alias_changed id=$id tag=$tag"
            continue
        fi
        if docker_local image rm -- "$tag"; then
            ((ALIAS_UNTAGGED += 1))
        else
            image_log "ERROR alias untag failed: $tag" >&2
            ((ALIAS_FAILURES += 1))
        fi
    done < <(jq -c '.[]' <<< "$aliases")
}

images_main() {
    local inventory refs previous keep_refs plan state row current current_refs id aliases
    local count eligible logical_bytes kept=0 removed=0 failures=0
    local -a removal_refs=()
    while (($#)); do
        case "$1" in
            --dry-run) MODE=dry-run ;;
            --record-only) MODE=record-only ;;
            --retention-days)
                [[ $# -ge 2 ]] || return 2
                RETENTION_DAYS="$2"; shift ;;
            *) image_log "ERROR unknown option: $1" >&2; return 2 ;;
        esac
        shift
    done
    [[ "$RETENTION_DAYS" =~ ^[1-9][0-9]{0,3}$ ]] || return 2
    ((EUID == 0)) || { image_log 'ERROR root is required' >&2; return 2; }
    NOW="$(date +%s)"
    if [[ -L "$STATE_DIR" ]] || { [[ -e "$STATE_DIR" ]] &&
        { [[ ! -d "$STATE_DIR" || "$(stat -c %u "$STATE_DIR")" != 0 ]] ||
            (( (8#$(stat -c %a "$STATE_DIR") & 8#077) != 0 )); }; }; then
        image_log "ERROR unsafe state directory: $STATE_DIR" >&2
        return 1
    fi
    if [[ "$MODE" != dry-run ]]; then
        install -d -m 700 "$STATE_DIR"
        if [[ -L "$STATE_DIR/images.lock" ]] ||
            { [[ -e "$STATE_DIR/images.lock" ]] && ! secure_file "$STATE_DIR/images.lock"; }; then
            image_log 'ERROR unsafe images.lock' >&2
            return 1
        fi
        exec 8>"$STATE_DIR/images.lock"
        flock -n 8 || { image_log 'SKIP another image scan is running'; return 0; }
    fi
    inventory="$(image_inventory)" || return 1
    previous="$(read_image_state)" || return 1
    keep_refs="$(read_keep_refs)" || return 1
    aliases="$(make_alias_plan "$inventory" "$keep_refs")" || return 1
    untag_aliases "$aliases" || return 1
    failures=$((failures + ALIAS_FAILURES))
    if ((ALIAS_UNTAGGED > 0)); then
        inventory="$(image_inventory)" || return 1
    fi
    refs="$(container_image_refs)" || return 1
    plan="$(make_image_plan "$inventory" "$refs" "$previous" "$keep_refs")" || return 1
    count="$(jq '.unused | length' <<< "$plan")"
    eligible="$(jq '[.unused[] | select(.eligible)] | length' <<< "$plan")"
    logical_bytes="$(jq '[.unused[] | select(.eligible) | .logical_bytes] | add // 0' <<< "$plan")"
    image_log "PLAN mode=$MODE observed_unused=$count eligible=$eligible retention_days=$RETENTION_DAYS rollback_retention_days=$ROLLBACK_RETENTION_DAYS aliases_untagged=$ALIAS_UNTAGGED eligible_logical_bytes=$logical_bytes (shared layers prevent treating this as freed space)"
    state="$(jq '.state' <<< "$plan")"
    while IFS= read -r row; do
        id="$(jq -r '.id' <<< "$row")"
        image_log "CANDIDATE id=$id tags=$(jq -c '.tags' <<< "$row") unused_since=$(jq -r '.unused_since' <<< "$row") rollback=$(jq -r '.rollback' <<< "$row") eligible=$(jq -r '.eligible' <<< "$row")"
        [[ "$MODE" == apply && "$(jq -r '.eligible' <<< "$row")" == true ]] || continue
        # Recheck references and tags immediately before deletion; never force.
        current_refs="$(container_image_refs)" || return 1
        if jq -e --arg id "$id" 'index($id) != null' <<< "$current_refs" >/dev/null; then
            image_log "SKIP newly_referenced=$id"
            state="$(jq --arg id "$id" 'del(.images[$id])' <<< "$state")"
            ((kept += 1))
            continue
        fi
        current="$(docker_local image inspect "$id")" || return 1
        if ! jq -e --argjson expected "$(jq '.tags' <<< "$row")" '
            ((.[0].RepoTags // []) | sort) == $expected and
            (.[0].Config.Labels["log-cleanup.keep"] // "false") != "true"' <<< "$current" >/dev/null; then
            image_log "SKIP tags_or_keep_label_changed=$id"
            state="$(jq --arg id "$id" 'del(.images[$id])' <<< "$state")"
            ((kept += 1))
            continue
        fi
        removal_refs=()
        mapfile -t removal_refs < <(jq -r '.[0].RepoTags // [] | .[]' <<< "$current")
        ((${#removal_refs[@]})) || removal_refs=("$id")
        if docker_local image rm -- "${removal_refs[@]}"; then
            state="$(jq --arg id "$id" 'del(.images[$id])' <<< "$state")"
            ((removed += 1))
        else
            image_log "ERROR image removal failed without force: $id" >&2
            ((failures += 1))
        fi
    done < <(jq -c '.unused[]' <<< "$plan")
    if [[ "$MODE" != dry-run ]]; then
        write_image_state "$state"
    fi
    image_log "DONE mode=$MODE removed=$removed aliases_untagged=$ALIAS_UNTAGGED rechecked_keep=$kept failures=$failures"
    ((failures == 0))
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    trap cleanup_image_temp EXIT
    images_main "$@"
fi
