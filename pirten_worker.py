"""Local GM requests, launch receipts and per-project execution leases."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from contextlib import contextmanager

from pirten_risk import SESSION, gateway_logs, verify_empty_failure

MINIMUM = 15

EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent')


def directory(value, name):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError(f'{name} 必须是绝对目录')
    path = Path(value).resolve()
    if not path.is_dir() or path == path.parent:
        raise ValueError(f'{name} 必须是存在的非根目录')
    return path


def request(data):
    fields = {'project', 'extra_dirs', 'handoff_dir', 'model', 'effort', 'prompt', 'request_id'}
    if not isinstance(data, dict) or data.keys() - fields:
        raise ValueError('请求须为 JSON 对象且只能包含派发字段')
    project = directory(data.get('project'), 'project')
    if not (project / '.git').exists():
        raise ValueError('project 必须是已信任的 Git 项目根目录')
    extra = data.get('extra_dirs', [])
    if not isinstance(extra, list):
        raise ValueError('extra_dirs 必须是目录数组')
    roots = dict.fromkeys([project, *(directory(d, 'extra_dirs') for d in extra)])
    target = directory(data.get('handoff_dir', str(project)), 'handoff_dir')
    if target not in roots:
        raise ValueError('handoff_dir 必须是 project 或显式 extra_dirs 中的一项')
    model = data.get('model')
    if not isinstance(model, str) or not re.fullmatch(r'(?:route-[A-Za-z0-9-]+/)?pirten/[A-Za-z0-9_.-]+', model):
        raise ValueError('model 必须是 pirten/<模型> 或 route-<线路>/pirten/<模型>')
    if 'effort' in data and data['effort'] not in EFFORTS:
        raise ValueError('effort 无效')
    prompt = data.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip() or '\0' in prompt or re.search(r'[\ud800-\udfff]', prompt):
        raise ValueError('prompt 必须是非空任务文本')
    key = data.get('request_id')
    if 'request_id' in data and (not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', key)):
        raise ValueError('request_id 仅允许 1–96 位字母、数字、下划线或连字符')
    return dict(project=str(project), extra_dirs=[str(d) for d in roots if d != project],
                handoff_dir=str(target), model=model, effort=data.get('effort'), request_id=key), prompt


def project_key(project):
    return hashlib.sha256(os.fsencode(project)).hexdigest()


@contextmanager
def execution_lease(state, project, lock_file):
    # Separate from the long-lived watcher/digest lock: an idle watcher must not
    # prevent the GM from starting a worker, nor claim its handoff before exit.
    with (state / (project_key(project) + '.running')).open('a+b') as stream:
        try:
            lock_file(stream)
        except BlockingIOError:
            yield False
        except PermissionError:
            if sys.platform != 'win32':
                raise
            yield False  # msvcrt.locking returns EACCES on contention.
        else:
            yield True


def receipt_path(state, project):
    return state / (project_key(project) + '.worker.json')


def receipt(state, project):
    try:
        return json.loads(receipt_path(state, project).read_bytes())
    except FileNotFoundError:
        return None


def pending(record, state, project, after):
    return (record and record.get('handoff_pending')
            and receipt_path(state, project).stat().st_mtime > after)


def finish_claim(state, project, record, reason='duplicate_handoff'):
    save_result(state, project, dict(record, handoff_pending=False, status='blocked', reason=reason,
                                     normal_completion_allowed=False))


def save_receipt(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data), encoding='utf-8')
    tmp.replace(path)


def scoped_session(state, session):
    return (isinstance(session, str) and SESSION.fullmatch(session)
            and (state / 'workers' / session).is_file())


def original_prompt(path, scope, thread):
    """Recover only the submitted item, never the AGENTS/environment user messages."""
    turn = context = prompt = user_input = None
    with path.open('rb') as stream:
        first = json.loads(stream.readline())
        meta = first['payload']
        if (first['type'] != 'session_meta' or meta['id'] != thread or meta['source'] != 'exec' or
                meta['model_provider'] not in ('magpie', 'openai') or meta['cwd'] != scope['project'] or
                set(meta['runtime_workspace_roots']) != {scope['project'], *scope['extra_dirs']}):
            raise ValueError('原会话来源或工作区与回执不匹配')
        for line in stream:
            if not line.endswith(b'\n'):
                raise ValueError('原会话记录未写完')
            record = json.loads(line)
            kind, data = record['type'], record['payload']
            event = data.get('type')
            if kind == 'world_state':
                continue
            if kind == 'response_item' and event in ('message', 'additional_tools') and data.get('role') == 'developer':
                continue
            if kind == 'response_item' and event == 'message' and data.get('role') == 'user' and prompt is None:
                user_input = data['content']
                continue
            if kind == 'turn_context' and turn and context is None and data['turn_id'] == turn:
                context = data
                continue
            if kind == 'event_msg':
                if event == 'task_started' and turn is None:
                    turn = data['turn_id']
                    continue
                if event == 'thread_settings_applied' or (event == 'token_count' and data['info'] is None):
                    continue
                if (event == 'item_completed' and data['item']['type'] == 'UserMessage' and prompt is None
                        and data['thread_id'] == thread and data['turn_id'] == turn and context):
                    item, = data['item']['content']
                    if item['type'] == 'text' and user_input == [{'type': 'input_text', 'text': item['text']}]:
                        prompt = item['text']
                        continue
            raise ValueError('原会话已有进展或存在无法确认的事件，不可重放')
    if (not prompt or prompt.startswith('本场交接文件：') or context['model'] != scope['model'] or
            context['cwd'] != scope['project'] or (scope.get('effort') and context.get('effort') != scope['effort'])):
        raise ValueError('原会话不符合空首场条件或模型配置不匹配')
    return prompt


class RetryRefused(ValueError):
    pass


def recovery(state, project, request_id, thread, incident, ledger):
    try:
        return _recovery(state, project, request_id, thread, incident, ledger)
    except (OSError, json.JSONDecodeError, UnicodeError, TypeError, KeyError, AttributeError) as exc:
        raise RetryRefused('恢复所需的回执、网关或会话记录缺失或损坏') from exc
    except ValueError as exc:
        raise RetryRefused(str(exc)) from exc


def _recovery(state, project, request_id, thread, incident, ledger):
    last = receipt(state, project)
    if (not last or not request_id or last.get('request_id') != request_id or last.get('thread_id') != thread or
            last.get('status') != 'failed' or last.get('reason') != 'paused' or last.get('handoff_pending') or
            last.get('project') != str(project) or not scoped_session(state, thread)):
        raise ValueError('项目最近失败回执、请求 ID 与原 Worker 会话不匹配')
    marker = json.loads(incident.read_bytes())
    if marker.get('reason') != 'gateway' or marker.get('session') != thread:
        raise ValueError('没有匹配该会话的网关暂停记录')
    verify_empty_failure(ledger, thread, last['model'])
    paths = list((state.parent / 'sessions').glob(f'*/*/*/rollout-*-{thread}.jsonl'))
    if len(paths) != 1 or paths[0].is_symlink():
        raise ValueError('未找到唯一原会话记录')
    prompt = original_prompt(paths[0], last, thread)
    data = {key: last[key] for key in ('project', 'extra_dirs', 'handoff_dir', 'model', 'request_id')}
    if last.get('effort'):
        data['effort'] = last['effort']
    scope, prompt = request(dict(data, prompt=prompt))
    if any(scope[key] != data[key] for key in ('project', 'extra_dirs', 'handoff_dir')):
        raise ValueError('原工作区路径已改变')
    return scope, prompt


def input_metrics(thread, model, since):
    """Only a full Magpie input for this worker generation can authorize completion."""
    unknown = dict(assistant_turns=None, user_messages=None, tool_calls=None, turn_count_source='unknown')
    if not thread or not SESSION.fullmatch(thread):
        return unknown
    path = gateway_logs()[0].parent / 'turn-guard-input' / (thread + '.json')
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return unknown
    except (OSError, ValueError):
        return dict(unknown, turn_count_source='unreadable')
    if (not isinstance(data, dict) or data.get('session') != thread or data.get('model') != model
            or type(data.get('observed_at')) is not int or not since <= data['observed_at'] <= int(time.time() * 1000)):
        return dict(unknown, turn_count_source='mismatch')
    history = data.get('history')
    names = ('assistant_turns', 'user_messages', 'tool_calls')
    if not isinstance(history, dict) or not all(type(history.get(k)) is int and history[k] >= 0 for k in names):
        return dict(unknown, turn_count_source='incomplete')
    return dict({k: history[k] for k in names}, turn_count_source='magpie_responses_input',
                observed_at=data['observed_at'])


def worker_history(state, project):
    path = state / (project_key(project) + '.history.json')
    if not path.exists():
        return []
    records = json.loads(path.read_bytes())
    if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
        raise ValueError('Worker 历史损坏，请核查项目状态')
    return records


def source_revision(path):
    stat = path.stat()
    return [stat.st_ino, stat.st_size, stat.st_mtime_ns]


def query(state, project, request_id, history):
    def matches(row):
        return request_id is None or row.get('request_id') == request_id

    last = receipt(state, project)
    if history:
        records = [r for r in worker_history(state, project) if matches(r)]
        path = state / (project_key(project) + '.claims.json')
        claims = json.loads(path.read_bytes()) if path.exists() else []
        return dict(status='history', workers=records, claims=[c for c in claims if matches(c)])
    if request_id and (not last or not matches(last)):
        last = next((r for r in reversed(worker_history(state, project)) if matches(r)), None)
    if not last:
        return {'status': 'unknown'}
    if last['status'] == 'started' and 'started_at' in last:
        last.update(input_metrics(last['thread_id'], last['model'], last['started_at']))
    if last.get('source_revision') and last['status'] in ('finished', 'handoff'):
        # A receipt describes the supervised generation, not a subsequent
        # desktop review. Do not certify later edits with a stale verdict.
        paths = list((state.parent / 'sessions').glob(f"*/*/*/rollout-*-{last['thread_id']}.jsonl"))
        if len(paths) != 1 or paths[0].is_symlink() or source_revision(paths[0]) != last['source_revision']:
            return dict(last, status='blocked', reason='source_changed', normal_completion_allowed=False,
                        handoff_pending=False, message='原会话已变化或不可核实；请核对接管情况，不要重派。')
    return last


def save_result(state, project, record):
    """Caller holds the project's execution lease. Keep one receipt per generation."""
    prior = worker_history(state, project)
    if prior and prior[-1].get('started_at') == record.get('started_at') and prior[-1].get('thread_id') == record.get('thread_id'):
        prior.pop()
    if prior and record.get('parent_thread_id') and prior[-1]['thread_id'] == record['parent_thread_id']:
        prior[-1]['handoff_pending'] = False
    prior.append(record)
    save_receipt(state / (project_key(project) + '.history.json'), prior[-128:])
    save_receipt(receipt_path(state, project), record)


class Worker:
    def __init__(self, state, scope, *, first=False):
        self.state = state
        self.scope = {name: scope[name] for name in ('project', 'extra_dirs', 'handoff_dir', 'model', 'effort', 'request_id')}
        self.scope['started_at'] = time.time_ns() // 1_000_000
        if not first:
            self.scope['parent_thread_id'] = scope.get('thread_id')
        self.first = first
        self.thread_id = None
        self.acknowledged = False
        self.failure = 'paused'
        self.path = receipt_path(state, scope['project'])

    def save(self, status, **details):
        data = dict(self.scope, status=status, thread_id=self.thread_id, minimum_turns=MINIMUM,
                    normal_completion_allowed=status == 'finished', **details)
        if status == 'starting':
            save_receipt(self.path, data)
        else:
            save_result(self.state, self.scope['project'], data)
        return data

    def metrics(self, breaker):
        stats = input_metrics(self.thread_id, self.scope['model'], self.scope['started_at'])
        usage = breaker.stream_usage.get(self.thread_id)
        stats.update(usage or dict(request_attempts=None, successful_requests=None, input_tokens=None))
        stats['request_count_source'] = 'magpie_usage' if usage else 'unknown'
        return stats

    def complete(self, breaker, pending, reason=None):
        stats = self.metrics(breaker)
        if pending:
            return self.save('handoff', handoff_pending=True, **stats)
        if reason in (None, 'unverified_session'):
            if stats['assistant_turns'] is None:
                reason = 'turn_count_unavailable'
            elif stats['assistant_turns'] < MINIMUM:
                reason = 'minimum_turns_not_met'
        if reason:
            return self.save('blocked', reason=reason, handoff_pending=False,
                             message='保留成果，核对原会话及任务范围；请勿补轮或自动重派。', **stats)
        return self.save('finished', handoff_pending=False, **stats)

    def interrupted(self):
        self.save('interrupted', reason='watcher_closed', message='监听已关闭，请核对现场，勿自动重发')

    def started(self, thread_id):
        self.thread_id = thread_id
        # A later rollout must never be rediscovered as a legacy multi-root
        # source by another project, even after the next generation starts.
        workers = self.state / 'workers'
        workers.mkdir(mode=0o700, exist_ok=True)
        (workers / thread_id).touch(exist_ok=False)
        data = self.save('started')
        if self.first:
            reply(data)
            self.acknowledged = True


def reply(data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


def environment(project):
    env = os.environ.copy()
    for name in ('CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CODEX_TOOL_CALL_ID', 'CODEX_MCP_PARENT_BINDING',
                 'CODEX_MCP_PARENT_PID', 'CODEX_APP_SERVER_WS_URL', 'CODEX_APP_TOOLS_PIPE_PATH',
                 'CODEX_PERMISSION_PROFILE', 'CODEX_TASK_WORKSPACE_VERIFYING_IDENTITY', 'OLDPWD'):
        env.pop(name, None)
    env['PWD'] = project
    return env


def background(script, payload, project, *, retry=None):
    # Only the handshake flows back to the GM. The supervisor keeps the pipes
    # to codex, tails the gateway and owns the execution lease until CLI exit.
    options = ({'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
               if sys.platform == 'win32' else {'start_new_session': True})
    args = ['--retry-child', *retry] if retry else ['--dispatch-child']
    child = subprocess.Popen([sys.executable, '-I', '-u', str(script), *args], cwd=project,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env=environment(project), **options)
    with child.stdin:
        child.stdin.write(payload)
    with child.stdout:
        line = child.stdout.readline()
    if not line:
        return {'status': 'error', 'reason': 'supervisor_exit', 'message': '后台进程未返回回执，请查项目状态，勿重发'}
    return json.loads(line)
