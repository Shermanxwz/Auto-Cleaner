#!/usr/bin/env bash
# Shared, side-effect-free checks for log-cleanup.sh. Sourced, never executed.

# Exact paths that are never acceptable as a cleanup root, and trees that a
# rule may neither sit inside of nor contain.
CLEAN_FORBIDDEN_EXACT=(/ /bin /boot /dev /etc /home /lib /lib32 /lib64 /media /mnt
    /opt /proc /root /run /sbin /snap /srv /sys /tmp /usr /usr/local /var /var/cache
    /var/lib /var/log /var/tmp)
CLEAN_FORBIDDEN_TREES=(/boot /dev /etc /proc /run /sys /usr/bin /usr/lib /usr/sbin
    /var/lib/docker /var/lib/containerd /var/lib/dpkg /var/lib/apt /var/lib/log-cleanup)

secure_root_file() {
    # Root-owned regular file, not a symlink, not group/world writable.
    [[ ! -L "$1" && -f "$1" && "$(stat -c %u "$1")" == 0 ]] &&
        (( (8#$(stat -c %a "$1") & 8#022) == 0 ))
}

path_is_within() {
    # path_is_within CHILD PARENT: CHILD equals PARENT or lies below it.
    [[ "$1" == "$2" || "$1" == "$2"/* ]]
}

clean_path_normalized() {
    local path="$1"
    [[ "$path" == /* && "$path" != */ && "$path" != *//* ]] || return 1
    [[ "/$path/" != */./* && "/$path/" != */../* ]] || return 1
    [[ "$path" =~ ^[A-Za-z0-9._/@+-]+$ ]]
}

# Check topology BEFORE the first stat. GNU find -xdev cannot detect a bind
# mount on the same filesystem, or a target rooted inside a remote mount.
# The optional second argument is a mountinfo fixture for tests.
cleanup_local_tree() {
    local target="$1" table="${2:-/proc/self/mountinfo}" part current=""
    local -a parts=()
    clean_path_normalized "$target" && [[ "$target" == /*/* ]] || return 1
    case "${target,,}" in /mnt/*|/media/*|*/clouddrive*) return 1 ;; esac
    # shellcheck disable=SC2016 # Field references belong to awk.
    timeout 5s awk -v dir="$target" '
        NR > 65536 { bad=1; exit }
        {
            if ($5 !~ /^\// || !index($0," - ")) { bad=1; exit }
            split($0, fields, " - ")
            split(fields[2], tail, " ")
            p=$5
            if (p == dir || index(p,dir"/") == 1) bad=1
            if (p == "/" || index(dir,p"/") == 1) {
                if (++seen[p] != 1 || $4 != "/" ||
                    tail[1] !~ /^(ext2|ext3|ext4|xfs|btrfs|tmpfs|zfs|overlay|f2fs)$/) bad=1
                if (p != "/" && p !~ /^\/(home|opt|root|tmp|usr|var|var\/tmp|var\/log|var\/cache)$/) bad=1
                if (++devices[$3] != 1) bad=1
            }
        }
        END { exit(bad || seen["/"] != 1) }
    ' "$table" || return 1
    IFS=/ read -r -a parts <<< "$target"
    for part in "${parts[@]}"; do
        [[ -n "$part" ]] || continue
        current="$current/$part"
        [[ ! -L "$current" ]] || return 1
    done
}

# validate_clean_rule RULE [PROTECTED_TREE...]
# RULE: name|absolute-path|days|name-glob|require-atime(0/1)|prune-empty-dirs(0/1)|excludes
# excludes is a comma-separated list of direct child names kept out of the sweep.
validate_clean_rule() {
    local rule="$1" name path days pattern atime prune excludes extra item tree
    shift
    IFS='|' read -r name path days pattern atime prune excludes extra <<< "$rule"
    [[ -z "${extra:-}" ]] || return 1
    [[ "$name" =~ ^[a-z0-9][a-z0-9-]{0,63}$ ]] || return 1
    clean_path_normalized "$path" || return 1
    [[ "$days" =~ ^[1-9][0-9]{0,3}$ ]] || return 1
    [[ -n "$pattern" && "$pattern" != */* && "$pattern" =~ ^[A-Za-z0-9._*?-]+$ ]] || return 1
    [[ "$atime" =~ ^[01]$ && "$prune" =~ ^[01]$ ]] || return 1
    if [[ -n "$excludes" ]]; then
        local -a names=()
        IFS=',' read -r -a names <<< "$excludes"
        for item in "${names[@]}"; do
            [[ "$item" =~ ^[A-Za-z0-9._-]+$ && "$item" != . && "$item" != .. ]] || return 1
        done
    fi
    # At least two components (for example /var/cache).
    [[ "$path" == /*/* ]] || return 1
    for item in "${CLEAN_FORBIDDEN_EXACT[@]}"; do
        [[ "$path" != "$item" ]] || return 1
    done
    for tree in "${CLEAN_FORBIDDEN_TREES[@]}" "$@"; do
        [[ -n "$tree" ]] || continue
        # Neither inside a protected tree nor an ancestor of one.
        if path_is_within "$path" "$tree" || path_is_within "$tree" "$path"; then
            return 1
        fi
    done
}

clock_synchronized() {
    # 0 = synchronized, 1 = not synchronized, 2 = cannot be determined.
    local value
    command -v timedatectl >/dev/null 2>&1 || return 2
    value="$(timeout 10s timedatectl show -p NTPSynchronized --value 2>/dev/null)" || return 2
    case "$value" in
        yes) return 0 ;;
        no) return 1 ;;
        *) return 2 ;;
    esac
}

# wait_for_clock_sync MAX_SECONDS POLL_SECONDS
# Age-based deletion must not run on a clock that is still being corrected
# (for example a VM whose RTC holds local time and boots hours ahead).
wait_for_clock_sync() {
    local max="$1" poll="$2" waited=0 rc
    while :; do
        if clock_synchronized; then rc=0; else rc=$?; fi
        case "$rc" in
            0) return 0 ;;
            2) return 2 ;;
        esac
        ((waited < max)) || return 1
        sleep "$poll"
        waited=$((waited + poll))
    done
}
