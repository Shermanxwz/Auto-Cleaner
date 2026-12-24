#!/usr/bin/env bash
# Docker's prune "until" measures creation time, not time since stop.
set -Eeuo pipefail
RETENTION_HOURS=168
DRY_RUN=0
DOCKER_SOCKET=unix:///var/run/docker.sock

container_log() {
    printf '%s [log-cleanup-containers] %s\n' "$(date --iso-8601=seconds)" "$*"
}
container_docker() {
    timeout --foreground --kill-after=5s 30s docker --host "$DOCKER_SOCKET" "$@"
}
container_eligible() {
    local row="$1" now="$2" finished
    jq -e '(.State.Status == "exited" or .State.Status == "dead") and
        (.State.Running == false) and
        (.Config.Labels["log-cleanup.keep"] // "false") != "true"' <<< "$row" >/dev/null || return 1
    finished="$(date -d "$(jq -r '.State.FinishedAt' <<< "$row")" +%s 2>/dev/null)" || return 1
    [[ "$finished" =~ ^[0-9]+$ ]] || return 1
    ((finished > 0 && now - finished >= RETENTION_HOURS * 3600))
}
containers_main() {
    local ids inventory row id current now stopped=0 removed=0 failures=0
    local -a list=()
    while (($#)); do
        case "$1" in
            --dry-run) DRY_RUN=1 ;;
            --retention-hours) [[ $# -ge 2 ]] || return 2; RETENTION_HOURS="$2"; shift ;;
            *) return 2 ;;
        esac
        shift
    done
    [[ "$RETENTION_HOURS" =~ ^[1-9][0-9]{0,7}$ ]] || return 2
    ((EUID == 0)) || return 2
    now="$(date +%s)"
    ids="$(container_docker container ls -aq --no-trunc)" || return 1
    if [[ -z "$ids" ]]; then
        container_log 'DONE eligible=0 removed=0 failures=0'
        return 0
    fi
    mapfile -t list <<< "$ids"
    inventory="$(container_docker container inspect "${list[@]}" | jq '[.[] | {
        Id, Name, State: {Status:.State.Status,Running:.State.Running,FinishedAt:.State.FinishedAt},
        Config: {Labels:{"log-cleanup.keep":(.Config.Labels["log-cleanup.keep"] // "false")}}
    }]')" || return 1
    while IFS= read -r row; do
        container_eligible "$row" "$now" || continue
        ((stopped += 1))
        id="$(jq -r '.Id' <<< "$row")"
        container_log "CANDIDATE id=$id name=$(jq -r '.Name' <<< "$row") stopped_at=$(jq -r '.State.FinishedAt' <<< "$row")"
        ((DRY_RUN == 0)) || continue
        current="$(container_docker container inspect "$id" | jq '.[0]')" || return 1
        if ! container_eligible "$current" "$now" ||
            [[ "$(jq -r '.State.FinishedAt' <<< "$current")" != "$(jq -r '.State.FinishedAt' <<< "$row")" ]]; then
            container_log "SKIP state_changed=$id"
            continue
        fi
        # Neither --force nor --volumes: restart races and attached data stay safe.
        if container_docker container rm -- "$id"; then
            ((removed += 1))
        else
            ((failures += 1))
            container_log "ERROR container removal failed without force: $id" >&2
        fi
    done < <(jq -c '.[]' <<< "$inventory")
    container_log "DONE dry_run=$DRY_RUN eligible=$stopped removed=$removed failures=$failures"
    ((failures == 0))
}
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    containers_main "$@"
fi
