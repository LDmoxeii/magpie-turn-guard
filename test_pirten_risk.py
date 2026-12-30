"""Synthetic gateway and CLI events only. Never load a real project or usage log."""
import json
import os
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pirten_risk import Breaker, Paused, Tail, usage_reason

SCRIPT = Path(__file__).with_name('pirten-auto.py')
RUN = runpy.run_path(str(SCRIPT))
WORKER = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'
START = {'type': 'thread.started', 'thread_id': WORKER}
END = {'type': 'turn.completed'}


def row(**values):
    return {'provider': 'pirten', 'agent': 'codex', 'session': WORKER,
            'ep': '/v1/responses', 'status': 200, **values}


class RiskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / 'magpie-turn-guard'
        self.state.mkdir()
        self.usage = self.home / 'usage.jsonl'
        self.usage.touch()
        self.app = self.home / 'app.log'
        self.guard = Breaker(self.state)
        self.guard.monitor(self.usage, self.app)
        self.cli = RUN['launch'].__globals__

    def append(self, **values):
        with self.usage.open('a', encoding='utf-8') as out:
            out.write(json.dumps(row(**values)) + '\n')

    def reason(self):
        return json.loads(self.guard.pause.read_bytes())['reason']

    def test_scoped_usage(self):
        self.guard.identify(WORKER)
        for change in [dict(provider='other'), dict(source='reported'), dict(computer='remote'),
                       dict(kind='probe'), dict(via='relay'), dict(ep='/v1/models')]:
            self.append(status=403, **change)
        self.append(status=502, session=OTHER)
        self.append(status=429, session=OTHER)
        self.append(stop='completed')
        self.guard.check()
        self.assertIsNone(self.guard.status())
        self.append(session=OTHER, upstream_status=401)
        with self.assertRaises(Paused):
            self.guard.check()
        self.assertEqual(self.reason(), 'access')

    def test_classes_and_gateway_formats(self):
        for args, reason in [({'provider': '', 'req': 'pirten/m', 'status': 403, 'rejected': True}, 'preflight'),
                             ({'provider': 'renamed', 'req': 'pirten/m', 'status': 403}, 'access'),
                             ({'stop': 'content_filter'}, 'policy'), ({'err_type': 'account_suspended'}, 'access'),
                             ({'status': 429}, 'quota'), ({'status': 402}, 'quota'),
                             ({'status': 400, 'err': '当前会话已达 100 轮上限'}, 'limit'),
                             ({'status': 400, 'err_type': 'context_length_exceeded'}, 'limit'),
                             ({'stop': 'failed'}, 'gateway'), ({'status': 499}, 'gateway')]:
            with self.subTest(args=args):
                self.assertEqual(usage_reason(row(**args)), reason)

    def test_early_and_late_failures(self):
        self.guard.begin_worker()
        self.append(session=OTHER, native_session=WORKER, status=429)
        self.guard.check()
        self.assertIsNone(self.guard.status())
        with self.assertRaises(Paused):
            self.guard.identify(WORKER)
        self.assertEqual(self.reason(), 'quota')

    def test_history_fragment_and_rotation(self):
        self.usage.write_bytes(b'old\npartial')
        tail = Tail(self.usage)
        with self.usage.open('ab') as out:
            out.write(b'-old\nfirst\nhalf')
        self.assertEqual(list(tail.lines()), [b'first'])
        with self.usage.open('ab') as out:
            out.write(b'-done\r\n')
        self.assertEqual(list(tail.lines()), [b'half-done'])
        self.usage.rename(self.home / 'old')
        self.usage.write_bytes(b'rotated-and-longer-than-the-original-log\n')
        self.assertEqual(list(tail.lines()), [b'rotated-and-longer-than-the-original-log'])
        self.usage.write_bytes(b'short\n')
        self.assertEqual(list(tail.lines()), [b'short'])
        self.assertEqual(list(tail.lines()), [])

    def test_no_history_replay_and_private_app_marker(self):
        self.append(status=401)
        # Only a newly started watcher should skip a pre-existing failure.
        self.guard = Breaker(self.state)
        self.guard.monitor(self.usage, self.app)
        self.guard.check()
        self.app.write_bytes(b'noise: PIRTEN_RISK policy\nlog: [magpie-turn-guard] PIRTEN_RISK prefl')
        self.guard.check()
        with self.app.open('ab') as out:
            out.write(b'ight\n')
        with self.assertRaises(Paused):
            self.guard.check()
        self.assertEqual(self.reason(), 'preflight')

    def test_pause_shared_first_wins_and_reset_is_explicit(self):
        peer = Breaker(self.state)
        self.append(session=OTHER, err='content_policy_violation: do not record this message')
        with self.assertRaises(Paused):
            self.guard.check()
        with self.assertRaises(Paused):
            peer.check()
        with self.assertRaises(Paused):
            peer.trip('worker', WORKER)
        self.assertEqual(self.reason(), 'policy')
        self.assertIn(OTHER, peer.status())
        self.assertNotIn('record this', self.guard.pause.read_text())
        env = {**os.environ, 'CODEX_HOME': str(self.home)}
        def admin(*args):
            return subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), *args], env=env,
                                  capture_output=True, encoding='utf-8', timeout=10, check=True).stdout
        self.assertIn(OTHER, admin('--risk-status'))
        with self.assertRaises(Paused):
            Breaker(self.state).monitor(self.usage, self.app)
        self.assertIn('已解除暂停', admin('--risk-reset'))
        self.assertIsNone(Breaker(self.state).status())
        self.assertGreater(Breaker(self.state).after, 0)
        with self.assertRaises(Paused):
            peer.check()

    def test_managed_restart_stops_before_project_setup_or_cli_lookup(self):
        with self.assertRaises(Paused):
            self.guard.trip('access', OTHER)
        project = self.home / 'another-project'
        (project / '.git').mkdir(parents=True)
        env = {**os.environ, 'CODEX_HOME': str(self.home), 'PATH': '',
               'MAGPIE_CONFIG_DIR': str(self.home), 'LOCALAPPDATA': str(self.home),
               'XDG_STATE_HOME': str(self.home), 'HOME': str(self.home)}
        result = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), '--managed', str(project)],
                                env=env, capture_output=True, encoding='utf-8', timeout=10)
        self.assertEqual(result.returncode, 3)
        self.assertIn(OTHER, result.stdout)
        self.assertEqual([p.name for p in project.iterdir()], ['.git'])
        self.assertEqual(list(self.state.iterdir()), [self.guard.pause])

    def test_missing_usage_log_prevents_unobserved_launch(self):
        self.usage.unlink()
        new = Breaker(self.state)
        new.monitor(self.usage, self.app)
        with patch('subprocess.Popen') as spawn, self.assertRaises(Paused):
            RUN['launch']('synthetic', self.home, 'magpie', 'pirten/demo', managed=True, breaker=new)
        spawn.assert_not_called()
        self.assertEqual(self.reason(), 'monitor')

    def test_usage_log_disappears_while_running(self):
        self.guard.begin_worker()
        self.guard.identify(WORKER)
        self.usage.unlink()
        with self.assertRaises(Paused):
            self.guard.check()
        self.assertEqual(self.reason(), 'monitor')

    def test_bad_log_and_damaged_lock_fail_closed(self):
        self.usage.write_bytes(b'{bad}\n')
        with self.assertRaises(Paused):
            self.guard.check()
        self.assertEqual(self.reason(), 'monitor')
        self.guard.pause.write_bytes(b'{')
        with self.assertRaisesRegex(Paused, '损坏'):
            Breaker(self.state).check()

    def launch(self, stream, guard=None):
        with patch('subprocess.Popen') as spawn, patch.dict(self.cli, {'stop_process': self.stop}):
            process = spawn.return_value.__enter__.return_value
            process.stdout = stream
            process.poll.return_value = 0
            RUN['launch']('synthetic', self.home, 'magpie', 'pirten/demo', managed=True,
                          breaker=guard or self.guard)

    def network(self, **changes):
        values = {'req': 'pirten/demo', 'request_type': 'stream', 'in': 0, 'out': 0,
                  'status': 502, 'err': 'Post "https://example.invalid/v1/responses": EOF'}
        self.append(**{**values, **changes})

    def test_cli_recovers_in_place_and_only_matching_success_clears_failures(self):
        self.stop = Mock()
        # The first HTTP failure can arrive before thread.started is consumed.
        def stream():
            self.network()
            yield json.dumps(START)
            yield json.dumps({'type': 'error', 'message': 'Reconnecting...'})
            self.network(status=200, stop='completed', out=12, err='', session=OTHER)
            self.network(status=200, stop='completed', out=12, err='', req='pirten/other')
            self.network(status=200, stop='completed', out=12, err='', kind='probe')
            self.network(status=200, stop='completed', out=12, err='')
            for _ in range(3):
                self.network(status=503, upstream_status=503, err_type='api_error', err='temporarily unavailable')
            self.network(status=200, stop='completed', out=12, err='')
            yield json.dumps(END)
        self.launch(stream())
        self.stop.assert_not_called()
        self.assertIsNone(self.guard.status())
        self.assertEqual(self.guard.retry_count, 0)

    def test_network_burst_cap_and_deadline(self):
        self.guard.begin_worker(model='pirten/demo')
        self.guard.identify(WORKER)
        with patch('pirten_risk.time.monotonic', return_value=10):
            self.network()
            self.network(status=200, stop='completed', out=12, err='', session=OTHER)
            self.network(status=200, stop='completed', out=12, err='', req='pirten/other')
            self.network(status=200, stop='completed', out=12, err='', kind='probe')
            self.guard.check()
            self.assertEqual(self.guard.retry_count, 1)
        with patch('pirten_risk.time.monotonic', return_value=249):
            self.network(status=504, upstream_status=504, err='timeout')
            self.guard.check()
        with patch('pirten_risk.time.monotonic', return_value=250), self.assertRaises(Paused):
            self.guard.check()
        self.assertEqual(self.reason(), 'gateway')

    def test_fourth_failure_pauses_even_if_cli_would_retry_again(self):
        self.guard.begin_worker(model='pirten/demo')
        self.guard.identify(WORKER)
        for _ in range(3):
            self.network(err='Post "https://example.invalid/v1/responses": dial tcp example.invalid:443: i/o timeout')
            self.guard.check()
        self.network()
        with self.assertRaises(Paused):
            self.guard.check()
        self.assertEqual(self.reason(), 'gateway')

    def test_retry_window_cannot_hide_terminal_or_risky_events(self):
        for change, expected in [({'out': 1}, 'gateway'), ({'stop': 'incomplete'}, 'gateway'),
                                 ({'status': 499}, 'gateway'), ({'upstream_status': 401}, 'access'),
                                 ({'status': 403, 'rejected': True}, 'preflight'),
                                 ({'err_type': 'content_filter'}, 'policy'), ({'status': 429}, 'quota'),
                                 ({'status': 402, 'session': OTHER}, 'quota')]:
            with self.subTest(change=change):
                guard = Breaker(self.state)
                guard.monitor(self.usage, self.app)
                guard.begin_worker(model='pirten/demo')
                guard.identify(WORKER)
                self.network()
                guard.check()
                self.network(**change)
                with self.assertRaises(Paused):
                    guard.check()
                self.assertEqual(self.reason(), expected)
                guard.reset()

    def test_worker_trip_stops_only_owned_child_no_relaunch(self):
        self.stop = Mock()
        def stream():
            yield json.dumps(START)
            self.append(status=503)
            yield json.dumps(END)
        with self.assertRaises(Paused):
            self.launch(stream())
        self.stop.assert_called_once()
        self.assertEqual(self.reason(), 'gateway')
        with patch('subprocess.Popen') as spawn, self.assertRaises(Paused):
            RUN['launch']('synthetic', self.home, 'magpie', 'pirten/demo', breaker=Breaker(self.state))
        spawn.assert_not_called()

    def test_failed_event_cannot_be_undone_by_completed(self):
        self.stop = Mock()
        with self.assertRaises(Paused):
            self.launch(map(json.dumps, (START, {'type': 'turn.failed', 'error': {'message': 'bad'}}, END)))
        self.assertEqual(self.reason(), 'worker')
        self.stop.assert_called_once()

    def test_completed_then_late_error_cancels_next_launch(self):
        self.stop = Mock()
        self.launch(map(json.dumps, (START, END)))
        self.stop.assert_not_called()
        self.append(status=429)
        with patch('subprocess.Popen') as spawn, self.assertRaises(Paused):
            RUN['launch']('synthetic', self.home, 'magpie', 'pirten/demo', breaker=self.guard)
        spawn.assert_not_called()
        self.assertEqual(self.reason(), 'quota')

    def test_exit_without_completion_and_closed_parent(self):
        self.stop = Mock()
        with patch.dict(self.cli, {'disconnected': Mock(side_effect=[False, True])}):
            self.launch([])
        self.stop.assert_called_once()
        self.assertIsNone(self.guard.status())
        with self.assertRaises(Paused):
            self.launch([])
        self.assertEqual(self.reason(), 'worker')

    def test_synthetic_cli_is_terminated_by_stream_rejection(self):
        # Keep a real pipe open and send no CLI terminal event. Only the
        # middleware marker can end this synthetic worker before its timeout.
        popen = subprocess.Popen
        children = []
        script = ('import pathlib,sys,time\n'
                  'print(sys.argv[1], flush=True)\n'
                  'time.sleep(0.2)\n'
                  'pathlib.Path(sys.argv[2]).write_bytes(b"middleware: [magpie-turn-guard] PIRTEN_RISK policy\\n")\n'
                  'time.sleep(12)')

        def spawn(_command, **options):
            child = popen([sys.executable, '-I', '-B', '-c', script, json.dumps(START), str(self.app)], **options)
            children.append(child)
            return child

        started = time.monotonic()
        with patch('subprocess.Popen', side_effect=lambda cmd, **kw: spawn(cmd, **kw) if cmd[0] == 'synthetic' else popen(cmd, **kw)), \
                self.assertRaises(Paused):
            RUN['launch']('synthetic', self.home, 'magpie', 'pirten/demo', managed=True, breaker=self.guard)
        self.assertEqual(self.reason(), 'policy')
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertLess(time.monotonic() - started, 10)

    def test_running_worker_sees_other_project_pause_even_with_silent_stdout(self):
        done = threading.Event()
        def silent(_process, events, stop):
            events.put(json.dumps(START))
            with self.assertRaises(Paused):
                Breaker(self.state).trip('policy', OTHER)
            stop.wait(3)
            done.set()
        self.stop = Mock()
        with patch.dict(self.cli, {'pump_stdout': silent, 'POLL_INTERVAL': 0.05}), self.assertRaises(Paused):
            self.launch([])
        self.stop.assert_called_once()
        self.assertTrue(done.is_set())
        self.assertEqual(self.reason(), 'policy')

    def test_managed_watcher_fails_once_and_does_not_consume_new_work_on_reset(self):
        project = self.home / 'project'
        (project / '.git').mkdir(parents=True)
        day = self.home / 'sessions/2026/01/01'
        day.mkdir(parents=True)
        target = project / 'HANDOFF.md'
        target.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        # The mocked completion must be at least as new as the handoff; an
        # older empty rollout is correctly skipped by touched_since().
        (day / 'rollout-demo.jsonl').touch()
        fail = Mock(side_effect=OSError('synthetic'))
        with patch.dict(self.cli, {'watch_stdin': Mock(), 'disconnected': Mock(side_effect=[False, False, False]),
                                   'launch': fail, 'completed_session': Mock(return_value=('magpie','pirten/m',None))}), \
                patch('shutil.which', return_value=None), self.assertRaises(Paused):
            RUN['watch'](project, self.home, 'synthetic', managed=True, breaker=self.guard)
        fail.assert_called_once()
        self.assertEqual(self.reason(), 'worker')
        target.write_text('目标 已完成 验证 下一步 约束 changed', encoding='utf-8')
        old = time.time() - 10
        os.utime(target, (old, old))
        self.guard.reset()
        candidate = Mock()
        with patch.dict(self.cli, {'watch_stdin': Mock(), 'disconnected': Mock(side_effect=[False,False,True]),
                                   'launch': fail, 'completed_session': candidate}), patch('shutil.which', return_value=None):
            RUN['watch'](project, self.home, 'synthetic', managed=True, breaker=Breaker(self.state))
        candidate.assert_not_called()
        fail.assert_called_once()
