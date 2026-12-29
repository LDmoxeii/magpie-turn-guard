import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import time
from datetime import datetime


PROMPT = "请先阅读项目根目录的 HANDOFF.md，核对当前代码与进度后，直接从「下一步」继续完成剩余任务。仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"


def timestamp(record):
    return datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()


def route(provider, model):
    if not isinstance(model, str) or not re.fullmatch(r"(?:pirten/)?[A-Za-z0-9_.-]+", model):
        return False
    return provider == "pirten" or (provider == "magpie" and model.startswith("pirten/"))


def completed_session(path, project, modified):
    with path.open("rb") as stream:
        first = json.loads(stream.readline())
        if first.get("type") != "session_meta":
            return None
        meta = first["payload"]
        if meta.get("cwd") != str(project) or meta.get("source") not in ("cli", "vscode", "exec", "appServer"):
            return None
        provider = meta.get("model_provider")
        if provider not in ("pirten", "magpie"):
            return None
        active = model = result = None
        for line in stream:
            if not line.endswith(b"\n"):
                return None
            record = json.loads(line)
            data = record.get("payload") or {}
            if record.get("type") == "turn_context":
                if data.get("cwd") != str(project) or not route(provider, data.get("model")):
                    return None
                if model and model != data["model"]:
                    return None
                if data.get("turn_id") == active:
                    model = data["model"]
                    context_ready = True
                continue
            if record.get("type") != "event_msg":
                continue
            kind = data.get("type")
            if kind == "task_started":
                result = None
                active = data.get("turn_id")
                started = timestamp(record)
                context_ready = False
            elif kind in ("turn_aborted", "error"):
                active = result = None
            elif kind == "task_complete" and active and data.get("turn_id") == active:
                active = None
                message = data.get("last_agent_message") or ""
                if (context_ready and model and started <= modified <= timestamp(record)
                        and "HANDOFF.md" in message and "新开" in message
                        and "交接点" in message and "继续执行" in message):
                    result = (provider, model)
        return result


def handoff(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 131072:
        return None
    content = path.read_bytes()
    text = content.decode("utf-8")
    if not all(word in text for word in ("目标", "已完成", "验证", "下一步", "约束")):
        return None
    return path.stat().st_mtime, hashlib.sha256(content).hexdigest()


def launch(binary, project, provider, model, managed=False):
    command = [binary, "exec", "--cd", str(project), "--sandbox", "workspace-write",
               "--approvals-reviewer", "user", "-c", 'model_provider="' + provider + '"',
               "--model", model, "--json", PROMPT]
    print("已确认 Pirten 交接，正在创建新的 Codex CLI 会话。", flush=True)
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                          stderr=subprocess.DEVNULL if managed else None) as process:
        completed = False
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "thread.started":
                print("新会话", event.get("thread_id"), flush=True)
            elif event.get("type") == "item.completed":
                item = event.get("item", {})
                if not managed and item.get("type") == "agent_message":
                    print(item.get("text", ""), flush=True)
            elif event.get("type") == "turn.completed":
                completed = True
        if process.wait() or not completed:
            raise SystemExit("续跑未正常结束，请检查 Codex 输出和项目状态。为避免重复执行，已停止监听。")


def disconnected(timeout):
    return bool(select.select([sys.stdin], [], [], timeout)[0])


def watch(project, home, binary, managed=False):
    sessions = home / "sessions"
    if not managed and not sessions.is_dir():
        raise SystemExit("找不到本地 Codex 会话目录。")
    state = home / "magpie-turn-guard"
    state.mkdir(mode=0o700, exist_ok=True)
    key = hashlib.sha256(os.fsencode(project)).hexdigest()
    with (state / key).open("a+") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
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
            subprocess.run(['bash', str(Path(__file__).with_name('ctl.sh')), 'pirten-handoff', '--project', str(project)],
                           env={**os.environ, 'MAGPIE_PIRTEN_PROJECT_ONLY': '1'}, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, check=True)
        target = project / "HANDOFF.md"
        since = time.time()
        previous = handoff(target)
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
            if not current or current[0] < since or (previous and previous[1] == current[1]):
                continue
            modified, digest = current
            candidates = []
            for path in sessions.glob("*/*/*/rollout-*.jsonl"):
                try:
                    if path.is_symlink() or path.stat().st_mtime < modified:
                        continue
                    candidate = completed_session(path, project, modified)
                    if candidate:
                        candidates.append(candidate)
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
            if not managed:
                return launch(binary, project, *candidates[0])
            previous = current
            try:
                launch(binary, project, *candidates[0], managed=True)
                print('续跑结束，继续等待新交接。')
            except (SystemExit, OSError):
                print('续跑失败，请在 Codex 检查会话。')
                previous = handoff(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="一次性监听 Pirten 交接并新建 Codex CLI 会话")
    parser.add_argument("project", nargs="?", default=".")
    parser.add_argument("--prompt-project", action="store_true")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    directory = input("请输入需要续跑的项目根目录：").strip() if args.prompt_project else args.project
    project = Path(directory).expanduser().resolve()
    if not directory or not project.is_dir():
        parser.error("项目目录无效")
    binary = shutil.which("codex")
    if not binary:
        parser.error("请先安装 Codex CLI 并加入 PATH")
    try:
        watch(project, Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"), binary, args.managed)
    except KeyboardInterrupt:
        sys.exit(130)
