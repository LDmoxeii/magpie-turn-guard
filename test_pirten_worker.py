"""Offline GM/desktop tests. All homes, projects, logs and CLI events are synthetic."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

SCRIPT = Path(__file__).with_name('pirten-auto.py').resolve()
AUTO = runpy.run_path(str(SCRIPT))
CLI = AUTO['dispatch'].__globals__
workers = AUTO['workers']
desktop = AUTO['pirten_desktop']
FIRST = '12345678-1234-1234-1234-123456789abc'
NEXT = '12345678-1234-1234-1234-123456789abd'
MESSAGE = '持续任务：HANDOFF，请新开会话，阅读 HANDOFF.md 继续执行。'


def events(session, text=MESSAGE):
    return [json.dumps(row) for row in [
        {'type': 'thread.started', 'thread_id': session},
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}},
        {'type': 'turn.completed'},
    ]]


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project, self.impl, self.gm, self.peer = [self.root / p for p in ('work tree', 'impl', 'gm', 'peer')]
        for project in (self.project, self.impl, self.gm, self.peer):
            (project / '.git').mkdir(parents=True)
        self.home = self.root / 'home'
        self.state = self.home / 'magpie-turn-guard'
        self.state.mkdir(parents=True)
        self.usage = self.root / 'usage.jsonl'
        self.usage.touch()
        self.guard = AUTO['Breaker'](self.state)
        self.data = dict(project=str(self.project), extra_dirs=[str(self.impl), str(self.project), str(self.impl)],
                         handoff_dir=str(self.impl), model='route-test/pirten/demo', effort='high',
                         request_id='task-1', prompt='--独立任务\n第二行')
        self.tools = self.root / 'bin'
        self.tools.mkdir()
        (self.tools / ('node.exe' if sys.platform == 'win32' else 'node')).touch(mode=0o700)
        self.env = dict(CODEX_HOME=str(self.home), MAGPIE_CONFIG_DIR=str(self.root), LOCALAPPDATA=str(self.root),
                        XDG_STATE_HOME=str(self.root), CODEX_THREAD_ID='gm', CODEX_SESSION_ID='gm')
        overrides = patch.dict(os.environ, self.env)
        overrides.start()
        self.addCleanup(overrides.stop)

    def cli(self, *args):
        return subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), *args], capture_output=True,
                              env={**os.environ, 'PATH': str(self.tools)},
                              input=json.dumps(self.data), encoding='utf-8', timeout=10)

    def spawn(self, rows):
        spawn = MagicMock()
        process = spawn.return_value.__enter__.return_value
        process.stdout = rows
        process.poll.return_value = 0
        return spawn, process

    def rollout(self, session, text=MESSAGE):
        day = self.home / 'sessions/2026/12/30'
        day.mkdir(parents=True, exist_ok=True)
        now = time.time()
        path = day / f'rollout-demo-{session}.jsonl'
        rows = [
            ('session_meta', dict(id=session, source='exec', cwd=str(self.project), model_provider='openai',
                                  runtime_workspace_roots=list(map(str, [self.project, self.impl, self.gm, self.peer])))),
            ('event_msg', dict(type='task_started', turn_id='t')),
            ('turn_context', dict(turn_id='t', cwd=str(self.project), model='pirten/demo', effort='medium')),
            ('event_msg', dict(type='task_complete', turn_id='t', last_agent_message=text)),
        ]
        path.write_text(''.join(json.dumps(dict(type=kind, payload=data,
            timestamp=datetime.fromtimestamp(now - 8 + i * 2, timezone.utc).isoformat())) + '\n'
            for i, (kind, data) in enumerate(rows)), encoding='utf-8')
        target = self.impl / 'HANDOFF.md'
        target.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        os.utime(target, (now - 3, now - 3))
        return path, target.stat().st_mtime

    def first(self, rows):
        spawn, process = self.spawn(rows)
        with patch.dict(CLI, {'codex_binary': lambda: 'synthetic'}), patch('subprocess.Popen', spawn), \
                patch.object(workers, 'reply') as reply:
            result = AUTO['dispatch'](*workers.request(self.data), self.guard)
        return result, reply, spawn, process

    def scoped_command(self, spawn, effort):
        spawn.assert_called_once()
        command = spawn.call_args.args[0]
        self.assertEqual(command[:2], ['synthetic', 'exec'])
        self.assertEqual(command[-1], '-')
        self.assertNotIn(self.data['prompt'], command)
        self.assertEqual(command[command.index('--cd') + 1], str(self.project))
        self.assertEqual(command[command.index('--sandbox') + 1], 'workspace-write')
        self.assertIn('sandbox_workspace_write.writable_roots=[]', command)
        self.assertEqual(command[command.index('--model') + 1], 'pirten/demo')
        self.assertIn('model_provider="magpie"', command)
        self.assertEqual(command[command.index('--effort') + 1], effort)
        self.assertEqual([command[i+1] for i, flag in enumerate(command) if flag == '--add-dir'], [str(self.impl)])
        for event in desktop.EVENTS:
            self.assertIn('hooks.' + event + '=', ' '.join(command))
        self.assertNotIn('CODEX_THREAD_ID', spawn.call_args.kwargs['env'])
        self.assertEqual(spawn.call_args.kwargs['cwd'], self.project)

    def test_background_handshake_precedes_exit_and_supervisor_stays_alive(self):
        # PATH and the Codey runtime lookup are private to this synthetic home.
        # The stand-in CLI waits for the caller to release it *after* the ACK.
        tools = self.tools
        stub = tools / 'standin.py'
        stub.write_text('''import json, os, pathlib, sys, time
if '--help' in sys.argv:
    print('--approvals-reviewer --effort')
    sys.exit(0)
assert 'CODEX_THREAD_ID' not in os.environ
assert pathlib.Path.cwd().name == 'work tree'
assert sys.stdin.buffer.read().decode() == ''' + repr(self.data['prompt']) + '''
print(''' + repr(events(FIRST)[0]) + ''', flush=True)
for _ in range(150):
    if pathlib.Path('release').exists():
        print(json.dumps({'type':'turn.failed'}), flush=True)
        break
    time.sleep(.05)
''', encoding='utf-8')
        if sys.platform == 'win32':
            (tools / 'codex.cmd').write_text(f'@"{sys.executable}" -I -B "{stub}" %1 %2\n')
        else:
            import shlex
            program = tools / 'codex'
            program.write_text('#!/bin/sh\nexec ' + shlex.join([sys.executable, '-I', '-B', str(stub)]) + ' "$@"\n')
            program.chmod(0o700)
        result = self.cli('--dispatch')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['thread_id'], FIRST)
        self.assertEqual(workers.receipt(self.state, self.project)['status'], 'started')
        (self.project / 'release').touch()
        for _ in range(100):
            if workers.receipt(self.state, self.project)['status'] == 'failed':
                break
            time.sleep(.05)
        self.assertEqual(workers.receipt(self.state, self.project)['reason'], 'turn_failed')
        self.assertEqual(json.loads(self.guard.pause.read_bytes())['session'], FIRST)

    def test_project_install_preserves_other_hooks_and_is_reversible(self):
        path = self.project / '.codex/hooks.json'
        path.parent.mkdir()
        other = {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'other'}]}]}, 'keep': True}
        path.write_text(json.dumps(other))
        self.assertFalse(desktop.configure('check', str(self.project)))
        for action in ('install', 'install', 'check'):
            self.assertTrue(desktop.configure(action, str(self.project)))
        hooks = json.loads(path.read_bytes())['hooks']
        for name in desktop.EVENTS:
            self.assertTrue(hooks[name][-1]['hooks'][0]['command'].endswith('pirten-budget-hook.mjs" --interactive'))
        self.assertTrue(desktop.configure('remove', str(self.project)))
        self.assertEqual(json.loads(path.read_bytes()), other)
        path.write_text('{broken')
        with self.assertRaises(ValueError):
            desktop.configure('install', str(self.project))
        self.assertEqual(path.read_text(), '{broken')

    def test_cli_refuses_paused_or_invalid_dispatch_before_launch(self):
        for field, value in [('project', '.'), ('model', 'other/model'), ('effort', 'unknown'),
                             ('extra_dirs', 'not-an-array'), ('handoff_dir', str(self.peer)), ('prompt', '')]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                workers.request(dict(self.data, **{field: value}))
        with self.assertRaises(AUTO['Paused']):
            self.guard.trip('policy')
        before = self.guard.pause.read_bytes()
        result = self.cli('--dispatch')
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(json.loads(result.stdout)['reason'], 'paused')
        self.assertEqual(before, self.guard.pause.read_bytes())
        self.assertFalse(workers.receipt_path(self.state, self.project).exists())

    def test_normal_finish_and_duplicate_request(self):
        self.data.update(extra_dirs=[], handoff_dir=str(self.project), model='pirten/demo')
        del self.data['effort']
        _, _, spawn, _ = self.first(events(FIRST, '已完成'))
        self.assertNotIn('--add-dir', spawn.call_args.args[0])
        self.assertNotIn('--effort', spawn.call_args.args[0])
        result = self.cli('--worker-status', str(self.project))
        self.assertFalse(json.loads(result.stdout)['handoff_pending'])
        replay = self.cli('--dispatch')
        self.assertEqual(replay.returncode, 2, replay.stderr)
        self.assertEqual(json.loads(replay.stdout)['reason'], 'duplicate')
        with workers.execution_lease(self.state, self.project, AUTO['lock_file']) as locked:
            self.assertTrue(locked)
            self.assertEqual(json.loads(self.cli('--dispatch').stdout)['reason'], 'busy')

    def test_after_ack_failure_is_persisted_not_sent_as_second_ack(self):
        result, reply, _, _ = self.first([events(FIRST)[0], json.dumps({'type': 'turn.failed'})])
        self.assertIsNone(result)
        reply.assert_called_once()
        self.assertEqual(workers.receipt(self.state, self.project)['reason'], 'turn_failed')
        self.assertEqual(json.loads(self.guard.pause.read_bytes())['session'], FIRST)

    def test_manual_recovery_requires_original_empty_failure_and_consumes_it_once(self):
        request = (str(self.project), self.data['request_id'], FIRST)
        entry = {'provider': 'pirten', 'session': FIRST, 'native_session': FIRST, 'req': 'pirten/demo',
                 'ep': '/v1/responses', 'request_type': 'stream', 'in': 0, 'out': 0, 'status': 502,
                 'err': 'Post "https://example.invalid/v1/responses": EOF'}
        def failed():
            yield events(FIRST)[0]
            self.usage.write_text(json.dumps(entry) + '\n', encoding='utf-8')
            yield json.dumps({'type': 'turn.failed'})
        self.first(failed())
        self.assertEqual(json.loads(self.guard.pause.read_bytes())['reason'], 'gateway')
        day = self.home / 'sessions/2026/12/30'
        day.mkdir(parents=True)
        path = day / f'rollout-demo-{FIRST}.jsonl'
        def record(kind, **payload):
            return json.dumps(dict(type=kind, payload=payload)) + '\n'
        prompt = self.data['prompt']
        original = ''.join([
            record('session_meta', source='exec', id=FIRST, model_provider='magpie', cwd=str(self.project),
                   runtime_workspace_roots=[str(self.project), str(self.impl)]),
            record('event_msg', type='task_started', turn_id='t'),
            record('turn_context', turn_id='t', cwd=str(self.project), model='pirten/demo', effort='high'),
            record('response_item', type='message', role='user', content=[dict(type='input_text', text='AGENTS')]),
            record('response_item', type='message', role='user', content=[dict(type='input_text', text=prompt)]),
            record('event_msg', type='item_completed', thread_id=FIRST, turn_id='t',
                   item=dict(type='UserMessage', content=[dict(type='text', text=prompt)])),
            record('event_msg', type='token_count', info=None),
        ])
        path.write_text(original, encoding='utf-8')
        with self.usage.open('a') as out:
            out.write(json.dumps(dict(entry, status=499, err_type='agent_canceled', err='canceled')) + '\n')
        self.assertEqual(json.loads(self.cli('--check-retry', *request).stdout)['status'], 'eligible')
        self.assertEqual(json.loads(self.cli('--retry-failed', *request).stdout)['reason'], 'paused')
        self.guard.reset()
        self.assertEqual(json.loads(self.cli('--dispatch').stdout)['reason'], 'duplicate')
        path.write_text(original + record('response_item', type='function_call'), encoding='utf-8')
        self.assertEqual(json.loads(self.cli('--retry-failed', *request).stdout)['reason'], 'retry_refused')
        path.write_text(original, encoding='utf-8')
        spawn, process = self.spawn(events(NEXT, 'done'))
        with patch.dict(CLI, {'codex_binary': lambda: 'synthetic'}), patch('subprocess.Popen', spawn), \
                patch.object(workers, 'reply') as reply:
            AUTO['dispatch'](self.data, 'replacement ignored', AUTO['Breaker'](self.state), retry_of=FIRST)
        self.scoped_command(spawn, 'high')
        process.stdin.buffer.write.assert_called_once_with(prompt.encode())
        ack = reply.call_args.args[0]
        self.assertEqual((ack['thread_id'], ack['retry_of'], ack['request_id']), (NEXT, FIRST, request[1]))
        self.assertEqual(json.loads(self.cli('--retry-failed', *request).stdout)['reason'], 'retry_refused')

    def test_missing_thread_cannot_return_success(self):
        result, reply, _, _ = self.first([events(FIRST)[-1]])
        reply.assert_not_called()
        self.assertEqual(result['reason'], 'missing_thread_id')
        self.assertEqual(json.loads(self.guard.pause.read_bytes())['reason'], 'worker')

    def test_no_agent_item_uses_rollout_and_protects_pending_handoff(self):
        self.rollout(FIRST)
        self.first(events(FIRST)[::2])
        self.assertTrue(workers.receipt(self.state, self.project)['handoff_pending'])
        self.data['request_id'] = 'task-2'
        self.assertEqual(json.loads(self.cli('--dispatch').stdout)['reason'], 'handoff_pending')

    def test_invalid_claim_does_not_hold_project(self):
        self.first(events(FIRST))
        self.assertFalse(workers.receipt(self.state, self.project)['handoff_pending'])
        self.rollout(NEXT, '已完成')
        self.data['request_id'] = 'another'
        self.first(events(NEXT))
        self.assertFalse(workers.receipt(self.state, self.project)['handoff_pending'])

    def test_duplicate_digest_releases_reservation_and_legacy_source_still_works(self):
        self.rollout(FIRST)
        self.first(events(FIRST))
        digest = AUTO['handoff'](self.impl / 'HANDOFF.md')[1]
        (self.state / workers.project_key(self.project)).write_text(digest)
        with patch('subprocess.Popen') as spawn, patch('time.sleep', side_effect=[None, KeyboardInterrupt]), \
                self.assertRaises(KeyboardInterrupt):
            AUTO['watch'](self.project, self.home, 'synthetic', breaker=self.guard)
        spawn.assert_not_called()
        self.assertFalse(workers.receipt(self.state, self.project)['handoff_pending'])
        source, stamp = self.rollout(NEXT)
        self.assertEqual(AUTO['completed_session'](source, self.project, stamp, self.state),
                         ('openai', 'pirten/demo', 'medium'))
        self.assertEqual(AUTO['handoff_target'](self.project, self.home / 'sessions', self.state), self.impl / 'HANDOFF.md')

    def test_closed_watcher_reports_interruption_without_tripping(self):
        scope, prompt = workers.request(self.data)
        worker = workers.Worker(self.state, scope)
        spawn, process = self.spawn(events(NEXT))
        with patch('subprocess.Popen', spawn), patch.dict(CLI, {'disconnected': MagicMock(side_effect=[False, True])}):
            AUTO['run_worker']('synthetic', self.project, 'magpie', 'pirten/demo', None, managed=True,
                               breaker=self.guard, worker=worker, prompt=prompt)
        self.assertIsNone(self.guard.status())
        self.assertEqual(workers.receipt(self.state, self.project)['status'], 'interrupted')

    def test_no_usage_ledger_stops_first_dispatch(self):
        self.usage.unlink()
        result, reply, spawn, _ = self.first(events(FIRST))
        reply.assert_not_called()
        spawn.assert_not_called()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(json.loads(self.guard.pause.read_bytes())['reason'], 'monitor')

    def test_first_and_authenticated_handoff_keep_explicit_roots(self):
        def complete():
            yield events(FIRST)[0]
            self.assertFalse(list(self.root.rglob('HANDOFF.md')))
            self.rollout(FIRST)
            yield from events(FIRST)[1:]

        result, reply, spawn, process = self.first(complete())
        self.assertIsNone(result)
        reply.assert_called_once()
        self.assertEqual(reply.call_args.args[0]['thread_id'], FIRST)
        self.assertEqual(reply.call_args.args[0]['status'], 'started')
        self.scoped_command(spawn, 'high')
        process.stdin.buffer.write.assert_called_once_with(self.data['prompt'].encode())
        self.assertNotIn(self.data['prompt'], str(workers.receipt(self.state, self.project)))
        source = next((self.home / 'sessions').rglob('rollout-*.jsonl'))
        stamp = (self.impl / 'HANDOFF.md').stat().st_mtime
        record = workers.receipt(self.state, self.project)
        self.assertIsNone(AUTO['completed_session'](source, self.peer, stamp, self.state))
        self.assertIsNone(AUTO['completed_session'](source, self.project, stamp, self.state, dict(record, thread_id=NEXT)))
        self.assertIsNone(AUTO['completed_session'](source, self.project, stamp, self.state, dict(record, model='pirten/other')))
        (self.project / 'HANDOFF.md').write_text('旧任务', encoding='utf-8')
        spawn, process = self.spawn(events(NEXT, '持续任务：COMPLETED'))
        with patch('subprocess.Popen', spawn), patch('time.sleep', side_effect=[None, AssertionError('missed handoff')]):
            AUTO['watch'](self.project, self.home, 'synthetic', breaker=self.guard)
        self.scoped_command(spawn, 'medium')
        self.assertIn(str(self.impl / 'HANDOFF.md'), process.stdin.buffer.write.call_args.args[0].decode())
        record = workers.receipt(self.state, self.project)
        self.assertEqual(record['thread_id'], NEXT)
        self.assertFalse(record['handoff_pending'])
        self.assertIsNone(AUTO['completed_session'](source, self.peer, stamp, self.state))
        self.assertEqual((self.state / workers.project_key(self.project)).read_text(), AUTO['handoff'](self.impl / 'HANDOFF.md')[1])
