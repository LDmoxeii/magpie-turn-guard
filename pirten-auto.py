import argparse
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

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


PROMPT = "请先阅读项目根目录的 HANDOFF.md，核对当前代码与进度后，直接从「下一步」继续完成剩余任务。仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"
PROMPT_ELSEWHERE = "请先阅读 HANDOFF.md（位置见项目 AGENTS.md），核对当前代码与进度后，直接从「下一步」继续完成剩余任务。仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"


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


def completed_session(path, project, modified):
    with path.open("rb") as stream:
        first = json.loads(stream.readline())
        if first.get("type") != "session_meta":
            return None
        meta = first["payload"]
        if not in_project(meta, project) or meta.get("source") not in ("cli", "vscode", "exec", "appServer"):
            return None
        provider = meta.get("model_provider")
        if provider not in ("pirten", "magpie", "codey_router", "openai"):
            return None
        cwd = meta.get("cwd")
        active = model = effort = result = None
        context_ready = False
        for line in stream:
            if not line.endswith(b"\n"):
                return None
            record = json.loads(line)
            data = record.get("payload") or {}
            if record.get("type") == "turn_context":
                if not active or data.get("turn_id") != active:
                    continue
                if (data.get("cwd") != cwd or not route(provider, data.get("model"))
                        or (model and model != data["model"])):
                    active = None
                    continue
                model = data["model"]
                level = data.get("effort")
                if level in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"):
                    effort = level
                context_ready = True
                continue
            if record.get("type") != "event_msg":
                continue
            kind = data.get("type")
            if kind == "task_started":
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
                if (context_ready and model and started <= modified <= timestamp(record)
                        and "HANDOFF.md" in message
                        and ("新开" in message or "新会话" in message)
                        and ("继续执行" in message or "接续" in message)):
                    result = (provider, model, effort)
        return result


def handoff(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 131072:
        return None
    content = path.read_bytes()
    text = content.decode("utf-8")
    if not all(word in text for word in ("目标", "已完成", "验证", "下一步", "约束")):
        return None
    return path.stat().st_mtime, hashlib.sha256(content).hexdigest()


def open_desktop(project, model):
    prompt = f"本次交接使用 Pirten 的 {model}。请先核对当前项目。" + PROMPT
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


def launch(binary, project, provider, model, effort=None, managed=False, show=False, extra_dirs=None, prompt=PROMPT):
    if provider == "codey_router":
        provider, model = "magpie", model.split("/", 1)[1]
    elif provider == "openai" and isinstance(model, str) and model.startswith("pirten/"):
        provider = "magpie"
    command = [binary, "exec", "--cd", str(project), "--sandbox", "danger-full-access",
               "--approvals-reviewer", "user", "-c", 'model_provider="' + provider + '"',
               "--model", model, "--json"]
    for directory in extra_dirs or ():
        command.extend(["--add-dir", directory])
    if effort:
        command.extend(["--effort", effort])
    command.append(prompt)
    print("已确认 Pirten 交接，正在创建新的 Codex CLI 会话。", flush=True)
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                          encoding="utf-8", errors="replace",
                          stderr=subprocess.DEVNULL if managed else None) as process:
        events = queue.Queue()

        def pump():
            for raw in process.stdout:
                events.put(raw)
            events.put(None)

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        completed = False
        completed_at = 0.0
        thread_id = None
        while True:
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
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "thread.started" and not thread_id:
                thread_id = event.get("thread_id")
                print("新会话", thread_id, flush=True)
            elif show and thread_id and event.get("type") in ("turn.started", "item.started", "item.completed", "turn.completed"):
                show = False
                show_thread(thread_id)
            elif event.get("type") == "item.completed":
                item = event.get("item", {})
                if not managed and item.get("type") == "agent_message":
                    print(item.get("text", ""), flush=True)
            elif event.get("type") == "turn.completed":
                completed = True
                completed_at = time.time()
        if completed:
            try:
                process.wait(timeout=max(1.0, EXIT_GRACE - (time.time() - completed_at)))
            except subprocess.TimeoutExpired:
                pass
            if process.poll() is None:
                print("Codex 已发出 turn.completed 但进程未退出，正在结束它。", flush=True)
                stop_process(process)
        else:
            stop_process(process)
            raise SystemExit("续跑未正常结束，请检查 Codex 输出和项目状态。为避免重复执行，已停止监听。")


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


def handoff_target(project, sessions):
    target = project / "HANDOFF.md"
    if target.exists():
        return target
    for path in sessions.glob("*/*/*/rollout-*.jsonl"):
        try:
            with path.open("rb") as stream:
                first = json.loads(stream.readline())
            meta = first.get("payload") or {}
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


def watch(project, home, binary, managed=False, desktop=False, show=False):
    if managed:
        watch_stdin()
    sessions = home / "sessions"
    if not managed and not sessions.is_dir():
        raise SystemExit("找不到本地 Codex 会话目录。")
    state = home / "magpie-turn-guard"
    state.mkdir(mode=0o700, exist_ok=True)
    key = hashlib.sha256(os.fsencode(project)).hexdigest()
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
        target = handoff_target(project, sessions)
        previous = None
        print("已开始监听 Pirten 交接。" if managed else "等待本项目下一次 Pirten 交接，Ctrl+C 取消。", flush=True)
        while True:
            if managed:
                if disconnected(2):
                    return
            else:
                time.sleep(2)
            try:
                current = handoff(target)
            except (FileNotFoundError, UnicodeError):
                continue
            if not current or (previous and previous[1] == current[1]):
                continue
            modified, digest = current
            candidates = []
            for path in sessions.glob("*/*/*/rollout-*.jsonl"):
                try:
                    if path.is_symlink() or not touched_since(path, modified):
                        continue
                    candidate = completed_session(path, project, modified)
                    if candidate:
                        candidates.append((candidate, path))
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    continue
            if len(candidates) > 1:
                raise SystemExit("多个会话同时交接，请核对 HANDOFF.md 后手动续接。")
            if not candidates:
                if time.time() - modified > 300:
                    previous = current
                    print("未匹配到有效的 Pirten 完成事件，继续等待下一份交接。", flush=True)
                continue
            if handoff(target) != current or (managed and disconnected(0)):
                continue
            lock.seek(0)
            if lock.read().strip() == digest:
                previous = current
                continue
            lock.seek(0)
            lock.truncate()
            lock.write(digest)
            lock.flush()
            os.fsync(lock.fileno())
            candidate, source = candidates[0]
            prompt = PROMPT if target == project / "HANDOFF.md" else PROMPT_ELSEWHERE
            if desktop:
                previous = current
                try:
                    open_desktop(project, candidate[1])
                except (OSError, subprocess.SubprocessError):
                    print("无法打开 Codex 桌面，请在项目中新建对话并发送「阅读 HANDOFF.md 继续执行」。", flush=True)
                    if not managed:
                        sys.exit(1)
                if not managed:
                    return
                continue
            if not managed:
                return launch(binary, project, *candidate, show=show,
                              extra_dirs=workspace_roots(source, project), prompt=prompt)
            previous = current
            try:
                launch(binary, project, *candidate, managed=True, show=show,
                       extra_dirs=workspace_roots(source, project), prompt=prompt)
                print('续跑结束，继续等待新交接。')
            except (SystemExit, OSError) as error:
                print(f'续跑失败，请在 Codex 检查会话。{error}', flush=True)
                previous = handoff(target)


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


if __name__ == "__main__":
    use_utf8_stdio()
    parser = argparse.ArgumentParser(description="一次性监听 Pirten 交接并新建 Codex CLI 会话")
    parser.add_argument("project", nargs="?", default=".")
    parser.add_argument("--prompt-project", action="store_true")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--desktop", action="store_true", help="在 macOS 打开 Codex 新对话草稿，确认后发送")
    mode.add_argument("--show-thread", action="store_true", help="自动续跑并在 macOS 打开同一会话")
    args = parser.parse_args()
    directory = input("请输入需要续跑的项目根目录：").strip() if args.prompt_project else args.project
    project = Path(directory).expanduser().resolve()
    if not directory or not project.is_dir():
        parser.error("项目目录无效")
    binary = codex_binary()
    if (args.desktop or args.show_thread) and sys.platform != "darwin":
        print("桌面交接需要 macOS。")
        sys.exit(1)
    if not binary and not args.desktop:
        parser.error("请先安装 Codex CLI 并加入 PATH")
    try:
        watch(project, Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"), binary, args.managed, args.desktop, args.show_thread)
    except KeyboardInterrupt:
        sys.exit(130)
