#!/usr/bin/env python3
"""Optional one-shot repair. Default is read-only; never age-expire real jobs.

Only the four independently diagnosed Claude probe/test origins are eligible.
--apply archives originals outside the sync queue; it never unlinks jobs or
changes Qdrant, real transcripts, monitoring, or normal workspace references.
"""
import argparse
import collections
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import uuid

CLAUDE_HOME = Path('/var/lib/claude-official-web/.claude')
TEST_ROOT = Path('/srv/caw-mcheck')
TEST_CASES = {'coll', 'cb', 'cjson-only', 'c', 'coll2', 'cexp', 'co', 'cboth', 'coll3'}


def signature(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def safe_directory(path):
    if path.resolve(strict=True) != path:
        raise ValueError('symlink directory forbidden')
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('directory must be owner-only')


def read_job(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 65536):
            raise ValueError('unsafe job file')
        raw = source.read(65537)
        if len(raw) != info.st_size or signature(os.fstat(source.fileno())) != signature(info):
            raise ValueError('job changed while reading')
    return raw, signature(info)


def category(job, device):
    if (not isinstance(job, dict) or set(job) != {'agent', 'path', 'session_id', 'source_device'}
            or job['agent'] != 'claude-code' or job['source_device'] != device):
        return None
    session = job['session_id']
    if not isinstance(session, str) or str(uuid.UUID(session)) != session:
        return None
    source = Path(job['path'])
    if (not source.is_absolute() or str(source) != job['path'] or '..' in source.parts
            or source.name != session + '.jsonl' or source.resolve(strict=False) != source):
        return None
    projects = CLAUDE_HOME / 'projects'
    fixed = {
        projects / '-opt-codex-monitor': 'api-monitor-probe',
        projects / '-var-lib-claude-official-web--local-state-claude-official-web-account': 'account-probe',
        projects / '-tmp-caw-usage-check-usage-probe': 'temporary-usage-probe',
    }
    kind = fixed.get(source.parent)
    if kind is None and source.is_relative_to(TEST_ROOT):
        parts = source.relative_to(TEST_ROOT).parts
        if (len(parts) == 5 and parts[0] in TEST_CASES and parts[1:3] == ('.claude', 'projects')
                and parts[3].startswith('-srv-caw-mcheck-' + parts[0] + '-projects-')):
            kind = 'integration-test'
    if not kind:
        return None
    try:
        source.lstat()
    except FileNotFoundError:
        return kind
    return None


def scan(spool, device):
    safe_directory(spool)
    jobs = spool / 'transcript-jobs'
    safe_directory(jobs)
    candidates, retained = [], []
    for path in sorted(jobs.glob('*.json')):
        raw, version = read_job(path)
        record = {'name': path.name, 'sha256': hashlib.sha256(raw).hexdigest(), 'signature': version}
        try:
            job = json.loads(raw)
            kind = category(job, device)
            if kind:
                expected = hashlib.sha256(f"claude-code:{job['session_id']}:{Path(job['path']).resolve()}".encode()).hexdigest()
                if path.name != expected + '.json':
                    kind = None
        except (ValueError, TypeError, KeyError, OSError):
            kind = None
        if kind:
            record.update(category=kind, job=job)
            candidates.append(record)
        else:
            retained.append(record)
    return {'schema': 1, 'spool': str(spool), 'source_device': device,
            'candidates': candidates, 'retained': retained}


def fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def archive(spool, device, expected_count):
    safe_directory(spool)
    with contextlib.ExitStack() as stack:
        for name in ('.transcript-materialize.lock', '.transcript-jobs.lock'):
            fd = os.open(spool / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            handle = stack.enter_context(os.fdopen(fd, 'r+'))
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
                raise ValueError('unsafe queue lock')
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = scan(spool, device)
        if len(plan['candidates']) != expected_count:
            raise ValueError('candidate count changed; review a new dry-run')
        if not plan['candidates']:
            return plan, None
        root = spool / 'retired-transcript-jobs'
        root.mkdir(mode=0o700, exist_ok=True)
        safe_directory(root)
        run = root / (dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:8])
        run.mkdir(mode=0o700)
        manifest = run / 'manifest.json'
        # Persist the complete recovery index before the first atomic rename.
        with manifest.open('x') as output:
            os.fchmod(output.fileno(), 0o600)
            json.dump(plan, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        fsync_directory(run)
        fsync_directory(root)
        if scan(spool, device) != plan:
            raise ValueError('queue changed during preflight; nothing moved')
        jobs = spool / 'transcript-jobs'
        for record in plan['candidates']:
            path = jobs / record['name']
            raw, version = read_job(path)
            if (version != record['signature'] or hashlib.sha256(raw).hexdigest() != record['sha256']
                    or category(json.loads(raw), device) != record['category']):
                raise ValueError('source/job changed; stop and inspect recovery manifest')
            os.rename(path, run / record['name'])
        fsync_directory(jobs)
        fsync_directory(run)
        for record in plan['retained']:
            raw, version = read_job(jobs / record['name'])
            if version != record['signature'] or hashlib.sha256(raw).hexdigest() != record['sha256']:
                raise ValueError('retained job changed unexpectedly')
        return plan, run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--spool-dir', type=Path, default=Path(str(Path.home() / '.memorybridge/spool')))
    parser.add_argument('--source-device', default=socket.gethostname())
    parser.add_argument('--apply', action='store_true', help='archive only after explicit operator approval')
    parser.add_argument('--expect-count', type=int, help='required exact preflight count for --apply')
    args = parser.parse_args()
    if args.apply:
        if args.expect_count is None or args.expect_count < 0:
            parser.error('--apply requires --expect-count from a reviewed dry-run')
        plan, run = archive(args.spool_dir, args.source_device, args.expect_count)
    else:
        plan, run = scan(args.spool_dir, args.source_device), None
    print(json.dumps({'mode': 'archive' if args.apply else 'dry-run',
                      'eligible': len(plan['candidates']), 'retained': len(plan['retained']),
                      'categories': dict(collections.Counter(x['category'] for x in plan['candidates'])),
                      'archive': str(run) if run else None}, sort_keys=True))


if __name__ == '__main__':
    main()
