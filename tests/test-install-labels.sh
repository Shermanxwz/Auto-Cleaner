#!/usr/bin/env bash
# Exercise the installer's real helpers with fake SELinux tools. No host labels
# or policy are read or changed; every installed file lives under mktemp.
set -Eeuo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
installer="$here/../install.sh"
[[ -f "$installer" ]] || installer="$here/fixtures/install.sh"
# Runner /tmp is noexec; executable mocks belong on the regular fixture disk,
# matching test-main.sh and test-sampleapp-cache.sh, without changing mounts.
ROOT=$(mktemp -d /var/tmp/log-cleanup-install-test.XXXXXXXX)
trap 'rm -rf -- "$ROOT"' EXIT
mkdir -p "$ROOT/tools"
export CASE_ROOT="$ROOT"
BASH_BIN=$(command -v bash)
# Extract only function declarations, never the installer entrypoint. Redirect
# its kernel-presence fallback to a fixture so this also works on SELinux hosts.
awk '/^say\(\)/ {helpers=1} /^place 0755 / {exit} helpers {print}' "$installer" |
    sed "s@/sys/fs/selinux/enforce@$ROOT/selinux-enforce@g" > "$ROOT/helpers.sh"
for tool in cmp stat cp chmod dirname; do
    ln -s "$(command -v "$tool")" "$ROOT/tools/$tool"
done
printf 'fixture cleanup executable\n' > "$ROOT/source.sh"

cat > "$ROOT/tools/install" <<'MOCK'
#!/bin/bash
set -e
printf '%s\n' install >> "$CASE_ROOT/calls"
args=("$@")
cp -- "${args[-2]}" "${args[-1]}"
chmod 0755 "${args[-1]}"
MOCK
cat > "$ROOT/restorecon.mock" <<'MOCK'
#!/bin/bash
set -e
[[ "$#" == 2 && "$1" == -- && -f "$2" ]]
printf 'restorecon %s\n' "$2" >> "$CASE_ROOT/calls"
[[ "${MOCK_RESTORE_FAIL:-0}" == 0 ]] || exit 7
printf 'bin_t\n' > "$2.context"
MOCK
cat > "$ROOT/selinuxenabled.mock" <<'MOCK'
#!/bin/bash
exit "${MOCK_ENABLED_STATUS:-0}"
MOCK
cat > "$ROOT/getenforce.mock" <<'MOCK'
#!/bin/bash
printf '%s\n' "${MOCK_STATE:-Enforcing}"
exit "${MOCK_STATE_STATUS:-0}"
MOCK
chmod 0755 "$ROOT/tools/install" "$ROOT/"*.mock

PASSED=0
pass() { PASSED=$((PASSED + 1)); printf 'PASS %s\n' "$1"; }
fail() { cat "$ROOT/out" >&2; printf 'FAIL %s\n' "$1" >&2; exit 1; }
reset_case() {
    rm -f "$ROOT/tools/selinuxenabled" "$ROOT/tools/getenforce" "$ROOT/tools/restorecon" \
        "$ROOT/target.sh" "$ROOT/target.sh.context" "$ROOT/selinux-enforce"
    ln -s "$ROOT/selinuxenabled.mock" "$ROOT/tools/selinuxenabled"
    ln -s "$ROOT/restorecon.mock" "$ROOT/tools/restorecon"
    export MOCK_ENABLED_STATUS=0 MOCK_STATE=Enforcing MOCK_STATE_STATUS=0 MOCK_RESTORE_FAIL=0 MOCK_DRY=0
    : > "$ROOT/calls"
    : > "$ROOT/out"
}
unchanged_target() {
    cp "$ROOT/source.sh" "$ROOT/target.sh"
    chmod 0755 "$ROOT/target.sh"
    printf 'user_tmp_t\n' > "$ROOT/target.sh.context"
}
run_place() {
    # Variables belong to the isolated child shell, not this test runner.
    # shellcheck disable=SC2016
    PATH="$ROOT/tools" "$BASH_BIN" -e -u -o pipefail -c '
        source "$CASE_ROOT/helpers.sh"
        DRY=$MOCK_DRY
        backup() { printf "%s\n" backup >> "$CASE_ROOT/calls"; }
        place 0755 "$CASE_ROOT/source.sh" "$CASE_ROOT/target.sh"
        printf "%s\n" completed
    ' > "$ROOT/out" 2>&1
}
restored() { [[ "$(cat "$ROOT/target.sh.context")" == bin_t ]]; }

reset_case
run_place || fail 'fresh install exit'
[[ "$(cat "$ROOT/calls")" == "$(printf 'backup\ninstall\nrestorecon %s' "$ROOT/target.sh")" ]] || fail 'install before restore'
restored || fail 'fresh install label'
pass 'fresh executable gets the default SELinux label after installation'

reset_case
unchanged_target
run_place || fail 'unchanged reinstall exit'
[[ "$(cat "$ROOT/calls")" == "restorecon $ROOT/target.sh" ]] || fail 'unchanged file was copied'
restored || fail 'unchanged reinstall label'
pass 'identical content and 0755 mode still repair an incorrect label without copying'

reset_case
unchanged_target
printf 'old version\n' > "$ROOT/target.sh"
run_place || fail 'upgrade exit'
cmp -s "$ROOT/source.sh" "$ROOT/target.sh" || fail 'upgrade content'
restored || fail 'upgrade context'
pass 'replaced executable gets the default label'

reset_case
unchanged_target
export MOCK_ENABLED_STATUS=1
rm "$ROOT/tools/restorecon"
run_place || fail 'disabled SELinux requires restorecon'
[[ ! -s "$ROOT/calls" ]] || fail 'disabled SELinux invoked restorecon'
pass 'disabled SELinux does not require label tools'

reset_case
unchanged_target
rm "$ROOT/tools/restorecon"
if run_place; then fail 'missing restorecon accepted'; fi
grep -q 'restorecon is missing' "$ROOT/out" || fail 'missing tool diagnostic'
! grep -q completed "$ROOT/out" || fail 'continued after missing tool'
pass 'enabled SELinux without restorecon stops with an actionable error'

for state in Enforcing Permissive; do
    reset_case
    unchanged_target
    rm "$ROOT/tools/selinuxenabled"
    ln -s "$ROOT/getenforce.mock" "$ROOT/tools/getenforce"
    export MOCK_STATE="$state"
    run_place || fail "getenforce $state exit"
    restored || fail "getenforce $state context"
    pass "getenforce fallback restores labels in $state mode"
done

reset_case
unchanged_target
rm "$ROOT/tools/selinuxenabled" "$ROOT/tools/restorecon"
ln -s "$ROOT/getenforce.mock" "$ROOT/tools/getenforce"
export MOCK_STATE=Disabled
run_place || fail 'getenforce Disabled'
[[ ! -s "$ROOT/calls" ]] || fail 'getenforce Disabled invoked restorecon'
pass 'getenforce disabled fallback skips restorecon'

reset_case
unchanged_target
rm "$ROOT/tools/selinuxenabled" "$ROOT/tools/restorecon"
run_place || fail 'non-SELinux host install'
[[ ! -s "$ROOT/calls" ]] || fail 'non-SELinux host invoked restorecon'
pass 'host without SELinux or its tools installs normally'

reset_case
unchanged_target
rm "$ROOT/tools/selinuxenabled"
touch "$ROOT/selinux-enforce"
run_place || fail 'SELinux kernel fallback exit'
restored || fail 'SELinux kernel fallback context'
pass 'kernel SELinux presence restores labels when detection tools are absent'

reset_case
unchanged_target
rm "$ROOT/tools/selinuxenabled" "$ROOT/tools/restorecon"
touch "$ROOT/selinux-enforce"
if run_place; then fail 'kernel SELinux without restorecon accepted'; fi
grep -q 'restorecon is missing' "$ROOT/out" || fail 'kernel missing tool diagnostic'
pass 'kernel SELinux presence prevents silently skipping a missing restorecon'

for kind in fresh unchanged; do
    reset_case
    [[ "$kind" != unchanged ]] || unchanged_target
    export MOCK_RESTORE_FAIL=1
    if run_place; then fail "restorecon failure accepted ($kind)"; fi
    grep -q 'Could not restore the SELinux label' "$ROOT/out" || fail 'restore failure diagnostic'
    ! grep -q completed "$ROOT/out" || fail 'continued after restore failure'
    pass "restorecon failure aborts $kind installation"
done

for kind in fresh unchanged; do
    reset_case
    [[ "$kind" != unchanged ]] || unchanged_target
    export MOCK_DRY=1
    run_place || fail "dry run ($kind)"
    ! grep -q '^restorecon ' "$ROOT/calls" || fail 'dry run called restorecon'
    ! grep -q '^install$' "$ROOT/calls" || fail 'dry run installed a file'
    grep -q 'would run: restorecon' "$ROOT/out" || fail 'dry run omitted label restoration'
    pass "dry run previews $kind label restoration without changing labels"
done

reset_case
unchanged_target
export MOCK_ENABLED_STATUS=2
if run_place; then fail 'failed state detection accepted'; fi
grep -q 'Unable to determine SELinux state' "$ROOT/out" || fail 'state detection diagnostic'
pass 'unexpected selinuxenabled failure aborts instead of assuming disabled'

for state in Unknown Error; do
    reset_case
    unchanged_target
    rm "$ROOT/tools/selinuxenabled"
    ln -s "$ROOT/getenforce.mock" "$ROOT/tools/getenforce"
    export MOCK_STATE="$state"
    [[ "$state" != Error ]] || export MOCK_STATE_STATUS=1
    if run_place; then fail "failed getenforce accepted ($state)"; fi
    [[ ! -s "$ROOT/calls" ]] || fail 'invalid state modified files'
    pass "getenforce $state aborts instead of assuming disabled"
done
printf '%s installer label tests passed\n' "$PASSED"
