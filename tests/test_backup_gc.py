#!/usr/bin/env python3
"""Fixture tests for memorybridge-backup-gc.py. Requires root (receipts and
artifacts must be root-owned). Qdrant, Docker and systemctl are faked; every
path lives under a private /var/tmp directory on the root filesystem."""
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest

HERE = Path(__file__).resolve().parent
CANDIDATES = [HERE.parent / 'memorybridge-backup-gc' / 'memorybridge-backup-gc.py',
              Path('/usr/local/sbin/memorybridge-backup-gc.py')]
SOURCE = next(p for p in CANDIDATES if p.exists())
DAY = 86400
REAL_NOW = __import__('time').time()
# The GC compares max(mtime, ctime) with its cutoff, and ctime cannot be set.
# Run the GC 30 days in the future instead: fixture files are then "old" and
# files dated close to FAKE_NOW are "recent".
FAKE_NOW = REAL_NOW + 30 * DAY


def stamp(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime('%Y-%m-%d-%H-%M-%S')


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


def snap(collection, epoch):
    return f'{collection}-2702907406021998-{stamp(epoch)}.snapshot'


class FakeQdrant:
    def __init__(self, gc, root):
        self.gc, self.root, self.collections, self.deleted = gc, root, {}, []

    def add(self, collection, epoch, size=None, write=True):
        name = snap(collection, epoch)
        path = self.root / 'snapshots' / collection / name
        if write:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
            Path(str(path) + '.checksum').write_text('x' * 64)
        self.collections.setdefault(collection, {})[name] = {
            'name': name, 'creation_time': iso(epoch)[:19],
            'size': size if size is not None else len(name.encode())}
        return name, path

    def __call__(self, method, path):
        parts = [p for p in path.split('?')[0].split('/') if p]
        if parts == ['collections']:
            return {'result': {'collections': [{'name': n} for n in self.collections]}}
        name = parts[1]
        if name not in self.collections:
            raise self.gc.QdrantMissing(path)
        if len(parts) == 2:
            return {'result': {}}
        if method == 'GET':
            return {'result': list(self.collections[name].values())}
        assert method == 'DELETE' and len(parts) == 4
        self.collections[name].pop(parts[3])
        target = self.root / 'snapshots' / name / parts[3]
        target.unlink()
        self.deleted.append(parts[3])
        return {'result': True}


class BackupGcTest(unittest.TestCase):
    def setUp(self):
        if os.geteuid() != 0:
            self.skipTest('needs root')
        self.root = Path(tempfile.mkdtemp(prefix='mbgc-test.', dir='/var/tmp'))
        spec = importlib.util.spec_from_file_location('mbgc_under_test', SOURCE)
        gc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gc)
        self.gc = gc
        gc.REPAIR = self.root / 'repair'
        gc.STAGES = [self.root / 'stage-mb', self.root / 'stage-archive']
        gc.SNAPSHOTS = self.root / 'snapshots'
        gc.STATE = self.root / 'state'
        gc.STATUS_DIR = self.root / 'status'
        gc.ARCHIVE_PROTECTED = self.root / 'protected_snapshot'
        gc.CONFIG_SCAN_ROOTS = [str(self.root / 'config')]
        gc.LOCKS = [str(self.root / f'lock{i}') for i in range(4)]
        for path in [gc.REPAIR, *gc.STAGES, gc.SNAPSHOTS, gc.STATUS_DIR, self.root / 'config']:
            path.mkdir(parents=True)
        (self.root / 'config' / 'unrelated.conf').write_text('nothing here\n')
        self.q = FakeQdrant(gc, self.root)
        gc.qdrant = self.q
        gc.call = lambda *args: '' if args[:2] == ('docker', 'ps') else 'Id=x\n'
        gc.time = types.SimpleNamespace(time=lambda: FAKE_NOW, time_ns=__import__('time').time_ns)
        self.q.collections['live_other'] = {}
        gc.clock_unsynchronized = lambda: False

    def tearDown(self):
        if hasattr(self, 'root') and self.root.name.startswith('mbgc-test.'):
            shutil.rmtree(self.root)

    # -- helpers ---------------------------------------------------------
    def receipt(self, job, collection, epoch, mode=0o644):
        name = snap(collection, epoch)
        path = self.gc.STATUS_DIR / f'{job}.json'
        data = json.loads(path.read_text()) if path.exists() else {
            'schema': 1, 'job': job, 'status': 'success',
            'last_success': {'recorded_at': iso(epoch + 600), 'collections': {}}}
        data['last_success']['collections'][collection] = {
            'snapshot': name, 'sha256': 'a' * 64, 'verified_at': iso(epoch + 300)}
        path.write_text(json.dumps(data))
        path.chmod(mode)
        return name

    def recent(self, path):
        os.utime(path, (FAKE_NOW - 3600, FAKE_NOW - 3600))

    def run_gc(self, *args):
        argv, stdout = sys.argv, sys.stdout
        sys.argv = ['memorybridge-backup-gc', *args]
        sys.stdout = open(os.devnull, 'w')
        try:
            rc = self.gc.main()
        finally:
            sys.stdout.close()
            sys.argv, sys.stdout = argv, stdout
        result = json.loads((self.gc.STATE / 'last-run.json').read_text())
        return rc, result

    # -- production snapshots ---------------------------------------------
    def test_orphan_snapshots_keep_newest_two_receipt_and_need_newer_cloud_copy(self):
        ages = [20, 15, 10, 9]
        made = [self.q.add('memorybridge_raw', FAKE_NOW - a * DAY) for a in ages]
        self.receipt('memorybridge', 'memorybridge_raw', FAKE_NOW - 12 * DAY)
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (0, 'ok'), result)
        # 20/15 days old predate the verified copy (12 days); 10/9 are newest two.
        self.assertEqual(sorted(self.q.deleted), sorted([made[0][0], made[1][0]]))
        self.assertFalse(Path(str(made[0][1]) + '.checksum').exists())
        self.assertTrue(made[2][1].exists() and made[3][1].exists())

    def test_snapshot_newer_than_verified_copy_is_kept(self):
        made = [self.q.add('memorybridge_raw', FAKE_NOW - a * DAY) for a in (20, 15, 10, 9)]
        self.receipt('memorybridge', 'memorybridge_raw', FAKE_NOW - 25 * DAY)
        rc, result = self.run_gc('--apply')
        self.assertEqual(rc, 0)
        self.assertEqual(self.q.deleted, [])
        self.assertTrue(all(p.exists() for _n, p in made))

    def test_missing_or_untrusted_receipt_blocks_snapshot_cleanup(self):
        for a in (20, 15, 10, 9):
            self.q.add('memorybridge_raw', FAKE_NOW - a * DAY)
        rc, _result = self.run_gc('--apply')
        self.assertEqual((rc, self.q.deleted), (0, []))
        self.receipt('memorybridge', 'memorybridge_raw', FAKE_NOW - 1 * DAY, mode=0o666)
        rc, _result = self.run_gc('--apply')
        self.assertEqual((rc, self.q.deleted), (0, []))

    def test_archive_baseline_required_and_never_deleted(self):
        base, base_path = self.q.add('archive_memory', FAKE_NOW - 40 * DAY)
        for a in (20, 10, 9):
            self.q.add('archive_memory', FAKE_NOW - a * DAY)
        self.receipt('archive', 'archive_memory', FAKE_NOW - 2 * DAY)
        rc, _result = self.run_gc('--apply')
        self.assertEqual((rc, self.q.deleted), (0, []), 'no baseline file: skip archive entirely')
        self.gc.ARCHIVE_PROTECTED.write_text(base + '\n')
        rc, _result = self.run_gc('--apply')
        self.assertEqual(rc, 0)
        self.assertEqual(self.q.deleted, [snap('archive_memory', FAKE_NOW - 20 * DAY)])
        self.assertTrue(base_path.exists())

    def test_size_mismatch_or_hardlink_keeps_snapshot(self):
        for a in (10, 9):
            self.q.add('memorybridge_meta', FAKE_NOW - a * DAY)
        _n1, p1 = self.q.add('memorybridge_meta', FAKE_NOW - 20 * DAY, size=999999)
        _n2, p2 = self.q.add('memorybridge_meta', FAKE_NOW - 19 * DAY)
        os.link(p2, self.root / 'extra-link')
        self.receipt('memorybridge', 'memorybridge_meta', FAKE_NOW - 1 * DAY)
        rc, _result = self.run_gc('--apply')
        self.assertEqual((rc, self.q.deleted), (0, []))

    # -- stale snapshot directories -----------------------------------------
    def test_stale_collection_snapshot_dirs(self):
        gone = self.gc.SNAPSHOTS / 'mb_e2e_0123456789_raw'
        gone.mkdir()
        (gone / 'x-1.snapshot').write_text('x')
        (gone / 'x-1.snapshot.checksum').write_text('x')
        live = self.gc.SNAPSHOTS / 'live_other'
        live.mkdir()
        (live / 'y.snapshot').write_text('y')
        odd = self.gc.SNAPSHOTS / 'deleted_with_notes'
        odd.mkdir()
        (odd / 'notes.txt').write_text('keep me')
        fresh = self.gc.SNAPSHOTS / 'deleted_recently'
        fresh.mkdir()
        (fresh / 'z.snapshot').write_text('z')
        self.recent(fresh / 'z.snapshot')
        qtmp = self.gc.SNAPSHOTS / 'tmp'
        qtmp.mkdir()
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (0, 'ok'), result)
        self.assertFalse(gone.exists())
        self.assertTrue(live.exists() and odd.exists() and fresh.exists() and qtmp.exists())

    # -- staging residue ----------------------------------------------------
    def test_stage_temp_and_superseded_copies(self):
        stage = self.gc.STAGES[0]
        old_temp = stage / 'memorybridge-meta-ab_cd123'
        old_temp.write_text('{}')
        new_temp = stage / 'memorybridge-meta-zz_cd123'
        new_temp.write_text('{}')
        self.recent(new_temp)
        readback = stage / ('age-readback-' + 'b' * 32 + '.decrypted')
        readback.write_text('r')
        unknown = stage / 'something-else'
        unknown.write_text('u')
        kept = [self.q.add('memorybridge_raw', FAKE_NOW - a * DAY)[0] for a in (10, 9)]
        old_name = snap('memorybridge_raw', FAKE_NOW - 20 * DAY)
        superseded = stage / f'memorybridge_raw--{old_name}--{"c" * 32}.age'
        superseded.write_text('s')
        protected_copy = stage / f'memorybridge_raw--{kept[0]}--{"d" * 32}'
        protected_copy.write_text('p')
        mismatched = stage / f'memorybridge_meta--{old_name}--{"e" * 32}'
        mismatched.write_text('m')
        self.receipt('memorybridge', 'memorybridge_raw', FAKE_NOW - 1 * DAY)
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (0, 'ok'), result)
        self.assertFalse(old_temp.exists() or readback.exists() or superseded.exists())
        self.assertTrue(new_temp.exists() and unknown.exists())
        self.assertTrue(protected_copy.exists(), 'copy of a kept snapshot stays')
        self.assertTrue(mismatched.exists(), 'collection/snapshot name mismatch stays')

    def test_superseded_copy_without_receipt_stays(self):
        stage = self.gc.STAGES[0]
        old_name = snap('memorybridge_raw', FAKE_NOW - 20 * DAY)
        superseded = stage / f'memorybridge_raw--{old_name}--{"c" * 32}'
        superseded.write_text('s')
        rc, _result = self.run_gc('--apply')
        self.assertEqual(rc, 0)
        self.assertTrue(superseded.exists())

    # -- repair runs ----------------------------------------------------------
    def make_run(self, name, complete):
        run = self.gc.REPAIR / name
        (run / 'cloud-input').mkdir(parents=True)
        (run / 'restore' / 'input').mkdir(parents=True)
        (run / 'restore' / 'source-storage' / 'collections').mkdir(parents=True)
        (run / 'restore' / 'source-storage' / 'collections' / 'seg').write_text('data')
        (run / 'cloud-input' / 'a.snapshot').write_text('same-bytes')
        (run / 'restore' / 'input' / 'a.snapshot').write_text('same-bytes')
        (run / 'restore' / 'input' / 'b.snapshot').write_text('unique-bytes')
        (run / 'sort.sort.sqlite3').write_text('derived')
        (run / 'restore' / 'x.sort.sqlite3').write_text('derived')
        if complete:
            (run / 'ARCHIVAL_REPAIR_ACCEPTANCE.md').write_text('Finalized: yes\n')
        return run

    def test_repair_runs(self):
        self.gc.REPAIR_EXPIRY_DAYS = 365  # keep the fourteen-day rule out of this test
        done = self.make_run('done', True)
        open_run = self.make_run('open', False)
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (0, 'ok'), result)
        self.assertFalse((done / 'restore' / 'input' / 'a.snapshot').exists(), 'duplicate removed')
        self.assertTrue((done / 'cloud-input' / 'a.snapshot').exists(), 'canonical kept')
        self.assertTrue((done / 'restore' / 'input' / 'b.snapshot').exists(), 'unique kept')
        self.assertFalse((done / 'restore' / 'x.sort.sqlite3').exists(), 'derived cache removed')
        self.assertFalse((done / 'restore' / 'source-storage').exists(), 'restored storage removed')
        self.assertTrue((open_run / 'restore' / 'input' / 'a.snapshot').exists())
        self.assertTrue((open_run / 'restore' / 'source-storage').exists())

    def test_expired_blobs_of_finalized_runs_go_but_evidence_stays(self):
        done = self.make_run('done', True)
        open_run = self.make_run('open', False)
        # Identical bytes in the open run would make the choice of keeper depend on directory order.
        (open_run / 'cloud-input' / 'a.snapshot').write_text('open-run-bytes')
        (done / 'REPORT.md').write_text('Result: PASS\n')
        (done / 'cloud-input' / 'c.snapshot.age').write_text('cloud-only')
        (done / 'cloud-input' / 'h.snapshot').write_text('hard')
        os.link(done / 'cloud-input' / 'h.snapshot', done / 'restore' / 'input' / 'h.snapshot')
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (0, 'ok'), result)
        for name in ('cloud-input/c.snapshot.age', 'restore/input/b.snapshot', 'restore/input/a.snapshot'):
            self.assertFalse((done / name).exists(), name)
        # a keeper waits until its duplicate is gone, then follows on the next run
        self.assertTrue((done / 'cloud-input' / 'a.snapshot').exists())
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (0, 'ok'), result)
        self.assertFalse((done / 'cloud-input' / 'a.snapshot').exists())
        self.assertTrue((done / 'cloud-input' / 'h.snapshot').exists(), 'hardlinked kept')
        self.assertTrue((done / 'restore' / 'input' / 'h.snapshot').exists(), 'hardlinked kept')
        self.assertEqual((done / 'ARCHIVAL_REPAIR_ACCEPTANCE.md').read_text(), 'Finalized: yes\n')
        self.assertTrue((done / 'REPORT.md').exists())
        self.assertTrue((open_run / 'cloud-input' / 'a.snapshot').exists())
        self.assertTrue((open_run / 'restore' / 'input' / 'b.snapshot').exists())

    def test_blobs_younger_than_expiry_stay(self):
        self.gc.REPAIR_EXPIRY_DAYS = 31  # fixtures look 30 days old
        done = self.make_run('done', True)
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (0, 'ok'), result)
        self.assertTrue((done / 'restore' / 'input' / 'b.snapshot').exists())
        self.assertTrue((done / 'cloud-input' / 'a.snapshot').exists())

    # -- isolated scope checks ------------------------------------------------
    def make_scope(self, name, age_hours, ok=False, image=None):
        stage = self.gc.STAGES[0]
        evidence = stage / f'scope-evidence-{name * 32}' / f'snapshot-scope-{name * 32}'
        (evidence / 'storage' / 'collections').mkdir(parents=True)
        (evidence / 'storage' / 'collections' / 'seg').write_text('data')
        (evidence / 'qdrant.log').write_text('log')
        receipt = evidence / 'result.json'
        receipt.write_text(json.dumps({
            'schema': 1, 'ok': ok, 'temporary_container_removed': True, 'network': 'none',
            'qdrant_image': image or self.gc.SCOPE_IMAGE, 'evidence_dir': str(evidence),
            'snapshot_sha256': 'a' * 64}))
        # Fixtures look 30 days old (see FAKE_NOW); the receipt mtime ranks the failures.
        stamp = REAL_NOW - age_hours * 3600
        os.utime(receipt, (stamp, stamp))
        return evidence

    def test_failed_scope_storage_keeps_newest_two_until_expiry(self):
        self.gc.REPAIR_EXPIRY_DAYS = 365  # fixtures look 30 days old: nothing has expired
        oldest, middle, newest = (self.make_scope(n, h) for n, h in (('a', 3), ('b', 2), ('c', 1)))
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (0, 'ok'), result)
        self.assertFalse((oldest / 'storage').exists(), 'third newest failure goes')
        self.assertTrue((middle / 'storage').exists() and (newest / 'storage').exists())
        for evidence in (oldest, middle, newest):
            self.assertTrue((evidence / 'result.json').exists() and (evidence / 'qdrant.log').exists())

    def test_failed_scope_storage_expires_but_receipts_and_other_checks_stay(self):
        old_a, old_b = self.make_scope('a', 3), self.make_scope('b', 2)
        young = self.make_scope('c', 1)
        self.recent(young / 'result.json')
        wrong_image = self.make_scope('d', 4, image='sha256:' + 'f' * 64)
        passed = self.make_scope('e', 5, ok=True)
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (0, 'ok'), result)
        self.assertFalse((old_a / 'storage').exists() or (old_b / 'storage').exists(), 'expired failures go')
        self.assertTrue((young / 'storage').exists(), 'young failure stays')
        self.assertTrue((wrong_image / 'storage').exists(), 'unproven image stays')
        self.assertTrue((passed / 'storage').exists(), 'not a failure: not covered')
        for evidence in (old_a, old_b, young, wrong_image, passed):
            self.assertTrue((evidence / 'result.json').exists() and (evidence / 'qdrant.log').exists())

    def test_expired_blob_changed_after_plan_aborts(self):
        done = self.make_run('done', True)
        original = self.gc.inspect_runtime
        victim = done / 'restore' / 'input' / 'b.snapshot'

        def tamper(targets):
            with open(victim, 'a') as handle:
                handle.write('changed')
            return original(targets)
        self.gc.inspect_runtime = tamper
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (1, 'failed'))
        self.assertEqual(result['deleted'], [])
        self.assertTrue(victim.exists())

    # -- safety rails -----------------------------------------------------------
    def test_dry_run_changes_nothing(self):
        self.make_run('done', True)
        gone = self.gc.SNAPSHOTS / 'mb_e2e_0123456789_raw'
        gone.mkdir()
        (gone / 'x.snapshot').write_text('x')
        for a in (20, 15, 10, 9):
            self.q.add('memorybridge_raw', FAKE_NOW - a * DAY)
        self.receipt('memorybridge', 'memorybridge_raw', FAKE_NOW - 1 * DAY)
        def inventory():
            return sorted(str(p) for p in self.root.rglob('*')
                          if 'state' not in p.parts and not p.name.startswith('lock'))
        before = inventory()
        rc, result = self.run_gc('--dry-run')
        after = inventory()
        self.assertEqual((rc, result['mode'], result['status']), (0, 'dry-run', 'ok'))
        self.assertGreater(len(result['candidates']), 0)
        self.assertEqual(before, after)
        self.assertEqual(self.q.deleted, [])

    def test_busy_backup_lock_skips(self):
        import fcntl
        holder = open(self.gc.LOCKS[1], 'a')
        fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            self.make_run('done', True)
            rc, result = self.run_gc('--apply')
        finally:
            holder.close()
        self.assertEqual((rc, result['status']), (0, 'skipped'))
        self.assertTrue((self.gc.REPAIR / 'done' / 'restore' / 'input' / 'a.snapshot').exists())

    def test_change_after_plan_aborts_before_any_deletion(self):
        run = self.make_run('done', True)
        original = self.gc.inspect_runtime
        victim = run / 'restore' / 'x.sort.sqlite3'

        def tamper(targets):
            with open(victim, 'a') as handle:
                handle.write('changed')
            return original(targets)
        self.gc.inspect_runtime = tamper
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (1, 'failed'))
        self.assertEqual(result['deleted'], [])
        self.assertTrue((run / 'restore' / 'input' / 'a.snapshot').exists())

    def test_unsynchronized_clock_skips(self):
        self.make_run('done', True)
        self.gc.clock_unsynchronized = lambda: True
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status'], result['reason']), (0, 'skipped', 'clock_not_synchronized'))
        self.assertTrue((self.gc.REPAIR / 'done' / 'restore' / 'input' / 'a.snapshot').exists())

    def test_config_reference_blocks_cleanup(self):
        run = self.make_run('done', True)
        (self.root / 'config' / 'job.conf').write_text(str(run / 'restore' / 'x.sort.sqlite3'))
        rc, result = self.run_gc('--apply')
        self.assertEqual((rc, result['status']), (1, 'failed'))
        self.assertIn('configuration_reference', result['reason'])
        self.assertTrue((run / 'restore' / 'x.sort.sqlite3').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
