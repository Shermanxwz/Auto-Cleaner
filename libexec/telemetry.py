#!/usr/bin/env python3
"""Read-only cleaner status and bounded next-run estimates; Python 3.8+."""
import datetime
import fnmatch
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import time


def command(args, timeout=12):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError('command_failed')
    return p.stdout.strip()


def epoch(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    # Docker reports nanoseconds, but Python 3.8 accepts only microseconds.
    value = re.sub(r'(\.\d{6})\d+', r'\1', value)
    return int(datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp())


def read_json(path):
    p = Path(path)
    if not p.exists():
        return None
    if p.is_symlink() or p.stat().st_size > 4 * 1024 * 1024:
        raise ValueError('unsafe_state')
    return json.loads(p.read_text())


def scheduled_time(properties):
    if properties.get('LoadState') != 'loaded' or properties.get('ActiveState') != 'active':
        return None
    value = properties.get('NextElapseUSecRealtime', '')
    if not value or value in ('n/a', 'infinity'):
        return None
    try:
        # D-Bus gives microseconds since epoch; abbreviations such as CST are ambiguous.
        raw = command(['busctl', 'get-property', 'org.freedesktop.systemd1',
            '/org/freedesktop/systemd1/unit/log_2dcleanup_2etimer',
            'org.freedesktop.systemd1.Timer', 'NextElapseUSecRealtime'])
        kind, micros = raw.split()
        if kind == 't' and int(micros) > 0:
            return int(micros) // 1000000
    except (OSError, RuntimeError, ValueError):
        pass
    # systemctl's pretty date is in the device's own local timezone. Do not
    # hand its CST suffix to GNU date, which may interpret it as US Central.
    match = re.match(r'^\w+ (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', value)
    if not match:
        raise ValueError('unrecognized_schedule_time')
    return int(datetime.datetime.strptime(match.group(1), '%Y-%m-%d %H:%M:%S').timestamp())


def scan_rule(rule, asof, max_entries=50000, budget=8):
    name, root, days, pattern, recent_access, _, excludes = rule.split('|')
    path = Path(root)
    result = {'name': name, 'bytes': 0, 'files': 0, 'partial': False}
    if not path.exists():
        return result
    if path.is_symlink() or path.resolve() != path or not path.is_dir():
        result['partial'] = True
        return result
    base_dev = path.stat().st_dev
    excluded = set(excludes.split(',')) if excludes else set()
    # GNU find -mmin +N requires the whole minute after N, not merely N seconds.
    cutoff = asof - int(days) * 86400 - 60
    pending, count, deadline = [path], 0, time.monotonic() + budget
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(str(directory)) as entries:
                for item in entries:
                    count += 1
                    if count > max_entries or time.monotonic() > deadline:
                        result['partial'] = True
                        return result
                    p = Path(item.path)
                    if p.relative_to(path).parts[0] in excluded:
                        continue
                    s = item.stat(follow_symlinks=False)
                    if s.st_dev != base_dev or stat.S_ISLNK(s.st_mode):
                        continue
                    if stat.S_ISDIR(s.st_mode):
                        if not os.path.ismount(str(p)):
                            pending.append(p)
                    elif (stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and
                            not item.name.endswith('.lock') and fnmatch.fnmatchcase(item.name, pattern) and
                            s.st_mtime < cutoff and (recent_access != '1' or s.st_atime < cutoff)):
                        result['bytes'] += s.st_blocks * 512
                        result['files'] += 1
        except (OSError, ValueError):
            result['partial'] = True
    return result


class DockerConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect('/var/run/docker.sock')


def docker_usage():
    conn = DockerConnection('localhost', timeout=10)
    try:
        conn.request('GET', '/system/df')
        response = conn.getresponse()
        data = response.read(8 * 1024 * 1024 + 1)
        if response.status != 200 or len(data) > 8 * 1024 * 1024:
            raise RuntimeError('docker_inventory_unavailable')
        return json.loads(data)
    finally:
        conn.close()


def package_cache_bytes(path):
    root = Path(path)
    if root.is_symlink() or root.resolve() != root:
        raise ValueError('redirected_package_cache')
    device, total, count, deadline = root.stat().st_dev, 0, 0, time.monotonic() + 8
    for base, dirs, files in os.walk(str(root), followlinks=False):
        dirs[:] = [d for d in dirs if not Path(base, d).is_symlink() and Path(base, d).stat().st_dev == device]
        for name in files:
            count += 1
            if count > 50000 or time.monotonic() > deadline:
                raise ValueError('package_cache_scan_limit')
            s = Path(base, name).lstat()
            if (name != 'lock' and not name.endswith('.lock') and stat.S_ISREG(s.st_mode)
                    and s.st_nlink == 1 and s.st_dev == device):
                total += s.st_blocks * 512
    return total


def image_bounds(images, history, keep, policy, asof):
    lower, upper, count = 0, 0, 0
    for image in images:
        ident, tags = image.get('Id'), sorted(image.get('RepoTags') or [])
        if (image.get('Containers', 0) != 0 or ident in keep or any(t in keep for t in tags) or
                (image.get('Labels') or {}).get('log-cleanup.keep') == 'true'):
            continue
        previous = (history or {}).get('images', {}).get(ident, {})
        since, seen = previous.get('unused_since'), previous.get('last_seen')
        if (previous.get('tags') != tags or not isinstance(since, (int, float)) or
                not isinstance(seen, (int, float)) or since > seen or seen > asof or asof - seen > 14 * 86400):
            continue
        rollback = tags and all(re.search(r':(?:before-|backup-|rollback-|candidate-|previous-|pre-)', t) for t in tags)
        if asof - since < (7 if rollback else policy['image_days']) * 86400:
            continue
        size, shared = max(0, image.get('Size', 0)), image.get('SharedSize', -1)
        lower += max(0, size - shared) if shared >= 0 else 0
        upper += size
        count += 1
    return lower, upper, count


def estimate(policy, asof):
    rows = [scan_rule(rule, asof) for rule in policy['clean_rules']]
    lower = upper = sum(row['bytes'] for row in rows)
    partial = any(row['partial'] for row in rows)
    notes = ['基于当前已有文件和引用，按下次计划时间判断保留期；不包含未来新增数据']
    if policy['package_cache']:
        busy = subprocess.run(['pgrep', '-x', 'apt|apt-get|dpkg|dnf|yum|rpm'], capture_output=True).returncode == 0
        if busy:
            partial = True
            notes.append('包管理器正在运行，下载缓存未计入')
        else:
            for kind, path in [('apt-get', '/var/cache/apt/archives'), ('dnf', '/var/cache/dnf')]:
                if shutil.which(kind) and Path(path).is_dir():
                    try:
                        # Do not count empty directory blocks or package-manager locks.
                        amount = package_cache_bytes(path)
                        lower += amount
                        upper += amount
                    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                        partial = True
                        notes.append('部分软件缓存无法计量')
    if policy.get('npm_cache') and policy.get('npm_binary'):
        cache_root = Path(policy['npm_cache_dir'])
        cacache = cache_root / '_cacache'
        if cache_root.is_dir() and not cache_root.is_symlink() and cacache.is_dir():
            try:
                proc = subprocess.run(['ps', '-eo', 'comm='], capture_output=True,
                                      text=True, timeout=8)
                if proc.returncode:
                    raise RuntimeError('process_inventory_unavailable')
                if any(re.match(r'^(npm|npx)( |$)', line.strip()) for line in proc.stdout.splitlines()):
                    partial = True
                    notes.append('npm 或 npx 正在运行，npm 缓存未计入')
                else:
                    amount = package_cache_bytes(cacache)
                    lower += amount
                    upper += amount
                    notes.append('npm 下载缓存按当前大小估算')
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                partial = True
                notes.append('npm 下载缓存无法计量')
    if policy['docker'] and Path('/var/run/docker.sock').exists():
        try:
            usage = docker_usage()
            keep_path = Path('/etc/log-cleanup/keep-images')
            if keep_path.is_symlink():
                raise ValueError('unsafe_keep_refs')
            keep = {s.strip() for s in keep_path.read_text().splitlines() if s.strip() and not s.lstrip().startswith('#')} if keep_path.exists() else set()
            history = read_json(Path(policy['state_dir']) / 'images-unused.json')
            lo, hi, _ = image_bounds(usage.get('Images') or [], history, keep, policy, asof)
            docker_lower, docker_upper = lo, hi
            cache = usage.get('BuildCache') or []
            limit = int(re.match(r'([0-9]+)', policy['cache_budget']).group(1)) * (10**9 if policy['cache_budget'].endswith('GB') else 10**6)
            total = sum(max(0, r.get('Size', 0)) for r in cache)
            retention = int(policy['cache_age'][:-1]) * 3600
            age = int((policy['cache_budget_age'] if total > limit else policy['cache_age'])[:-1]) * 3600
            for row in cache:
                used = epoch(row.get('LastUsedAt') or row.get('CreatedAt'))
                if not row.get('InUse') and used and used < asof - age:
                    size = max(0, row.get('Size', 0))
                    docker_upper += size
                    if not row.get('Shared', True) and used < asof - retention:
                        docker_lower += size
            lower += docker_lower
            upper += docker_upper
            notes.append('Docker 共享层按范围估计，不将镜像逻辑大小当作必然释放量')
        except (OSError, RuntimeError, ValueError, TypeError):
            partial = True
            notes.append('Docker 预估不可用，未计入')
    if policy['journal'] or policy['tmpfiles'] or policy['host_plugins']:
        partial = True
        notes.append('系统日志、tmpfiles 和主机插件等动态项目未计入')
    return {'status': 'partial' if partial else 'ok', 'lower_bytes': lower, 'upper_bytes': upper,
            'as_of': asof, 'generated_at': int(time.time()), 'notes': notes,
            'counted_files': sum(r['files'] for r in rows)}


def last_bytes_summary(previous):
    if not previous:
        return None, 'filesystem_delta'
    deleted = previous.get('deleted_file_bytes')
    if isinstance(deleted, int) and not isinstance(deleted, bool) and deleted >= 0:
        return deleted, 'deleted_file_bytes'
    return previous.get('available_change_bytes'), 'filesystem_delta'


def collect():
    policy = json.loads(command(['/usr/local/bin/log-cleanup.sh', '--print-policy-json']))
    properties = dict(line.split('=', 1) for line in command(['systemctl', 'show', 'log-cleanup.timer',
        '-p', 'LoadState', '-p', 'ActiveState', '-p', 'UnitFileState', '-p', 'NextElapseUSecRealtime']).splitlines() if '=' in line)
    next_run = scheduled_time(properties)
    previous = read_json(Path(policy['state_dir']) / 'last-run.json')
    last_bytes, last_bytes_basis = last_bytes_summary(previous)
    prediction = estimate(policy, next_run) if next_run else {'status': 'unknown', 'lower_bytes': None,
        'upper_bytes': None, 'generated_at': int(time.time()), 'notes': ['定时器未运行或没有下次计划']}
    return {'schema': 1, 'platform': 'linux', 'sampled_at': int(time.time()),
            'last_run_at': previous.get('finished_at') if previous else None,
            'last_status': previous.get('status') if previous else None,
            'last_bytes': last_bytes,
            'last_bytes_basis': last_bytes_basis, 'next_run_at': next_run,
            'schedule_active': properties.get('ActiveState') == 'active', 'estimate': prediction}


if __name__ == '__main__':
    try:
        print(json.dumps(collect(), ensure_ascii=False))
    except Exception:
        # No raw command output, secret-bearing paths or tracebacks cross the panel boundary.
        print(json.dumps({'schema': 1, 'error': 'cleaner_status_collection_failed'}))
        raise SystemExit(1)
