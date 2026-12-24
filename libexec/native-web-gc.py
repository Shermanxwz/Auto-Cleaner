#!/usr/bin/env python3
"""Reclaim only expired native-web-sync source snapshots and staged releases.

The VPS coordinates both hosts while holding the synchronizer's existing lock.
No cloud backup, receiver backup, live source tree or archive is a target.
"""
import argparse
from collections import Counter
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

STATE = Path('/var/lib/native-web-sync')
DEFAULT_CONFIG = Path('/etc/native-web-sync/sender.json')
CONFIG = DEFAULT_CONFIG
LEGACY_CONFIG = Path('/opt/native-web-sync/config.json')
ARCHIVE = re.compile(r'(claude(?:-frontend)?|codex)-([a-f0-9]{64})\.tgz\Z')
LOCK = Path('/run/native-web-sync.lock')
REPORT = Path('/var/lib/log-cleanup/native-web-sync-gc.json')
HELPER = '/usr/local/libexec/log-cleanup/native-web-gc.py'
PROC_ROOT = Path('/proc')
SOURCES = {'codex': Path('/opt/codex-app-server-web')}
TARGETS = {'codex': Path('/opt/codex-app-server-web-remote')}
KEEP, DAYS, MAX_RECENT = 5, 2, 10
NAME = re.compile(r'(claude(?:-frontend)?|codex)-([a-f0-9]{64})\Z')
HASH = re.compile(r'[a-f0-9]{64}\Z')
REF_ROOTS = [Path(p) for p in ('/etc/systemd', '/etc/cron.d', '/etc/cron.daily',
    '/var/spool/cron/crontabs', str(Path.home() / '.config/systemd'), str(Path.home() / '.config/autostart'))]
# Only locations that can launch or link a native deployment. Never recurse
# through host roots, unrelated application data or remote workspaces.
LINK_ROOTS = [Path(p) for p in (
    '/etc/native-web-sync', '/etc/nginx', '/etc/default', '/etc/xdg/autostart',
    '/usr/local/bin', '/usr/local/sbin', '/usr/local/libexec', str(Path.home() / '.local/bin'),
    '/opt/native-web-sync', '/opt/codex-collection-tools', '/srv/development/tools',
    '/var/lib/native-web-sync', '/opt/codex-app-server-web', '/opt/codex-app-server-web-remote')]
MOUNTINFO = Path('/proc/self/mountinfo')
LOCAL_FS = {'ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'zfs', 'f2fs', 'overlay', 'tmpfs'}
MAX_ENTRIES = 200000
MAX_DEPTH = 48
SKIP_SUBTREES = {'.git', 'node_modules', '.cache', '.codex', '.claude',
                 '.state', 'data', 'storage', 'snapshots', 'releases', 'backups'}
REGISTRIES = [Path(p) for p in (str(Path.home() / '.local/state/codex-app-server-web/collections.json'),
    str(Path.home() / '.local/state/codex-app-server-web/local-collections/collections.json'),
    '/var/lib/codex-collection-web/collections.json',
    '/var/lib/claude-collection-web/state/collections.json',
    '/var/lib/claude-official-web/collections.json', '/var/lib/claude-official-web/state/collections.json')]


class Unsafe(RuntimeError):
    pass


def digest(value):
    return hashlib.sha256(value).hexdigest()


def inside(child, parent):
    return child == parent or parent in child.parents


def mount_table():
    def decode(value):
        return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)
    rows = []
    for line in MOUNTINFO.read_text().splitlines():
        left, right = line.split(' - ', 1)
        parts = left.split()
        rows.append((Path(decode(parts[4])), right.split()[0], decode(parts[3]), parts[2]))
    return rows


def local_tree(path, rows=None):
    """Check topology before following any component, including same-device binds."""
    rows = mount_table() if rows is None else rows
    covering = [r for r in rows if inside(path, r[0])]
    if not covering:
        raise Unsafe('missing_mount_information')
    selected = max(covering, key=lambda r: len(r[0].parts))
    if (selected[1] not in LOCAL_FS or selected[2] != '/' or
            any(r is not selected and (r[0] == selected[0] or
                (r[2:] == selected[2:] and len(r[0].parts) < len(selected[0].parts))) for r in rows)):
        raise Unsafe('nonlocal_or_bind_mount')
    if any(r[0] != path and inside(r[0], path) for r in rows):
        raise Unsafe('nested_mount')


def no_symlinks(path):
    if not path.is_absolute() or '..' in path.parts:
        raise Unsafe('unsafe_path')
    for component in reversed((path, *path.parents)):
        if stat.S_ISLNK(component.lstat().st_mode):
            raise Unsafe('symlinked_path')


def trusted(path, directory=False):
    """Reject symlinked parents, untrusted ownership and writable control files."""
    no_symlinks(path)
    s = path.lstat()
    if s.st_uid != 0 or s.st_mode & 0o022 or not (
            stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode)):
        raise Unsafe('unsafe_owner_mode_or_type')
    return s


def read_json(path):
    local_tree(path)
    trusted(path)
    if path.stat().st_size > 1024 * 1024:
        raise Unsafe('oversize_control_file')
    return json.loads(path.read_bytes())


def manifest(root):
    local_tree(root)
    trusted(root, directory=True)
    file = root / 'SOURCE_MANIFEST.sha256'
    trusted(file)
    text = file.read_bytes()
    seen = set()
    for line in text.decode().splitlines():
        match = re.fullmatch(r'([a-f0-9]{64})  (.+)', line)
        if not match:
            raise Unsafe('invalid_manifest')
        rel = Path(match[2])
        if rel.is_absolute() or any(p in {'.', '..', '.git', 'node_modules', '.state'} for p in rel.parts):
            raise Unsafe('unsafe_manifest_path')
        if str(rel) in seen:
            raise Unsafe('duplicate_manifest_path')
        seen.add(str(rel))
        target = root / rel
        trusted(target)
        if digest(target.read_bytes()) != match[1]:
            raise Unsafe('manifest_content_changed')
    if not seen:
        raise Unsafe('empty_manifest')
    return digest(text)


def version_hashes(value):
    if isinstance(value, str):
        return {value} if HASH.fullmatch(value) else set()
    if isinstance(value, dict):
        return set().union(*(version_hashes(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(version_hashes(v) for v in value))
    return set()


def protected_versions(roots, extra=None):
    protected = {app: {manifest(root)} for app, root in roots.items()}
    for app, hashes in (extra or {}).items():
        if app not in protected or not isinstance(hashes, list) or not all(
                isinstance(h, str) and HASH.fullmatch(h) for h in hashes):
            raise Unsafe('invalid_protected_versions')
        protected[app].update(hashes)
    return protected


def tree_inventory(root):
    """No symlink traversal, mount crossing, hardlinked or special files."""
    local_tree(root)
    base = trusted(root, directory=True)
    rows, allocated, newest = [], 0, 0
    pending = [root]
    while pending:
        entry = pending.pop()
        if len(rows) >= MAX_ENTRIES or len(entry.parts) - len(root.parts) > MAX_DEPTH:
            raise Unsafe('inventory_limit')
        s = entry.lstat()
        if s.st_dev != base.st_dev or s.st_uid != 0:
            raise Unsafe('foreign_tree_entry')
        kind = stat.S_IFMT(s.st_mode)
        if kind not in {stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK}:
            raise Unsafe('special_tree_entry')
        if kind != stat.S_IFLNK and s.st_mode & 0o022:
            raise Unsafe('writable_tree_entry')
        if kind == stat.S_IFREG and s.st_nlink != 1:
            raise Unsafe('hardlinked_or_writable_file')
        newest = max(newest, s.st_mtime, s.st_ctime)
        allocated += s.st_blocks * 512
        rows.append((str(entry.relative_to(root)), s.st_dev, s.st_ino, s.st_mode,
                     s.st_nlink, s.st_size, s.st_mtime_ns, s.st_ctime_ns,
                     os.readlink(entry) if kind == stat.S_IFLNK else ''))
        if kind == stat.S_IFDIR:
            for child in entry.iterdir():
                if len(pending) + len(rows) >= MAX_ENTRIES:
                    raise Unsafe('inventory_limit')
                pending.append(child)
    return {'signature': digest(json.dumps(sorted(rows)).encode()),
            'allocated_bytes': allocated, 'newest': newest}


def references(paths):
    """Incomplete scans abort the plan; only disappearing processes are ignored."""
    refs = set()
    def mark(value):
        p = Path(value.removesuffix(' (deleted)'))
        if p.is_absolute():
            refs.update(str(t) for t in paths if inside(p, t))
    def scan_text(data):
        refs.update(str(t) for t in paths if os.fsencode(t) in data)
    for proc in PROC_ROOT.iterdir():
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        try:
            for link in [proc / n for n in ('cwd', 'root', 'exe')] + list((proc / 'fd').iterdir()):
                try:
                    mark(os.readlink(link))
                except FileNotFoundError:
                    pass
            scan_text((proc / 'maps').read_bytes())
            scan_text((proc / 'cmdline').read_bytes())
        except OSError as error:
            if error.errno not in {errno.ENOENT, errno.ESRCH}:
                raise Unsafe('incomplete_process_reference_scan') from error
    scan_text((PROC_ROOT / 'self/mountinfo').read_bytes())
    if Path('/var/run/docker.sock').exists():
        ids = command(['docker', 'ps', '-aq']).stdout.split()
        containers = json.loads(command(['docker', 'inspect', *ids]).stdout) if ids else []
        for container in containers:
            for mount in container.get('Mounts', []):
                source = Path(mount['Source'])
                refs.update(str(t) for t in paths if inside(source, t) or inside(t, source))
    topology = mount_table()
    scanned = 0
    for root in dict.fromkeys([*REF_ROOTS, *LINK_ROOTS]):
        local_tree(root, topology)
        try:
            no_symlinks(root)
        except FileNotFoundError:
            continue
        root_dev = root.lstat().st_dev
        stack = [(root, 0)]
        while stack:
            directory, depth = stack.pop()
            if depth > MAX_DEPTH:
                raise Unsafe('reference_depth_limit')
            with os.scandir(directory) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned > MAX_ENTRIES:
                        raise Unsafe('reference_scan_limit')
                    p = Path(entry.path)
                    st = entry.stat(follow_symlinks=False)
                    if st.st_dev != root_dev:
                        raise Unsafe('reference_filesystem_changed')
                    if stat.S_ISLNK(st.st_mode):
                        # Check even pruned links such as node_modules. Resolve the
                        # text relative to its parent without probing the destination.
                        mark(os.path.normpath(os.path.join(directory, os.readlink(p))))
                    elif stat.S_ISDIR(st.st_mode):
                        if root in REF_ROOTS or entry.name not in SKIP_SUBTREES:
                            stack.append((p, depth + 1))
                    elif root in REF_ROOTS and stat.S_ISREG(st.st_mode):
                        if st.st_size > 4 * 1024 * 1024:
                            raise Unsafe('oversize_reference_file')
                        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                        with os.fdopen(fd, 'rb') as stream:
                            if not os.path.samestat(os.fstat(fd), st):
                                raise Unsafe('reference_file_changed')
                            data = stream.read(4 * 1024 * 1024 + 1)
                            if len(data) != st.st_size:
                                raise Unsafe('reference_file_changed')
                            scan_text(data)
    for file in REGISTRIES:
        local_tree(file, topology)
        try:
            trusted(file)
        except FileNotFoundError:
            continue
        scan_text(file.read_bytes())
    return refs


def resolve_config():
    if CONFIG != DEFAULT_CONFIG or CONFIG.exists():
        return CONFIG
    return LEGACY_CONFIG if LEGACY_CONFIG.exists() else CONFIG


def build_archive_plan(roots, extra=None, now=None, *, recheck=None):
    now = time.time() if now is None else now
    protected = protected_versions(roots, extra)
    local_tree(STATE)
    trusted(STATE, directory=True)
    rows, retained = [], []
    for entry in STATE.iterdir():
        match = ARCHIVE.fullmatch(entry.name)
        if not match:
            continue
        if entry.is_symlink() or not entry.is_file():
            retained.append({'name': entry.name, 'reason': 'unknown_name_or_type'})
            continue
        family, version = match.groups()
        s = entry.lstat()
        if s.st_uid != 0 or s.st_mode & 0o022 or s.st_nlink != 1:
            retained.append({'name': entry.name, 'reason': 'unsafe_or_unverifiable_archive'})
            continue
        rows.append({'name': entry.name, 'family': family, 'version': version,
                     'stamp': max(s.st_mtime_ns, s.st_ctime_ns), 'allocated_bytes': s.st_blocks * 512,
                     'size': s.st_size})
    counts, candidates = {}, []
    for row in sorted(rows, key=lambda r: (r['stamp'], r['name']), reverse=True):
        family = row['family']
        counts[family] = counts.get(family, 0) + 1
        app = 'claude' if family.startswith('claude') else 'codex'
        entry = STATE / row['name']
        # Re-rank all entries on every removal, but re-hash only the one being removed.
        if recheck is not None and str(entry) != recheck:
            continue
        reason = None
        if app not in protected:
            reason = 'retired_app_not_synchronized'
        elif row['version'] in protected[app]:
            reason = 'current_or_referenced_version'
        elif counts[family] <= KEEP:
            reason = 'newest_five'
        elif counts[family] <= MAX_RECENT and row['stamp'] / 1e9 >= now - DAYS * 86400:
            reason = 'younger_than_retention'
        else:
            candidates.append({'path': str(entry), **row})
        if reason:
            retained.append({'name': row['name'], 'reason': reason})
    if candidates:
        used = references([Path(r['path']) for r in candidates])
        for item in list(candidates):
            if item['path'] in used:
                candidates.remove(item)
                retained.append({'name': item['name'], 'reason': 'runtime_or_configuration_reference'})
    plan = {'kind': 'archives', 'candidates': candidates, 'retained': retained,
            'protected': {k: sorted(v) for k, v in protected.items()}}
    plan['fingerprint'] = digest(json.dumps(plan, sort_keys=True).encode())
    return plan


def remove_archive_plan(plan, roots, extra=None):
    deleted = []
    if build_archive_plan(roots, extra)['fingerprint'] != plan['fingerprint']:
        raise Unsafe('archive_batch_changed_before_removal')
    for item in plan['candidates']:
        fresh = build_archive_plan(roots, extra, recheck=item['path'])
        current = next((r for r in fresh['candidates'] if r['path'] == item['path']), None)
        if current != item:
            raise Unsafe('archive_candidate_changed_before_removal')
        p = Path(item['path'])
        if p.parent != STATE or not ARCHIVE.fullmatch(p.name) or p.is_symlink():
            raise Unsafe('target_outside_allowlist')
        p.unlink()
        deleted.append(item['name'])
    return deleted


def build_plan(kind, roots, extra=None, now=None, *, recheck=None):
    if kind not in {'snapshots', 'releases'}:
        raise Unsafe('invalid_cleanup_root')
    now = time.time() if now is None else now
    protected = protected_versions(roots, extra)
    directory = STATE / kind
    local_tree(STATE)
    trusted(STATE, directory=True)
    trusted(directory, directory=True)
    rows, retained = [], []
    for entry in directory.iterdir():
        match = NAME.fullmatch(entry.name)
        if not match or entry.is_symlink() or not entry.is_dir():
            retained.append({'name': entry.name, 'reason': 'unknown_name_or_type'})
            continue
        family, version = match.groups()
        s = entry.lstat()
        rows.append({'name': entry.name, 'family': family, 'version': version,
                     'stamp': max(s.st_mtime_ns, s.st_ctime_ns)})
    counts, candidates = {}, []
    for row in sorted(rows, key=lambda r: (r['stamp'], r['name']), reverse=True):
        family = row['family']
        counts[family] = counts.get(family, 0) + 1
        app = 'claude' if family.startswith('claude') else 'codex'
        entry = directory / row['name']
        # Re-rank all entries on every removal, but re-hash only the one being removed.
        if recheck is not None and str(entry) != recheck:
            continue
        reason = None
        if app not in protected:
            # Retired app with no live source/target: keep it, never crash.
            reason = 'retired_app_not_synchronized'
        elif row['version'] in protected[app]:
            reason = 'current_or_referenced_version'
        elif counts[family] <= KEEP:
            reason = 'newest_five'
        elif counts[family] <= MAX_RECENT and row['stamp'] / 1e9 >= now - DAYS * 86400:
            reason = 'younger_than_retention'
        else:
            try:
                inventory = tree_inventory(entry)
                if counts[family] <= MAX_RECENT and inventory['newest'] >= now - DAYS * 86400:
                    reason = 'recent_contents'
                elif manifest(entry) != row['version']:
                    reason = 'manifest_name_mismatch'
                else:
                    candidates.append({'path': str(entry), **row, **inventory})
            except (OSError, Unsafe, ValueError, UnicodeError):
                reason = 'unsafe_or_unverifiable_tree'
        if reason:
            retained.append({'name': row['name'], 'reason': reason})
    if candidates:
        used = references([Path(r['path']) for r in candidates])
        for item in list(candidates):
            if item['path'] in used:
                candidates.remove(item)
                retained.append({'name': item['name'], 'reason': 'runtime_or_configuration_reference'})
    plan = {'kind': kind, 'candidates': candidates, 'retained': retained,
            'protected': {k: sorted(v) for k, v in protected.items()}}
    plan['fingerprint'] = digest(json.dumps(plan, sort_keys=True).encode())
    return plan


def remove_plan(plan, roots, extra=None):
    if not shutil.rmtree.avoids_symlink_attacks:
        raise Unsafe('safe_rmtree_unavailable')
    deleted = []
    started, monotonic = time.time(), time.monotonic()
    if build_plan(plan['kind'], roots, extra)['fingerprint'] != plan['fingerprint']:
        raise Unsafe('batch_changed_before_removal')
    for item in plan['candidates']:
        if abs((time.time() - started) - (time.monotonic() - monotonic)) > 5:
            raise Unsafe('clock_changed_during_cleanup')
        # Recheck the rank, age, manifest, full tree identity and all references.
        fresh = build_plan(plan['kind'], roots, extra, recheck=item['path'])
        current = next((r for r in fresh['candidates'] if r['path'] == item['path']), None)
        if current != item:
            raise Unsafe('candidate_changed_before_removal')
        p = Path(item['path'])
        if p.parent != STATE / plan['kind'] or not NAME.fullmatch(p.name):
            raise Unsafe('target_outside_allowlist')
        # rmtree uses directory FDs and never follows node_modules symlinks.
        local_tree(p)
        shutil.rmtree(p)
        deleted.append(item['name'])
    return deleted


def command(args, **kwargs):
    return subprocess.run(args, text=True, capture_output=True, check=True, timeout=kwargs.pop('timeout', 120), **kwargs)


def synchronized():
    return command(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value']).stdout.strip() == 'yes'


def acquire_lock(fd, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.25, remaining))


def summary(plan, deleted=None):
    return {'kind': plan['kind'], 'fingerprint': plan['fingerprint'],
            'candidates': len(plan['candidates']), 'retained': len(plan['retained']),
            'candidate_allocated_bytes': sum(r['allocated_bytes'] for r in plan['candidates']),
            'deleted': deleted or [], 'protected': plan['protected'],
            'retained_by_reason': dict(Counter(r['reason'] for r in plan['retained']))}


def record(result):
    trusted(REPORT.parent, directory=True)
    if REPORT.exists() or REPORT.is_symlink():
        trusted(REPORT)
    temporary = REPORT.with_name('.native-web-sync-gc-' + str(os.getpid()))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as output:
        json.dump(result, output, sort_keys=True)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, REPORT)


def remote_request(config, request):
    result = json.loads(command(['ssh', *config['ssh'], 'python3', '-B', HELPER, '--remote'],
                                input=json.dumps(request), timeout=420).stdout)
    if result.get('status') != 'ok':
        raise Unsafe('remote_preflight_or_cleanup_failed')
    return result


def remote_main():
    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        raise Unsafe('oversize_request')
    request = json.loads(raw)
    if set(request) != {'schema', 'action', 'requested_at', 'hashes', 'helper_hash', 'fingerprint'} or (
            request['schema'] != 1 or request['action'] not in {'plan', 'apply'} or
            abs(time.time() - request['requested_at']) > 120 or
            request['helper_hash'] != digest(Path(__file__).read_bytes())):
        raise Unsafe('invalid_or_stale_coordinator_request')
    if not synchronized():
        raise Unsafe('remote_clock_not_synchronized')
    plan = build_plan('releases', TARGETS, request['hashes'])
    deleted = []
    if request['action'] == 'apply':
        if request['fingerprint'] != plan['fingerprint']:
            raise Unsafe('remote_plan_changed')
        deleted = remove_plan(plan, TARGETS, request['hashes'])
    result = {'status': 'ok', **summary(plan, deleted)}
    if request['action'] == 'apply':
        record({**result, 'finished_at': time.time()})
    return result


def coordinator(apply=False):
    config = read_json(resolve_config())
    if config.get('state') != str(STATE) or config.get('remoteState') != str(STATE) or (
            set(config.get('projects', {})) != set(SOURCES)):
        raise Unsafe('unsupported_sync_configuration')
    for app, root in SOURCES.items():
        if config['projects'][app].get('source') != str(root) or config['projects'][app].get('target') != str(TARGETS[app]):
            raise Unsafe('unexpected_live_source_or_target')
    if not isinstance(config.get('ssh'), list) or not config['ssh'] or not all(
            isinstance(v, str) and v and '\0' not in v for v in config['ssh']):
        raise Unsafe('invalid_ssh_configuration')
    status_file = STATE / 'status.json'
    trusted(status_file)
    before = status_file.read_bytes()
    status = read_json(status_file)
    settled = {'synchronized', 'waiting-for-idle', 'waiting-for-source-seal', 'waiting-for-stable-source',
               'source-validation-blocked', 'update-blocked-after-rollback',
               'validated-and-staged', 'mcp-synchronized'}
    for app in SOURCES:
        row = status.get(app)
        if isinstance(row, dict) and row.get('state') == 'error':
            raise Unsafe('synchronizer_failed')
        if not isinstance(row, dict) or row.get('state') not in settled:
            raise Unsafe('sync_state_unsettled')
        for key in {'sourceHash', 'remoteHash', 'stagedHash', 'failedHash', 'validationFailedHash'}:
            value = row.get(key)
            if (key in {'sourceHash', 'remoteHash'} or key in row) and not (
                    isinstance(value, str) and HASH.fullmatch(value)):
                raise Unsafe('incomplete_version_protection_state')
    hashes = {app: sorted(version_hashes(status[app])) for app in SOURCES}
    hashes = {k: sorted(v) for k, v in protected_versions(SOURCES, hashes).items()}
    request = {'schema': 1, 'action': 'plan', 'requested_at': time.time(), 'hashes': hashes,
               'helper_hash': digest(Path(__file__).read_bytes()), 'fingerprint': None}
    remote = remote_request(config, request)
    # A manual remote rollback may precede the last VPS status update. Protect
    # the actual remote manifests on the VPS too, not just in releases/.
    hashes = remote['protected']
    local = build_plan('snapshots', SOURCES, hashes)
    archives = build_archive_plan(SOURCES, hashes)
    request['hashes'] = hashes
    deleted, deleted_archives = [], []
    if apply:
        if (status_file.read_bytes() != before or
                build_plan('snapshots', SOURCES, hashes)['fingerprint'] != local['fingerprint'] or
                build_archive_plan(SOURCES, hashes)['fingerprint'] != archives['fingerprint']):
            raise Unsafe('local_plan_changed')
        remote = remote_request(config, {**request, 'action': 'apply', 'requested_at': time.time(),
                                         'fingerprint': remote['fingerprint']})
        if status_file.read_bytes() != before:
            raise Unsafe('sync_status_changed')
        deleted = remove_plan(local, SOURCES, hashes)
        deleted_archives = remove_archive_plan(archives, SOURCES, hashes)
    return {'status': 'ok', 'mode': 'apply' if apply else 'dry-run', 'keep_per_family': KEEP,
            'retention_days': DAYS, 'local': summary(local, deleted),
            'archives': summary(archives, deleted_archives), 'remote': remote}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--apply', action='store_true')
    modes.add_argument('--dry-run', action='store_true')
    modes.add_argument('--remote', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--wait-lock-seconds', type=int, default=0, choices=range(61),
                        metavar='0..60', help='bounded wait for an active synchronizer')
    args = parser.parse_args()
    if os.geteuid() != 0:
        return 2
    result = {'status': 'failed', 'mode': 'apply' if args.apply else 'dry-run'}
    try:
        if args.remote:
            result = remote_main()
        elif not resolve_config().exists():
            result.update(status='skipped', reason='not_sync_coordinator')
        elif not synchronized():
            raise Unsafe('clock_not_synchronized')
        else:
            trusted(LOCK)
            fd = os.open(LOCK, os.O_RDWR | os.O_NOFOLLOW)
            with os.fdopen(fd, 'r+') as lock:
                acquire_lock(lock, args.wait_lock_seconds)
                result = coordinator(args.apply)
    except BlockingIOError:
        result.update(status='skipped', reason='synchronizer_busy')
    except Exception as error:
        # Never echo config, SSH arguments, stderr, tokens or arbitrary payloads.
        reason = str(error) if isinstance(error, Unsafe) else type(error).__name__
        if isinstance(error, Unsafe) and reason == 'sync_state_unsettled':
            result.update(status='skipped', reason=reason)
        else:
            result.update(reason=reason)
    result['finished_at'] = time.time()
    if args.apply:
        record(result)
    print(json.dumps(result, sort_keys=True))
    return 1 if result['status'] == 'failed' else 0


if __name__ == '__main__':
    raise SystemExit(main())
