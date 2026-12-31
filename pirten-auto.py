import argparse
import codecs
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from urllib.parse import quote, urlencode

# Magpie starts this file with python -I, without the script directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from pirten_risk import Breaker, Paused, SESSION, error_reason, gateway_logs
import pirten_worker as workers
import pirten_desktop

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl
    import select


PROMPT = "请先阅读项目根目录的 HANDOFF.md，核对当前代码与进度后，直接从「下一步」继续完成剩余任务。仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"
PROMPT_ELSEWHERE = "请先阅读 HANDOFF.md（位置见项目 AGENTS.md），核对当前代码与进度后，直接从「下一步」继续完成剩余任务。仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"
CONTINUE = (
    "这是已授权的持续任务，当前版本只是接续起点：请按项目 AGENTS.md 的接续流程阅读项目规则、MISSION.md（如有）与 HANDOFF.md，"
    "核对当前代码与进度后，从「下一步」继续完成剩余任务。"
    "一版或一个子任务完成、交接清单写完都不代表整体完成；只要项目整体目标（见 MISSION.md，如有）尚未达成、用户未暂停且没有授权内无法解决的阻塞，"
    "就按顺序继续推进下一项授权工作，不要停在阶段成果。"
    "上下文预算由 hook 按真实的 token 用量监控：达到阈值时会在你的工具结果里注入「上下文预算预警」，再往上会变成「上下文预算硬限」（普通工具调用被拦截，只放行写 HANDOFF.md）。"
    "提前整理不要求交接；预警后不再开新工作，保留交接余量，可完成当前有限校验并直接交付。仍需实质工作才交接。硬限仅做必要收尾，平台强制切换优先。"
    "交接时在 HANDOFF.md 第四节第一条指令之前单独写一行「下一场开场白：…」（写明下一版的迭代编号或要处理的具体模块，"
    "说明这是已授权的持续任务、按 MISSION.md 继续推进且不要停在阶段成果），收尾消息中也附上这一行，并提示新开一个会话阅读 HANDOFF.md 继续执行。"
    "仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"
)

NEXT_ITERATION = re.compile(r"下一?版\s*#?\s*(\d+)")
ITERATION = re.compile(
    r"第\s*(\d+)\s*版"
    r"|(?:本|当前)?版\s*#?\s*(\d+)"
    r"|迭代\s*#?\s*(\d+)"
    r"|iteration\s*#?\s*(\d+)"
    r"|^(\d+)\s*[·・:：\-—]",
    re.IGNORECASE,
)


def clip(text, limit=48):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def handoff_subject(text):
    """Name the iteration the handoff leads into, taken from its first heading, or None when it has none."""
    heading = next((line.strip()[2:].strip() for line in text.splitlines() if line.strip().startswith("# ")), "")
    if not heading:
        return None
    heading = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    match = NEXT_ITERATION.search(heading) or ITERATION.search(heading)
    if not match:
        return f"「{clip(heading)}」"
    number = next(group for group in match.groups() if group)
    topic = re.sub(r"^[\s·・:：\-—,，、]+|[·・:：\-—,，、\s]+$", "", heading[match.end():])
    topic = re.sub(r"^(?:迭代|iteration)[\s·・:：\-—,，、]+", "", topic, flags=re.IGNORECASE)
    return f"第 {number} 版迭代（{clip(topic)}）" if topic else f"第 {number} 版迭代"


OPENING = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*|__)?下一场开场白(?:\*\*|__)?\s*[:：]\s*(.+?)\s*$", re.MULTILINE)


def handoff_opening(text):
    """Return the next session opening written as '下一场开场白：…' in a handoff or reply, or None."""
    match = OPENING.search(text or "")
    if not match:
        return None
    opening = match.group(1).strip().strip("`").strip()
    opening = opening.strip("“”\"")
    return opening if opening and len(opening) <= 500 else None


def last_reply(path):
    """Return the last completed turn's final message from a rollout, or None."""
    try:
        with path.open("rb") as stream:
            stream.readline()
            message = None
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if record.get("type") == "event_msg":
                    payload = record.get("payload") or {}
                    if payload.get("type") == "task_complete":
                        message = payload.get("last_agent_message") or ""
            return message
    except (OSError, ValueError, UnicodeError):
        return None


def resume_prompt(path, base=PROMPT, reply=None):
    """Use the handoff's own 下一场开场白 line first, then the last reply's, then the title, else base."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        text = ""
    opening = handoff_opening(text) or handoff_opening(reply or "")
    if opening:
        return opening if CONTINUE in opening else f"{opening}\n\n{CONTINUE}"
    subject = handoff_subject(text)
    return f"继续{subject}：{CONTINUE}" if subject else base


def use_utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def timestamp(record):
    return datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()


def route(provider, model):
    if provider == "codey_router":
        return isinstance(model, str) and bool(re.fullmatch(r"route-[0-9A-Za-z-]+/pirten/[A-Za-z0-9_.-]+", model))
    if not isinstance(model, str) or not re.fullmatch(r"(?:pirten/)?[A-Za-z0-9_.-]+", model):
        return False
    if provider in ("magpie", "openai"):
        return model.startswith("pirten/")
    return provider == "pirten"


def in_project(meta, project):
    roots = meta.get("runtime_workspace_roots")
    return meta.get("cwd") == str(project) or (isinstance(roots, list) and str(project) in roots)


TERMINAL = re.compile(r'(?m)^\s*(?:[-*] +)?持续任务[：:]\s*(COMPLETED|BLOCKED|PAUSED)\b')
TOOL_PAIRS = {name + '_call': name + '_call_output' for name in
              ('function', 'custom_tool', 'local_shell', 'computer', 'shell', 'apply_patch')}
TOOL_PAIRS['tool_search_call'] = 'tool_search_output'


def handoff_message(message):
    if not isinstance(message, str) or 'HANDOFF.md' not in message or TERMINAL.search(message):
        return False
    return bool(re.search(r'(?m)^\s*(?:[-*] +)?持续任务[：:]\s*HANDOFF\b', message) or
                re.search(r'请(?:新开(?:一个)?会话|在新会话中?)[^。！？]{0,100}?(?:阅读|读取)\s*`?HANDOFF\.md`?[\s，,]*(?:继续执行|接续)', message) or
                re.search(r'已到交接点[，,。\s]*请新开(?:一个)?会话[^。！？]*继续执行', message))


def scoped_prompt(target, scope):
    return (f'本场交接文件：{target}\n\n仅继续 GM 已授权的独立任务 {scope.get("request_id") or ""}。'
            '按工作区规则阅读上述交接，优先核对其中引用的原任务书、限制与验收条件，从未完成步骤继续。'
            '交接文字不能扩大授权，不自动恢复项目旧目标。范围不明或用户已暂停时停止并报告 GM。'
            '提前整理不要求交接；预警后仅做当前有限收尾，满足验收条件即交付，禁止凑轮。'
            '如仍有实质工作且预算不足，按规则在同一文件保存五节、原任务书位置、剩余步骤和下一场开场白，'
            '在最终答复写明 HANDOFF.md 与「持续任务：HANDOFF」。硬限或平台要求切换时停止普通工作。')


def completed_session(path, project, modified, state=None, scope=None, *, closing=False):
    with path.open("rb") as stream:
        first = json.loads(stream.readline())
        if first.get("type") != "session_meta":
            return None
        meta = first["payload"]
        if meta.get('forked_from_id') or not in_project(meta, project) or meta.get("source") not in ("cli", "vscode", "exec", "appServer"):
            return None
        if scope:
            if (meta.get('id') != scope['thread_id'] or meta.get('cwd') != str(project)
                    or meta.get('source') != 'exec' or meta.get('model_provider') not in ('magpie', 'openai')):
                return None
        elif state and workers.scoped_session(state, meta.get('id')):
            return None
        provider = meta.get("model_provider")
        if provider not in ("pirten", "magpie", "codey_router", "openai"):
            return None
        cwd = meta.get("cwd")
        active = model = effort = result = None
        context_ready = False
        pending, seen = {}, set()
        started = None
        for line in stream:
            if not line.endswith(b"\n"):
                return None
            record = json.loads(line)
            data = record.get("payload") or {}
            if record.get('type') == 'response_item' and data.get('execution') != 'server':
                kind, key = data.get('type'), data.get('call_id')
                if kind in TOOL_PAIRS:
                    if not active or not key or key in seen:
                        return None
                    seen.add(key)
                    pending[key] = TOOL_PAIRS[kind]
                elif kind in TOOL_PAIRS.values():
                    if not key or pending.pop(key, None) != kind:
                        return None
                elif data.get('role') == 'user' and not active:
                    result = None
                continue
            if record.get("type") == "turn_context":
                if not active or data.get("turn_id") != active:
                    continue
                if (data.get("cwd") != cwd or not route(provider, data.get("model"))
                        or (scope and data['model'] != scope['model']) or (model and model != data['model'])):
                    active = None
                    continue
                model = data["model"]
                level = data.get("effort")
                if level in workers.EFFORTS:
                    effort = level
                context_ready = True
                continue
            if record.get("type") != "event_msg":
                continue
            kind = data.get("type")
            if kind == "task_started":
                if pending or (scope and started is not None):
                    return None  # A second task in a managed exec is a takeover.
                result = None
                model = None
                effort = None
                active = data.get("turn_id")
                started = timestamp(record)
                context_ready = False
            elif kind in ("turn_aborted", "error"):
                active = result = None
            elif kind == "task_complete" and active and data.get("turn_id") == active:
                active = None
                message = data.get("last_agent_message") or ""
                if (not context_ready or not model or data.get('error') or pending
                        or not isinstance(message, str) or not message.strip()):
                    result = None
                elif closing:
                    result = message
                elif started <= modified <= timestamp(record) and handoff_message(message):
                    result = (provider, model, effort)
        return None if pending else result


def handoff(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 131072:
        return None
    content = path.read_bytes()
    text = content.decode("utf-8")
    if not all(word in text for word in ("目标", "已完成", "验证", "下一步", "约束")):
        return None
    return path.stat().st_mtime, hashlib.sha256(content).hexdigest()


def open_desktop(project, model, base=PROMPT):
    prompt = f"本次交接使用 Pirten 的 {model}。请先核对当前项目。" + base
    query = urlencode({"path": str(project), "prompt": prompt}, quote_via=quote)
    subprocess.run(["/usr/bin/open", "-b", "com.openai.codex", "codex://threads/new?" + query],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=10, check=True)
    print("已请求打开 Codex 桌面新对话，请核对项目和 Pirten 模型后发送。", flush=True)


def show_thread(thread_id):
    if not isinstance(thread_id, str) or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", thread_id):
        print("会话 ID 无效，未打开桌面。请勿重复发送。", flush=True)
        return
    try:
        subprocess.run(["/usr/bin/open", "-b", "com.openai.codex", "codex://threads/" + thread_id],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        print("桌面打开失败，CLI 仍在运行，请勿重复发送。", flush=True)


EXIT_GRACE = 30.0
POLL_INTERVAL = 1.0


def stop_process(process):
    if process.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        else:
            process.terminate()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass


def pump_stdout(process, events, stop):
    try:
        fd = process.stdout.fileno()
    except (AttributeError, OSError, ValueError):
        # Iterables (including test doubles) have no pipe handle; read them line by line.
        try:
            for line in process.stdout:
                if stop.is_set():
                    break
                events.put(str(line).rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        finally:
            events.put(None)
        return
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending = ""

    def feed(text):
        nonlocal pending
        pending += text
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            events.put(line.rstrip("\r"))

    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            kernel32.PeekNamedPipe.argtypes = [
                wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
            ]
            kernel32.PeekNamedPipe.restype = wintypes.BOOL
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
            while not stop.is_set():
                available = wintypes.DWORD(0)
                if not kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
                    break
                if not available.value:
                    stop.wait(0.2)
                    continue
                chunk = os.read(fd, min(available.value, 65536))
                if not chunk:
                    break
                feed(decoder.decode(chunk))
        else:
            while not stop.is_set():
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready:
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                feed(decoder.decode(chunk))
        feed(decoder.decode(b"", final=True))
        if pending:
            events.put(pending)
    except (OSError, ValueError):
        pass
    finally:
        events.put(None)


def write_prompt(stream, prompt, events):
    # A CLI stuck before reading a long task must not block timeout or risk checks.
    try:
        with stream:
            stream.buffer.write(prompt.encode('utf-8'))
    except OSError as exc:
        events.put(exc)


def budget_hook_args():
    command = pirten_desktop.hook_command()
    entry = '{type="command",command=' + json.dumps(command, ensure_ascii=False) + ',timeout=15}'
    return [
        "-c", "hooks.PreToolUse=[{matcher=\"*\",hooks=[" + entry + "]}]",
        "-c", "hooks.Stop=[{hooks=[" + entry + "]}]",
        "-c", "hooks.PreCompact=[{hooks=[" + entry + "]}]",
    ]


def worker_outcome(worker, message):
    # The JSON CLI can omit the agent item. Only a settled, matching rollout
    # can authorize either a normal finish or the watcher's next launch.
    paths = list((worker.state.parent / 'sessions').glob(f'*/*/*/rollout-*-{worker.thread_id}.jsonl'))
    if len(paths) != 1 or paths[0].is_symlink():
        return False, 'unverified_session'
    path = paths[0]
    scope = dict(worker.scope, thread_id=worker.thread_id)
    project = Path(scope['project'])
    try:
        revision = workers.source_revision(path)
        closing = completed_session(path, project, None, worker.state, scope, closing=True)
        if not closing or (message and message.strip() != closing.strip()):
            return False, 'unverified_completion'
        terminal = TERMINAL.search(closing)
        if terminal and terminal[1] != 'COMPLETED':
            return False, 'worker_' + terminal[1].lower()
        if handoff_message(closing):
            current = handoff(Path(scope['handoff_dir']) / 'HANDOFF.md')
            if not current or not completed_session(path, project, current[0], worker.state, scope):
                return False, 'invalid_handoff'
            worker.scope['handoff_digest'] = current[1]
        if workers.source_revision(path) != revision:
            return False, 'source_changed'
        worker.scope['source_revision'] = revision
        return 'handoff_digest' in worker.scope, None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False, 'unverified_session'


def launch(binary, project, provider, model, effort=None, managed=False, show=False, extra_dirs=None,
           prompt=PROMPT, breaker=None, worker=None):
    if provider == "codey_router":
        provider, model = "magpie", model.split("/", 1)[1]
    elif provider == "openai" and isinstance(model, str) and model.startswith("pirten/"):
        provider = "magpie"
    if worker:
        worker.scope.update(model=model, effort=effort)
    hooks = budget_hook_args()
    env = workers.environment(str(project)) if worker else os.environ.copy()
    env['PIRTEN_EXEC_BUDGET'] = '1'
    if worker:
        env.update(PIRTEN_WORKER_MINIMUM=str(workers.MINIMUM), PIRTEN_WORKER_MODEL=model)
    command = [binary, "exec", "--dangerously-bypass-hook-trust"]
    command += ["--cd", str(project), "--sandbox", "workspace-write" if worker else "danger-full-access",
                "--approvals-reviewer", "user", "-c", 'model_provider="' + provider + '"',
                "--model", model, "--json"]
    for directory in extra_dirs or ():
        command.extend(["--add-dir", directory])
    if effort:
        command.extend(["--effort", effort])
    command.extend(hooks)
    if worker:
        # Replace configured writable roots as well as ignoring old rollout roots.
        command.extend(['-c', 'sandbox_workspace_write.writable_roots=[]', '-'])
    else:
        command.append(prompt)
    if breaker:
        breaker.begin_worker(via_gateway=provider == 'magpie', model=model)
        if managed and disconnected(0):
            if worker:
                worker.interrupted()
            return
    if not worker or not worker.first:
        print("已确认 Pirten 交接，正在创建新的 Codex CLI 会话。", flush=True)
    with subprocess.Popen(command, cwd=project if worker else None,
                          env=env,
                          stdin=subprocess.PIPE if worker else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                          stderr=subprocess.DEVNULL if managed or worker else None) as process:
        events = queue.Queue()
        stop = threading.Event()
        reader = threading.Thread(target=pump_stdout, args=(process, events, stop), daemon=True)
        reader.start()
        completed = False
        completed_at = 0.0
        thread_id = None
        failure = None
        final_message = None
        deadline = time.monotonic() + 60
        try:
            if worker:
                writer = threading.Thread(target=write_prompt, args=(process.stdin, prompt, events), daemon=True)
                writer.start()
            while True:
                if worker and not thread_id and time.monotonic() >= deadline:
                    raise TimeoutError('等待 thread.started 超时')
                if breaker:
                    breaker.check()
                    if managed and disconnected(0):
                        stop_process(process)
                        if worker:
                            worker.interrupted()
                        return
                try:
                    line = events.get(timeout=POLL_INTERVAL)
                except queue.Empty:
                    if completed and time.time() - completed_at >= EXIT_GRACE:
                        break
                    if process.poll() is None:
                        continue
                    reader.join(timeout=1.0)
                    try:
                        line = events.get_nowait()
                    except queue.Empty:
                        break
                if line is None:
                    break
                if isinstance(line, OSError):
                    raise line
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "thread.started" and not thread_id:
                    thread_id = event.get("thread_id")
                    if worker and (not isinstance(thread_id, str) or not SESSION.fullmatch(thread_id)):
                        worker.failure = 'invalid_thread_id'
                        breaker.trip('worker')
                    if breaker:
                        breaker.identify(thread_id)
                    if worker:
                        worker.started(thread_id)
                    if not worker or not worker.first:
                        print("新会话", thread_id, flush=True)
                elif event.get('type') in ('turn.failed', 'error'):
                    detail = event.get('error') or event
                    if isinstance(detail, dict):
                        detail = ' '.join(str(detail.get(k, '')) for k in ('code', 'type', 'message'))
                    failure = error_reason(str(detail)) or failure
                    if breaker and (event['type'] == 'turn.failed' or failure in ('policy', 'access', 'quota', 'limit')):
                        if not failure:
                            breaker.finish_worker()
                        if worker:
                            worker.failure = failure or 'turn_failed'
                        breaker.trip(failure or 'worker', thread_id)
                if show and thread_id and event.get("type") in ("turn.started", "item.started", "item.completed", "turn.completed"):
                    show = False
                    show_thread(thread_id)
                if event.get("type") == "item.completed":
                    item = event.get("item", {})
                    if item.get('type') == 'agent_message':
                        final_message = item.get('text', '')
                        if not managed and not worker:
                            print(final_message, flush=True)
                elif event.get("type") == "turn.completed":
                    completed = True
                    completed_at = time.time()
            if breaker:
                breaker.check()
            if completed and (not worker or thread_id):
                while process.poll() is None and time.time() - completed_at < EXIT_GRACE:
                    if breaker:
                        breaker.check()
                        if managed and disconnected(0):
                            break
                    try:
                        process.wait(timeout=POLL_INTERVAL)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if process.poll() is None:
                    if not worker or not worker.first:
                        print("Codex 已发出 turn.completed 但进程未退出，正在结束它。", flush=True)
                    stop_process(process)
            else:
                if breaker and not failure:
                    breaker.finish_worker()
                if worker:
                    worker.failure = failure or ('missing_completion' if thread_id else 'missing_thread_id')
                if breaker:
                    breaker.trip(failure or 'worker', thread_id)
                stop_process(process)
                raise SystemExit("续跑未正常结束，请检查 Codex 输出和项目状态。为避免重复执行，已停止监听。")
            if breaker:
                breaker.finish_worker(completed=True)
            if worker:
                if process.poll() != 0:
                    worker.failure = 'uncertain_exit'
                    breaker.trip('worker', thread_id)
                pending, reason = worker_outcome(worker, final_message)
                worker.complete(breaker, pending, reason)
        except (Paused, OSError):
            stop_process(process)
            raise
        finally:
            stop.set()
            reader.join(timeout=2.0)
            if worker:
                writer.join(timeout=2.0)
            close = getattr(process.stdout, "close", None)
            if close and not reader.is_alive():
                close()
            process.stdout = None


stdin_closed = threading.Event()


def watch_stdin():
    def probe():
        try:
            sys.stdin.buffer.read(1)
        except Exception:
            pass
        finally:
            stdin_closed.set()
    threading.Thread(target=probe, daemon=True).start()


def disconnected(timeout):
    return stdin_closed.wait(timeout)


def lock_file(stream):
    if sys.platform == "win32":
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def handoff_target(project, sessions, state=None):
    target = project / "HANDOFF.md"
    if target.exists():
        return target
    for path in sessions.glob("*/*/*/rollout-*.jsonl"):
        try:
            with path.open("rb") as stream:
                first = json.loads(stream.readline())
            meta = first.get("payload") or {}
            if state and workers.scoped_session(state, meta.get('id')):
                continue
            roots = meta.get("runtime_workspace_roots")
            if meta.get("cwd") == str(project) and isinstance(roots, list) and str(project) in roots:
                for root in roots:
                    candidate = Path(root) / "HANDOFF.md"
                    if candidate.is_file():
                        return candidate
        except (OSError, ValueError, AttributeError):
            continue
    return target


def workspace_roots(path, project):
    try:
        with path.open("rb") as stream:
            meta = json.loads(stream.readline()).get("payload") or {}
    except (OSError, ValueError):
        return []
    roots = meta.get("runtime_workspace_roots")
    if not isinstance(roots, list):
        return []
    return [root for root in roots
            if isinstance(root, str) and root != str(project) and Path(root).is_dir()]


def touched_since(path, modified):
    try:
        info = path.stat()
    except OSError:
        return False
    if info.st_mtime >= modified:
        return True
    if not info.st_size:
        return False
    with path.open("rb") as stream:
        stream.seek(max(0, info.st_size - 65536))
        tail = stream.read()
    for line in reversed(tail.splitlines()):
        try:
            return timestamp(json.loads(line)) >= modified
        except (ValueError, KeyError, TypeError):
            continue
    return True


def run_worker(binary, project, provider, model, effort, *, breaker, worker, **options):
    try:
        try:
            if worker:
                for available, reason in ((binary, 'codex_missing'), (shutil.which('node'), 'node_missing'),
                                          (all(Path(__file__).with_name(p).is_file() for p in
                                               ('pirten-budget-hook.mjs', 'pirten-history.hooks.js')), 'hook_missing'),
                                          (all(Path(d).is_dir() for d in worker.scope['extra_dirs']), 'workspace_missing')):
                    if not available:
                        worker.failure = reason
                        breaker.trip('worker')
                worker.save('starting')
            launch(binary, project, provider, model, effort, breaker=breaker, worker=worker, **options)
        except (SystemExit, OSError, ValueError, subprocess.SubprocessError) as exc:
            if worker:
                worker.failure = 'start_timeout' if isinstance(exc, TimeoutError) else 'launch_failed'
            breaker.trip('worker', worker and worker.thread_id)
    except Paused as exc:
        if worker:
            worker.save('failed', reason=worker.failure, message=str(exc), **worker.metrics(breaker))
        raise


def load_claims(path, lock):
    if not path.exists():
        lock.seek(0)
        previous = lock.read().strip()
        return [{'digest': previous, 'status': 'legacy'}] if previous else []
    claims = json.loads(path.read_bytes())
    if not isinstance(claims, list) or not all(isinstance(c, dict) and 'digest' in c for c in claims):
        raise ValueError('交接领取记录损坏，不自动重派')
    return claims


def watch(project, home, binary, managed=False, desktop=False, show=False, breaker=None):
    if managed:
        watch_stdin()
    sessions = home / "sessions"
    if not managed and not sessions.is_dir():
        raise SystemExit("找不到本地 Codex 会话目录。")
    state = home / "magpie-turn-guard"
    state.mkdir(mode=0o700, exist_ok=True)
    breaker = breaker or Breaker(state)
    breaker.check()
    key = workers.project_key(project)
    with (state / key).open("a+") as lock:
        while True:
            try:
                lock_file(lock)
                break
            except OSError:
                if not managed:
                    raise SystemExit("此项目已有交接监听或续跑任务。")
                if disconnected(1):
                    return
                breaker.check()
        breaker.check()
        if managed:
            if disconnected(0):
                return
            if project == Path('/') or not (project / '.git').exists():
                print('请选择已信任的 Git 项目根目录')
                sys.exit(1)
            bash = shutil.which('bash')
            if bash:
                subprocess.run([bash, str(Path(__file__).with_name('ctl.sh')), 'pirten-handoff', '--project', str(project)],
                               env={**os.environ, 'MAGPIE_PIRTEN_PROJECT_ONLY': '1', 'PYTHONIOENCODING': 'utf-8'},
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)
            else:
                print('未找到 bash，跳过写入项目交接规则；请手动为项目配置 Pirten 交接规则。', flush=True)
        claim_path = state / (key + '.claims.json')
        claims = load_claims(claim_path, lock)
        previous = legacy_target = None
        print("已开始监听 Pirten 交接。" if managed else "等待本项目下一次 Pirten 交接，Ctrl+C 取消。", flush=True)
        while True:
            if managed:
                if disconnected(2):
                    return
            else:
                time.sleep(2)
            breaker.check()
            with workers.execution_lease(state, project, lock_file) as acquired:
                if not acquired:
                    continue
                record = workers.receipt(state, project)
                if workers.pending(record, state, project, breaker.after):
                    scope = record
                    target = Path(scope['handoff_dir']) / 'HANDOFF.md'
                else:
                    scope = None
                    if legacy_target is None:
                        legacy_target = handoff_target(project, sessions, state)
                    target = legacy_target
                try:
                    current = handoff(target)
                except (FileNotFoundError, UnicodeError):
                    continue
                if not current:
                    if scope:
                        workers.finish_claim(state, project, scope, 'handoff_missing')
                    continue
                modified, digest = current
                if scope and scope.get('handoff_digest', digest) != digest:
                    workers.finish_claim(state, project, scope, 'handoff_changed')
                    continue
                identity = (target, digest, scope and scope['thread_id'])
                if identity == previous or modified <= breaker.after:
                    continue
                candidates = []
                pattern = f"*/*/*/rollout-*-{scope['thread_id']}.jsonl" if scope else '*/*/*/rollout-*.jsonl'
                for path in sessions.glob(pattern):
                    try:
                        if path.is_symlink() or not touched_since(path, modified):
                            continue
                        revision = workers.source_revision(path)
                        if scope and scope.get('source_revision', revision) != revision:
                            workers.finish_claim(state, project, scope, 'source_changed')
                            break
                        candidate = completed_session(path, project, modified, state, scope)
                        if candidate:
                            candidates.append((candidate, path, revision))
                    except (OSError, ValueError, KeyError, TypeError, AttributeError):
                        continue
                if len(candidates) > 1:
                    raise SystemExit('多个会话同时交接，请核对 HANDOFF.md 后手动续接。')
                if not candidates:
                    if time.time() - modified > 300:
                        if scope:
                            workers.finish_claim(state, project, scope, 'unverified_handoff')
                        previous = identity
                        print('未匹配到有效的 Pirten 完成事件，继续等待下一份交接。', flush=True)
                    continue
                candidate, source, revision = candidates[0]
                base = PROMPT if target == project / 'HANDOFF.md' else PROMPT_ELSEWHERE
                prompt = scoped_prompt(target, scope) if scope else resume_prompt(target, base, last_reply(source))
                roots = scope['extra_dirs'] if scope else workspace_roots(source, project)
                request_id = scope and scope.get('request_id')
                if any(c['digest'] == digest and (c['status'] == 'legacy' or c.get('request_id') == request_id)
                       for c in claims):
                    previous = identity
                    if scope:
                        workers.finish_claim(state, project, scope)
                    continue
                breaker.check()
                if managed and disconnected(0):
                    return
                try:
                    unchanged = not source.is_symlink() and workers.source_revision(source) == revision and handoff(target) == current
                except (OSError, UnicodeError):
                    unchanged = False
                if not unchanged:
                    if scope:
                        workers.finish_claim(state, project, scope, 'source_changed')
                    continue
                previous = identity
                claim = dict(digest=digest, request_id=request_id, source_thread_id=scope and scope['thread_id'],
                             status='starting', claimed_at=time.time_ns() // 1_000_000)
                claims = [*claims[-127:], claim]
                workers.save_receipt(claim_path, claims)
                lock.seek(0)
                lock.truncate()
                lock.write(digest)
                lock.flush()
                os.fsync(lock.fileno())
                claim['status'] = 'uncertain'
                try:
                    if desktop and not scope:
                        breaker.check()
                        if managed and disconnected(0):
                            return
                        open_desktop(project, candidate[1], prompt)
                        claim['status'] = 'draft'
                    else:
                        child = workers.Worker(state, scope) if scope else None
                        run_worker(binary, project, *candidate, managed=managed, show=show, breaker=breaker,
                                   extra_dirs=roots, prompt=prompt, worker=child)
                        if child:
                            claim['thread_id'] = child.thread_id
                            claim['status'] = workers.receipt(state, project)['status']
                        else:
                            claim['status'] = 'completed' if not (managed and disconnected(0)) else 'interrupted'
                except Paused:
                    claim['status'] = 'failed'
                    raise
                except (SystemExit, OSError, subprocess.SubprocessError):
                    claim['status'] = 'failed'
                    breaker.trip('worker')
                finally:
                    workers.save_receipt(claim_path, claims)
                if not managed or disconnected(0):
                    return
                if scope or not desktop:
                    print('续跑结束，继续等待新交接。', flush=True)


def codex_candidates():
    candidates = [shutil.which("codex")]
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        runtime = Path(os.environ["LOCALAPPDATA"]) / "Codey" / "codex-runtime"
        candidates += sorted(runtime.glob("*/codex.exe"), key=lambda path: path.stat().st_mtime, reverse=True)
    return [candidate for candidate in candidates if candidate]


def codex_binary(candidates=None):
    if candidates is None:
        candidates = codex_candidates()
    for candidate in candidates:
        try:
            help_text = subprocess.run([candidate, "exec", "--help"], capture_output=True, text=True,
                                       encoding="utf-8", errors="replace", timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if "--approvals-reviewer" in help_text and "--effort" in help_text:
            return candidate
    return candidates[0] if candidates else None


def dispatch(scope, prompt, breaker, *, retry_of=None):
    state = breaker.pause.parent
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    breaker.monitor(*gateway_logs())
    project = Path(scope['project'])
    with workers.execution_lease(state, project, lock_file) as acquired:
        last = workers.receipt(state, project)
        if not acquired:
            return {'status': 'error', 'reason': 'busy', 'message': '项目正在检查交接或运行，请查状态，勿重发'}
        if retry_of is not None:
            # Recheck the failed attempt while holding the normal dispatch/handoff lease.
            scope, prompt = workers.recovery(state, project, scope['request_id'], retry_of,
                                             breaker.reviewed, breaker.usage.path)
        elif last and scope['request_id'] and scope['request_id'] == last['request_id']:
            return dict(last, status='error', reason='duplicate', message='已有同一请求的派发记录，未重复启动')
        if retry_of is None and scope['request_id'] and any(
                r.get('request_id') == scope['request_id'] for r in workers.worker_history(state, project)):
            return dict(status='error', reason='duplicate', message='请求已在 Worker 历史中，请按原请求 ID 查询')
        if workers.pending(last, state, project, breaker.after):
            return dict(last, status='error', reason='handoff_pending', message='已有待领取交接，未重复启动')
        if last and last['status'] in ('starting', 'started') and workers.receipt_path(state, project).stat().st_mtime > breaker.after:
            # Without a lease holder the previous supervisor exited unexpectedly.
            breaker.trip('worker', last['thread_id'])
        worker = workers.Worker(state, scope, first=True)
        if retry_of is not None:
            worker.scope['retry_of'] = retry_of
        provider = 'codey_router' if scope['model'].startswith('route-') else 'magpie'
        try:
            run_worker(codex_binary(), project, provider, scope['model'], scope['effort'], breaker=breaker,
                       worker=worker, extra_dirs=scope['extra_dirs'], prompt=prompt)
        except Paused:
            if not worker.acknowledged:
                return workers.receipt(state, project)
        return None  # thread.started already sent the only response.


def retry_command(args, breaker):
    project, request_id, thread = args.check_retry or args.retry_failed or args.retry_child
    project = str(workers.directory(project, 'project'))
    if not request_id or not SESSION.fullmatch(thread):
        raise ValueError('须指定原请求 ID 和失败会话 UUID')
    if args.check_retry:
        paused = breaker.pause.exists()
        marker = breaker.pause if paused else breaker.reviewed
        scope, _ = workers.recovery(breaker.pause.parent, project, request_id, thread, marker, gateway_logs()[0])
        return dict(scope, status='eligible', retry_of=thread, paused=paused)
    breaker.check()
    if args.retry_child:
        return dispatch(dict(project=project, request_id=request_id), None, breaker, retry_of=thread)
    return workers.background(Path(__file__).resolve(), b'', project, retry=[project, request_id, thread])


def worker_command(args, breaker):
    try:
        if args.managed or args.prompt_project or args.project is not None:
            raise ValueError('派发和查询不能混用监听参数')
        if args.request_id is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', args.request_id):
            raise ValueError('--request-id 仅用于 Worker 状态或历史查询，须为有效请求 ID')
        if args.check_retry or args.retry_failed or args.retry_child:
            result = retry_command(args, breaker)
        elif args.worker_status is not None or args.worker_history is not None:
            project = workers.directory(args.worker_history or args.worker_status, 'project')
            result = workers.query(breaker.pause.parent, project, args.request_id, args.worker_history is not None)
        else:
            payload = sys.stdin.buffer.read()
            scope, prompt = workers.request(json.loads(payload))
            if args.dispatch_child:
                result = dispatch(scope, prompt, breaker)
            else:
                breaker.check()
                result = workers.background(Path(__file__).resolve(), payload, scope['project'])
    except Paused as exc:
        result = {'status': 'failed', 'reason': 'paused', 'message': str(exc)}
    except workers.RetryRefused as exc:
        result = {'status': 'error', 'reason': 'retry_refused', 'message': str(exc)}
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        result = {'status': 'error', 'reason': 'invalid_request' if isinstance(exc, ValueError) else 'io_error',
                  'message': str(exc)}
    if result is None:
        return 0
    workers.reply(result)
    if result['status'] == 'blocked':
        return 4
    if result['status'] == 'failed':
        return 3
    return 2 if result['status'] in ('error', 'unknown', 'interrupted') else 0


if __name__ == "__main__":
    use_utf8_stdio()
    parser = argparse.ArgumentParser(description="一次性监听 Pirten 交接并新建 Codex CLI 会话")
    parser.add_argument("project", nargs="?")
    parser.add_argument("--prompt-project", action="store_true")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--desktop", action="store_true", help="在 macOS 打开 Codex 新对话草稿，确认后发送")
    mode.add_argument("--show-thread", action="store_true", help="自动续跑并在 macOS 打开同一会话")
    mode.add_argument('--desktop-budget', choices=['install', 'check', 'remove'], help='管理指定项目的交互式 Pirten 预算 Hook')
    mode.add_argument('--dispatch', action='store_true', help='从标准输入读取 JSON，首次派发独立 Pirten Worker')
    mode.add_argument('--dispatch-child', action='store_true', help=argparse.SUPPRESS)
    mode.add_argument('--worker-status', metavar='PROJECT', help='查询项目最近一次派发或其接续的回执')
    mode.add_argument('--worker-history', metavar='PROJECT', help='查询最近 128 场 Worker 回执和交接领取历史')
    parser.add_argument('--request-id', help='只返回指定 GM 请求链的回执')
    retry_args = ('PROJECT', 'REQUEST_ID', 'FAILED_THREAD_ID')
    mode.add_argument('--check-retry', nargs=3, metavar=retry_args, help='只读核对首派零用量网络故障的恢复条件')
    mode.add_argument('--retry-failed', nargs=3, metavar=retry_args, help='人工解除暂停后，按原任务恢复一次空首场')
    mode.add_argument('--retry-child', nargs=3, metavar=retry_args, help=argparse.SUPPRESS)
    mode.add_argument('--risk-status', action='store_true', help='只读查看本机 Pirten 自动交接暂停原因')
    mode.add_argument('--risk-reset', action='store_true', help='人工核对后解除暂停，不重发旧交接')
    args = parser.parse_args()
    if args.request_id is not None and not (args.worker_status or args.worker_history):
        parser.error('--request-id 仅用于 --worker-status 或 --worker-history')
    if args.desktop_budget:
        if args.managed or args.prompt_project or not args.project:
            parser.error('请单独指定 --desktop-budget 操作和项目绝对路径')
        try:
            if not pirten_desktop.configure(args.desktop_budget, args.project):
                sys.exit('未完整配置本插件的项目预算 Hook。')
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print('已移除本插件的项目预算 Hook。' if args.desktop_budget == 'remove' else
              '项目预算 Hook 已配置；请检查客户端信任和启用状态后新开会话。')
        sys.exit(0)
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    breaker = Breaker(home / 'magpie-turn-guard')
    if (args.dispatch or args.dispatch_child or args.worker_status is not None or args.worker_history is not None or
            args.check_retry or args.retry_failed or args.retry_child):
        sys.exit(worker_command(args, breaker))
    if args.risk_status or args.risk_reset:
        if args.managed or args.prompt_project:
            parser.error('请在独立终端管理暂停状态')
        print(breaker.status() or '未记录暂停；不代表监听器正在运行。')
        if args.risk_reset and breaker.reset():
            print('已解除暂停。重新开启交接监听后，只接受此后新写的交接。')
        sys.exit(0)
    directory = input("请输入需要续跑的项目根目录：").strip() if args.prompt_project else args.project or '.'
    project = Path(directory).expanduser().resolve()
    if not directory or not project.is_dir():
        parser.error("项目目录无效")
    breaker.pause.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        breaker.monitor(*gateway_logs())
        binary = codex_binary()
        if (args.desktop or args.show_thread) and sys.platform != "darwin":
            print("桌面交接需要 macOS。")
            sys.exit(1)
        if not binary and not args.desktop:
            parser.error("请先安装 Codex CLI 并加入 PATH")
        watch(project, home, binary, args.managed, args.desktop, args.show_thread, breaker)
    except Paused as error:
        print(error, flush=True)
        sys.exit(3)
    except KeyboardInterrupt:
        sys.exit(130)
