#!/usr/bin/env bash
# log-cleanup.sh v4 - conservative, auditable host/development cleanup
#
# Retention policy (defaults; see /etc/log-cleanup/log-cleanup.conf):
#   * journald: 30 days
#   * allowlisted cache/temp/log directories (CLEAN_RULES): 30 / 7 / 30 days
#   * temporary files: managed by systemd-tmpfiles
#   * Docker stopped containers / unused networks: 7 days, keep-label respected
#   * Docker images: observed without container references for 30 days
#   * Buildx cache: idle 14 days; 2GB budget only evicts cache idle 48 hours
#
# Deliberately protected:
#   * All Docker volumes and running containers
#   * Resources labelled log-cleanup.keep=true; image refs in keep-images file
#   * PROTECTED_TREES (backups, credentials, workspaces) and all source trees
#   * /var/log security/audit files (logrotate owns their rotation)
#   * Playwright runtimes; UV caches are managed only by uv's native cleaner
#
# No age-based deletion runs until the system clock reports synchronized.
# Stopped container writable layers are eligible after 7 days.
# Run with --dry-run for inventory and planned commands, without cleanup.

set -Eeuo pipefail

export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/sbin:/usr/local/bin
umask 027

SCRIPT_NAME="log-cleanup"
SCRIPT_VERSION=4
LIBEXEC_DIR="${LOG_CLEANUP_LIBEXEC:-/usr/local/libexec/log-cleanup}"
# LOG_CLEANUP_CONFIG exists for fixture tests and staged rollouts.
readonly CLEANER_ROOT_HOME=/root
CONFIG_FILE="${LOG_CLEANUP_CONFIG:-/etc/log-cleanup/log-cleanup.conf}"
STATE_DIR=/var/lib/log-cleanup
COMMON_HELPER="$LIBEXEC_DIR/common.sh"
IMAGE_HELPER="$LIBEXEC_DIR/images.sh"
CONTAINER_HELPER="$LIBEXEC_DIR/containers.sh"
CACHE_HELPER="$LIBEXEC_DIR/cache-budget.sh"
HOST_HELPER_DIR="$LIBEXEC_DIR/host.d"
DOCKER_SOCKET=unix:///var/run/docker.sock
STEP_TIMEOUT="15m"

if [[ -L "$COMMON_HELPER" || ! -f "$COMMON_HELPER" || "$(stat -c %u "$COMMON_HELPER" 2>/dev/null)" != 0 ]] ||
    (( (8#$(stat -c %a "$COMMON_HELPER") & 8#022) != 0 )); then
    printf 'Missing or unsafe cleanup helper: %s\n' "$COMMON_HELPER" >&2
    exit 2
fi
# shellcheck source=../libexec/common.sh
source "$COMMON_HELPER"

# Site configuration is plain bash, sourced as root: it must be root-owned and
# not writable by anyone else. Use `: "${VAR:=value}"` there so that one-off
# environment overrides still win.
if [[ -e "$CONFIG_FILE" || -L "$CONFIG_FILE" ]]; then
    if ! secure_root_file "$CONFIG_FILE"; then
        printf 'Unsafe configuration file: %s\n' "$CONFIG_FILE" >&2
        exit 2
    fi
    # shellcheck source=/dev/null
    source "$CONFIG_FILE"
fi

LOCK_FILE="$STATE_DIR/run.lock"
JOURNAL_RETENTION="${JOURNAL_RETENTION:-30d}"
APP_LOG_RETENTION_DAYS="${APP_LOG_RETENTION_DAYS:-30}"
ROOT_CACHE_RETENTION_DAYS="${ROOT_CACHE_RETENTION_DAYS:-30}"
ROOT_TEMP_RETENTION_DAYS="${ROOT_TEMP_RETENTION_DAYS:-7}"
DOCKER_PRUNE_AGE="${DOCKER_PRUNE_AGE:-168h}"
DOCKER_IMAGE_RETENTION_DAYS="${DOCKER_IMAGE_RETENTION_DAYS:-30}"
DOCKER_CACHE_AGE="${DOCKER_CACHE_AGE:-336h}"
DOCKER_CACHE_BUDGET_AGE="${DOCKER_CACHE_BUDGET_AGE:-48h}"
DOCKER_CACHE_MAX_USED_SPACE="${DOCKER_CACHE_MAX_USED_SPACE:-2GB}"
DOCKER_LOG_WARN_BYTES=$((200 * 1024 * 1024))
CLOCK_SYNC_WAIT_SECONDS="${CLOCK_SYNC_WAIT_SECONDS:-900}"
CLOCK_SYNC_REQUIRED="${CLOCK_SYNC_REQUIRED:-1}"
ENABLE_JOURNAL_VACUUM="${ENABLE_JOURNAL_VACUUM:-1}"
ENABLE_TMPFILES_CLEAN="${ENABLE_TMPFILES_CLEAN:-1}"
ENABLE_PACKAGE_CACHE_CLEAN="${ENABLE_PACKAGE_CACHE_CLEAN:-1}"
ENABLE_NPM_CACHE_CLEAN="${ENABLE_NPM_CACHE_CLEAN:-1}"
ENABLE_PNPM_STORE_PRUNE="${ENABLE_PNPM_STORE_PRUNE:-1}"
ENABLE_ORPHAN_PYCACHE_CLEAN="${ENABLE_ORPHAN_PYCACHE_CLEAN:-1}"
ENABLE_DOCKER_CLEAN="${ENABLE_DOCKER_CLEAN:-1}"
NPM_CACHE_DIR="${NPM_CACHE_DIR:-$CLEANER_ROOT_HOME/.npm}"
PNPM_STORE_DIR="${PNPM_STORE_DIR:-$CLEANER_ROOT_HOME/.local/share/pnpm/store}"
UV_CACHE_DIR_PATH="${UV_CACHE_DIR_PATH:-$CLEANER_ROOT_HOME/.cache/uv}"
if ! declare -p PROTECTED_TREES >/dev/null 2>&1; then
    PROTECTED_TREES=()
fi
if ! declare -p ORPHAN_PYCACHE_ROOTS >/dev/null 2>&1; then
    ORPHAN_PYCACHE_ROOTS=(/usr/local/bin /usr/local/sbin /usr/local/lib /usr/local/libexec)
fi
DRY_RUN=0
DOCKER_ONLY=0
PRINT_POLICY=0
STEPS=0
FAILURES=0
LAST_STEP_OK=0
DELETED_FILE_BYTES=0
START_EPOCH="$(date +%s)"
# Elapsed time uses the monotonic uptime clock: wall time may be corrected mid-run.
START_UPTIME="$(cut -d. -f1 /proc/uptime)"
START_AVAILABLE_BYTES=0
CLOCK_STATE=unchecked

usage() {
    cat <<'EOF'
Usage: log-cleanup.sh [--dry-run] [--docker-only] [--print-policy-json]

The default mode performs conservative cleanup. --dry-run reports the planned
commands but does not delete files, vacuum journals, clean package caches, or
prune Docker resources or advance image retention timestamps.
--docker-only restricts the run to local Docker inventory/cleanup.
--print-policy-json validates and prints the effective policy without running
cleanup, creating state files, or advancing retention observations.

Defaults: logs/general caches 30 days, temporary files 7 days, images 30 days
since first observed unused, build cache 14 idle days. Cache above 2GB may also
be reclaimed if idle at least 48 hours. No volumes are pruned.
EOF
}

while (($# > 0)); do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            ;;
        --docker-only)
            DOCKER_ONLY=1
            ;;
        --print-policy-json)
            PRINT_POLICY=1
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            printf 'Unknown option: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

if ((EUID != 0)); then
    printf '%s must run as root\n' "$SCRIPT_NAME" >&2
    exit 2
fi

for setting in APP_LOG_RETENTION_DAYS ROOT_CACHE_RETENTION_DAYS ROOT_TEMP_RETENTION_DAYS DOCKER_IMAGE_RETENTION_DAYS; do
    if [[ ! "${!setting}" =~ ^[1-9][0-9]{0,3}$ ]]; then
        printf 'Invalid positive-day setting: %s\n' "$setting" >&2
        exit 2
    fi
done
for setting in DOCKER_PRUNE_AGE DOCKER_CACHE_AGE DOCKER_CACHE_BUDGET_AGE; do
    if [[ ! "${!setting}" =~ ^[1-9][0-9]{0,7}h$ ]]; then
        printf 'Invalid duration (use hours, e.g. 336h): %s\n' "$setting" >&2
        exit 2
    fi
done
if [[ ! "$JOURNAL_RETENTION" =~ ^[1-9][0-9]{0,3}[dh]$ ||
      ! "$DOCKER_CACHE_MAX_USED_SPACE" =~ ^[1-9][0-9]{0,5}(MB|GB)$ ]]; then
    printf 'Invalid journal retention or Docker cache budget\n' >&2
    exit 2
fi
if [[ ! "$CLOCK_SYNC_WAIT_SECONDS" =~ ^[0-9]{1,5}$ ]]; then
    printf 'Invalid CLOCK_SYNC_WAIT_SECONDS\n' >&2
    exit 2
fi
for setting in CLOCK_SYNC_REQUIRED ENABLE_JOURNAL_VACUUM ENABLE_TMPFILES_CLEAN \
    ENABLE_PACKAGE_CACHE_CLEAN ENABLE_NPM_CACHE_CLEAN ENABLE_PNPM_STORE_PRUNE \
    ENABLE_ORPHAN_PYCACHE_CLEAN ENABLE_DOCKER_CLEAN; do
    if [[ ! "${!setting}" =~ ^[01]$ ]]; then
        printf 'Invalid on/off setting (use 0 or 1): %s\n' "$setting" >&2
        exit 2
    fi
done
if [[ "$STATE_DIR" != /* ]] || ! clean_path_normalized "$STATE_DIR"; then
    printf 'Invalid STATE_DIR\n' >&2
    exit 2
fi
for setting in NPM_CACHE_DIR PNPM_STORE_DIR UV_CACHE_DIR_PATH; do
    if ! clean_path_normalized "${!setting}"; then
        printf 'Invalid path setting: %s\n' "$setting" >&2
        exit 2
    fi
done

# Direct filesystem deletion is limited to these rules. Format:
#   name|absolute-path|days|name-glob|require-atime(0/1)|prune-empty-dirs(0/1)|excluded-children
# A site configuration may replace the whole list by defining CLEAN_RULES.
if ! declare -p CLEAN_RULES >/dev/null 2>&1; then
    CLEAN_RULES=(
        "root-cache-retention|$CLEANER_ROOT_HOME/.cache|$ROOT_CACHE_RETENTION_DAYS|*|1|1|uv,ms-playwright"
        "npm-log-retention|$CLEANER_ROOT_HOME/.npm/_logs|$APP_LOG_RETENTION_DAYS|*.log|0|0|"
        "ruff-cache-retention|$CLEANER_ROOT_HOME/.ruff_cache|$ROOT_CACHE_RETENTION_DAYS|*|1|1|"
        "usr-local-bin-old-retention|/usr/local/bin|$ROOT_TEMP_RETENTION_DAYS|*.old|0|0|"
    )
fi
for setting in "${PROTECTED_TREES[@]}"; do
    if ! clean_path_normalized "$setting"; then
        printf 'Invalid protected tree: %s\n' "$setting" >&2
        exit 2
    fi
done
for setting in "${ORPHAN_PYCACHE_ROOTS[@]}"; do
    if ! clean_path_normalized "$setting"; then
        printf 'Invalid orphan pycache root: %s\n' "$setting" >&2
        exit 2
    fi
done
declare -A CLEAN_RULE_NAMES=()
for rule in "${CLEAN_RULES[@]}"; do
    if ! validate_clean_rule "$rule" "${PROTECTED_TREES[@]}" "$STATE_DIR"; then
        printf 'Invalid or unsafe CLEAN_RULES entry: %s\n' "$rule" >&2
        exit 2
    fi
    rule_name="${rule%%|*}"
    if [[ -n "${CLEAN_RULE_NAMES[$rule_name]:-}" ]]; then
        printf 'Duplicate CLEAN_RULES name: %s\n' "$rule_name" >&2
        exit 2
    fi
    CLEAN_RULE_NAMES[$rule_name]=1
done
for required in timeout flock jq stat find awk; do
    command -v "$required" >/dev/null 2>&1 || {
        printf 'Missing required command: %s\n' "$required" >&2
        exit 2
    }
done
if [[ -L "$STATE_DIR" ]] || { [[ -e "$STATE_DIR" ]] &&
    { [[ ! -d "$STATE_DIR" || "$(stat -c %u "$STATE_DIR")" != 0 ]] ||
        (( (8#$(stat -c %a "$STATE_DIR") & 8#077) != 0 )); }; }; then
    printf 'Unsafe cleanup state directory\n' >&2
    exit 2
fi
for helper in "$IMAGE_HELPER" "$CONTAINER_HELPER" "$CACHE_HELPER"; do
    if [[ -L "$helper" || ! -f "$helper" || "$(stat -c %u "$helper")" != 0 ]] ||
        (( (8#$(stat -c %a "$helper") & 8#022) != 0 )); then
        printf 'Missing or unsafe cleanup helper: %s\n' "$helper" >&2
        exit 2
    fi
done
# Optional host-specific plugins: every host.d/*.sh is run with --dry-run in
# preview mode and without arguments otherwise. Each one gates itself.
HOST_HELPERS=()
if [[ -e "$HOST_HELPER_DIR" || -L "$HOST_HELPER_DIR" ]]; then
    if [[ -L "$HOST_HELPER_DIR" || ! -d "$HOST_HELPER_DIR" || "$(stat -c %u "$HOST_HELPER_DIR")" != 0 ]] ||
        (( (8#$(stat -c %a "$HOST_HELPER_DIR") & 8#022) != 0 )); then
        printf 'Unsafe host helper directory\n' >&2
        exit 2
    fi
    for helper in "$HOST_HELPER_DIR"/*.sh; do
        [[ -e "$helper" || -L "$helper" ]] || continue
        if ! secure_root_file "$helper"; then
            printf 'Unsafe host cleanup helper: %s\n' "$helper" >&2
            exit 2
        fi
        HOST_HELPERS+=("$helper")
    done
fi
if ((PRINT_POLICY)); then
    jq -n --arg state "$STATE_DIR" --argjson package "$ENABLE_PACKAGE_CACHE_CLEAN" \
        --argjson npm_cache "$ENABLE_NPM_CACHE_CLEAN" --arg npm_cache_dir "$NPM_CACHE_DIR" \
        --arg npm_binary "$(command -v npm || :)" \
        --argjson pnpm_store "$ENABLE_PNPM_STORE_PRUNE" --arg pnpm_store_dir "$PNPM_STORE_DIR" \
        --arg pnpm_binary "$(command -v pnpm || :)" \
        --argjson docker "$ENABLE_DOCKER_CLEAN" --arg age "$DOCKER_CACHE_AGE" \
        --arg budget_age "$DOCKER_CACHE_BUDGET_AGE" --arg budget "$DOCKER_CACHE_MAX_USED_SPACE" \
        --argjson image_days "$DOCKER_IMAGE_RETENTION_DAYS" \
        --argjson journal "$ENABLE_JOURNAL_VACUUM" --argjson tmpfiles "$ENABLE_TMPFILES_CLEAN" \
        --argjson plugins "${#HOST_HELPERS[@]}" --args \
        '{schema:1,state_dir:$state,clean_rules:$ARGS.positional,package_cache:$package,
          npm_cache:$npm_cache,npm_cache_dir:$npm_cache_dir,npm_binary:$npm_binary,
          pnpm_store:$pnpm_store,pnpm_store_dir:$pnpm_store_dir,pnpm_binary:$pnpm_binary,
          docker:$docker,cache_age:$age,cache_budget_age:$budget_age,cache_budget:$budget,
          image_days:$image_days,journal:$journal,tmpfiles:$tmpfiles,host_plugins:$plugins}' \
        "${CLEAN_RULES[@]}"
    exit 0
fi
install -d -m 700 "$STATE_DIR"
export LOG_CLEANUP_STATE_DIR="$STATE_DIR"
if [[ -L "$LOCK_FILE" ]] || { [[ -e "$LOCK_FILE" ]] &&
    { [[ "$(stat -c %u "$LOCK_FILE")" != 0 ]] ||
        (( (8#$(stat -c %a "$LOCK_FILE") & 8#022) != 0 )); }; }; then
    printf 'Unsafe cleanup lock\n' >&2
    exit 2
fi
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    printf '%s: another run is already in progress; exiting\n' "$SCRIPT_NAME"
    exit 0
fi

log() {
    printf '%s [%s] %s\n' "$(date --iso-8601=seconds)" "$SCRIPT_NAME" "$*"
}

warn() {
    log "WARN $*"
}

finish() {
    local rc=$?
    local elapsed=$(( $(cut -d. -f1 /proc/uptime) - START_UPTIME ))
    local disk_state
    local available delta status status_file

    disk_state="$(df -hP / | tail -1 || true)"
    available="$(df -PB1 / | awk 'NR == 2 {print $4}' || true)"
    available="${available:-0}"
    delta=$((available - START_AVAILABLE_BYTES))
    trap - EXIT
    if (( $(date +%s) < START_EPOCH )); then
        warn "clock_moved_backwards_during_run started_at=$START_EPOCH"
        ((FAILURES += 1))
    fi

    if ((rc == 0 && FAILURES == 0)); then
        status=ok
    else
        status=degraded
        if ((rc == 0)); then
            rc=1
        fi
    fi
    if ((DRY_RUN == 0)); then
        status_file=
        if status_file="$(mktemp "$STATE_DIR/.last-run.XXXXXX")" &&
            jq -n --arg status "$status" --argjson version "$SCRIPT_VERSION" \
            --argjson started "$START_EPOCH" --argjson finished "$(date +%s)" \
            --argjson failures "$FAILURES" --argjson available "$available" \
            --argjson delta "$delta" --argjson deleted_bytes "$DELETED_FILE_BYTES" \
            --argjson elapsed "$elapsed" --arg clock "$CLOCK_STATE" \
            '{version:$version,status:$status,started_at:$started,finished_at:$finished,
                elapsed_seconds:$elapsed,clock:$clock,failures:$failures,
                available_bytes:$available,available_change_bytes:$delta,
                deleted_file_bytes:$deleted_bytes}' > "$status_file" &&
            chmod 600 "$status_file" && mv -T -- "$status_file" "$STATE_DIR/last-run.json"; then
            :
        else
            [[ -z "$status_file" || ! -f "$status_file" ]] || rm -- "$status_file"
            warn "could_not_write_last_run_status"
            status=degraded
            ((FAILURES += 1))
            rc=1
        fi
    fi
    log "DONE status=$status mode=$([[ $DRY_RUN -eq 1 ]] && echo dry-run || echo apply) steps=$STEPS failures=$FAILURES exit=$rc elapsed=${elapsed}s"
    log "DISK $disk_state available_change_bytes=$delta deleted_file_bytes=$DELETED_FILE_BYTES (available_change_bytes includes concurrent host activity)"
    exit "$rc"
}

trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

run_step() {
    local name="$1"
    shift
    local started
    local rc
    local display
    local read_only=0
    LAST_STEP_OK=0

    if [[ "${1:-}" == --read-only ]]; then
        read_only=1
        shift
    fi

    ((STEPS += 1))
    printf -v display '%q ' "$@"

    if ((DRY_RUN == 1 && read_only == 0)); then
        log "DRY-RUN step=$name command=$display"
        return 0
    fi

    log "BEGIN step=$name"
    started="$SECONDS"
    if timeout --foreground --kill-after=15s "$STEP_TIMEOUT" "$@"; then
        LAST_STEP_OK=1
        log "OK step=$name elapsed=$((SECONDS - started))s"
    else
        rc=$?
        ((FAILURES += 1))
        log "FAIL step=$name rc=$rc elapsed=$((SECONDS - started))s command=$display"
    fi
    return 0
}

require_cleanup_tree() {
    if ! cleanup_local_tree "$1"; then
        warn "unsafe_mount_or_symlink_or_non_directory_cleanup_path=$1"
        ((FAILURES += 1))
        return 1
    fi
}

allocated_tree_bytes() {
    local target="$1"
    [[ -d "$target" && ! -L "$target" ]] || { printf '0\n'; return 0; }
    timeout 2m find "$target" -xdev -maxdepth 32 -type f ! -name 'lock' ! -name '*.lock' -links 1 -printf '%b\n' 2>/dev/null |
        awk '{b += $1 * 512} END {printf "%.0f\n", b + 0}' || printf '0\n'
}

clean_files() {
    # Rules were validated before locking; CLEAN_RULES is the only authority
    # for direct filesystem deletion.
    local name root days pattern recent_access prune_empty excludes child raw_inv inventory rule_alloc
    local -a match=() excluded=()
    IFS='|' read -r name root days pattern recent_access prune_empty excludes <<< "$1"
    require_cleanup_tree "$root" || return 0
    [[ -e "$root" || -L "$root" ]] || return 0
    if [[ -L "$root" || ! -d "$root" || "$(realpath -e -- "$root")" != "$root" ]]; then
        warn "symlink_or_non_directory_cleanup_path=$root"
        ((FAILURES += 1))
        return 0
    fi
    if [[ -n "$excludes" ]]; then
        IFS=',' read -r -a excluded <<< "$excludes"
    fi
    match=(-type f -name "$pattern" ! -name '*.lock' ! -name 'LOCK' ! -name 'lock' ! -name '.keep' ! -name '.log-cleanup.keep' -links 1 -mmin "+$((days * 1440))")
    if ((recent_access == 1)); then
        match+=(-amin "+$((days * 1440))")
    fi
    # find -delete implies -depth: use exclusions rather than incompatible -prune.
    for child in "${excluded[@]}"; do
        match+=(! -path "$root/$child/*")
    done
    if raw_inv="$(timeout 2m find "$root" -xdev -maxdepth 32 "${match[@]}" -printf '%s %b\n' |
        awk '{n++;bytes+=$1;alloc+=$2*512} END {printf "files=%d logical_bytes=%.0f\t%.0f",n,bytes,alloc+0}')"; then
        inventory="${raw_inv%%$'\t'*}"
        rule_alloc="${raw_inv#*$'\t'}"
        log "CANDIDATES step=$name path=$root $inventory retention_days=$days"
    else
        warn "inventory_failed path=$root"
        ((FAILURES += 1))
        return 0
    fi
    require_cleanup_tree "$root" || return 0
    run_step "$name" find "$root" -xdev -maxdepth 32 "${match[@]}" -delete
    if ((DRY_RUN == 0 && LAST_STEP_OK == 1)); then
        DELETED_FILE_BYTES=$((DELETED_FILE_BYTES + rule_alloc))
    fi
    # Empty cache/temp directories only. Log directory layout belongs to apps.
    ((prune_empty == 1)) || return 0
    match=(-mindepth 1 -depth -type d -empty -mmin "+$((days * 1440))")
    for child in "${excluded[@]}"; do
        match+=(! -path "$root/$child" ! -path "$root/$child/*")
    done
    require_cleanup_tree "$root" || return 0
    run_step "$name-empty-dirs" find "$root" -xdev -maxdepth 32 "${match[@]}" -delete
}

clean_orphan_pycache() {
    local pyroot pyc base stem parent blocks count bytes
    local -a orphans=()
    for pyroot in "${ORPHAN_PYCACHE_ROOTS[@]}"; do
        require_cleanup_tree "$pyroot" || continue
        [[ -e "$pyroot" || -L "$pyroot" ]] || continue
        if [[ -L "$pyroot" || ! -d "$pyroot" || "$(realpath -e -- "$pyroot")" != "$pyroot" ]]; then
            warn "symlink_or_non_directory_pycache_root=$pyroot"
            ((FAILURES += 1))
            continue
        fi
        orphans=()
        count=0
        bytes=0
        while IFS= read -r -d '' pyc; do
            base="${pyc##*/}"
            if [[ "$base" == *.cpython-*.pyc ]]; then
                stem="${base%%.cpython-*}"
            elif [[ "$base" == *cpython-*.pyc ]]; then
                stem="${base%cpython-*}"
            else
                continue
            fi
            [[ -n "$stem" && "$stem" != "$base" ]] || continue
            parent="${pyc%/*}"
            parent="${parent%/*}"
            if [[ ! -e "$parent/$stem.py" && ! -L "$parent/$stem.py" && ! -e "$parent/$stem.pyw" && ! -L "$parent/$stem.pyw" && ! -e "$parent/$stem" && ! -L "$parent/$stem" ]]; then
                blocks="$(stat -c '%b' "$pyc" 2>/dev/null || printf '0')"
                orphans+=("$pyc")
                count=$((count + 1))
                bytes=$((bytes + blocks * 512))
            fi
        done < <(timeout 2m find "$pyroot" -xdev -maxdepth 32 -type f -path '*/__pycache__/*cpython-*.pyc' -uid 0 -links 1 -print0 2>/dev/null || true)
        require_cleanup_tree "$pyroot" || continue
        log "CANDIDATES step=orphan-pycache path=$pyroot files=$count allocated_bytes=$bytes"
        if ((count > 0)); then
            if ((DRY_RUN == 1)); then
                log "DRY-RUN step=orphan-pycache path=$pyroot would_delete=$count"
                continue
            fi
            run_step "orphan-pycache-$(basename "$pyroot")" rm -f -- "${orphans[@]}"
            if ((LAST_STEP_OK == 1)); then
                DELETED_FILE_BYTES=$((DELETED_FILE_BYTES + bytes))
            fi
        fi
        if ((DRY_RUN == 0)) && [[ -n "$(timeout 30s find "$pyroot" -xdev -maxdepth 32 -type d -name '__pycache__' -uid 0 -empty -print -quit 2>/dev/null || true)" ]]; then
            run_step "orphan-pycache-empty-dirs-$(basename "$pyroot")" find "$pyroot" -xdev -maxdepth 32 -depth -type d -name '__pycache__' -uid 0 -empty -delete
        fi
    done
}

audit_docker_logging() {
    local id
    local name
    local config
    local log_path
    local size
    local driver

    while IFS= read -r id; do
        [[ -n "$id" ]] || continue
        name="$(timeout 20s docker --host "$DOCKER_SOCKET" inspect --format '{{.Name}}' "$id" 2>/dev/null | sed 's#^/##' || true)"
        driver="$(timeout 20s docker --host "$DOCKER_SOCKET" inspect --format '{{.HostConfig.LogConfig.Type}}' "$id" 2>/dev/null || true)"
        case "$driver" in
            json-file|local)
                config="$(timeout 20s docker --host "$DOCKER_SOCKET" inspect --format '{{json .HostConfig.LogConfig.Config}}' "$id" 2>/dev/null || true)"
                log_path="$(timeout 20s docker --host "$DOCKER_SOCKET" inspect --format '{{.LogPath}}' "$id" 2>/dev/null || true)"
                if [[ "$driver" == json-file && ( "$config" != *'"max-size"'* || "$config" != *'"max-file"'* ) ]]; then
                    warn "docker_log_rotation_missing container=$name config=${config:-unknown}"
                fi
                if [[ -f "$log_path" ]]; then
                    size="$(stat -c '%s' "$log_path" 2>/dev/null || printf '0')"
                    if ((size > DOCKER_LOG_WARN_BYTES)); then
                        warn "docker_log_large container=$name bytes=$size path=$log_path"
                    fi
                fi
                ;;
        esac
    done < <(timeout 20s docker --host "$DOCKER_SOCKET" ps -q 2>/dev/null || true)
}

START_AVAILABLE_BYTES="$(df -PB1 / | awk 'NR == 2 {print $4}')"
log "START version=$SCRIPT_VERSION mode=$([[ $DRY_RUN -eq 1 ]] && echo dry-run || echo apply) journal_retention=$JOURNAL_RETENTION docker_resource_age=$DOCKER_PRUNE_AGE image_unused_days=$DOCKER_IMAGE_RETENTION_DAYS cache_idle_age=$DOCKER_CACHE_AGE cache_budget=$DOCKER_CACHE_MAX_USED_SPACE budget_min_idle=$DOCKER_CACHE_BUDGET_AGE"

if ((DRY_RUN == 0 && CLOCK_SYNC_REQUIRED == 1)); then
    if wait_for_clock_sync "$CLOCK_SYNC_WAIT_SECONDS" 15; then
        CLOCK_STATE=synchronized
        log "OK clock synchronized"
    else
        clock_rc=$?
        if ((clock_rc == 2)); then
            CLOCK_STATE=unknown
            warn "clock_sync_state_unknown; all cleanup skipped"
        else
            CLOCK_STATE=unsynchronized
            # Retention ages would be computed from a wrong clock. Nothing is
            # deleted; the next scheduled run retries.
            warn "clock_not_synchronized_after=${CLOCK_SYNC_WAIT_SECONDS}s; all cleanup skipped"
        fi
        ((FAILURES += 1))
        exit 1
    fi
fi

if ((DOCKER_ONLY == 0)); then
if ((ENABLE_JOURNAL_VACUUM == 1)) && command -v journalctl >/dev/null 2>&1; then
    run_step "journal-vacuum" journalctl --vacuum-time="$JOURNAL_RETENTION"
fi

# /var/log is rotated daily by the system logrotate.timer. Do not duplicate
# that policy here or delete audit/security history by filename and mtime.
if systemctl is-active --quiet logrotate.timer 2>/dev/null; then
    log "OK logrotate.timer is active; system log rotation is delegated"
else
    warn "logrotate.timer is not active; inspect /var/log retention manually"
fi

if ((ENABLE_TMPFILES_CLEAN == 1)) && command -v systemd-tmpfiles >/dev/null 2>&1; then
    run_step "systemd-tmpfiles-clean" systemd-tmpfiles --clean
fi

# Root-level cleanup is deliberately allowlisted. Never scan /root broadly:
# it contains credentials, certificates, Codex databases/WAL files, sessions,
# plugin state, UV environments, CloudDrive bindings, and user work products.
for rule in "${CLEAN_RULES[@]}"; do
    clean_files "$rule"
done

if ((ENABLE_ORPHAN_PYCACHE_CLEAN == 1)); then
    clean_orphan_pycache
fi

if command -v uv >/dev/null 2>&1 && require_cleanup_tree "$UV_CACHE_DIR_PATH" && [[ -d "$UV_CACHE_DIR_PATH" && ! -L "$UV_CACHE_DIR_PATH" ]]; then
    if ps -eo comm= | awk '/^uv( |$)/ {busy=1} END {exit !busy}'; then
        log "SKIP uv-ci-cache-prune reason=uv_process_running"
    else
        uv_before=0
        if ((DRY_RUN == 0)); then uv_before="$(allocated_tree_bytes "$UV_CACHE_DIR_PATH")"; fi
        run_step "uv-ci-cache-prune" uv --no-config --offline cache prune --ci --cache-dir "$UV_CACHE_DIR_PATH"
        if ((DRY_RUN == 0 && LAST_STEP_OK == 1)); then
            uv_after="$(allocated_tree_bytes "$UV_CACHE_DIR_PATH")"
            if ((uv_before > uv_after)); then
                DELETED_FILE_BYTES=$((DELETED_FILE_BYTES + uv_before - uv_after))
            fi
        fi
    fi
fi

if ((ENABLE_PACKAGE_CACHE_CLEAN == 1)) && command -v apt-get >/dev/null 2>&1 && require_cleanup_tree /var/cache/apt/archives; then
    if command -v fuser >/dev/null 2>&1 && fuser /var/lib/dpkg/lock /var/lib/dpkg/lock-frontend /var/cache/apt/archives/lock /var/lib/apt/lists/lock >/dev/null 2>&1; then
        log "SKIP apt-cache-clean reason=package_manager_busy"
    else
        apt_before=0
        if ((DRY_RUN == 0)); then apt_before="$(allocated_tree_bytes /var/cache/apt/archives)"; fi
        run_step "apt-cache-clean" apt-get -o DPkg::Lock::Timeout=30 clean
        if ((DRY_RUN == 0 && LAST_STEP_OK == 1)); then
            apt_after="$(allocated_tree_bytes /var/cache/apt/archives)"
            if ((apt_before > apt_after)); then
                DELETED_FILE_BYTES=$((DELETED_FILE_BYTES + apt_before - apt_after))
            fi
        fi
    fi
fi

if ((ENABLE_PACKAGE_CACHE_CLEAN == 1)) && command -v dnf >/dev/null 2>&1 && require_cleanup_tree /var/cache/dnf; then
    # Keep repository indexes, which metadata refresh otherwise downloads again.
    if ps -eo comm= | awk '/^(dnf|dnf5|yum|rpm)( |$)/ {busy=1} END {exit !busy}'; then
        log "SKIP dnf-cache-clean reason=package_manager_busy"
    else
        dnf_before=0
        if ((DRY_RUN == 0)); then dnf_before="$(allocated_tree_bytes /var/cache/dnf)"; fi
        run_step "dnf-cache-clean" dnf clean packages
        if ((DRY_RUN == 0 && LAST_STEP_OK == 1)); then
            dnf_after="$(allocated_tree_bytes /var/cache/dnf)"
            if ((dnf_before > dnf_after)); then
                DELETED_FILE_BYTES=$((DELETED_FILE_BYTES + dnf_before - dnf_after))
            fi
        fi
    fi
fi

if ((ENABLE_NPM_CACHE_CLEAN == 1)) && command -v npm >/dev/null 2>&1 &&
    require_cleanup_tree "$NPM_CACHE_DIR" && require_cleanup_tree "$NPM_CACHE_DIR/_cacache" &&
    [[ -d "$NPM_CACHE_DIR" && ! -L "$NPM_CACHE_DIR" ]]; then
    # Skip the regenerable npm cache if a package operation is already running.
    if ps -eo comm= | awk '/^(npm|npx)( |$)/ {busy=1} END {exit !busy}'; then
        log "SKIP npm-cache-clean reason=npm_or_npx_process_running"
    else
        npm_before=0
        if ((DRY_RUN == 0)); then npm_before="$(allocated_tree_bytes "$NPM_CACHE_DIR/_cacache")"; fi
        run_step "npm-cache-clean" npm cache clean --force --cache "$NPM_CACHE_DIR"
        if ((DRY_RUN == 0 && LAST_STEP_OK == 1)); then
            npm_after="$(allocated_tree_bytes "$NPM_CACHE_DIR/_cacache")"
            if ((npm_before > npm_after)); then
                DELETED_FILE_BYTES=$((DELETED_FILE_BYTES + npm_before - npm_after))
            fi
        fi
    fi
fi

if ((ENABLE_PNPM_STORE_PRUNE == 1)) && command -v pnpm >/dev/null 2>&1 &&
    require_cleanup_tree "$PNPM_STORE_DIR" && [[ -d "$PNPM_STORE_DIR" && ! -L "$PNPM_STORE_DIR" ]]; then
    if ps -eo comm= | awk '/^(pnpm|pnpx)( |$)/ {busy=1} END {exit !busy}'; then
        log "SKIP pnpm-store-prune reason=pnpm_process_running"
    else
        pnpm_before=0
        if ((DRY_RUN == 0)); then pnpm_before="$(allocated_tree_bytes "$PNPM_STORE_DIR")"; fi
        run_step "pnpm-store-prune" pnpm store prune --store-dir "$PNPM_STORE_DIR"
        if ((DRY_RUN == 0 && LAST_STEP_OK == 1)); then
            pnpm_after="$(allocated_tree_bytes "$PNPM_STORE_DIR")"
            if ((pnpm_before > pnpm_after)); then
                DELETED_FILE_BYTES=$((DELETED_FILE_BYTES + pnpm_before - pnpm_after))
            fi
        fi
    fi
fi
for helper in "${HOST_HELPERS[@]}"; do
    helper_name="$(basename "$helper" .sh)"
    if ((DRY_RUN)); then
        run_step "host-$helper_name-preview" --read-only bash "$helper" --dry-run
    else
        run_step "host-$helper_name" bash "$helper"
    fi
done
if ((DRY_RUN == 0)) && secure_root_file "$STATE_DIR/local-artifacts.json"; then
    artifacts_deleted="$(jq -r --argjson start "$START_EPOCH" \
        'if (.finished_at // 0) >= $start then (.deleted_bytes // 0 | floor) else 0 end' \
        "$STATE_DIR/local-artifacts.json" 2>/dev/null || printf '0')"
    if [[ "$artifacts_deleted" =~ ^[0-9]+$ ]] && ((artifacts_deleted > 0)); then
        DELETED_FILE_BYTES=$((DELETED_FILE_BYTES + artifacts_deleted))
    fi
fi
fi

if ((ENABLE_DOCKER_CLEAN == 1)) && command -v docker >/dev/null 2>&1; then
    if timeout 20s docker --host "$DOCKER_SOCKET" info >/dev/null 2>&1; then
        run_step "docker-space-before" --read-only docker --host "$DOCKER_SOCKET" system df
        # Separate operations make each retention rule explicit. No volume prune.
        if ((DRY_RUN == 1)); then
            run_step "docker-stopped-containers-preview" --read-only bash "$CONTAINER_HELPER" --dry-run --retention-hours "${DOCKER_PRUNE_AGE%h}"
        else
            run_step "docker-stopped-containers" bash "$CONTAINER_HELPER" --retention-hours "${DOCKER_PRUNE_AGE%h}"
        fi
        run_step "docker-unused-networks" docker --host "$DOCKER_SOCKET" network prune -f --filter "until=$DOCKER_PRUNE_AGE" --filter 'label!=log-cleanup.keep=true' --filter 'label!=io.autocleaner.ci.owner=auto-cleaner-v1'
        if ((DRY_RUN == 1)); then
            run_step "docker-images-preview" --read-only bash "$IMAGE_HELPER" --dry-run --retention-days "$DOCKER_IMAGE_RETENTION_DAYS"
        else
            run_step "docker-unused-images" bash "$IMAGE_HELPER" --retention-days "$DOCKER_IMAGE_RETENTION_DAYS"
        fi
        if docker --host "$DOCKER_SOCKET" buildx version >/dev/null 2>&1; then
            # Pin the local default builder, irrespective of a user's selection.
            # shellcheck disable=SC2016 # $1 expands in the inventory subshell.
            run_step "docker-cache-inventory" --read-only bash -o pipefail -c 'docker --host "$1" buildx du --builder default | tail -n 4' _ "$DOCKER_SOCKET"
            # BuildKit refuses to prune non-reclaimable/in-use records itself.
            # An explicit `inuse=false` filter can match nothing on this daemon.
            run_step "docker-cache-retention" docker --host "$DOCKER_SOCKET" buildx prune --builder default -a -f --filter "until=$DOCKER_CACHE_AGE"
            if ((DRY_RUN)); then
                run_step "docker-cache-budget-preview" --read-only bash "$CACHE_HELPER" --dry-run --min-idle "$DOCKER_CACHE_BUDGET_AGE" --max-used-space "$DOCKER_CACHE_MAX_USED_SPACE"
            else
                run_step "docker-cache-budget" bash "$CACHE_HELPER" --min-idle "$DOCKER_CACHE_BUDGET_AGE" --max-used-space "$DOCKER_CACHE_MAX_USED_SPACE"
            fi
        else
            run_step "docker-cache-retention-fallback" docker --host "$DOCKER_SOCKET" builder prune -a -f --filter "until=$DOCKER_CACHE_AGE"
            warn "Buildx unavailable; cache size budget could not be enforced"
        fi
        audit_docker_logging
        if ((DRY_RUN == 0)); then
            run_step "docker-space-after" --read-only docker --host "$DOCKER_SOCKET" system df
        fi
    else
        warn "docker is installed but unavailable; Docker cleanup skipped"
        ((FAILURES += 1))
    fi
fi

log "PROTECTED volumes, running containers, credentials, backup/source paths, Playwright runtimes and UV tool/Python installations"
