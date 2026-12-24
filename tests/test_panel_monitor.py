import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('monitor', ROOT / 'integrations/scripts-panel/monitor.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class PanelTests(unittest.TestCase):
    def entry(self, **overrides):
        metrics = {'last_run_at': 1000, 'next_run_at': 2000, 'last_bytes': 1024,
                   'last_status': 'ok', 'schedule_active': True, 'last_bytes_basis': 'filesystem_delta',
                   'estimate': {'status': 'partial', 'lower_bytes': 1024, 'upper_bytes': 2048,
                                'generated_at': 1000, 'notes': ['<script>bad()</script>']}}
        metrics.update(overrides)
        return {'ok': True, 'last_success_at': 1000, 'metrics': metrics}

    def test_four_fields_and_range_and_escaping(self):
        output = m.render(self.entry(), now=1001)
        for label in ['上次运行时间', '下次运行时间', '上次清理多少', '下次预计清理多少']:
            self.assertIn(label, output)
        self.assertIn('1.0 KiB – 2.0 KiB', output)
        self.assertIn('净释放', output)
        self.assertNotIn('<script>', output)
        self.assertIn('&lt;script&gt;', output)

    def test_missing_or_failed_estimate_is_not_zero(self):
        output = m.render({}, now=1001)
        self.assertIn('未知 · 等待采集', output)
        self.assertNotIn('0 B', output)
        output = m.render(self.entry(estimate={'status': 'unknown'}), now=1001)
        self.assertIn('暂无法估算', output)
        self.assertNotIn('0 B', output)

    def test_failed_host_retains_only_explicitly_historical_values(self):
        old = self.entry()['metrics']
        output = m.render({'ok': False, 'last_success_at': 1000, 'last_known': old}, now=1001)
        self.assertIn('上次缓存', output)
        self.assertIn('等待采集', output)
        self.assertIn('待确认', output)

    def test_negative_space_delta_is_not_reported_as_freed(self):
        output = m.render(self.entry(last_bytes=-1024), now=1001)
        self.assertIn('净增 1.0 KiB 空间占用', output)
        self.assertNotIn('约 1.0 KiB 净释放', output)

    def test_error_keeps_previous_success_and_does_not_fake_online(self):
        old = self.entry()
        with patch.object(m, 'probe', side_effect=ValueError('DO NOT LEAK THIS')):
            _, result = m.updated_entry({'id': 'device'}, {}, old)
        self.assertFalse(result['ok'])
        self.assertEqual(result['last_known'], old['metrics'])
        self.assertNotIn('DO NOT LEAK', str(result))

    def test_nested_windows_envelope_and_invalid_metrics(self):
        import json
        value = {'schema': 1, 'sampled_at': 1000, 'last_bytes': 10}
        self.assertEqual(m.unwrap(json.dumps({'exit_code': 0, 'stdout': json.dumps(value)})), value)
        with self.assertRaises(ValueError):
            m.unwrap(json.dumps({'schema': 1, 'last_bytes': True}))

    def test_page_visit_collects_before_returning_without_background_service(self):
        snapshot = {'collected_at': 0}
        def finished():
            snapshot['collected_at'] = 1000
        with patch.object(m, 'time') as clock, patch.object(m, 'cached', return_value=snapshot), \
                patch.object(m, 'collect', side_effect=finished) as collect, \
                patch.object(m.subprocess, 'run') as process:
            clock.time.return_value = 1000
            m.refresh()
            self.assertEqual(snapshot['collected_at'], 1000)
            collect.assert_called_once()
            process.assert_not_called()

    def test_repeated_visits_reuse_recent_result_but_future_cache_is_refreshed(self):
        for timestamp, expected in [(995, False), (980, True), (1010, True)]:
            with patch.object(m.time, 'time', return_value=1000), \
                    patch.object(m, 'cached', return_value={'collected_at': timestamp}), \
                    patch.object(m, 'collect') as collect:
                m.refresh()
                self.assertEqual(collect.called, expected)


if __name__ == '__main__':
    unittest.main()
