import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SOURCE = next(p for p in (HERE.parent / 'libexec/operation-backups.py',
                          HERE / 'fixtures/operation-backups.py') if p.exists())
spec = importlib.util.spec_from_file_location('operation_backups', SOURCE)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class OperationBackupsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='operation-backups-test-', dir='/var/tmp')
        self.root = Path(self.temp.name) / 'backups'
        self.backups = m.Backups(self.root)
        self.now = int(time.time())

    def tearDown(self):
        self.temp.cleanup()

    def item(self, age=0):
        return self.backups.new('fixture', 'AI chose these files', now=self.now - age)

    def test_age_is_registration_time_and_expiry_is_exact_seven_days(self):
        row = self.item(m.RETENTION - 1)
        payload = Path(row['content_path']) / 'old-database-dump'
        payload.write_text('payload')
        os.utime(payload, (1, 1))
        before = self.backups.gc(apply=True, now=self.now)
        self.assertEqual(before['deleted'], [])
        after = self.backups.gc(apply=True, now=self.now + 1)
        self.assertEqual(after['deleted'], [row['id']])
        self.assertFalse(payload.exists())

    def test_dry_run_does_not_write_or_remove(self):
        row = self.item(m.RETENTION + 1)
        directory = self.root / row['id']
        before = {p.name: p.stat().st_mtime_ns for p in directory.iterdir()}
        report = self.backups.gc(now=self.now)
        self.assertEqual(report['expired'], [row['id']])
        self.assertEqual(report['deleted'], [])
        self.assertEqual(before, {p.name: p.stat().st_mtime_ns for p in directory.iterdir()})

    def test_complete_never_extends_expiry(self):
        row = self.item(5 * 86400)
        result = self.backups.complete(row['id'])
        self.assertEqual(result['expires_at'], row['expires_at'])
        self.assertEqual(result['state'], 'complete')

    def test_all_expired_states_removed_without_latest_or_pin_exceptions(self):
        rows = [self.item(m.RETENTION + 1) for _ in range(3)]
        for row, state in zip(rows, ('complete', 'failed', 'allocated')):
            row.pop('content_path')
            row['state'] = state
            row['pinned'] = True  # Not a supported retention escape hatch.
            m.write_json(self.root / row['id'] / 'manifest.json', row)
        report = self.backups.gc(apply=True, now=self.now)
        self.assertEqual(set(report['deleted']), {r['id'] for r in rows})
        self.assertFalse(report['errors'])

    def test_unregistered_files_are_untouched(self):
        row = self.item(m.RETENTION + 1)
        outside = Path(self.temp.name) / 'outside.bak'
        outside.write_text('keep')
        unknown = self.root / 'manual-backup.bak'
        unknown.write_text('keep')
        report = self.backups.gc(apply=True, now=self.now)
        self.assertEqual(report['deleted'], [row['id']])
        self.assertEqual(outside.read_text(), 'keep')
        self.assertEqual(unknown.read_text(), 'keep')

    def test_payload_symlink_is_unlinked_without_reading_target(self):
        row = self.item(m.RETENTION + 1)
        outside = Path(self.temp.name) / 'important'
        outside.mkdir()
        (outside / 'original').write_text('keep')
        (Path(row['content_path']) / 'link').symlink_to(outside)
        report = self.backups.gc(apply=True, now=self.now)
        self.assertEqual(report['deleted'], [row['id']])
        self.assertEqual((outside / 'original').read_text(), 'keep')

    def test_symlink_backup_directory_is_rejected(self):
        row = self.item(m.RETENTION + 1)
        path = self.root / row['id']
        target = Path(self.temp.name) / 'target'
        path.rename(target)
        path.symlink_to(target)
        report = self.backups.gc(apply=True, now=self.now)
        self.assertTrue(report['errors'])
        self.assertTrue((target / 'manifest.json').exists())

    def test_manifest_symlink_or_expiry_tampering_is_rejected(self):
        row = self.item(m.RETENTION + 1)
        path = self.root / row['id'] / 'manifest.json'
        doc = json.loads(path.read_text())
        doc['expires_at'] += 86400
        m.write_json(path, doc)
        report = self.backups.gc(apply=True, now=self.now)
        self.assertTrue(report['errors'])
        self.assertTrue(path.exists())
        outside = Path(self.temp.name) / 'manifest'
        path.rename(outside)
        path.symlink_to(outside)
        report = self.backups.gc(apply=True, now=self.now)
        self.assertTrue(report['errors'])
        self.assertTrue(outside.exists())

    def test_busy_backup_reports_error_then_is_removed_after_release(self):
        row = self.item(m.RETENTION + 1)
        with self.backups.locked(row['id']):
            report = self.backups.gc(apply=True, now=self.now)
            self.assertEqual(report['deleted'], [])
            self.assertIn('backup_busy', report['errors'][0]['error'])
        report = self.backups.gc(apply=True, now=self.now)
        self.assertEqual(report['deleted'], [row['id']])

    def test_command_selects_backup_content_and_marks_success_or_failure(self):
        row = self.item()
        self.assertEqual(self.backups.run(row['id'], [sys.executable, '-c',
            "import pathlib; pathlib.Path('chosen.txt').write_text('selected by AI')"]), 0)
        self.assertTrue((Path(row['content_path']) / 'chosen.txt').exists())
        self.assertEqual(self.backups.read(self.root / row['id'])['state'], 'complete')
        self.assertEqual(self.backups.run(row['id'], [sys.executable, '-c', 'raise SystemExit(7)']), 7)
        self.assertEqual(self.backups.read(self.root / row['id'])['state'], 'failed')

    def test_expired_command_is_not_started(self):
        row = self.item(m.RETENTION + 1)
        with patch.object(subprocess, 'Popen') as popen:
            with self.assertRaisesRegex(m.Unsafe, 'expired'):
                self.backups.run(row['id'], ['never-run'])
            popen.assert_not_called()

    def test_nonlocal_and_bind_mounts_rejected_before_path_inspection(self):
        for filesystem, mountroot in [('fuse.sshfs', '/'), ('nfs4', '/'), ('ext4', '/cloud')]:
            with patch.object(m, 'mounts', return_value=[(Path('/'), 'ext4', '/', '8:1'),
                                                       (self.root, filesystem, mountroot, '8:2')]), \
                 patch.object(m, 'secure_directory') as inspect:
                with self.assertRaises(m.Unsafe):
                    self.backups.prepare(create=True)
                inspect.assert_not_called()

    def test_nested_mount_prevents_traversal(self):
        self.item(m.RETENTION + 1)
        with patch.object(m, 'mounts', return_value=[(Path('/'), 'ext4', '/', '8:1'),
                (self.root / 'nested', 'fuse.rclone', '/', '0:99')]), \
                patch.object(os, 'scandir') as scan:
            with self.assertRaisesRegex(m.Unsafe, 'nested_mount'):
                self.backups.gc(apply=True, now=self.now)
            scan.assert_not_called()

    def test_bad_manifest_reports_error_and_other_expired_item_can_clean(self):
        first, second = self.item(m.RETENTION + 1), self.item(m.RETENTION + 1)
        (self.root / first['id'] / 'manifest.json').write_text('broken')
        report = self.backups.gc(apply=True, now=self.now)
        self.assertEqual(report['deleted'], [second['id']])
        self.assertEqual(len(report['errors']), 1)

    def test_no_pin_or_retention_arguments_exist(self):
        result = subprocess.run([sys.executable, str(SOURCE), 'new', '--help'],
                                capture_output=True, text=True, check=True)
        self.assertNotIn('--days', result.stdout)
        self.assertNotIn('--pin', result.stdout)

    def test_interrupted_deletion_resumes_without_manifest(self):
        row = self.item(m.RETENTION + 1)
        with patch.object(self.backups, 'remove', side_effect=OSError('interrupted')):
            report = self.backups.gc(apply=True, now=self.now)
        self.assertTrue(report['errors'])
        tombstone = self.root / ('.expired-' + row['id'])
        self.assertTrue(tombstone.is_dir())
        (tombstone / 'manifest.json').unlink()
        (tombstone / '.lock').unlink()
        report = self.backups.gc(apply=True, now=self.now)
        self.assertEqual(report['deleted'], [row['id']])
        self.assertFalse(tombstone.exists())


if __name__ == '__main__':
    unittest.main()
