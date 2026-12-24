"""No production spool, Qdrant or network is accessed by these fixtures."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

HERE = Path(__file__).resolve().parent
CANDIDATES = [HERE.parent / 'extras/retire-transcript-refs.py',
              HERE.parent / 'retire-transcript-refs.py']
SOURCE = next(p for p in CANDIDATES if p.is_file())


class ReferenceRepairTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        spec = importlib.util.spec_from_file_location('refs', SOURCE)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.tool.CLAUDE_HOME = self.root / 'claude'
        self.tool.TEST_ROOT = self.root / 'tests'
        self.spool = self.root / 'spool'
        self.spool.mkdir(mode=0o700)
        self.jobs = self.spool / 'transcript-jobs'
        self.jobs.mkdir(mode=0o700)
        self.device = 'fixture-host'

    def add(self, folder, present=False, **overrides):
        session = str(uuid.uuid4())
        source = folder / (session + '.jsonl')
        if present:
            folder.mkdir(parents=True, exist_ok=True)
            source.write_text('real source: must not be archived\n')
        job = {'agent': 'claude-code', 'path': str(source), 'session_id': session, 'source_device': self.device}
        job.update(overrides)
        digest = hashlib.sha256(f"{job['agent']}:{job['session_id']}:{Path(job['path']).resolve()}".encode()).hexdigest()
        path = self.jobs / (digest + '.json')
        path.write_text(json.dumps(job))
        path.chmod(0o600)
        return path, source

    def probe(self, **kwargs):
        return self.add(self.tool.CLAUDE_HOME / 'projects/-opt-codex-monitor', **kwargs)

    def populate(self):
        self.probe()
        self.add(self.tool.CLAUDE_HOME / 'projects/-var-lib-claude-official-web--local-state-claude-official-web-account')
        self.add(self.tool.CLAUDE_HOME / 'projects/-tmp-caw-usage-check-usage-probe')
        self.add(self.tool.TEST_ROOT / 'cb/.claude/projects/-srv-caw-mcheck-cb-projects-workspace')
        self.add(self.tool.CLAUDE_HOME / 'projects/-srv-claude-workspaces')
        self.add(self.tool.CLAUDE_HOME / 'projects/-tmp')
        self.probe(present=True)

    def test_dry_run_only_four_confirmed_origins(self):
        self.populate()
        plan = self.tool.scan(self.spool, self.device)
        self.assertEqual((len(plan['candidates']), len(plan['retained'])), (4, 3))
        self.assertEqual(len(list(self.jobs.glob('*.json'))), 7)
        self.assertFalse((self.spool / 'retired-transcript-jobs').exists())

    def test_archive_is_recoverable_and_preserves_normal_jobs(self):
        self.populate()
        before = {p.name: p.read_bytes() for p in self.jobs.glob('*.json')}
        plan, archive = self.tool.archive(self.spool, self.device, 4)
        self.assertEqual(len(list(self.jobs.glob('*.json'))), 3)
        self.assertEqual(json.loads((archive / 'manifest.json').read_text()), plan)
        for row in plan['candidates']:
            self.assertEqual((archive / row['name']).read_bytes(), before[row['name']])
        for row in plan['retained']:
            self.assertEqual((self.jobs / row['name']).read_bytes(), before[row['name']])
        self.assertEqual(self.tool.archive(self.spool, self.device, 0)[1], None)

    def test_wrong_device_or_agent_preserved(self):
        self.probe(source_device='other')
        self.probe(agent='other')
        self.assertEqual(len(self.tool.scan(self.spool, self.device)['candidates']), 0)

    def test_unknown_test_case_and_noncanonical_filename_preserved(self):
        self.add(self.tool.TEST_ROOT / 'not-diagnosed/.claude/projects/-srv-caw-mcheck-not-diagnosed-projects-workspace')
        path, _ = self.probe()
        path.rename(path.parent / 'unrecognized.json')
        self.assertEqual(len(self.tool.scan(self.spool, self.device)['candidates']), 0)

    def test_mismatched_count_does_nothing(self):
        path, _ = self.probe()
        with self.assertRaisesRegex(ValueError, 'count changed'):
            self.tool.archive(self.spool, self.device, 2)
        self.assertTrue(path.exists())
        self.assertFalse((self.spool / 'retired-transcript-jobs').exists())

    def test_source_reappearing_aborts_before_moves(self):
        path, source = self.probe()
        original, calls = self.tool.scan, []
        def changing_scan(*args):
            if calls:
                source.parent.mkdir(parents=True)
                source.write_text('restored real transcript\n')
            calls.append(True)
            return original(*args)
        with patch.object(self.tool, 'scan', changing_scan), self.assertRaisesRegex(ValueError, 'preflight'):
            self.tool.archive(self.spool, self.device, 1)
        self.assertTrue(path.exists())

    def test_busy_materializer_lock_prevents_apply(self):
        path, _ = self.probe()
        lock = self.spool / '.transcript-materialize.lock'
        with lock.open('w') as handle:
            lock.chmod(0o600)
            self.tool.fcntl.flock(handle, self.tool.fcntl.LOCK_EX | self.tool.fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.tool.archive(self.spool, self.device, 1)
        self.assertTrue(path.exists())

    def test_unsafe_job_files_fail_closed(self):
        for kind in ('permissions', 'symlink', 'hardlink'):
            with self.subTest(kind=kind):
                path, _ = self.probe()
                if kind == 'permissions':
                    path.chmod(0o644)
                elif kind == 'symlink':
                    real = self.root / 'saved'
                    path.rename(real)
                    path.symlink_to(real)
                else:
                    os.link(path, self.root / 'linked')
                with self.assertRaises((ValueError, OSError)):
                    self.tool.archive(self.spool, self.device, 1)
                path.unlink()

    def test_broken_source_symlink_is_not_missing_source(self):
        _, source = self.probe()
        source.parent.mkdir(parents=True)
        source.symlink_to(source.parent / 'missing')
        self.assertEqual(len(self.tool.scan(self.spool, self.device)['candidates']), 0)


if __name__ == '__main__':
    unittest.main()
