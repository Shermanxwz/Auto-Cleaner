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
SOURCE = next(p for p in [HERE.parent / 'libexec/local-artifacts.py',
                         HERE.parent / 'local-artifacts.py'] if p.exists())
spec = importlib.util.spec_from_file_location('local_artifacts', SOURCE)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class LocalArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='local-artifacts-test-', dir='/var/tmp')
        self.root = Path(self.temp.name)
        self.scratch = self.root / 'tmp'
        self.scratch.mkdir()
        self.cfg = dict(schema=1, retention_days=30, native_caches=[], npx_roots=[],
                        repositories=[], scratch_roots=[str(self.scratch)])
        self.future = time.time() + 40 * 86400

    def tearDown(self):
        self.temp.cleanup()

    def fixture(self, name='caw-seed-fixture'):
        p = self.scratch / name
        p.mkdir()
        (p / 'settings.json').write_text('{"fixture":true}')
        return p

    def planned(self):
        with patch.object(m, 'process_references', return_value=([], [])), patch.object(m, 'references'):
            return m.plan(self.cfg, self.future)

    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'user.name=Fixture',
            '-c', 'user.email=fixture@example.invalid', *args], text=True, stderr=subprocess.PIPE)

    def test_old_fixture_candidate_and_recent_fixture_kept(self):
        self.fixture()
        found, kept = self.planned()
        self.assertEqual(len(found), 1)
        self.assertFalse(kept)
        with patch.object(m, 'process_references', return_value=([], [])):
            found, kept = m.plan(self.cfg)
        self.assertFalse(found)
        self.assertEqual(kept[0]['reason'], 'younger_than_retention')

    def test_fixture_prefix_does_not_authorize_unique_source(self):
        p = self.fixture()
        (p / 'important.py').write_text('print("uncommitted")\n')
        found, kept = self.planned()
        self.assertFalse(found)
        self.assertEqual(kept[0]['reason'], 'fixture_contains_unique_source')

    def test_standalone_unknown_source_is_not_an_empty_walk(self):
        p = self.scratch / 'caw-valuable.mjs'
        p.write_text('uncommitted source')
        self.assertFalse(m.source_is_retained(p, set()))
        found, kept = self.planned()
        self.assertFalse(found)
        self.assertEqual(kept[0]['reason'], 'unique_or_unverified_source')

    def test_symlink_hardlink_and_keep_marker_protect_candidates(self):
        real = self.fixture()
        (real / '.log-cleanup.keep').touch()
        (self.scratch / 'caw-seed-link').symlink_to(real, target_is_directory=True)
        hard = self.fixture('caw-seed-hard')
        os.link(hard / 'settings.json', self.root / 'other-link')
        found, kept = self.planned()
        self.assertFalse(found)
        self.assertEqual(len(kept), 3)

    def test_reference_scan_keeps_candidate(self):
        self.fixture()
        with patch.object(m, 'process_references', return_value=([], [])), \
                patch.object(m, 'references', side_effect=m.Unsafe('process_reference')):
            found, kept = m.plan(self.cfg, self.future)
        self.assertFalse(found)
        self.assertEqual(kept[0]['reason'], 'process_reference')

    def test_dry_run_does_not_remove_candidate_or_clean_native_cache(self):
        p = self.fixture()
        row = dict(path=str(p), kind='fixture', repo=None, **m.inventory(p))
        with patch.object(m, 'plan', return_value=([row], [])), patch.object(m, 'native_clean') as native:
            report = m.execute(self.cfg, apply=False)
        self.assertTrue(p.exists())
        self.assertFalse(report['deleted'])
        native.assert_not_called()

    def test_apply_rechecks_and_removes_only_exact_fixture(self):
        p = self.fixture()
        sibling = self.root / 'keep.txt'
        sibling.write_text('keep')
        row = dict(path=str(p), kind='fixture', repo=None, **m.inventory(p))
        with patch.object(m, 'plan', return_value=([row], [])), patch.object(m, 'references') as refs:
            report = m.execute(self.cfg, apply=True)
        self.assertEqual(refs.call_count, 1)
        self.assertEqual(refs.call_args.args[0], p)
        self.assertIn('extra_link_roots', refs.call_args.kwargs)
        self.assertFalse(p.exists())
        self.assertTrue(sibling.exists())
        self.assertEqual(report['deleted'], [str(p)])
        self.assertGreater(report['deleted_bytes'], 0)

    def test_changed_candidate_aborts_before_removal(self):
        p = self.fixture()
        row = dict(path=str(p), kind='fixture', repo=None, **m.inventory(p))
        (p / 'new').write_text('new')
        with patch.object(m, 'plan', return_value=([row], [])), patch.object(m, 'references'):
            with self.assertRaisesRegex(m.Unsafe, 'candidate_changed'):
                m.execute(self.cfg, apply=True)
        self.assertTrue(p.exists())

    def test_native_cache_dry_run_and_busy_guard(self):
        p = self.root / '.npm'
        p.mkdir()
        with patch.object(m, 'run', return_value=''), patch.object(m.shutil, 'which', return_value='/usr/bin/npm'), \
                patch.object(m.subprocess, 'run') as action:
            self.assertEqual(m.native_clean({'path': str(p), 'kind': 'npm'}, False), 'would_clean')
            action.assert_not_called()
        with patch.object(m, 'run', return_value='npm install\n'):
            self.assertEqual(m.native_clean({'path': str(p), 'kind': 'npm'}, True), 'package_manager_busy')
        uv_dir = self.root / '.cache' / 'uv'
        uv_dir.mkdir(parents=True)
        with patch.object(m, 'run', return_value=''), patch.object(m.shutil, 'which', return_value='/usr/local/bin/uv'), \
                patch.object(m.subprocess, 'run') as action:
            self.assertEqual(m.native_clean({'path': str(uv_dir), 'kind': 'uv'}, True), 'cleaned')
            action.assert_called_once_with(
                ['/usr/local/bin/uv', '--no-config', '--offline', 'cache', 'prune', '--ci', '--cache-dir', str(uv_dir)],
                check=True, capture_output=True, timeout=180)

    def test_configuration_and_world_writable_system_tmp(self):
        config = self.root / 'config.json'
        value = {**self.cfg, 'scratch_roots': ['/tmp', '/var/tmp']}
        config.write_text(json.dumps(value))
        self.assertEqual(m.configuration(config), value)
        config.chmod(0o666)
        with self.assertRaises(m.Unsafe):
            m.configuration(config)
        config.chmod(0o600)
        value['npx_roots'] = ['/root']
        config.write_text(json.dumps(value))
        with self.assertRaises(m.Unsafe):
            m.configuration(config)

    def test_source_copy_requires_git_object_and_unique_changes_are_kept(self):
        repo = self.root / 'repo'
        repo.mkdir()
        self.git('-C', str(repo), 'init', '-q')
        (repo / 'app.py').write_text('print("saved")\n')
        self.git('-C', str(repo), 'add', '.')
        self.git('-C', str(repo), 'commit', '-qm', 'fixture')
        objects = m.git_objects([str(repo)])
        copy = self.scratch / 'caw-copy'
        copy.mkdir()
        (copy / 'app.py').write_bytes((repo / 'app.py').read_bytes())
        self.assertTrue(m.source_is_retained(copy, objects))
        (copy / 'app.py').write_text('uncommitted')
        self.assertFalse(m.source_is_retained(copy, objects))

    def test_worktree_clean_merged_only(self):
        repo = self.root / 'repo'
        repo.mkdir()
        self.git('-C', str(repo), 'init', '-q')
        (repo / 'app').write_text('saved')
        self.git('-C', str(repo), 'add', '.')
        self.git('-C', str(repo), 'commit', '-qm', 'fixture')
        wt = self.scratch / 'caw-worktree'
        self.git('-C', str(repo), 'worktree', 'add', '-qb', 'fixture-work', str(wt))
        self.assertTrue(m.worktree_retained(wt, str(repo)))
        (wt / 'app').write_text('unsaved')
        self.assertFalse(m.worktree_retained(wt, str(repo)))
        self.git('-C', str(wt), 'add', '.')
        self.git('-C', str(wt), 'commit', '-qm', 'unmerged')
        self.assertFalse(m.worktree_retained(wt, str(repo)))

    def test_writable_nested_directory_is_not_a_deletion_candidate(self):
        p = self.fixture()
        inner = p / 'untrusted'
        inner.mkdir(mode=0o777)
        inner.chmod(0o777)
        found, kept = self.planned()
        self.assertFalse(found)
        self.assertEqual(kept[0]['reason'], 'foreign_writable_or_mounted_entry')

    def test_idle_npx_uses_its_own_thirty_day_grace(self):
        root = self.root / '.npm' / '_npx'
        root.mkdir(parents=True)
        cache = root / ('a' * 16)
        cache.mkdir()
        (cache / 'package.json').write_text('{}')
        self.cfg.update(retention_days=7, npx_retention_days=30, scratch_roots=[], npx_roots=[str(root)])
        with patch.object(m, 'process_references', return_value=([], [])), patch.object(m, 'references'):
            found, kept = m.plan(self.cfg, time.time() + 20 * 86400)
            self.assertFalse(found)
            self.assertEqual(len(kept), 1)
            found, kept = m.plan(self.cfg, self.future)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['retention_days'], 30)

    def test_real_process_cwd_protects_scratch(self):
        p = self.fixture()
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'], cwd=p)
        try:
            with patch.object(m, 'LINK_ROOTS', []):
                runtime = m.process_references()
            with self.assertRaisesRegex(m.Unsafe, 'reference'):
                m.references(p, runtime)
        finally:
            child.terminate()
            child.wait(timeout=5)

    def test_reverse_symlink_protects_scratch(self):
        p = self.fixture()
        (self.root / 'dormant-tool').symlink_to(p)
        with patch.object(m, 'LINK_ROOTS', [str(self.root)]):
            runtime = m.process_references()
        with self.assertRaisesRegex(m.Unsafe, 'reference'):
            m.references(p, runtime)

    def test_native_cache_symlink_is_refused(self):
        p = self.root / '.npm'
        p.mkdir()
        target = self.root / 'important'
        target.mkdir()
        (p / '_cacache').symlink_to(target, target_is_directory=True)
        with patch.object(m, 'run', return_value=''):
            with self.assertRaisesRegex(m.Unsafe, 'symlinked_native_cache'):
                m.native_clean({'path': str(p), 'kind': 'npm'}, True)
        self.assertTrue(target.exists())

    def test_bun_native_cache_validation_and_fallback_clean(self):
        bun_cache = self.root / '.bun' / 'install' / 'cache'
        bun_cache.mkdir(parents=True)
        for cur in (self.root / '.bun', self.root / '.bun' / 'install', bun_cache):
            cur.chmod(0o700)
        pkg = bun_cache / 'demo@1.0.0'
        pkg.mkdir(mode=0o700)
        (pkg / 'index.js').write_text('export default 1;\n')
        cfg = {**self.cfg, 'native_caches': [{'path': str(bun_cache), 'kind': 'bun'}]}
        cfg_file = self.root / 'bun-cfg.json'
        cfg_file.write_text(m.json.dumps(cfg))
        cfg_file.chmod(0o600)
        with patch.object(m, 'TMP_ROOTS', {self.scratch}):
            parsed = m.configuration(cfg_file)
        self.assertEqual(parsed['native_caches'][0]['kind'], 'bun')
        with patch.object(m, 'run', return_value=''), patch.object(m.shutil, 'which', return_value=None):
            self.assertEqual(m.native_clean({'path': str(bun_cache), 'kind': 'bun'}, False), 'would_clean')
            self.assertTrue(pkg.exists())
            self.assertEqual(m.native_clean({'path': str(bun_cache), 'kind': 'bun'}, True), 'cleaned')
            self.assertFalse(pkg.exists())
            self.assertTrue(bun_cache.is_dir())
        bad_cfg = self.root / 'bad-bun.json'
        bad_cfg.write_text(m.json.dumps({**self.cfg, 'native_caches': [{'path': str(self.root / '.bun'), 'kind': 'bun'}]}))
        bad_cfg.chmod(0o600)
        with patch.object(m, 'TMP_ROOTS', {self.scratch}), self.assertRaisesRegex(m.Unsafe, 'unexpected_native_cache_path'):
            m.configuration(bad_cfg)

    def test_fixture_with_credentials_or_private_state_is_kept(self):
        p = self.fixture()
        (p / 'auth.json').write_text('{"fixture-token":"do-not-delete"}')
        found, kept = self.planned()
        self.assertFalse(found)
        self.assertEqual(kept[0]['reason'], 'fixture_contains_private_state')

    def test_ignored_worktree_credentials_are_kept(self):
        repo = self.root / 'repo'
        repo.mkdir()
        self.git('-C', str(repo), 'init', '-q')
        (repo / '.gitignore').write_text('.env\n')
        self.git('-C', str(repo), 'add', '.')
        self.git('-C', str(repo), 'commit', '-qm', 'fixture')
        wt = self.scratch / 'caw-worktree'
        self.git('-C', str(repo), 'worktree', 'add', '-qb', 'fixture-work', str(wt))
        (wt / '.env').write_text('UNIQUE_PRIVATE_VALUE=fixture')
        self.assertFalse(m.worktree_retained(wt, str(repo)))

    def test_playwright_mcp_scratch_and_untracked_repo_artifacts(self):
        self.fixture('playwright-mcp-session1')
        self.fixture('playwright-download-volOMz')
        self.fixture('playwright_chromiumdev_profile-abc123')
        self.fixture('playwright-artifacts-xyz987')
        self.fixture('cweb-auth-layout-abc123')
        self.fixture('cweb-orch-eff-xyz789')
        self.fixture('cweb-production-seal-123456')
        repo = self.root / 'repo'
        repo.mkdir()
        self.git('-C', str(repo), 'init', '-q')
        tracked = repo / 'test-results'
        tracked.mkdir()
        (tracked / 'baseline.json').write_text('{"tracked":true}\n')
        self.git('-C', str(repo), 'add', '.')
        self.git('-C', str(repo), 'commit', '-qm', 'fixture')
        untracked = repo / '.playwright-cli'
        untracked.mkdir()
        (untracked / 'page-1.yml').write_text('snapshot: true\n')
        self.cfg['repositories'] = [str(repo)]
        found, kept = self.planned()
        self.assertEqual({row['path'] for row in found}, {
            str(self.scratch / 'playwright-mcp-session1'),
            str(self.scratch / 'playwright-download-volOMz'),
            str(self.scratch / 'playwright_chromiumdev_profile-abc123'),
            str(self.scratch / 'playwright-artifacts-xyz987'),
            str(self.scratch / 'cweb-auth-layout-abc123'),
            str(self.scratch / 'cweb-orch-eff-xyz789'),
            str(self.scratch / 'cweb-production-seal-123456'),
            str(untracked),
        })
        self.assertFalse(kept)
        self.assertTrue(tracked.exists())

    def test_cloud_directory_rejected_before_any_stat(self):
        with patch.object(Path, 'lstat') as inspect:
            with self.assertRaises(m.Unsafe):
                m.local_tree(self.scratch / 'CloudDrive2' / 'demo', [(Path('/'), 'ext4', '/', '8:1')])
            inspect.assert_not_called()

    def test_bind_and_remote_subtrees_rejected_before_filesystem_access(self):
        candidate = self.scratch / 'caw-seed-temp'
        base = [(Path('/'), 'ext4', '/', '8:1')]
        for mount, fs, source, device in [
                (candidate / 'mount', 'ext4', '/other', '8:1'),
                (candidate / 'mount', 'fuse.remote', '/', '0:9'),
                (candidate, 'tmpfs', '/', '0:10'),
                (self.scratch, 'ext4', '/other', '8:1'),
                (self.scratch, 'ext4', '/', '8:1'),
                (self.scratch, 'nfs4', '/', '0:8')]:
            with self.subTest(fs=fs, mount=mount), patch.object(Path, 'lstat') as inspect:
                with self.assertRaises(m.Unsafe):
                    m.local_tree(candidate, base + [(mount, fs, source, device)])
                inspect.assert_not_called()

    def test_scratch_listing_does_not_authorize_mounted_child(self):
        mount = self.fixture('caw-seed-mounted')
        ordinary = self.fixture()
        rows = m.mount_table() + [(mount, 'fuse.remote', '/', '0:19')]
        with patch.object(m, 'mount_table', return_value=rows):
            found, kept = self.planned()
        self.assertEqual([c['path'] for c in found], [str(ordinary)])
        self.assertEqual([c['path'] for c in kept], [str(mount)])

    def test_backup_and_nested_keep_are_not_scratch(self):
        self.fixture('caw-backup-20251002')
        self.fixture('caw-before-cutover')
        for i, name in enumerate(['.keep', '.log-cleanup.keep', 'source.before-cleanup', 'file.bak']):
            inner = self.fixture('caw-seed-' + str(i)) / 'nested'
            inner.mkdir()
            (inner / name).touch()
        found, kept = self.planned()
        self.assertFalse(found)
        self.assertEqual(len(kept), 6)

    def test_link_inspection_never_resolves_the_target(self):
        entry = self.fixture() / 'link.py'
        entry.symlink_to('/mnt/never-local/remote')
        with patch.object(Path, 'resolve', side_effect=AssertionError('resolved a link')):
            with self.assertRaisesRegex(m.Unsafe, 'symlink'):
                m.local_tree(entry / 'nested')
            self.assertEqual(list(m.links_under(self.root, m.mount_table())), [Path('/mnt/never-local/remote')])
            self.assertFalse(m.source_is_retained(entry, set()))
            found, kept = self.planned()
        self.assertFalse(found)
        self.assertEqual(len(kept), 1)

    def test_foreign_worktree_gitdir_never_enters_git(self):
        wt = self.fixture()
        (wt / '.git').write_text('gitdir: /mnt/never-local/remote\n')
        with patch.object(m, 'run') as git:
            self.assertFalse(m.worktree_retained(wt, self.root))
            git.assert_not_called()

    def test_changed_mount_aborts_apply_before_references(self):
        path = self.fixture()
        row = dict(path=str(path), kind='fixture', repo=None, **m.inventory(path))
        rows = m.mount_table() + [(path / 'subdir', 'ext4', '/foreign', '8:1')]
        with patch.object(m, 'plan', return_value=([row], [])), patch.object(m, 'references') as refs, \
                patch.object(m, 'mount_table', return_value=rows):
            with self.assertRaisesRegex(m.Unsafe, 'nested_mount'):
                m.execute(self.cfg, apply=True)
            refs.assert_not_called()
        self.assertTrue(path.exists())

    def test_git_objects_passes_missing_allow_any_for_partial_clones(self):
        repo = self.root / 'partial-repo'
        repo.mkdir()
        with patch.object(m, 'run', return_value='deadbeef file.txt\n') as run_mock:
            objs = m.git_objects([str(repo)])
        self.assertEqual(objs, {'deadbeef'})
        run_mock.assert_called_once_with(
            'git', '-C', str(repo), 'rev-list', '--objects', '--all', '--missing=allow-any')


if __name__ == '__main__':
    unittest.main()
