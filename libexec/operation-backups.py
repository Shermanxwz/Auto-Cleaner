#!/usr/bin/env python3
"""Register AI-selected local rollback files; expire every managed job after 7 days.

This tool never decides what to back up and never copies source files itself.
It operates only inside its private directory, not arbitrary *.bak files.
"""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time
import uuid

ROOT = Path('/var/backups/ai-operations')
RETENTION = 7 * 86400
MAX_RUN_SECONDS = 7200
ID = re.compile(r'^(\d{10})-([0-9a-f]{32})$')
LOCAL_FS = {'ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'zfs', 'f2fs', 'overlay'}


class Unsafe(RuntimeError):
    pass


def mounts():
    def decode(value):
        return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)
    rows = []
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left, right = line.split(' - ', 1)
        a, b = left.split(), right.split()
        rows.append((Path(decode(a[4])), b[0], decode(a[3]), a[2]))
    return rows


def beneath(path, parent):
    return path == parent or parent in path.parents


def local_tree(path):
    rows = mounts()  # Read mount topology before traversing any backup content.
    covering = [r for r in rows if beneath(path, r[0])]
    if not covering:
        raise Unsafe('mount_not_found')
    selected = max(covering, key=lambda r: len(r[0].parts))
    if selected[1] not in LOCAL_FS or selected[2] != '/':
        raise Unsafe('nonlocal_or_bind_mount')
    if any(r[0] != selected[0] and r[3] == selected[3] and r[2] == selected[2]
           and len(r[0].parts) < len(selected[0].parts) for r in rows):
        raise Unsafe('duplicate_bind_mount')
    if any(r[0] != path and beneath(r[0], path) for r in rows):
        raise Unsafe('nested_mount')


def secure_directory(path, private=False):
    if not path.is_absolute() or '..' in path.parts:
        raise Unsafe('absolute_canonical_path_required')
    for parent in reversed((path, *path.parents)):
        s = parent.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0:
            raise Unsafe('unsafe_directory_owner_or_type')
        # Root-owned sticky /tmp and /var/tmp are allowed only as ancestors.
        sticky_parent = parent != path and bool(s.st_mode & stat.S_ISVTX)
        if s.st_mode & 0o022 and not sticky_parent:
            raise Unsafe('writable_directory_ancestor')
    if private and path.stat().st_mode & 0o077:
        raise Unsafe('backup_directory_must_be_private')


def write_json(path, value):
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        d = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    finally:
        temporary.unlink(missing_ok=True)


class Backups:
    def __init__(self, root=ROOT):
        self.root = Path(root)

    def prepare(self, create=False):
        local_tree(self.root)  # No path stat/read before ruling out remote mounts.
        secure_directory(self.root.parent)
        try:
            self.root.lstat()
        except FileNotFoundError:
            if not create:
                raise
            self.root.mkdir(mode=0o700)
        secure_directory(self.root, private=True)

    def path(self, ident):
        if not ID.fullmatch(ident):
            raise Unsafe('invalid_backup_id')
        return self.root / ident

    @contextlib.contextmanager
    def locked(self, ident):
        self.prepare()
        directory = self.path(ident)
        secure_directory(directory, private=True)
        fd = os.open(directory / '.lock', os.O_RDWR | os.O_NOFOLLOW)
        try:
            s = os.fstat(fd)
            if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o077 or s.st_nlink != 1:
                raise Unsafe('unsafe_lock')
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Unsafe('backup_busy_retry_next_run') from None
            yield directory
        finally:
            os.close(fd)

    def read(self, directory):
        secure_directory(directory, private=True)
        fd = os.open(directory / 'manifest.json', os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as stream:
            s = os.fstat(stream.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o077 or s.st_size > 16384 or s.st_nlink != 1:
                raise Unsafe('unsafe_manifest')
            row = json.load(stream)
        born = int(ID.fullmatch(directory.name)[1])
        if not isinstance(row, dict) or row.get('schema') != 1 or row.get('id') != directory.name or row.get('created_at') != born or row.get('expires_at') != born + RETENTION or row.get('state') not in ('allocated', 'complete', 'failed'):
            raise Unsafe('invalid_manifest')
        return row

    def new(self, project, reason, now=None):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', project):
            raise Unsafe('invalid_project')
        if not isinstance(reason, str) or not 1 <= len(reason) <= 500:
            raise Unsafe('reason_required_max_500_characters')
        self.prepare(create=True)
        born = int(time.time() if now is None else now)
        ident = str(born) + '-' + uuid.uuid4().hex
        directory = self.path(ident)
        directory.mkdir(mode=0o700)
        (directory / 'content').mkdir(mode=0o700)
        os.close(os.open(directory / '.lock', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        row = dict(schema=1, id=ident, project=project, reason=reason, created_at=born,
                   expires_at=born + RETENTION, state='allocated')
        write_json(directory / 'manifest.json', row)
        return dict(row, content_path=str(directory / 'content'))

    def complete(self, ident):
        with self.locked(ident) as directory:
            row = self.read(directory)
            if time.time() >= row['expires_at']:
                raise Unsafe('backup_expired')
            row['state'] = 'complete'
            write_json(directory / 'manifest.json', row)
            return row

    def run(self, ident, command):
        if not command:
            raise Unsafe('command_required')
        with self.locked(ident) as directory:
            row = self.read(directory)
            seconds = min(MAX_RUN_SECONDS, int(row['expires_at'] - time.time()))
            if seconds <= 0:
                raise Unsafe('backup_expired')
            env = dict(os.environ, OPERATION_BACKUP_DIR=str(directory / 'content'))
            child = subprocess.Popen(command, cwd=directory / 'content', env=env,
                                     start_new_session=True)
            try:
                code = child.wait(timeout=seconds)
            except BaseException:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
                row['state'] = 'failed'
                write_json(directory / 'manifest.json', row)
                raise
            row['state'] = 'complete' if code == 0 else 'failed'
            write_json(directory / 'manifest.json', row)
            return code

    def entries(self):
        local_tree(self.root)
        secure_directory(self.root.parent)
        try:
            self.root.lstat()
        except FileNotFoundError:
            return []
        self.prepare()
        entries = list(self.root.iterdir())
        if len(entries) > 10000:
            raise Unsafe('too_many_backups')
        return entries

    def listing(self):
        return [self.read(p) for p in self.entries() if ID.fullmatch(p.name)]

    def gc(self, apply=False, now=None):
        now = time.time() if now is None else now
        report = dict(schema=1, retention_days=7, checked_at=now, dry_run=not apply,
                      expired=[], deleted=[], errors=[], ignored=0)
        for directory in self.entries():
            # A directory is renamed here only after expiry and a valid receipt
            # have been checked. Finish an interrupted delete even if its
            # manifest or lock was already removed in the previous attempt.
            if directory.name.startswith('.expired-') and ID.fullmatch(directory.name[9:]):
                ident = directory.name[9:]
                try:
                    secure_directory(directory, private=True)
                    if now < int(ID.fullmatch(ident)[1]) + RETENTION:
                        raise Unsafe('deletion_receipt_not_expired')
                    report['expired'].append(ident)
                    self.validate_content(directory)
                    if apply:
                        self.prepare()
                        self.remove(directory)
                        report['deleted'].append(ident)
                except (OSError, ValueError, Unsafe) as error:
                    report['errors'].append(dict(id=ident, error=str(error)))
                continue
            if not ID.fullmatch(directory.name):
                report['ignored'] += 1
                continue
            try:
                with self.locked(directory.name):
                    row = self.read(directory)
                    if now < row['expires_at']:
                        continue
                    report['expired'].append(directory.name)
                    self.validate_content(directory)
                    if apply:
                        # Recheck mount topology and receipt immediately before removal.
                        self.prepare()
                        if self.read(directory) != row:
                            raise Unsafe('manifest_changed')
                        tombstone = self.root / ('.expired-' + directory.name)
                        if tombstone.exists() or tombstone.is_symlink():
                            raise Unsafe('deletion_already_pending')
                        os.rename(directory, tombstone)
                        self.remove(tombstone)
                        report['deleted'].append(directory.name)
            except (OSError, ValueError, Unsafe) as error:
                report['errors'].append(dict(id=directory.name, error=str(error)))
        return report

    def validate_content(self, directory):
        device = directory.lstat().st_dev
        count = 0
        deadline = time.monotonic() + 60
        def visit(path, depth=0):
            nonlocal count
            if depth > 128 or time.monotonic() > deadline:
                raise Unsafe('backup_inventory_limit')
            with os.scandir(path) as entries:
                for entry in entries:
                    count += 1
                    if count > 1000000:
                        raise Unsafe('backup_inventory_limit')
                    s = entry.stat(follow_symlinks=False)
                    if s.st_dev != device:
                        raise Unsafe('cross_filesystem_entry')
                    if stat.S_ISDIR(s.st_mode):
                        visit(entry.path, depth + 1)
                    elif not (stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode)):
                        raise Unsafe('special_file_in_backup')
        visit(directory)

    def remove(self, directory):
        # descriptor-relative unlinking never follows payload symlinks.
        parent = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fd = os.open(directory.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        device = os.fstat(fd).st_dev
        def clear(current):
            for name in os.listdir(current):
                info = os.stat(name, dir_fd=current, follow_symlinks=False)
                if info.st_dev != device:
                    raise Unsafe('filesystem_changed_during_delete')
                if stat.S_ISDIR(info.st_mode):
                    sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
                    try:
                        if os.fstat(sub).st_ino != info.st_ino:
                            raise Unsafe('directory_changed_during_delete')
                        clear(sub)
                    finally:
                        os.close(sub)
                    os.rmdir(name, dir_fd=current)
                else:
                    os.unlink(name, dir_fd=current)
        try:
            clear(fd)
            if os.stat(directory.name, dir_fd=parent, follow_symlinks=False).st_ino != os.fstat(fd).st_ino:
                raise Unsafe('backup_changed_during_delete')
            os.rmdir(directory.name, dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(fd)
            os.close(parent)


def clock_synced():
    result = subprocess.run(['timedatectl', 'show', '--property=NTPSynchronized', '--value'],
                            capture_output=True, text=True, timeout=10)
    return result.returncode == 0 and result.stdout.strip() == 'yes'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    new = commands.add_parser('new')
    new.add_argument('--project', required=True)
    new.add_argument('--reason', required=True)
    commands.add_parser('list')
    complete = commands.add_parser('complete')
    complete.add_argument('id')
    run = commands.add_parser('run')
    run.add_argument('id')
    run.add_argument('argv', nargs=argparse.REMAINDER)
    gc = commands.add_parser('gc')
    modes = gc.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true')
    modes.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('root_required')
    backups = Backups()
    try:
        if args.command in ('new', 'gc') and not clock_synced():
            raise Unsafe('clock_not_synchronized_retry_next_run')
        if args.command == 'new':
            result = backups.new(args.project, args.reason)
        elif args.command == 'complete':
            result = backups.complete(args.id)
        elif args.command == 'list':
            result = backups.listing()
        elif args.command == 'run':
            command = args.argv[1:] if args.argv[:1] == ['--'] else args.argv
            return backups.run(args.id, command)
        else:
            result = backups.gc(apply=args.apply)
        print(json.dumps(result, ensure_ascii=False))
        return 1 if isinstance(result, dict) and result.get('errors') else 0
    except (OSError, ValueError, Unsafe, subprocess.TimeoutExpired) as error:
        print(json.dumps({'error': str(error)}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
