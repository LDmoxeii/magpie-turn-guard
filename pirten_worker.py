"""Local GM requests, launch receipts and per-project execution leases."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from contextlib import contextmanager

from pirten_risk import SESSION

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


def finish_claim(state, project, record):
    save_receipt(receipt_path(state, project), dict(record, handoff_pending=False))


def save_receipt(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data), encoding='utf-8')
    tmp.replace(path)


def scoped_session(state, session):
    return (isinstance(session, str) and SESSION.fullmatch(session)
            and (state / 'workers' / session).is_file())


class Worker:
    def __init__(self, state, scope, *, first=False):
        self.state = state
        self.scope = {name: scope[name] for name in ('project', 'extra_dirs', 'handoff_dir', 'model', 'effort', 'request_id')}
        self.first = first
        self.thread_id = None
        self.acknowledged = False
        self.failure = 'paused'
        self.path = receipt_path(state, scope['project'])

    def save(self, status, **details):
        data = dict(self.scope, status=status, thread_id=self.thread_id, **details)
        save_receipt(self.path, data)
        return data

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


def background(script, payload, project):
    # Only the handshake flows back to the GM. The supervisor keeps the pipes
    # to codex, tails the gateway and owns the execution lease until CLI exit.
    options = ({'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
               if sys.platform == 'win32' else {'start_new_session': True})
    child = subprocess.Popen([sys.executable, '-I', '-u', str(script), '--dispatch-child'], cwd=project,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env=environment(project), **options)
    with child.stdin:
        child.stdin.write(payload)
    with child.stdout:
        line = child.stdout.readline()
    if not line:
        return {'status': 'error', 'reason': 'supervisor_exit', 'message': '后台进程未返回回执，请查项目状态，勿重发'}
    return json.loads(line)
