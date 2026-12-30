"""Local Pirten handoff breaker. Never store a gateway row or an error body."""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path


REASONS = {
    'preflight': '本地授权预检拒绝',
    'policy': '网关返回内容安全或合规拒绝',
    'access': '账号或访问权限受限',
    'quota': '额度不足或请求限流',
    'limit': '会话轮次或上下文已到限',
    'gateway': '自动续跑请求失败或中断',
    'worker': '自动续跑未正常结束',
    'monitor': '网关日志缺失或无法可靠读取',
}
SESSION = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
SIGNAL = re.compile(rb'\[magpie-turn-guard\] PIRTEN_RISK (preflight|policy|access|quota)$')
POLICY = re.compile(r'content[_ -](?:filter|policy)|policy[_ -]violation|safety[_ -](?:block|violation)|'
                    r'sensitive[_ -](?:data|information)|违规|不合规|敏感(?:信息|内容)|违反.{0,10}(?:政策|协议)', re.I)
ACCESS = re.compile(r'account[_ -](?:suspended|disabled|deactivated|banned)|authentication_error|'
                    r'账号.{0,8}(?:封禁|限制|暂停|冻结)|账户.{0,8}(?:封禁|限制|暂停|冻结)', re.I)
QUOTA = re.compile(r'insufficient_quota|usage_limit_reached|rate_limit_exceeded|额度不足', re.I)
LIMIT = re.compile(r'context_length_exceeded|会话.{0,16}100\s*(?:次|轮)|上下文.{0,18}上限', re.I)


def error_reason(message):
    for pattern, reason in ((POLICY, 'policy'), (ACCESS, 'access'), (QUOTA, 'quota'), (LIMIT, 'limit')):
        if pattern.search(message):
            return reason
    return None


def usage_reason(row):
    # A local rejection may have no provider. A request alias is not evidence
    # that an unrelated provider is Pirten, except for our explicit model prefix.
    if row.get('source') or row.get('computer') or row.get('via') or row.get('kind') == 'probe':
        return None
    if row.get('ep') not in ('/v1/responses', '/v1/responses/compact', '/v1/chat/completions', '/v1/messages'):
        return None
    if not (str(row.get('provider', '')).lower() == 'pirten' or
            any(str(row.get(k, '')).lower().startswith('pirten/') for k in ('req', 'model'))):
        return None
    statuses = (row.get('status'), row.get('upstream_status'))
    if 403 in statuses and (row.get('rejected') or not row.get('provider')):
        return 'preflight'
    message = ' '.join(str(row.get(k, '')) for k in ('err_type', 'err', 'stop'))
    reason = error_reason(message)
    if reason in ('policy', 'access'):
        return reason
    if 401 in statuses or 403 in statuses:
        return 'access'
    if 402 in statuses or 429 in statuses or reason == 'quota':
        return 'quota'
    if (any(isinstance(s, int) and s >= 400 for s in statuses) or row.get('rejected') or
            row.get('stop') in ('failed', 'error', 'incomplete') or row.get('err_type') or row.get('err')):
        return reason or 'gateway'
    return None


class Tail:
    """Follow complete records after startup. Reopen for each poll (Windows rotation)."""
    def __init__(self, path, *, required=False):
        self.path = path
        self.required = required
        self.identity = None
        self.offset = 0
        self.skip = False
        try:
            with path.open('rb') as stream:
                stat = os.fstat(stream.fileno())
                self.identity = (stat.st_dev, stat.st_ino)
                self.offset = stat.st_size
                if self.offset:
                    stream.seek(self.offset - 1)
                    self.skip = stream.read(1) != b'\n'
        except FileNotFoundError:
            pass  # The first gateway call creates the log.

    def lines(self):
        try:
            stream = self.path.open('rb')
        except FileNotFoundError:
            if self.identity is not None and self.required:
                raise
            return
        with stream:
            stat = os.fstat(stream.fileno())
            identity = (stat.st_dev, stat.st_ino)
            if identity != self.identity or stat.st_size < self.offset:
                self.identity, self.offset, self.skip = identity, 0, False
            stream.seek(self.offset)
            while self.offset < stat.st_size:
                line = stream.readline(1024 * 1024)
                if not line.endswith(b'\n'):
                    if len(line) >= 1024 * 1024:
                        raise ValueError('oversized log line')
                    break  # Reread the unfinished line on the next poll.
                self.offset += len(line)
                if self.skip:
                    self.skip = False
                elif line.strip():
                    yield line.rstrip(b'\r\n')


def gateway_logs():
    config = Path(os.environ.get('MAGPIE_CONFIG_DIR') or
                  Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'magpie')
    if sys.platform == 'win32':
        logs = Path(os.environ['LOCALAPPDATA']) / 'magpie' / 'logs'
    elif sys.platform == 'darwin':
        logs = Path.home() / 'Library' / 'Logs' / 'magpie'
    else:
        logs = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state') / 'magpie'
    return config / 'usage.jsonl', logs / 'app.log'


class Paused(Exception):
    """A persistent stop or a revoked watcher; never retry the handoff."""


class Breaker:
    def __init__(self, state):
        self.pause = state / 'pirten-paused.json'
        self.reviewed = state / 'pirten-reviewed.json'
        self.after = self.review_time()
        self.usage = self.app = None
        self.last_worker = None
        self.starting = False
        self.early_failures = {}

    def review_time(self):
        try:
            return self.reviewed.stat().st_mtime
        except FileNotFoundError:
            return 0

    def status(self):
        try:
            data = json.loads(self.pause.read_bytes())
            reason = REASONS[data['reason']]
            stamp = datetime.fromisoformat(data['at']).astimezone().isoformat(timespec='seconds')
            session = data.get('session', '')
            return f'Pirten 自动交接已暂停：{reason}，{stamp}' + (f'，会话 {session}' if SESSION.fullmatch(session) else '')
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError, OSError, RecursionError):
            return 'Pirten 暂停记录损坏或不可读；保持暂停，请人工核对。'

    def reset(self):
        # Acknowledging the incident never clears any project claim. Files
        # written before the acknowledgement cannot become new work on restart.
        if self.status() is None:
            return False
        os.utime(self.pause)
        self.pause.replace(self.reviewed)
        return True

    def trip(self, reason, session=None):
        data = {'reason': reason, 'at': datetime.now(timezone.utc).isoformat()}
        if isinstance(session, str) and SESSION.fullmatch(session):
            data['session'] = session
        try:
            # First incident wins across projects. Even an interrupted write
            # leaves a stop marker; a missing/partial payload is not a reset.
            with self.pause.open('x', encoding='utf-8') as out:
                json.dump(data, out)
                out.flush()
                os.fsync(out.fileno())
        except FileExistsError:
            pass
        except OSError as exc:
            raise Paused(f'无法保存 Pirten 暂停记录（{exc.errno}），已停止本监听器，请检查状态目录。') from exc
        raise Paused(self.status() or 'Pirten 交接已停止，请人工核对。')

    def monitor(self, usage, app):
        self.check()
        try:
            self.usage, self.app = Tail(usage, required=True), Tail(app)
        except OSError:
            self.trip('monitor')

    def begin_worker(self, via_gateway=True):
        self.check()
        # A fresh profile can start listening before Magpie creates the log,
        # but an unattended launch must not silently run without a ledger.
        if via_gateway and self.usage is not None and not self.usage.path.is_file():
            self.trip('monitor')
        self.starting = True
        self.early_failures.clear()

    def identify(self, worker):
        if not isinstance(worker, str) or not worker:
            self.trip('worker')
        self.last_worker = worker
        self.starting = False
        reason = self.early_failures.pop(worker, None)
        self.early_failures.clear()
        if reason:
            self.trip(reason, worker)

    def observe(self, row):
        reason = usage_reason(row)
        if not reason:
            return
        sessions = [s for s in (row.get('session'), row.get('native_session')) if isinstance(s, str) and s]
        if reason in ('preflight', 'policy', 'access') or (reason == 'quota' and
                429 not in (row.get('status'), row.get('upstream_status'))):
            self.trip(reason, row.get('session'))
        # Only attribute ordinary request failures to the managed worker,
        # including delayed rows after it exited. A fast response may be logged
        # before we have consumed thread.started: hold only its id and category.
        if self.last_worker in sessions:
            self.trip(reason, self.last_worker)
        if self.starting:
            for session in sessions:
                self.early_failures.setdefault(session, reason)

    def check(self):
        status = self.status()
        if status:
            raise Paused(status)
        if self.review_time() != self.after:
            raise Paused('先前的监听器已失效，请重新开启监听。')
        if self.usage is None:
            return
        try:
            for line in self.usage.lines():
                row = json.loads(line)
                if not isinstance(row, dict):
                    self.trip('monitor')
                self.observe(row)
            for line in self.app.lines():
                signal = SIGNAL.search(line)
                if signal:
                    self.trip(signal[1].decode('ascii'))
        except (OSError, ValueError, RecursionError):
            self.trip('monitor')
