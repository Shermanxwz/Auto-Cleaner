#!/usr/bin/env python3
"""Opt-in local cache/scratch GC. Never remove unique source or live resources."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time

MOUNTINFO = Path('/proc/self/mountinfo')
LOCAL_FS = {'ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'zfs', 'f2fs', 'overlay', 'tmpfs'}
CONFIG = Path('/etc/log-cleanup/local-artifacts.json')
STATE = Path('/var/lib/log-cleanup')
TMP_ROOTS = {Path('/tmp'), Path('/var/tmp')}
REF_ROOTS = ['/etc/systemd/system', '/etc/cron.d', '/etc/crontab',
             '/var/spool/cron/crontabs', '/usr/local/bin', '/usr/local/sbin', '/usr/local/libexec',
             str(Path.home() / '.codex/config.toml'), str(Path.home() / '.config/systemd'),
             str(Path.home() / '.local/state/codex-app-server-web/collections.json')]
# Explicit local configuration trees only: never walk /opt or /srv.
LINK_ROOTS = ['/etc/systemd/system', '/etc/nginx', '/etc/cron.d',
              '/usr/local/bin', '/usr/local/sbin', '/usr/local/libexec',
              str(Path.home() / '.config/systemd')]
FORBIDDEN = [Path(p) for p in ('/etc', '/proc', '/sys', '/dev', '/var/lib/docker',
    '/var/lib/containerd', '/var/lib/memorybridge', str(Path.home() / '.memorybridge'), '/opt/qdrant',
    '/srv/maintenance-hold')]
ARTIFACT_SUFFIXES = {'.png', '.jpg', '.webp', '.log', '.zip'}
TEST_PREFIXES = ('caw-seed-', 'caw-login-', 'caw-e2e-', 'native-sync-test-',
                 'native-sync-activation-', 'native-sync-manifest-', 'caw-native-applied-',
                 'cweb-browser-regression-', 'cweb-auth-layout-', 'cweb-conversation-header-',
                 'cweb-history-delivery-', 'cweb-notifications-ui-', 'cweb-orch-eff-',
                 'cweb-production-seal-', 'cweb-runtime-ui-', 'usage-monitor-', 'dsh-spill-',
                 'playwright-mcp-', 'playwright-artifacts-', 'playwright-cli-', '.playwright-cli-',
                 'playwright-download-',
                 'playwright_chromiumdev_profile-', 'playwright_firefoxdev_profile-',
                 'playwright_webkitdev_profile-', '.org.chromium.Chromium.')
PLAYWRIGHT_REPO_ARTIFACTS = ('.playwright-cli', 'playwright-report', 'test-results')
COPY_PREFIXES = ('caw-', 'cweb-', 'claude-', 'codex-', 'web-', 'native-web-sync-verify-')
PRIVATE_DIRS = {'.state', '.claude', '.codex', '.ssh', '.config'}
PRIVATE_FILES = {'.env', 'auth.json', 'accounts.json', 'credentials.json', 'vault.sqlite3', 'master.key'}


class Unsafe(RuntimeError):
    pass


def run(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.PIPE, timeout=60,
        env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_NO_LAZY_FETCH': '1'})


def inside(path, root):
    return path == root or root in path.parents


def mount_table():
    def decode(value):
        return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)
    rows = []
    for line in MOUNTINFO.read_text().splitlines():
        left, right = line.split(' - ', 1)
        parts = left.split()
        rows.append((Path(decode(parts[4])), right.split()[0], decode(parts[3]), parts[2]))
    return rows


def local_tree(path, rows=None, *, listing=False):
    """Check topology before following any component, including same-device binds."""
    if (not path.is_absolute() or '..' in path.parts or (len(path.parts) < 3 and path not in TMP_ROOTS)
            or any(inside(path, Path(base)) for base in ('/mnt', '/media'))
            or any(part.casefold().startswith('clouddrive') for part in path.parts)):
        raise Unsafe('unsafe_path')
    rows = mount_table() if rows is None else rows
    covering = [r for r in rows if inside(path, r[0])]
    if not covering:
        raise Unsafe('missing_mount_information')
    selected = max(covering, key=lambda r: len(r[0].parts))
    if path == selected[0] and path not in TMP_ROOTS:
        raise Unsafe('mounted_candidate')
    if (selected[1] not in LOCAL_FS or selected[2] != '/' or
            any(r is not selected and (r[0] == selected[0] or
                (r[2:] == selected[2:] and len(r[0].parts) < len(selected[0].parts))) for r in rows)):
        raise Unsafe('nonlocal_or_bind_mount')
    if not listing and any(r[0] != path and inside(r[0], path) for r in rows):
        raise Unsafe('nested_mount')
    for component in reversed((path, *path.parents)):
        try:
            if stat.S_ISLNK(component.lstat().st_mode):
                raise Unsafe('symlink_or_noncanonical_path')
        except FileNotFoundError:
            break


def links_under(root, mounts):
    # os.walk can stat the target when classifying a symlink as a directory.
    local_tree(root, mounts)
    if not root.is_dir():
        return
    device = root.lstat().st_dev
    todo = [(root, 0)]
    budget = 150000
    deadline = time.monotonic() + 15
    while todo:
        path, depth = todo.pop()
        with os.scandir(path) as entries:
            for entry in entries:
                budget -= 1
                if budget < 0 or time.monotonic() > deadline:
                    raise Unsafe('link_scan_limit')
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != device:
                    raise Unsafe('mount_changed')
                if stat.S_ISLNK(info.st_mode):
                    yield Path(os.path.normpath(os.path.join(path, os.readlink(entry.path))))
                elif stat.S_ISDIR(info.st_mode) and entry.name != '.git' and depth < 8:
                    todo.append((Path(entry.path), depth + 1))


def trusted(path, directory=False):
    local_tree(path)
    info = path.lstat()
    if info.st_uid != 0 or info.st_mode & 0o022 or not (
            stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise Unsafe('unsafe_owner_mode_or_type')
    return info


def configuration(path):
    info = trusted(path)
    if info.st_size > 65536:
        raise Unsafe('oversize_configuration')
    cfg = json.loads(path.read_text())
    if cfg.get('schema') != 1 or type(cfg.get('retention_days')) is not int or not 7 <= cfg['retention_days'] <= 365:
        raise Unsafe('invalid_retention')
    if set(cfg) - {'schema', 'retention_days', 'npx_retention_days', 'native_caches', 'npx_roots', 'repositories', 'scratch_roots'}:
        raise Unsafe('unknown_configuration_key')
    if type(cfg.get('npx_retention_days', 30)) is not int or not 7 <= cfg.get('npx_retention_days', 30) <= 365:
        raise Unsafe('invalid_npx_retention')
    for name in ('native_caches', 'npx_roots', 'repositories', 'scratch_roots'):
        if not isinstance(cfg.get(name), list):
            raise Unsafe('invalid_path_list')
    for row in cfg['native_caches']:
        if not isinstance(row, dict) or set(row) != {'kind', 'path'} or row['kind'] not in {'npm', 'uv', 'bun'}:
            raise Unsafe('invalid_native_cache')
        p = Path(row['path'])
        if ((row['kind'] == 'npm' and p.name != '.npm')
                or (row['kind'] == 'uv' and p.parts[-2:] != ('.cache', 'uv'))
                or (row['kind'] == 'bun' and p.parts[-3:] != ('.bun', 'install', 'cache'))):
            raise Unsafe('unexpected_native_cache_path')
    for value in cfg['npx_roots']:
        if Path(value).parts[-2:] != ('.npm', '_npx'):
            raise Unsafe('unexpected_npx_root')
    for value in cfg['scratch_roots']:
        if Path(value) not in TMP_ROOTS:
            raise Unsafe('unexpected_scratch_root')
    for value in [*cfg['npx_roots'], *cfg['repositories'], *cfg['scratch_roots'],
                  *(r['path'] for r in cfg['native_caches'])]:
        p = Path(value)
        if not isinstance(value, str) or str(p) != value or not p.is_absolute() or '..' in p.parts:
            raise Unsafe('invalid_absolute_path')
        if any(inside(p, root) for root in FORBIDDEN):
            raise Unsafe('protected_root')
        local_tree(p, listing=p in TMP_ROOTS)
        if p in TMP_ROOTS:
            if not p.is_dir() or p.stat().st_uid != 0:
                raise Unsafe('unsafe_scratch_root')
        elif p.exists():
            trusted(p, directory=True)
            if value in cfg['repositories']:
                trusted(p / '.git', directory=True)
    return cfg


def inventory(root):
    local_tree(root)
    base = trusted(root, directory=stat.S_ISDIR(root.lstat().st_mode))
    deadline = time.monotonic() + 15
    entries = [root]
    rows, allocated, newest = [], 0, 0
    while entries:
        path = entries.pop()
        s = path.lstat()
        if len(rows) >= 100000 or len(path.parts) - len(root.parts) > 40 or time.monotonic() > deadline:
            raise Unsafe('inventory_limit')
        if path.name in ('.keep', '.log-cleanup.keep') or path.name.endswith(('.before-cleanup', '.bak')):
            raise Unsafe('explicit_keep_or_backup')
        if (s.st_dev != base.st_dev or s.st_uid != 0
                or (s.st_mode & 0o022 and not stat.S_ISLNK(s.st_mode))):
            raise Unsafe('foreign_writable_or_mounted_entry')
        if not (stat.S_ISREG(s.st_mode) or stat.S_ISDIR(s.st_mode) or stat.S_ISLNK(s.st_mode)):
            raise Unsafe('special_entry')
        if stat.S_ISREG(s.st_mode) and s.st_nlink != 1:
            raise Unsafe('hardlinked_entry')
        newest = max(newest, s.st_mtime, s.st_ctime, s.st_atime if stat.S_ISREG(s.st_mode) else 0)
        allocated += s.st_blocks * 512
        rows.append((str(path.relative_to(root)), s.st_dev, s.st_ino, s.st_mode,
                     s.st_size, s.st_mtime_ns, s.st_ctime_ns,
                     os.readlink(path) if path.is_symlink() else ''))
        if stat.S_ISDIR(s.st_mode):
            with os.scandir(path) as children:
                for child in children:
                    if len(entries) + len(rows) >= 100000:
                        raise Unsafe('inventory_limit')
                    entries.append(Path(child.path))
    return {'signature': hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest(),
            'allocated_bytes': allocated, 'newest': newest}


def process_references(extra_link_roots=()):
    blobs, paths = [], []
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        for name in ('cmdline', 'environ', 'maps'):
            try:
                blobs.append((proc / name).read_bytes())
            except (FileNotFoundError, ProcessLookupError):
                pass
            except PermissionError:
                raise Unsafe('process_reference_scan_incomplete') from None
        links = [proc / 'cwd', proc / 'root', proc / 'exe']
        try:
            links += list((proc / 'fd').iterdir())
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            raise Unsafe('process_fd_scan_incomplete') from None
        for link in links:
            try:
                value = os.readlink(link).removesuffix(' (deleted)')
            except (FileNotFoundError, ProcessLookupError, OSError):
                continue
            if value.startswith('/'):
                paths.append(Path(value))
    mounts = mount_table()
    for root in dict.fromkeys([*LINK_ROOTS, *extra_link_roots]):
        paths.extend(links_under(Path(root), mounts))
    return blobs, paths


def references(path, runtime=None, extra_link_roots=()):
    if any(inside(path, root) or inside(root, path) for root in FORBIDDEN):
        raise Unsafe('protected_tree_overlap')
    blobs, paths = process_references(extra_link_roots) if runtime is None else runtime
    if any(str(path).encode() in b for b in blobs) or any(inside(p, path) for p in paths):
        raise Unsafe('process_reference')
    if shutil.which('docker'):
        ids = run('docker', 'ps', '-aq').split()
        if ids:
            rows = run('docker', 'inspect', '--format', '{{json .Mounts}}', *ids).splitlines()
            for row in rows:
                for mount in json.loads(row):
                    p = Path(mount['Source'])
                    if inside(p, path) or inside(path, p):
                        raise Unsafe('container_mount_reference')
    roots = []
    mounts = mount_table()
    for root in REF_ROOTS:
        local_tree(Path(root), mounts)
        if Path(root).exists():
            roots.append(root)
    if not roots:
        raise Unsafe('configuration_scan_unavailable')
    checked = subprocess.run(['rg', '--no-config', '--one-file-system', '--max-depth', '24', '-lF', '--', str(path), *roots],
                             capture_output=True, text=True, timeout=45)
    if checked.returncode != 1:
        raise Unsafe('configuration_reference_or_scan_failure')


def git_objects(repositories):
    objects = set()
    for repo in repositories:
        trusted(Path(repo), directory=True)
        objects.update(line.split(' ', 1)[0] for line in run('git', '-C', repo,
                       'rev-list', '--objects', '--all', '--missing=allow-any').splitlines())
    return objects


def local_walk(root):
    # The candidate was inventoried first. Classify links without following them.
    todo = [root]
    while todo:
        base = todo.pop()
        dirs, files = [], []
        with os.scandir(base) as entries:
            for entry in entries:
                (dirs if entry.is_dir(follow_symlinks=False) else files).append(entry.name)
        yield base, dirs, files
        todo.extend(base / name for name in dirs)


def source_is_retained(root, objects):
    if root.is_symlink():
        return False
    walker = local_walk(root) if root.is_dir() else [(root.parent, [], [root.name])]
    for base, dirs, files in walker:
        if '.git' in dirs or '.git' in files:
            return False
        if PRIVATE_DIRS.intersection(dirs) or PRIVATE_FILES.intersection(files):
            return False
        dirs[:] = [d for d in dirs if d != 'node_modules']
        for name in files:
            p = Path(base) / name
            if p.is_symlink() or name == 'SOURCE_MANIFEST.sha256' or p.suffix in ARTIFACT_SUFFIXES:
                continue
            if p.stat().st_size > 32 * 1024 * 1024:
                return False
            fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NOATIME)
            with os.fdopen(fd, 'rb') as stream:
                data = stream.read()
            oid = hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()
            if oid not in objects:
                return False
    return True


def worktree_retained(path, repo):
    # Only inspect a registered worktree pointing back to its local common repo.
    gitfile = path / '.git'
    local_tree(gitfile)
    if not gitfile.is_file() or gitfile.lstat().st_size > 4096:
        return False
    raw = gitfile.read_text().strip()
    gitdir = Path(raw.removeprefix('gitdir: '))
    if not raw.startswith('gitdir: ') or gitdir.parent != Path(repo) / '.git' / 'worktrees':
        return False
    local_tree(gitdir)
    for base, dirs, files in local_walk(path):
        if PRIVATE_DIRS.intersection(dirs) or PRIVATE_FILES.intersection(files):
            return False
        dirs[:] = [d for d in dirs if d not in {'node_modules', '.git'}]
    if run('git', '-C', str(path), 'status', '--porcelain').strip():
        return False
    head = run('git', '-C', str(path), 'rev-parse', 'HEAD').strip()
    result = subprocess.run(['git', '-C', repo, 'merge-base', '--is-ancestor', head, 'HEAD'],
                            capture_output=True, timeout=30)
    return result.returncode == 0


def plan(cfg, now=None):
    now = time.time() if now is None else now
    mounts = mount_table()
    for root in cfg['scratch_roots'] + cfg['npx_roots'] + cfg['repositories']:
        local_tree(Path(root), mounts, listing=root in cfg['scratch_roots'])
    runtime = process_references(cfg['repositories'])
    objects = git_objects(cfg['repositories'])
    worktrees, paths = {}, {}
    for repo in cfg['repositories']:
        for line in run('git', '-C', repo, 'worktree', 'list', '--porcelain').splitlines():
            if line.startswith('worktree '):
                p = Path(line[9:])
                if p.parent in TMP_ROOTS:
                    worktrees[p] = repo
        for name in PLAYWRIGHT_REPO_ARTIFACTS:
            p = Path(repo) / name
            if (p.is_symlink() or p.exists()) and not run('git', '-C', repo, 'ls-files', '--', name).strip():
                paths[p] = 'fixture'
    for root in cfg['scratch_roots']:
        for index, p in enumerate(Path(root).iterdir()):
            if index >= 100000:
                raise Unsafe('scratch_listing_limit')
            if p.name.startswith(TEST_PREFIXES):
                paths[p] = 'fixture'
            elif p.name.startswith(COPY_PREFIXES) or p in worktrees:
                paths[p] = 'source_copy'
    for root in cfg['npx_roots']:
        if Path(root).exists():
            for index, p in enumerate(Path(root).iterdir()):
                if index >= 100000:
                    raise Unsafe('npx_listing_limit')
                if re.fullmatch('[a-f0-9]{16,64}', p.name):
                    paths[p] = 'npx'
    candidates, retained = [], []
    for p, kind in sorted(paths.items()):
        try:
            if re.search(r'[-_.](?:backup|before|rollback)(?:[-_.]|$)', p.name, re.I):
                raise Unsafe('backup_not_scratch')
            local_tree(p, mounts)
            marker = p / '.log-cleanup.keep'
            if marker.is_symlink() or marker.exists():
                raise Unsafe('explicit_keep_or_symlink')
            tree = inventory(p)
            days = cfg.get('npx_retention_days', 30) if kind == 'npx' else cfg['retention_days']
            if tree['newest'] > now - days * 86400:
                raise Unsafe('younger_than_retention')
            references(p, runtime)
            repo = worktrees.get(p)
            if repo:
                if not worktree_retained(p, repo):
                    raise Unsafe('dirty_or_unmerged_worktree')
                kind = 'worktree'
            elif kind == 'source_copy' and not source_is_retained(p, objects):
                raise Unsafe('unique_or_unverified_source')
            elif kind == 'fixture':
                # A familiar fixture prefix never authorizes deletion of Git
                # repositories or newly written, uncommitted program source.
                if not p.is_dir():
                    raise Unsafe('unexpected_fixture_file')
                for base, dirs, files in local_walk(p):
                    if '.git' in dirs or '.git' in files:
                        raise Unsafe('fixture_contains_repository')
                    if PRIVATE_DIRS.intersection(dirs) or PRIVATE_FILES.intersection(files):
                        raise Unsafe('fixture_contains_private_state')
                    for name in files:
                        candidate = Path(base) / name
                        if candidate.suffix in {'.py', '.js', '.mjs', '.ts', '.tsx', '.sh', '.c', '.go'}:
                            if not source_is_retained(candidate, objects):
                                raise Unsafe('fixture_contains_unique_source')
            candidates.append({'path': str(p), 'kind': kind, 'repo': repo, 'retention_days': days, **tree})
        except (Unsafe, OSError, subprocess.SubprocessError) as error:
            retained.append({'path': str(p), 'reason': str(error) if isinstance(error, Unsafe) else type(error).__name__})
    return candidates, retained


def native_clean(row, apply):
    path = Path(row['path'])
    local_tree(path)
    if path.is_symlink():
        raise Unsafe('symlinked_native_cache')
    if not path.exists():
        return 'absent'
    trusted(path, directory=True)
    busy = run('ps', '-eo', 'comm=').splitlines()
    if any(re.match(r'^(npm|npx|uv|pip\d*|bun|bunx)(?:\s|$)', name.strip()) for name in busy):
        return 'package_manager_busy'
    if row['kind'] == 'npm' and (path / '_cacache').is_symlink():
        raise Unsafe('symlinked_native_cache')
    if row['kind'] == 'bun':
        inventory(path)
        tool = shutil.which('bun')
        if apply:
            if tool:
                subprocess.run([tool, 'pm', 'cache', 'rm'], check=True, capture_output=True,
                               timeout=180, env={**os.environ, 'BUN_INSTALL_CACHE_DIR': str(path)})
            else:
                for child in list(path.iterdir()):
                    if child.is_symlink() or not child.is_dir():
                        child.unlink()
                    else:
                        shutil.rmtree(child)
        return 'cleaned' if apply else 'would_clean'
    tool = shutil.which(row['kind'])
    if not tool:
        return 'tool_absent'
    command = ([tool, 'cache', 'clean', '--force', '--cache', str(path)] if row['kind'] == 'npm'
               else [tool, '--no-config', '--offline', 'cache', 'prune', '--ci', '--cache-dir', str(path)])
    if apply:
        subprocess.run(command, check=True, capture_output=True, timeout=180)
    return 'cleaned' if apply else 'would_clean'


def execute(cfg, apply=False, report=None):
    candidates, retained = plan(cfg)
    report = {} if report is None else report
    report.update({'schema': 1, 'mode': 'apply' if apply else 'dry-run', 'status': 'ok',
              'retention_days': cfg['retention_days'], 'candidates': candidates,
              'retained': retained, 'deleted': [], 'deleted_bytes': 0, 'native_caches': []})
    for row in candidates if apply else []:
        path = Path(row['path'])
        local_tree(path)
        references(path, extra_link_roots=cfg['repositories'])
        current = inventory(path)
        if current['signature'] != row['signature']:
            raise Unsafe('candidate_changed')
        if row['kind'] == 'worktree':
            if not worktree_retained(path, row['repo']):
                raise Unsafe('worktree_changed')
            run('git', '-C', row['repo'], 'worktree', 'remove', str(path))
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        report['deleted'].append(row['path'])
        report['deleted_bytes'] += max(0, int(row.get('allocated_bytes', 0)))
    for row in cfg['native_caches']:
        report['native_caches'].append({'path': row['path'], 'result': native_clean(row, apply)})
    return report


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    report = {'status': 'failed', 'mode': 'dry-run' if args.dry_run else 'apply'}
    lock = None
    try:
        if os.geteuid() != 0:
            raise Unsafe('root_required')
        local_tree(CONFIG)
        if not CONFIG.exists():
            report.update(status='skipped', reason='not_enrolled')
        else:
            cfg = configuration(CONFIG)
            if not args.dry_run:
                value = run('timedatectl', 'show', '-p', 'NTPSynchronized', '--value').strip()
                if value != 'yes':
                    raise Unsafe('clock_not_synchronized')
                trusted(STATE, directory=True)
                descriptor = os.open(STATE / 'local-artifacts.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                lock = os.fdopen(descriptor, 'r+')
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o077:
                    raise Unsafe('unsafe_cleanup_lock')
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            execute(cfg, apply=not args.dry_run, report=report)
    except BlockingIOError:
        report.update(status='skipped', reason='cleanup_lock_busy')
    except Exception as error:
        report.update(status='failed', reason=str(error) if isinstance(error, Unsafe) else type(error).__name__)
    finally:
        if lock:
            lock.close()
    report['finished_at'] = time.time()
    if not args.dry_run and report['status'] not in {'skipped'}:
        trusted(STATE, directory=True)
        fd, temporary = tempfile.mkstemp(prefix='.local-artifacts.', dir=STATE)
        with os.fdopen(fd, 'w') as output:
            json.dump(report, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, STATE / 'local-artifacts.json')
    print(json.dumps({key: len(value) if key in {'candidates', 'retained', 'deleted'} else value
                      for key, value in report.items()}, ensure_ascii=False))
    return 1 if report['status'] == 'failed' else 0


if __name__ == '__main__':
    raise SystemExit(main())
