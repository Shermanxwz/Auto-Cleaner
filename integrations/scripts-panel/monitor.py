#!/usr/bin/env python3
"""Cached fleet telemetry for existing audit cards; no cleanup operations."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime
import fcntl
import html
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tempfile
import time

CONFIG = Path('/etc/scripts-panel/auto-cleaner.json')
CACHE = Path('/var/lib/scripts-panel/auto-cleaner/status.json')


def trusted_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError('untrusted_configuration')
    return path.read_text()


def config():
    value = json.loads(trusted_file(CONFIG))
    if value.get('schema') != 1 or not isinstance(value.get('hosts'), list):
        raise ValueError('invalid_configuration')
    return value


def cached():
    try:
        value = json.loads(CACHE.read_text())
        return value if value.get('schema') == 1 else {}
    except (OSError, ValueError, AttributeError):
        return {}


def password(source, variable):
    if not re.fullmatch('[A-Z][A-Z0-9_]*PASS', variable):
        raise ValueError('invalid_credential_reference')
    match = re.search(r'^' + re.escape(variable) + r'=(.+)$', trusted_file(Path(source)), re.MULTILINE)
    if not match:
        raise ValueError('credential_reference_missing')
    parts = shlex.split(match.group(1))
    if len(parts) != 1 or not parts[0]:
        raise ValueError('invalid_credential_reference')
    return parts[0]


def unwrap(output):
    value = json.loads(output)
    for _ in range(5):
        if isinstance(value, dict) and value.get('schema') == 1:
            if value.get('error'):
                raise ValueError('probe_failed')
            for key in ('sampled_at', 'last_run_at', 'next_run_at', 'last_bytes'):
                if value.get(key) is not None and type(value[key]) is not int:
                    raise ValueError('invalid_metric')
            return value
        if not isinstance(value, dict) or value.get('exit_code', value.get('exit_status', 0)) != 0:
            break
        child = value.get('stdout', value.get('result'))
        value = json.loads(child) if isinstance(child, str) else child
    raise ValueError('invalid_metric_envelope')


def probe(host, settings):
    env = {**os.environ, 'LC_ALL': 'C'}
    if host.get('local'):
        args = host['argv']
    else:
        args = ['ssh', '-T', '-o', 'ConnectTimeout=8', '-o', 'ConnectionAttempts=1',
                '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=2',
                '-o', 'StrictHostKeyChecking=yes', '-o', 'HostKeyAlgorithms=ssh-ed25519',
                '-o', 'UpdateHostKeys=no',
                '-o', 'UserKnownHostsFile=' + settings['known_hosts'], '-o', 'LogLevel=ERROR']
        if host.get('identity_file'):
            args += ['-i', host['identity_file'], '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes']
        else:
            env['SSHPASS'] = password(settings['credential_source'], host['credential_variable'])
            args = ['sshpass', '-e', *args, '-o', 'PreferredAuthentications=password', '-o', 'PubkeyAuthentication=no']
        args += [host['target'], host['command']]
    p = subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace', env=env, timeout=80)
    if p.returncode or len(p.stdout) > 262144:
        raise ValueError('probe_failed')
    return unwrap(p.stdout)


def updated_entry(host, settings, old):
    now = int(time.time())
    try:
        metrics = probe(host, settings)
        return host['id'], {'ok': True, 'metrics': metrics, 'attempted_at': now, 'last_success_at': int(time.time())}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return host['id'], {'ok': False, 'attempted_at': now,
            'error': '采集失败或设备不可达', 'last_success_at': old.get('last_success_at'),
            'last_known': old.get('metrics') or old.get('last_known')}


def collect():
    settings = config()
    CACHE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = CACHE.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError('untrusted_cache_directory')
    lock = os.open(str(CACHE.parent / 'collect.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        old = cached().get('hosts', {})
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda h: updated_entry(h, settings, old.get(h['id'], {})), settings['hosts']))
        data = {'schema': 1, 'collected_at': int(time.time()), 'hosts': dict(rows)}
        fd, name = tempfile.mkstemp(prefix='.status-', dir=str(CACHE.parent))
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(data, stream, ensure_ascii=False)
                stream.write('\n')
            os.replace(name, str(CACHE))
        finally:
            if os.path.exists(name):
                os.unlink(name)
    finally:
        os.close(lock)


def refresh():
    age = time.time() - cached().get('collected_at', 0)
    if 0 <= age < 15:
        return
    # The page waits for this read-only collection before rendering its cards.
    # No timer, scheduler or detached background collector is started here.
    collect()


def human_bytes(value):
    number = abs(value)
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if number < 1024 or unit == 'TiB':
            return '{} {}'.format(int(number) if unit == 'B' else '{:.1f}'.format(number), unit)
        number /= 1024


def human_time(value):
    if not isinstance(value, (int, float)) or value <= 0:
        return '暂无记录'
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.fromtimestamp(value, tz).strftime('%Y-%m-%d %H:%M:%S')


def render(entry, now=None):
    now = int(time.time()) if now is None else now
    fresh = entry.get('ok') is True and now - entry.get('last_success_at', 0) <= 900
    metrics = entry.get('metrics') or entry.get('last_known') or {}
    active = metrics.get('schedule_active') is True
    if not fresh:
        status, color = '状态待更新 · ' + ('采集失败' if entry else '首次采集中'), 'yellow'
    elif not active:
        status, color = '自动清理未启用', 'red'
    elif metrics.get('last_status') in ('failed', 'degraded', 'partial'):
        status, color = '上次运行异常 · 定时清理已启用', 'red'
    else:
        status, color = '定时清理已启用', 'green'
    values = [human_time(metrics.get('last_run_at')),
              human_time(metrics.get('next_run_at')) if fresh and active else '待确认' if not fresh else '未安排']
    last = metrics.get('last_bytes')
    last_tip = 'Windows 实际删除文件的大小'
    if type(last) is not int:
        last_text = '暂无可用记录'
    elif metrics.get('last_bytes_basis') == 'filesystem_delta':
        last_text = ('净增 ' if last < 0 else '约 ') + human_bytes(last) + (' 空间占用' if last < 0 else ' 净释放')
        last_tip = 'Linux 清理前后的可用空间净变化，包含同期并发写入，不等于逐文件删除量'
    else:
        last_text = human_bytes(last)
    if not fresh and metrics:
        values[0] += '（上次缓存）'
        last_text += '（上次缓存）'
    values.append(last_text)
    prediction = metrics.get('estimate') or {}
    lo, hi = prediction.get('lower_bytes'), prediction.get('upper_bytes')
    estimated = fresh and prediction.get('status') in ('ok', 'partial') and type(lo) is int and type(hi) is int and 0 <= lo <= hi
    if estimated:
        forecast = '约 ' + human_bytes(lo) if lo == hi else '约 ' + human_bytes(lo) + ' – ' + human_bytes(hi)
        if prediction.get('status') == 'partial':
            forecast += ' · 可计量项'
    else:
        forecast = '暂无法估算' if fresh else '未知 · 等待采集'
    values.append(forecast)
    notes = '；'.join(str(s) for s in prediction.get('notes', []))
    notes += '；估算时间：' + human_time(prediction.get('generated_at'))
    tips = ['清理记录时间，统一为北京时间', '来自设备实际定时任务，统一为北京时间', last_tip, notes]
    labels = ['上次运行时间', '下次运行时间', '上次清理多少', '下次预计清理多少']
    output = ['<div class="row ac-header"><span class="k">Auto-Cleaner</span><span class="v {}">{}</span></div>'.format(color, html.escape(status)),
              '<div class="ac-grid" data-autocleaner="1">']
    for label, value, tip in zip(labels, values, tips):
        output.append('<div class="ac-cell" title="{}"><span class="ac-label">{}</span><span class="ac-value">{}</span></div>'.format(
            html.escape(tip, quote=True), html.escape(label), html.escape(value)))
    stamp = human_time(entry.get('last_success_at'))
    output.append('</div><div class="ac-stamp">北京时间 · 更新 {} · 仅进入/刷新页面时检测</div>'.format(stamp))
    return '\n'.join(output)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['collect', 'refresh', 'row'])
    parser.add_argument('host', nargs='?')
    args = parser.parse_args()
    if args.operation == 'collect':
        collect()
    elif args.operation == 'refresh':
        refresh()
    else:
        print(render(cached().get('hosts', {}).get(args.host, {})))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # Never print raw SSH/password source/command errors to CGI or journals.
        raise SystemExit(1)
