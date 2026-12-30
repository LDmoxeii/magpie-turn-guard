"""Opt-in project hooks. Never change Codex trust or global configuration."""
import json
from pathlib import Path
import re
import tempfile

from pirten_worker import directory


EVENTS = ('PreToolUse', 'Stop', 'PreCompact')


def hook_command():
    hook = Path(__file__).with_name('pirten-budget-hook.mjs').resolve()
    if not hook.is_file():
        raise FileNotFoundError('缺少 pirten-budget-hook.mjs')
    script = hook.as_posix()
    if re.search(r'["`$%\r\n]', script):
        raise ValueError('Hook 安装路径含命令行展开字符，请更换安装目录')
    return f'node "{script}"'


def configure(action, project):
    root = directory(project, 'project')
    if not (root / '.git').exists():
        raise ValueError('须指定 Git 项目根目录')
    folder = root / '.codex'
    config = folder / 'hooks.json'
    if folder.resolve() != folder or config.is_symlink():
        raise ValueError('不通过目录链接或符号链接修改项目 Hook')
    original = json.loads(config.read_bytes()) if config.exists() else {}
    if not isinstance(original, dict) or not isinstance(original.get('hooks', {}), dict):
        raise ValueError('hooks.json 或 hooks 不是 JSON 对象')
    events = original.setdefault('hooks', {})
    command = hook_command() + ' --interactive'
    changed = False
    for event in EVENTS:
        groups = events.get(event, [])
        if not isinstance(groups, list):
            raise ValueError(f'hooks.{event} 不是数组')
        group = {'hooks': [{'type': 'command', 'command': command, 'timeout': 15}]}
        if event == 'PreToolUse':
            group['matcher'] = '*'
        if action == 'remove':
            if group in groups:
                groups.remove(group)
                if not groups:
                    del events[event]
                changed = True
        elif group not in groups:
            if action == 'check':
                return False
            groups.append(group)
            events[event] = groups
            changed = True
    if changed:
        folder.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile('w', dir=folder, encoding='utf-8', delete=False) as out:
            json.dump(original, out, ensure_ascii=False, indent=2)
            out.write('\n')
        Path(out.name).replace(config)
    return True
