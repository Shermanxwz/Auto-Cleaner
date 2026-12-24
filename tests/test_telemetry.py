import importlib.util
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import os
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'libexec/telemetry.py'
if not SOURCE.exists():
    SOURCE = ROOT / 'telemetry.py'
spec = importlib.util.spec_from_file_location('telemetry', SOURCE)
t = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t)


class TelemetryTests(unittest.TestCase):
    def test_npm_estimate_matches_enabled_idle_cache_without_deleting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / '_cacache'
            cache.mkdir()
            item = cache / 'package'
            item.write_bytes(b'x' * 8192)
            policy = {'clean_rules': [], 'package_cache': 0, 'docker': 0,
                      'journal': 0, 'tmpfiles': 0, 'host_plugins': 0,
                      'npm_cache': 1, 'npm_cache_dir': str(root), 'npm_binary': '/bin/true'}
            with patch.object(t.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='node\n')):
                result = t.estimate(policy, int(time.time()) + 86400)
            self.assertEqual(result['lower_bytes'], item.stat().st_blocks * 512)
            self.assertEqual(result['upper_bytes'], result['lower_bytes'])
            self.assertTrue(item.exists())
            with patch.object(t.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='npm install\n')):
                busy = t.estimate(policy, int(time.time()) + 86400)
            self.assertEqual(busy['lower_bytes'], 0)
            self.assertEqual(busy['status'], 'partial')
            self.assertTrue(item.exists())

    def test_docker_nanosecond_timestamp(self):
        self.assertEqual(t.epoch('2026-10-25T21:07:19.366890142Z'),
                         t.epoch('2026-10-25T21:07:19.366890Z'))

    def test_empty_package_cache_does_not_count_directories_or_locks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'partial').mkdir()
            (root / 'lock').write_bytes(b'x' * 8192)
            self.assertEqual(t.package_cache_bytes(root), 0)
            (root / 'cached.deb').write_bytes(b'x' * 8192)
            self.assertEqual(t.package_cache_bytes(root), (root / 'cached.deb').stat().st_blocks * 512)

    def test_forecast_uses_next_time_and_preserves_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = root / 'old.tmp'
            old.write_bytes(b'x' * 8192)
            now = int(time.time())
            os.utime(old, (now - 29 * 86400, now - 29 * 86400))
            rule = 'test|%s|30|*|1|0|excluded' % root
            self.assertEqual(t.scan_rule(rule, now)['files'], 0)
            self.assertEqual(t.scan_rule(rule, now + 2 * 86400)['files'], 1)
            self.assertTrue(old.exists())
            self.assertEqual(old.stat().st_size, 8192)

    def test_excludes_recent_access_locks_links_and_mounts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = int(time.time())
            for name in ['old.tmp', 'recent.tmp', 'busy.lock', 'hard.tmp', 'excluded/data.tmp']:
                p = root / name
                p.parent.mkdir(exist_ok=True)
                p.write_bytes(b'x' * 8192)
                os.utime(p, (now - 40 * 86400, now - 40 * 86400))
            os.utime(root / 'recent.tmp', (now, now - 40 * 86400))
            os.link(root / 'hard.tmp', root / 'another-hard.tmp')
            (root / 'link').symlink_to(root / 'excluded', target_is_directory=True)
            result = t.scan_rule('test|%s|30|*.tmp|1|0|excluded' % root, now)
            self.assertEqual(result['files'], 1)
            self.assertFalse(result['partial'])
            self.assertTrue(t.scan_rule('test|%s|30|*|1|0|' % root, now, max_entries=1)['partial'])

    def test_stopped_or_missing_schedule_is_unknown(self):
        self.assertIsNone(t.scheduled_time({'LoadState': 'not-found'}))
        self.assertIsNone(t.scheduled_time({'LoadState': 'loaded', 'ActiveState': 'inactive'}))
        self.assertIsNone(t.scheduled_time({'LoadState': 'loaded', 'ActiveState': 'active', 'NextElapseUSecRealtime': ''}))

    def test_dbus_time_avoids_ambiguous_cst(self):
        properties = {'LoadState': 'loaded', 'ActiveState': 'active',
                      'NextElapseUSecRealtime': 'Sun 2026-11-01 03:00:00 CST'}
        with patch.object(t, 'command', return_value='t 1793473200000000'):
            self.assertEqual(t.scheduled_time(properties), 1793473200)

    def test_images_respect_references_pins_observation_and_shared_sizes(self):
        now = 40 * 86400
        image = {'Id': 'sha256:a', 'RepoTags': ['app:old'], 'Containers': 0,
                 'Size': 1000, 'SharedSize': 700}
        history = {'images': {'sha256:a': {'tags': ['app:old'], 'unused_since': 0, 'last_seen': now - 86400}}}
        policy = {'image_days': 30}
        self.assertEqual(t.image_bounds([image], history, set(), policy, now), (300, 1000, 1))
        for keep in [{'app:old'}, {'sha256:a'}]:
            self.assertEqual(t.image_bounds([image], history, keep, policy, now), (0, 0, 0))
        self.assertEqual(t.image_bounds([{**image, 'Containers': 1}], history, set(), policy, now), (0, 0, 0))
        self.assertEqual(t.image_bounds([{**image, 'Labels': {'log-cleanup.keep': 'true'}}], history, set(), policy, now), (0, 0, 0))
        self.assertEqual(t.image_bounds([image], None, set(), policy, now), (0, 0, 0))
        self.assertEqual(t.image_bounds([image], history, set(), policy, now + 20 * 86400), (0, 0, 0))

    def test_state_symlink_is_not_read(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)
            (p / 'state').write_text(json.dumps({'secret': 'not-returned'}))
            (p / 'alias').symlink_to(p / 'state')
            with self.assertRaises(ValueError):
                t.read_json(p / 'alias')

    def test_last_bytes_prefers_deleted_file_bytes_when_recorded(self):
        self.assertEqual(t.last_bytes_summary(None), (None, 'filesystem_delta'))
        self.assertEqual(t.last_bytes_summary({'available_change_bytes': -472453120}),
                         (-472453120, 'filesystem_delta'))
        self.assertEqual(t.last_bytes_summary({'available_change_bytes': -472453120, 'deleted_file_bytes': 0}),
                         (0, 'deleted_file_bytes'))
        self.assertEqual(t.last_bytes_summary({'available_change_bytes': -1024, 'deleted_file_bytes': 8192}),
                         (8192, 'deleted_file_bytes'))
        self.assertEqual(t.last_bytes_summary({'available_change_bytes': 4096, 'deleted_file_bytes': True}),
                         (4096, 'filesystem_delta'))


if __name__ == '__main__':
    unittest.main()
