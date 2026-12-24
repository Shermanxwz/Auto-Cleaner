#!/usr/bin/env python3
"""Isolated source-retention tests; never run against production paths."""
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / 'libexec/native-web-gc.py'
if not SOURCE.exists():
    SOURCE = Path(__file__).resolve().parents[1] / 'native-web-gc.py'
spec = importlib.util.spec_from_file_location('native_web_gc', SOURCE)
gc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc)
REAL_REFERENCES = gc.references


@unittest.skipUnless(os.geteuid() == 0, 'fixture ownership checks require root')
class NativeWebGcTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='native-web-gc-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.state = self.base / 'state'
        self.state.mkdir()
        for name in ('snapshots', 'releases', 'backups'):
            (self.state / name).mkdir()
        self.roots = {}
        for app in ('claude', 'codex'):
            self.roots[app] = self.base / ('live-' + app)
            self.roots[app].mkdir()
            self.write_source(self.roots[app], 'live-' + app)
        self.now = time.time() + 50 * 86400
        for p in (patch.object(gc, 'STATE', self.state), patch.object(gc, 'KEEP', 5),
                  patch.object(gc, 'SOURCES', self.roots), patch.object(gc, 'TARGETS', self.roots),
                  patch.object(gc, 'CONFIG', self.base / 'config.json'),
                  patch.object(gc, 'LOCK', self.base / 'sync.lock'),
                  patch.object(gc, 'REPORT', self.base / 'report.json')):
            p.start()
            self.addCleanup(p.stop)
        self.ref = patch.object(gc, 'references', return_value=set()).start()
        self.addCleanup(patch.stopall)

    def coordinator_fixture(self):
        config = {'state': str(self.state), 'remoteState': str(self.state), 'ssh': ['fixture'],
                  'projects': {app: {'source': str(p), 'target': str(p)} for app, p in self.roots.items()}}
        gc.CONFIG.write_text(json.dumps(config))
        rows = {app: {'state': 'synchronized', 'sourceHash': gc.manifest(p),
                      'remoteHash': gc.manifest(p)} for app, p in self.roots.items()}
        (self.state / 'status.json').write_text(json.dumps(rows))

    def write_source(self, root, content):
        data = content.encode()
        (root / 'app.js').write_bytes(data)
        text = (hashlib.sha256(data).hexdigest() + '  app.js\n').encode()
        (root / 'SOURCE_MANIFEST.sha256').write_bytes(text)
        return gc.digest(text)

    def version(self, label, family='claude', kind='snapshots'):
        root = self.state / kind / 'building'
        root.mkdir()
        version = self.write_source(root, label)
        target = root.with_name(family + '-' + version)
        root.rename(target)
        return target

    def old_versions(self, family='claude', kind='snapshots'):
        versions = [self.version(str(n), family, kind) for n in range(7)]
        # Fast/coarse-clock filesystems may assign identical timestamps to
        # several fixtures. Match the production name tie-breaker explicitly.
        return sorted(versions, key=lambda p: (
            max(p.stat().st_mtime_ns, p.stat().st_ctime_ns), p.name))

    def plan(self, kind='snapshots', extra=None):
        return gc.build_plan(kind, self.roots, extra, now=self.now)

    def apply(self, plan):
        with patch.object(gc.time, 'time', return_value=self.now):
            return gc.remove_plan(plan, self.roots)

    def test_keep_newest_five_per_family(self):
        self.old_versions()
        self.old_versions('codex')
        self.assertEqual(len(self.plan()['candidates']), 4)

    def test_current_manifest_protected_even_if_old(self):
        versions = self.old_versions()
        version = gc.manifest(versions[0])
        # The oldest fixture may not have label "0" when filesystem timestamps
        # tie and the production name tie-breaker decides the order.
        self.write_source(self.roots['claude'], (versions[0] / 'app.js').read_text())
        self.assertEqual(gc.manifest(self.roots['claude']), version)
        self.assertNotIn(version, [r['version'] for r in self.plan()['candidates']])

    def test_staged_and_failed_hashes_protected(self):
        versions = self.old_versions()
        hashes = [gc.manifest(p) for p in versions[:2]]
        self.assertEqual(self.plan(extra={'claude': hashes})['candidates'], [])

    def test_recent_entries_kept(self):
        self.old_versions()
        self.assertEqual(gc.build_plan('snapshots', self.roots)['candidates'], [])

    def test_recent_contents_keep_old_directory(self):
        versions = self.old_versions()
        os.utime(versions[0] / 'app.js', (self.now, self.now))
        self.assertNotIn(str(versions[0]), [r['path'] for r in self.plan()['candidates']])

    def test_unknown_names_and_symlink_roots_kept(self):
        unknown = self.state / 'snapshots' / 'user-project'
        unknown.mkdir()
        link = self.state / 'snapshots' / ('claude-' + 'a' * 64)
        link.symlink_to(self.roots['claude'], target_is_directory=True)
        self.assertEqual(self.plan()['candidates'], [])
        self.assertTrue(link.is_symlink())

    def test_symlinked_cleanup_parent_refused(self):
        old = self.state / 'snapshots'
        old.rmdir()
        old.symlink_to(self.roots['claude'], target_is_directory=True)
        with self.assertRaises(gc.Unsafe):
            self.plan()

    def test_corrupt_manifest_kept(self):
        versions = self.old_versions()
        (versions[0] / 'app.js').write_text('changed')
        self.assertNotIn(str(versions[0]), [r['path'] for r in self.plan()['candidates']])

    def test_hardlink_kept(self):
        versions = self.old_versions()
        os.link(versions[0] / 'app.js', self.base / 'linked')
        self.assertNotIn(str(versions[0]), [r['path'] for r in self.plan()['candidates']])

    def test_reference_keeps_candidate(self):
        versions = self.old_versions()
        self.ref.return_value = {str(versions[0])}
        self.assertNotIn(str(versions[0]), [r['path'] for r in self.plan()['candidates']])

    def test_incomplete_reference_scan_aborts(self):
        self.old_versions()
        self.ref.side_effect = PermissionError('fixture')
        with self.assertRaises(PermissionError):
            self.plan()

    def test_dry_plan_changes_nothing(self):
        versions = self.old_versions()
        self.plan()
        self.assertTrue(all(p.exists() for p in versions))
        self.assertFalse(gc.REPORT.exists())

    def test_apply_removes_only_expired_unreferenced_versions(self):
        versions = self.old_versions()
        backup = self.state / 'backups' / 'keep'
        backup.write_text('keep')
        other = self.state / 'releases' / 'keep'
        other.mkdir()
        deleted = self.apply(self.plan())
        self.assertEqual(len(deleted), 2)
        self.assertFalse(versions[0].exists())
        self.assertTrue(versions[-1].exists())
        self.assertTrue(backup.exists() and other.exists())
        self.assertEqual((self.roots['claude'] / 'app.js').read_text(), 'live-claude')

    def test_outgoing_node_modules_link_never_followed(self):
        versions = self.old_versions()
        (versions[0] / 'node_modules').symlink_to(self.roots['claude'], target_is_directory=True)
        self.apply(self.plan())
        self.assertTrue((self.roots['claude'] / 'app.js').exists())

    def test_targeted_recheck_recounts_and_only_rehashes_selected_tree(self):
        versions = self.old_versions('codex')
        row = self.plan()['candidates'][0]
        with patch.object(gc, 'tree_inventory', wraps=gc.tree_inventory) as inventory:
            fresh = gc.build_plan('snapshots', self.roots, now=self.now, recheck=row['path'])
            self.assertEqual(fresh['candidates'], [row])
            inventory.assert_called_once_with(Path(row['path']))
        for p in versions[-2:]:
            p.rename(self.base / p.name)
        self.assertFalse(gc.build_plan('snapshots', self.roots, now=self.now,
                                       recheck=row['path'])['candidates'])

    def test_changed_file_aborts_removal(self):
        versions = self.old_versions()
        plan = self.plan()
        (versions[0] / 'extra').write_text('new')
        with self.assertRaises(gc.Unsafe):
            self.apply(plan)
        self.assertTrue(all(p.exists() for p in versions))

    def test_new_reference_aborts_removal(self):
        versions = self.old_versions()
        plan = self.plan()
        self.ref.return_value = {str(p) for p in versions}
        with self.assertRaises(gc.Unsafe):
            self.apply(plan)
        self.assertTrue(all(p.exists() for p in versions))

    def test_releases_and_frontend_family(self):
        self.old_versions('claude-frontend', 'releases')
        self.assertEqual(len(self.plan('releases')['candidates']), 2)

    def test_invalid_cleanup_root_refused(self):
        with self.assertRaises(gc.Unsafe):
            self.plan('backups')

    def test_invalid_protected_hash_refused(self):
        with self.assertRaises(gc.Unsafe):
            self.plan(extra={'claude': ['../live']})

    def test_remote_failure_keeps_local_snapshots(self):
        versions = self.old_versions()
        self.coordinator_fixture()
        with patch.object(gc, 'remote_request', side_effect=gc.Unsafe('remote unavailable')):
            with self.assertRaises(gc.Unsafe):
                gc.coordinator(apply=True)
        self.assertTrue(all(p.exists() for p in versions))

    def test_remote_actual_version_also_protects_local_snapshot(self):
        versions = self.old_versions()
        self.coordinator_fixture()
        protected = {k: [gc.manifest(v)] for k, v in self.roots.items()}
        protected['claude'].append(gc.manifest(versions[0]))
        with patch.object(gc, 'remote_request', return_value={'status': 'ok', 'protected': protected}), \
                patch.object(gc.time, 'time', return_value=self.now):
            result = gc.coordinator()
        self.assertEqual(result['local']['candidates'], 1)

    def test_missing_status_version_fails_closed(self):
        self.coordinator_fixture()
        (self.state / 'status.json').write_text('{"claude":{"state":"synchronized"}}')
        with patch.object(gc, 'remote_request') as remote:
            with self.assertRaises(gc.Unsafe):
                gc.coordinator()
            remote.assert_not_called()

    def test_busy_sync_lock_skips_without_running_cleanup(self):
        self.coordinator_fixture()
        gc.LOCK.write_text('')
        with gc.LOCK.open('r+') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with patch.object(gc, 'synchronized', return_value=True), patch.object(gc, 'coordinator') as run, \
                    patch.object(sys, 'argv', ['native-web-gc.py', '--dry-run']), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(gc.main(), 0)
                run.assert_not_called()
                self.assertIn('synchronizer_busy', output.getvalue())

    def test_busy_lock_waits_then_acquires(self):
        with patch.object(gc.fcntl, 'flock', side_effect=[BlockingIOError(), None]) as lock, \
                patch.object(gc.time, 'monotonic', return_value=0), \
                patch.object(gc.time, 'sleep') as sleep:
            gc.acquire_lock(7, 60)
            self.assertEqual(lock.call_count, 2)
            sleep.assert_called_once_with(0.25)

    def test_busy_lock_wait_is_bounded(self):
        with patch.object(gc.fcntl, 'flock', side_effect=BlockingIOError()), \
                patch.object(gc.time, 'monotonic', side_effect=[0, 61]), \
                patch.object(gc.time, 'sleep') as sleep:
            with self.assertRaises(BlockingIOError):
                gc.acquire_lock(7, 60)
            sleep.assert_not_called()

    def test_remote_plan_change_refuses_apply(self):
        versions = self.old_versions(kind='releases')
        request = {'schema': 1, 'action': 'apply', 'requested_at': self.now,
                   'hashes': {app: [] for app in self.roots}, 'helper_hash': gc.digest(SOURCE.read_bytes()),
                   'fingerprint': 'incorrect'}
        with patch.object(gc, 'synchronized', return_value=True), patch.object(gc.time, 'time', return_value=self.now), \
                patch.object(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode()))):
            with self.assertRaises(gc.Unsafe):
                gc.remote_main()
        self.assertTrue(all(p.exists() for p in versions))

    def test_unknown_clock_fails_closed(self):
        gc.CONFIG.write_text('{}')
        with patch.object(gc, 'synchronized', side_effect=OSError('unavailable')), \
                patch.object(gc, 'coordinator') as coordinator, \
                patch.object(sys, 'argv', ['native-web-gc.py', '--dry-run']), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gc.main(), 1)
            coordinator.assert_not_called()

    def test_reference_scanner_checks_pruned_symlinks(self):
        # Test the real scanner while all scan roots are redirected to fixtures.
        candidate = self.state / 'releases' / 'fixture'
        candidate.mkdir()
        link_root = self.base / 'links'
        link_root.mkdir()
        (link_root / 'node_modules').symlink_to(candidate, target_is_directory=True)
        proc = self.base / 'proc'
        (proc / 'self').mkdir(parents=True)
        (proc / 'self/mountinfo').write_text('')
        with patch.object(gc, 'REF_ROOTS', []), patch.object(gc, 'LINK_ROOTS', [link_root]), \
                patch.object(gc, 'REGISTRIES', []), patch.object(gc, 'PROC_ROOT', proc), \
                patch.object(gc, 'command', return_value=SimpleNamespace(stdout='')):
            used = REAL_REFERENCES([candidate])
        self.assertIn(str(candidate), used)

    def test_reference_locations_exclude_host_roots(self):
        for root in [*gc.LINK_ROOTS, *gc.REF_ROOTS]:
            self.assertNotIn(str(root), {'/', '/etc', '/mnt', '/media', '/opt', '/srv', '/var', '/root'})
            self.assertNotIn(root.parts[1], {'mnt', 'media'})

    def test_mount_guard_rejects_remote_nested_and_same_device_binds(self):
        root = self.base / 'dir with spaces'
        initial = [(Path('/'), 'ext4', '/', '8:1')]
        gc.local_tree(root, initial)
        for mount in [(root, 'fuse.sshfs', '/', '0:3'),
                      (root, 'ext4', '/export', '8:1'),
                      (root, 'ext4', '/', '8:1'),
                      (root / 'nested', 'ext4', '/sub', '8:1')]:
            with self.subTest(mount=mount), self.assertRaises(gc.Unsafe):
                gc.local_tree(root, [*initial, mount])
        fake = self.base / 'mountinfo'
        escaped = str(root).replace(' ', r'\040')
        fake.write_text(f"1 0 8:1 / / rw - ext4 disk rw\n2 1 0:5 / {escaped} rw - fuse.x remote rw\n")
        with patch.object(gc, 'MOUNTINFO', fake), self.assertRaises(gc.Unsafe):
            gc.local_tree(root / 'data')

    def test_candidate_mount_blocks_inventory_and_apply(self):
        versions = self.old_versions()
        plan = self.plan()
        rows = gc.mount_table() + [(versions[0] / 'bind', 'ext4', '/foreign', '8:9')]
        with patch.object(gc, 'mount_table', return_value=rows), self.assertRaises(gc.Unsafe):
            self.apply(plan)
        self.assertTrue(all(p.exists() for p in versions))

    def test_reference_links_are_read_lexically_even_when_relative(self):
        candidate = self.state / 'releases' / 'fixture'
        links = self.base / 'links'
        links.mkdir()
        (links / 'node_modules').symlink_to(os.path.relpath(candidate / 'lib', links))
        proc = self.base / 'proc'
        (proc / 'self').mkdir(parents=True)
        (proc / 'self/mountinfo').write_text('')
        with patch.object(gc, 'REF_ROOTS', []), patch.object(gc, 'REGISTRIES', []), \
                patch.object(gc, 'PROC_ROOT', proc), patch.object(gc, 'LINK_ROOTS', [links]), \
                patch.object(gc, 'command', return_value=SimpleNamespace(stdout='')), \
                patch.object(os.path, 'realpath', side_effect=AssertionError('dereferenced a link')):
            self.assertEqual(REAL_REFERENCES([candidate]), {str(candidate)})

    def test_reference_limit_does_not_authorize_deletion(self):
        link_root = self.base / 'links'
        (link_root / 'nested').mkdir(parents=True)
        proc = self.base / 'proc'
        (proc / 'self').mkdir(parents=True)
        (proc / 'self/mountinfo').write_text('')
        with patch.object(gc, 'REF_ROOTS', []), patch.object(gc, 'REGISTRIES', []), \
                patch.object(gc, 'PROC_ROOT', proc), patch.object(gc, 'LINK_ROOTS', [link_root]), \
                patch.object(gc, 'command', return_value=SimpleNamespace(stdout='')), \
                patch.object(gc, 'MAX_DEPTH', 0), self.assertRaises(gc.Unsafe):
            REAL_REFERENCES([self.state / 'snapshots'])

    def test_failed_synchronizer_does_not_report_success(self):
        self.coordinator_fixture()
        (self.state / 'status.json').write_text(json.dumps({'claude': {'state': 'error'}}))
        gc.LOCK.write_text('')
        with patch.object(gc, 'synchronized', return_value=True), \
                patch.object(sys, 'argv', ['native-web-gc.py', '--dry-run']), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(gc.main(), 1)
        self.assertEqual(json.loads(output.getvalue())['reason'], 'synchronizer_failed')

    def test_retired_app_family_is_retained_without_crashing(self):
        versions = self.old_versions()
        codex_only = {'codex': self.roots['codex']}
        plan = gc.build_plan('snapshots', codex_only, now=self.now)
        self.assertEqual(plan['candidates'], [])
        reasons = {row['name']: row['reason'] for row in plan['retained']}
        self.assertEqual({reasons[v.name] for v in versions}, {'retired_app_not_synchronized'})


    def test_expired_archives_pruned_while_newest_and_protected_kept(self):
        protected_hash = gc.manifest(self.roots['codex'])
        kept_protected = self.state / f'codex-{protected_hash}.tgz'
        kept_protected.write_bytes(b'live')
        os.utime(kept_protected, (100, 100))
        archives = []
        base_stamp = int(time.time()) + 60
        for idx in range(7):
            h = f'{idx:064x}'
            f = self.state / f'codex-{h}.tgz'
            f.write_bytes(f'archive-{idx}'.encode())
            stamp = base_stamp + idx * 10
            os.utime(f, (stamp, stamp))
            archives.append(f)
        plan = gc.build_archive_plan({'codex': self.roots['codex']}, now=self.now)
        self.assertCountEqual([c['name'] for c in plan['candidates']], [archives[0].name, archives[1].name])
        with patch.object(gc.time, 'time', return_value=self.now):
            deleted = gc.remove_archive_plan(plan, {'codex': self.roots['codex']})
        self.assertCountEqual(deleted, [archives[0].name, archives[1].name])
        self.assertTrue(kept_protected.exists())
        self.assertFalse(archives[0].exists())
        self.assertTrue(archives[-1].exists())

    def test_unsettled_sync_state_skips_with_exit_zero(self):
        self.coordinator_fixture()
        (self.state / 'status.json').write_text(json.dumps({
            app: {'state': 'remote-unreachable', 'sourceHash': gc.manifest(p), 'remoteHash': gc.manifest(p)}
            for app, p in self.roots.items()
        }))
        gc.LOCK.write_text('')
        with patch.object(gc, 'synchronized', return_value=True), \
                patch.object(sys, 'argv', ['native-web-gc.py', '--dry-run']), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(gc.main(), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload['status'], 'skipped')
        self.assertEqual(payload['reason'], 'sync_state_unsettled')

if __name__ == '__main__':
    unittest.main(verbosity=2)
