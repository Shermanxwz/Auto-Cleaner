#!/usr/bin/env python3
"""Local-only backup GC: bounded allowlists, seven-day grace, no cloud mutations.

Reclaims, after a seven-day grace and only with proof that nothing is lost:
  * duplicate/derived repair and staging artifacts (identical canonical copy kept);
  * restored scratch storage of finalized repair runs and failed isolated scope
    checks (the newest two failures are kept for diagnosis until fourteen days old);
  * bulky snapshot copies left in finalized repair runs once they are fourteen
    days old, even when no identical copy remains (reports, logs and hash
    files of the run are kept);
  * orphan local Qdrant snapshots of production collections that a newer,
    verified cloud backup supersedes (newest two per collection always kept);
  * snapshot directories of Qdrant collections that no longer exist.
"""
import argparse
from contextlib import ExitStack
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

REPAIR = Path('/var/lib/memorybridge-repair')
STAGES = [Path('/var/lib/memorybridge-backup/staging'),
          Path('/var/lib/qdrant-archive-backup/staging')]
SNAPSHOTS = Path('/opt/qdrant/snapshots')
STATE = Path('/var/lib/memorybridge-backup-gc')
LOCKS = ['/run/lock/memorybridge-backup-gc.lock', '/run/lock/memorybridge-backup.lock',
         '/run/lock/qdrant-archive-backup.lock', '/run/lock/memorybridge-service-backup.lock']
UNITS = ['memorybridge-cloud-backup.service', 'memorybridge-service-backup.service',
         'qdrant-archive-backup.service']
EXCLUDED = {'raw-export-permission-hold', 'service-upload-hold', 'rollback', '.git'}
STORAGE = re.compile(r'(?:restore/(?:source-storage|e2e-storage)|restore-final/storage|'
                     r'restore-local-final-[0-9]{8}T[0-9]{4}Z/(?:baseline|recovery)/storage|'
                     r'(?:baseline|recovery)/storage)\Z')
CONFIG_SCAN_ROOTS = ['/etc/systemd/system', '/etc/cron.d', '/etc/crontab', '/var/spool/cron/crontabs',
                     '/usr/local/bin', '/usr/local/sbin', '/usr/local/libexec', '/opt/memorybridge/scripts']
STATUS_DIR = Path('/var/lib/memorybridge/archive/backup-status')
ARCHIVE_PROTECTED = Path('/var/lib/qdrant-archive-backup/protected_snapshot')
# Production collection -> backup job whose success receipt proves a cloud copy.
PRODUCTION = {'memorybridge_raw': 'memorybridge', 'memorybridge_meta': 'memorybridge',
              'archive_memory': 'archive'}
KEEP_LOCAL_SNAPSHOTS = 2
# Snapshot copies inside a finalized repair run are scratch inputs of an already
# accepted drill; the run's reports and hashes stay as the evidence.
REPAIR_EXPIRY_DAYS = 14
EXPIRING_PARENTS = {'input', 'source-input', 'replica-input', 'local-postcapture', 'cloud-input'}
QDRANT_URL = os.getenv('MEMORYBRIDGE_BACKUP_QDRANT_URL', 'http://127.0.0.1:6333').rstrip('/')
QDRANT_API_KEY = os.getenv('MEMORYBRIDGE_BACKUP_QDRANT_API_KEY', '')
SNAPSHOT_NAME = re.compile(r'[A-Za-z0-9_.-]{1,200}\.snapshot\Z')
COLLECTION_NAME = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
SNAPSHOT_STAMP = re.compile(r'-([0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2})\.snapshot\Z')
STAGE_TEMP = re.compile(r'(?:memorybridge-meta-[A-Za-z0-9_]{8}|previous-latest-[0-9a-f]{32}\.json|'
                        r'age-readback-[0-9a-f]{32}(?:\.decrypted)?)\Z')
STAGE_BLOB = re.compile(r'(?:(?P<collection>[a-z][a-z0-9_]{0,63})--)?'
                        r'(?P<snapshot>[A-Za-z0-9_.-]{1,200}\.snapshot)--[0-9a-f]{32}(?:\.age)?\Z')
STALE_FILE = re.compile(r'[A-Za-z0-9_.-]{1,240}\.snapshot(?:\.checksum)?\Z')
DAY = 86400
SCOPE_IMAGE = 'sha256:75eab8c4ba42096724fdcfde8b4de0b5713d529dde32f285a1f86fdcb2c9e50c'


def call(*args):
    return subprocess.check_output(args, text=True, timeout=45)


class QdrantMissing(Exception):
    pass


def qdrant(method, path):
    headers = {'Accept': 'application/json'}
    if QDRANT_API_KEY:
        headers['api-key'] = QDRANT_API_KEY
    request = urllib.request.Request(QDRANT_URL + path, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read(4 * 1024 * 1024))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise QdrantMissing(path) from exc
        raise


def collection_url(name):
    if not COLLECTION_NAME.fullmatch(name):
        raise RuntimeError('invalid_collection_name')
    return '/collections/' + urllib.parse.quote(name, safe='')


def snapshot_rows(collection):
    rows = qdrant('GET', collection_url(collection) + '/snapshots').get('result')
    if not isinstance(rows, list):
        raise RuntimeError('qdrant_snapshot_list_invalid')
    return {r['name']: r for r in rows if isinstance(r, dict) and isinstance(r.get('name'), str)}


def live_collections():
    rows = qdrant('GET', '/collections').get('result', {}).get('collections')
    if not isinstance(rows, list):
        raise RuntimeError('qdrant_collection_list_invalid')
    return {r['name'] for r in rows if isinstance(r, dict) and isinstance(r.get('name'), str)}


def collection_absent(name):
    try:
        qdrant('GET', collection_url(name))
    except QdrantMissing:
        return True
    return False


def utc(text):
    value = dt.datetime.fromisoformat(str(text).replace('Z', '+00:00'))
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.timestamp()


def trusted_json(path, limit=262144):
    s = path.lstat()
    if (not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o022
            or s.st_size > limit):
        raise RuntimeError('untrusted_receipt')
    return json.loads(path.read_text())


def backup_proof(collection):
    """Newest verified cloud copy of a production collection, or None."""
    receipt = STATUS_DIR / (PRODUCTION[collection] + '.json')
    try:
        data = trusted_json(receipt)
    except (OSError, ValueError, RuntimeError):
        return None
    success = data.get('last_success') if data.get('schema') == 1 else None
    entry = (success or {}).get('collections', {}).get(collection) if isinstance(success, dict) else None
    if not isinstance(entry, dict) or not SNAPSHOT_NAME.fullmatch(str(entry.get('snapshot', ''))):
        return None
    if not re.fullmatch('[0-9a-f]{64}', str(entry.get('sha256', ''))):
        return None
    stamp = SNAPSHOT_STAMP.search(entry['snapshot'])
    try:
        verified = min(utc(success['recorded_at']), utc(entry['verified_at']))
        created = dt.datetime.strptime(stamp.group(1), '%Y-%m-%d-%H-%M-%S').replace(
            tzinfo=dt.timezone.utc).timestamp() if stamp else None
    except (KeyError, TypeError, ValueError):
        return None
    if created is None or created > verified:
        return None
    return {'receipt': str(receipt), 'receipt_signature': signature(receipt),
            'snapshot': entry['snapshot'], 'created_at': created, 'verified_at': verified}


def protected_baseline():
    """The Archive restore baseline; None when it cannot be established."""
    try:
        if ARCHIVE_PROTECTED.is_symlink() or ARCHIVE_PROTECTED.stat().st_size > 4096:
            return None
        name = ARCHIVE_PROTECTED.read_text().strip()
    except OSError:
        return None
    return name if SNAPSHOT_NAME.fullmatch(name) else None


def snapshot_file(collection, name):
    return SNAPSHOTS / collection / name


def production_context(retained):
    """Per production collection: newest verified cloud copy and protected names.

    Collections without a trustworthy receipt, or Archive without its restore
    baseline, are absent: nothing tied to them is reclaimed.
    """
    context = {}
    baseline = protected_baseline()
    for collection in sorted(PRODUCTION):
        proof = backup_proof(collection)
        if proof is None or (collection == 'archive_memory' and baseline is None):
            retained.append({'path': str(SNAPSHOTS / collection), 'reason': 'no_verified_backup_receipt'})
            continue
        try:
            rows = snapshot_rows(collection)
        except QdrantMissing:
            continue
        dated = []
        for name, row in rows.items():
            try:
                dated.append((utc(row['creation_time']), name, row))
            except (KeyError, TypeError, ValueError):
                retained.append({'path': str(snapshot_file(collection, name)), 'reason': 'unknown_creation_time'})
                # An undatable snapshot makes "newest N" unknowable.
                break
        else:
            dated.sort(reverse=True)
            keep = {name for _created, name, _row in dated[:KEEP_LOCAL_SNAPSHOTS]}
            keep |= {proof['snapshot'], baseline or ''}
            context[collection] = {'proof': proof, 'keep': keep, 'dated': dated}
    return context


def snapshot_stamp(name):
    match = SNAPSHOT_STAMP.search(name)
    if not match:
        return None
    return dt.datetime.strptime(match.group(1), '%Y-%m-%d-%H-%M-%S').replace(
        tzinfo=dt.timezone.utc).timestamp()


def stage_kind(path, context):
    """Classify a direct staging child: ('temp', None) or ('superseded', collection)."""
    if path.parent not in STAGES:
        return None, None
    if STAGE_TEMP.fullmatch(path.name):
        return 'temp', None
    match = STAGE_BLOB.fullmatch(path.name)
    if not match:
        return None, None
    snapshot = match.group('snapshot')
    collection = match.group('collection') or snapshot.split('-', 1)[0]
    if match.group('collection') and not snapshot.startswith(collection + '-'):
        return None, None
    item = context.get(collection)
    created = snapshot_stamp(snapshot)
    if item is None or created is None or snapshot in item['keep']:
        return None, None
    if created >= item['proof']['created_at']:
        return None, None
    return 'superseded', collection


def stage_targets(context, cutoff, retained):
    """Leftovers of finished or failed backup runs in the staging roots.

    temp: upload metadata copies, readback downloads and pointer backups, which
    only live for one run. superseded: plaintext/encrypted copies of snapshots
    a newer verified cloud backup supersedes (protected names are excluded).
    """
    targets = []
    for stage in STAGES:
        if not stage.exists():
            continue
        checked(stage)
        for path in sorted(stage.iterdir()):
            if path.is_symlink() or not path.is_file():
                continue
            kind, collection = stage_kind(path, context)
            if kind is None:
                continue
            s = path.lstat()
            if s.st_nlink != 1 or not old(path, cutoff):
                continue
            if kind == 'temp' and s.st_size > 64 * 1024 * 1024:
                retained.append({'path': str(path), 'reason': 'oversized_temp_artifact'})
                continue
            targets.append({'path': str(path), 'kind': 'stale_stage_' + kind, 'collection': collection,
                            'signature': signature(path), 'sha256': digest(path),
                            'allocated_bytes': s.st_blocks * 512})
    return targets


def orphan_snapshots(context, cutoff, retained):
    """Local production snapshots that a newer verified cloud backup supersedes.

    The backup jobs delete their own snapshot only after a fully verified run;
    failed or partial runs leave theirs behind indefinitely. Kept regardless:
    the newest KEEP_LOCAL_SNAPSHOTS per collection, the snapshot named by the
    success receipt, and the Archive protected baseline. A collection without a
    trustworthy receipt (or Archive without its baseline) is skipped entirely.
    """
    targets = []
    for collection, item in sorted(context.items()):
        proof, keep = item['proof'], item['keep']
        for created, name, row in item['dated']:
            path = snapshot_file(collection, name)
            if name in keep or not SNAPSHOT_NAME.fullmatch(name):
                continue
            # Superseded: the verified cloud copy was captured after this one.
            if not (created < cutoff and created < proof['created_at']):
                continue
            try:
                checked(path)
                s = path.lstat()
            except (OSError, RuntimeError):
                retained.append({'path': str(path), 'reason': 'snapshot_file_missing_or_unsafe'})
                continue
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or not old(path, cutoff):
                retained.append({'path': str(path), 'reason': 'snapshot_file_recent_or_linked'})
                continue
            if row.get('size') != s.st_size:
                retained.append({'path': str(path), 'reason': 'snapshot_size_mismatch'})
                continue
            targets.append({'path': str(path), 'kind': 'orphan_production_snapshot',
                            'collection': collection, 'snapshot': name,
                            'signature': signature(path), 'sha256': digest(path),
                            'created_at': created, 'superseded_by': proof,
                            'allocated_bytes': s.st_blocks * 512})
    return targets


def stale_snapshot_dirs(cutoff, retained):
    """Snapshot directories whose Qdrant collection no longer exists."""
    targets = []
    if not SNAPSHOTS.exists():
        return targets
    checked(SNAPSHOTS)
    live = live_collections()
    for folder in sorted(SNAPSHOTS.iterdir()):
        # "tmp" is Qdrant's own scratch area for snapshot creation/upload.
        if (folder.is_symlink() or not folder.is_dir() or folder.name in live
                or folder.name in PRODUCTION or folder.name == 'tmp'
                or not COLLECTION_NAME.fullmatch(folder.name)):
            continue
        try:
            inventory = storage_inventory(folder, cutoff)
        except RuntimeError:
            retained.append({'path': str(folder), 'reason': 'stale_snapshots_recent_or_special'})
            continue
        names = [Path(x) for x in inventory if Path(x) != folder]
        if any(p.parent != folder or not STALE_FILE.fullmatch(p.name) for p in names):
            retained.append({'path': str(folder), 'reason': 'unexpected_content'})
            continue
        if not collection_absent(folder.name):
            continue
        targets.append({'path': str(folder), 'kind': 'stale_collection_snapshots',
                        'collection': folder.name, 'inventory': inventory,
                        'allocated_bytes': sum(Path(x).lstat().st_blocks * 512 for x in inventory)})
    return targets


def under(path, root):
    return path == root or root in path.parents


def signature(path):
    s = path.lstat()
    return [s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_size,
            s.st_mtime_ns, s.st_ctime_ns, s.st_nlink]


def checked(path):
    for p in [path, *path.parents]:
        if p.is_symlink():
            raise RuntimeError('symlink_or_symlink_ancestor')
    # systemd's ReadWritePaths creates bind mounts at these exact roots.
    allowed_roots = {REPAIR, SNAPSHOTS, *STAGES}
    if path.resolve() != path or (path.is_mount() and path not in allowed_roots):
        raise RuntimeError('unexpected_mount_or_resolution')
    if path.stat().st_dev != Path('/').stat().st_dev:
        raise RuntimeError('not_on_local_root_filesystem')


def files(root):
    if not root.exists():
        return []
    checked(root)
    result = []
    for base, dirs, names in os.walk(root, followlinks=False):
        folder = Path(base)
        for name in list(dirs):
            p = folder / name
            if name in EXCLUDED or p.is_symlink() or p.is_mount():
                dirs.remove(name)
        for name in names:
            p = folder / name
            if stat.S_ISREG(p.lstat().st_mode):
                result.append(p)
                if len(result) > 50000:
                    raise RuntimeError('bounded_inventory_limit_exceeded')
    return result


def digest(path):
    checked(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as source:
        before = signature(path)
        if not stat.S_ISREG(before[2]):
            raise RuntimeError('not_regular_file')
        h = hashlib.sha256()
        for block in iter(lambda: source.read(4 * 1024 * 1024), b''):
            h.update(block)
        if signature(path) != before or os.fstat(source.fileno()).st_ino != before[1]:
            raise RuntimeError('file_changed_during_hash')
    return h.hexdigest()


def old(path, cutoff):
    s = path.lstat()
    return max(s.st_mtime, s.st_ctime) < cutoff


def blob(path):
    return path.name.endswith(('.snapshot', '.snapshot.age')) or '.snapshot--' in path.name


def repair_complete(run):
    for name, marker in [('INDEPENDENT_CLOUD_RECOVERY_REPORT.md', 'Result: PASS'),
                         ('ARCHIVAL_REPAIR_ACCEPTANCE.md', 'Finalized:')]:
        p = run / name
        if p.is_file() and not p.is_symlink() and p.stat().st_size <= 131072:
            if marker in p.read_text():
                return True
    return False


def file_eligible(path):
    if any(under(path, stage) for stage in STAGES):
        return any(path.parent == stage for stage in STAGES) and (
            blob(path) or path.name.startswith('age-readback-'))
    if not under(path, REPAIR) or any(part in EXCLUDED for part in path.parts):
        return False
    relative = path.relative_to(REPAIR)
    if len(relative.parts) < 3 or not repair_complete(REPAIR / relative.parts[0]):
        return False
    return (path.name.endswith('.sort.sqlite3') or
            (path.parent.name in {'input', 'source-input', 'replica-input', 'local-postcapture'}
             and blob(path)))


def expired_eligible(path):
    if not under(path, REPAIR) or any(part in EXCLUDED for part in path.parts):
        return False
    relative = path.relative_to(REPAIR)
    return (len(relative.parts) >= 3 and repair_complete(REPAIR / relative.parts[0])
            and path.parent.name in EXPIRING_PARENTS and blob(path))


def storage_inventory(path, cutoff):
    checked(path)
    entries = [path, *path.rglob('*')]
    result = {}
    for item in entries:
        checked(item)
        s = item.lstat()
        if not (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode)) or not old(item, cutoff):
            raise RuntimeError('storage_not_idle_or_contains_special_files')
        result[str(item)] = signature(item)
        if len(result) > 50000:
            raise RuntimeError('bounded_storage_limit_exceeded')
    return result


def plan(retention_days=7, expiry_days=None):
    cutoff = time.time() - retention_days * DAY
    expiry_cutoff = time.time() - (REPAIR_EXPIRY_DAYS if expiry_days is None else expiry_days) * DAY
    snapshot_retained = []
    context = production_context(snapshot_retained)
    snapshot_targets = (orphan_snapshots(context, cutoff, snapshot_retained) +
                        stale_snapshot_dirs(cutoff, snapshot_retained) +
                        stage_targets(context, cutoff, snapshot_retained))
    leaving = [Path(r['path']) for r in snapshot_targets]
    repair_files = files(REPAIR)
    stage_files = [p for stage in STAGES for p in files(stage)]
    potential = [p for p in repair_files + stage_files if file_eligible(p) and old(p, cutoff)
                 and p not in leaving]
    directories = []
    for run in sorted(REPAIR.iterdir()) if REPAIR.exists() else []:
        if run.is_symlink() or not run.is_dir() or not repair_complete(run):
            continue
        for base, dirs, _names in os.walk(run, followlinks=False):
            folder = Path(base)
            dirs[:] = [n for n in dirs if n not in EXCLUDED and not (folder / n).is_symlink()
                       and not (folder / n).is_mount()]
            if STORAGE.fullmatch(str(folder.relative_to(run))):
                dirs[:] = []
                directories.append(folder)
    # Failed isolated-check storage is disposable only with explicit removal
    # evidence. Keep the newest two failures for diagnosis, but only until they
    # reach the fourteen-day expiry; the receipt and logs always stay.
    evidence = []
    for receipt in stage_files:
        if (receipt.name != 'result.json'
                or not re.fullmatch(r'snapshot-scope-[0-9a-f]{32}', receipt.parent.name)
                or not re.fullmatch(r'scope-evidence-[0-9a-f]{32}', receipt.parent.parent.name)):
            continue
        if receipt.stat().st_size > 65536:
            continue
        data = json.loads(receipt.read_text())
        if (data.get('schema') == 1 and data.get('ok') is False
                and data.get('temporary_container_removed') is True
                and data.get('network') == 'none' and data.get('qdrant_image') == SCOPE_IMAGE
                and data.get('evidence_dir') == str(receipt.parent)
                and re.fullmatch('[0-9a-f]{64}', str(data.get('snapshot_sha256', '')))):
            evidence.append((receipt.stat().st_mtime, receipt.parent / 'storage'))
    directories += [p for rank, (_stamp, p) in enumerate(sorted(evidence, reverse=True))
                    if p.is_dir() and (rank >= 2 or old(p.parent / 'result.json', expiry_cutoff))]
    targets, retained = list(snapshot_targets), list(snapshot_retained)
    # Canonical cloud-input copies and every production snapshot are protected.
    canonical = [p for p in repair_files if p.parent.name == 'cloud-input' and blob(p)]
    # A snapshot about to be reclaimed can never serve as the surviving copy.
    canonical += [p for p in files(SNAPSHOTS) if p.name.endswith('.snapshot')
                  and not any(under(p, gone) for gone in leaving)]
    canonical += [p for p in stage_files if p.parent in STAGES and blob(p) and p not in leaving]
    identities = {}
    sizes = {p.stat().st_size for p in potential if not p.name.endswith('.sort.sqlite3')}
    for p in canonical:
        if p.stat().st_size in sizes:
            identities.setdefault((p.stat().st_size, digest(p)), p)
    for p in potential:
        checked(p)
        if p.stat().st_nlink != 1:
            retained.append({'path': str(p), 'reason': 'hardlinked_file'})
            continue
        record = {'path': str(p), 'signature': signature(p), 'allocated_bytes': p.stat().st_blocks * 512}
        if p.name.endswith('.sort.sqlite3'):
            record.update(kind='derived_sort_cache', sha256=digest(p))
        else:
            h = digest(p)
            keeper = identities.get((p.stat().st_size, h))
            if keeper is None or keeper == p:
                retained.append({'path': str(p), 'reason': 'unique_or_unverified_artifact'})
                continue
            record.update(kind='duplicate', sha256=h, keeper=str(keeper), keeper_signature=signature(keeper))
        targets.append(record)
    # Finalized runs keep only their evidence: old snapshot copies go even when
    # nothing identical survives. A copy that still serves as the keeper of a
    # duplicate waits until that duplicate is gone (next run).
    keepers = {r['keeper'] for r in targets if 'keeper' in r}
    planned = {r['path'] for r in targets}
    kept = {r['path'] for r in retained}
    for p in repair_files:
        if (str(p) in keepers or str(p) in planned or not expired_eligible(p)
                or not old(p, expiry_cutoff)):
            continue
        checked(p)
        if p.stat().st_nlink != 1:
            if str(p) not in kept:
                retained.append({'path': str(p), 'reason': 'hardlinked_file'})
            continue
        targets.append({'path': str(p), 'kind': 'expired_repair_blob', 'signature': signature(p),
                        'sha256': digest(p), 'allocated_bytes': p.stat().st_blocks * 512})
        retained[:] = [r for r in retained if r['path'] != str(p)]
    for p in directories:
        try:
            inv = storage_inventory(p, cutoff)
        except RuntimeError:
            continue
        item = {'path': str(p), 'kind': 'disposable_restored_storage', 'inventory': inv,
                'allocated_bytes': sum(Path(x).lstat().st_blocks * 512 for x in inv)}
        if any(under(p, stage) for stage in STAGES):
            proof = p.parent / 'result.json'
            item.update(proof=str(proof), proof_signature=signature(proof), proof_sha256=digest(proof))
        targets.append(item)
    deleted_paths = {r['path'] for r in targets}
    if any(r.get('keeper') in deleted_paths for r in targets):
        raise RuntimeError('keeper_is_also_a_target')
    # Parent trees subsume files: never unlink a child and then claim unchanged
    # preflight inventory for its parent directory.
    directory_paths = [Path(r['path']) for r in targets if 'inventory' in r]
    targets = [r for r in targets if not any(Path(r['path']) != d and under(Path(r['path']), d)
                                             for d in directory_paths)]
    return targets, retained


def qdrant_store_mount(mount):
    # Qdrant's own storage/snapshot bind mounts contain every snapshot; they are
    # not a reference to one. Its snapshot API (or 404) is the authority there.
    return (Path(mount.get('Source', '')) in {SNAPSHOTS, SNAPSHOTS.parent}
            and str(mount.get('Destination', '')).startswith('/qdrant/'))


def inspect_runtime(targets):
    paths = [Path(r['path']) for r in targets]
    snapshot_paths = {Path(r['path']) for r in targets if under(Path(r['path']), SNAPSHOTS)}
    ids = call('docker', 'ps', '-aq').split()
    containers = json.loads(call('docker', 'inspect', *ids)) if ids else []
    for c in containers:
        for mount in c.get('Mounts', []):
            source = Path(mount['Source'])
            for p in paths:
                if p in snapshot_paths and qdrant_store_mount(mount) and under(p, source):
                    continue
                if under(source, p) or under(p, source):
                    raise RuntimeError('container_mount_reference')
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        try:
            links = [proc / x for x in ('cwd', 'root', 'exe')] + list((proc / 'fd').iterdir())
            for link in links:
                try:
                    used = Path(os.readlink(link).removesuffix(' (deleted)'))
                except FileNotFoundError:
                    continue
                if used.is_absolute() and any(under(used, p) for p in paths):
                    raise RuntimeError('active_process_reference')
            maps = (proc / 'maps').read_text()
            if any(str(p) in maps for p in paths):
                raise RuntimeError('active_memory_map_reference')
            arguments = (proc / 'cmdline').read_bytes().replace(b'\0', b' ')
            if any(os.fsencode(p) in arguments for p in paths):
                raise RuntimeError('active_process_arguments_reference')
        except FileNotFoundError:
            continue
    if paths:
        args = ['rg', '--json', '--hidden', '-F', '-g', '!memorybridge-backup-gc.py']
        for p in paths:
            args.extend(['-e', str(p)])
        roots = [p for p in CONFIG_SCAN_ROOTS if Path(p).exists()]
        found = subprocess.run([*args, '--', *roots], capture_output=True, text=True, timeout=60)
        if found.returncode != 1:
            raise RuntimeError('configuration_reference_or_scan_error')
    return {'running_containers': {c['Id']: c['State']['StartedAt'] for c in containers if c['State']['Running']},
            'units': call('systemctl', 'show', *UNITS, '-p', 'Id', '-p', 'ActiveState',
                          '-p', 'SubState', '-p', 'Result', '-p', 'ExecMainStatus')}


def validate(record, cutoff, expiry_cutoff=None):
    path = Path(record['path'])
    checked(path)
    if record['kind'] == 'expired_repair_blob':
        if expiry_cutoff is None:
            expiry_cutoff = time.time() - REPAIR_EXPIRY_DAYS * DAY
        if (not expired_eligible(path) or not old(path, expiry_cutoff)
                or signature(path) != record['signature'] or digest(path) != record['sha256']
                or path.stat().st_nlink != 1):
            raise RuntimeError('expired_blob_changed_since_plan')
        return
    if record['kind'] == 'orphan_production_snapshot':
        proof = record['superseded_by']
        current = backup_proof(record['collection'])
        if current is None or current['created_at'] < proof['created_at']:
            raise RuntimeError('backup_receipt_regressed')
        if (path != snapshot_file(record['collection'], record['snapshot'])
                or record['snapshot'] not in snapshot_rows(record['collection'])
                or record['snapshot'] in {current['snapshot'], protected_baseline()}
                or signature(path) != record['signature'] or digest(path) != record['sha256']
                or not old(path, cutoff)):
            raise RuntimeError('snapshot_changed_since_plan')
        return
    if record['kind'] in {'stale_stage_temp', 'stale_stage_superseded'}:
        kind, collection = stage_kind(path, production_context([]))
        if ('stale_stage_' + str(kind) != record['kind'] or collection != record['collection']
                or signature(path) != record['signature'] or digest(path) != record['sha256']
                or not old(path, cutoff)):
            raise RuntimeError('stage_artifact_changed_since_plan')
        return
    if record['kind'] == 'stale_collection_snapshots':
        if (path.parent != SNAPSHOTS or record['collection'] in live_collections()
                or not collection_absent(record['collection'])
                or storage_inventory(path, cutoff) != record['inventory']):
            raise RuntimeError('stale_snapshots_changed_since_plan')
        return
    if 'inventory' in record:
        relative = path.relative_to(REPAIR) if under(path, REPAIR) else None
        allowed = (relative is not None and len(relative.parts) > 1 and
                   repair_complete(REPAIR / relative.parts[0]) and
                   STORAGE.fullmatch(str(Path(*relative.parts[1:]))))
        allowed = allowed or (any(under(path, s) for s in STAGES) and path.name == 'storage'
                             and re.fullmatch(r'snapshot-scope-[0-9a-f]{32}', path.parent.name))
        if not allowed or storage_inventory(path, cutoff) != record['inventory']:
            raise RuntimeError('storage_changed_since_plan')
        if record.get('proof'):
            proof = Path(record['proof'])
            if (signature(proof) != record['proof_signature'] or digest(proof) != record['proof_sha256']
                    or json.loads(proof.read_text()).get('temporary_container_removed') is not True):
                raise RuntimeError('isolation_removal_evidence_changed')
    else:
        if not file_eligible(path) or not old(path, cutoff) or signature(path) != record['signature']:
            raise RuntimeError('file_changed_since_plan')
        if digest(path) != record['sha256']:
            raise RuntimeError('candidate_checksum_changed')
        if record['kind'] == 'duplicate':
            keeper = Path(record['keeper'])
            if signature(keeper) != record['keeper_signature'] or digest(keeper) != record['sha256']:
                raise RuntimeError('canonical_copy_changed')


def delete_snapshot(item):
    """Qdrant owns its snapshot files: delete through its API, then confirm."""
    url = (collection_url(item['collection']) + '/snapshots/' +
           urllib.parse.quote(item['snapshot'], safe='') + '?wait=true')
    if qdrant('DELETE', url).get('result') is not True:
        raise RuntimeError('qdrant_snapshot_delete_unconfirmed')
    if item['snapshot'] in snapshot_rows(item['collection']) or Path(item['path']).exists():
        raise RuntimeError('qdrant_snapshot_still_present')
    sidecar = Path(item['path'] + '.checksum')
    if sidecar.exists() and not sidecar.is_symlink() and sidecar.parent == Path(item['path']).parent:
        sidecar.unlink()


def clock_unsynchronized():
    """True only when the kernel explicitly reports an unsynchronized clock."""
    try:
        value = subprocess.run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'],
                               capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return value == 'no'


def report(value):
    STATE.mkdir(mode=0o700, exist_ok=True)
    os.chmod(STATE, 0o700)
    p = STATE / f'run-{time.time_ns()}.json'
    encoded = json.dumps(value, ensure_ascii=False, indent=2) + '\n'
    p.write_text(encoded)
    temporary = STATE / '.last-run.tmp'
    temporary.write_text(encoded)
    os.replace(temporary, STATE / 'last-run.json')
    for expired in sorted(STATE.glob('run-*.json'))[:-14]:
        expired.unlink()
    print(json.dumps({k: len(v) if k in {'deleted', 'candidates', 'retained'} else v
                      for k, v in value.items()}, ensure_ascii=False))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    result = {'started_at': time.time(), 'mode': 'apply' if args.apply else 'dry-run',
              'status': 'failed', 'retention_days': 7, 'deleted': [], 'candidates': [],
              'retained': [], 'cloud_operations': 0}
    if clock_unsynchronized():
        # Seven-day ages computed from a clock that is still being corrected
        # are meaningless; the next daily run retries.
        result.update(status='skipped', reason='clock_not_synchronized', finished_at=time.time())
        report(result)
        return 0
    try:
        with ExitStack() as stack:
            for path in LOCKS:
                fd = stack.enter_context(open(path, 'a'))
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            targets, retained = plan()
            result.update(candidates=targets, retained=retained)
            before = inspect_runtime(targets)
            cutoff = time.time() - 7 * DAY
            for item in targets:
                validate(item, cutoff)
            available_before = os.statvfs('/').f_bavail * os.statvfs('/').f_frsize
            if args.apply:
                if inspect_runtime(targets) != before:
                    raise RuntimeError('backup_runtime_changed')
                for item in targets:
                    validate(item, cutoff)
                    if item['kind'] == 'orphan_production_snapshot':
                        delete_snapshot(item)
                    elif 'inventory' in item:
                        if not shutil.rmtree.avoids_symlink_attacks:
                            raise RuntimeError('safe_rmtree_unavailable')
                        shutil.rmtree(item['path'])
                    else:
                        Path(item['path']).unlink()
                    result['deleted'].append(item)
                os.sync()
                # Same read-only checks also pin backup unit/container identities.
                if inspect_runtime([]) != before:
                    raise RuntimeError('backup_runtime_changed_after_cleanup')
            result.update(status='ok', available_change_bytes=(os.statvfs('/').f_bavail * os.statvfs('/').f_frsize
                          - available_before), candidate_allocated_bytes=sum(r['allocated_bytes'] for r in targets))
    except BlockingIOError:
        result.update(status='skipped', reason='backup_or_gc_lock_busy')
    except Exception as exc:
        result.update(reason=type(exc).__name__ + ': ' + str(exc))
    result['finished_at'] = time.time()
    report(result)
    return 1 if result['status'] == 'failed' else 0


if __name__ == '__main__':
    raise SystemExit(main())
