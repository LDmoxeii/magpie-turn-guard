import { realpathSync } from 'node:fs'
import { spawn } from 'node:child_process'
import { homedir } from 'node:os'
import { delimiter, isAbsolute, join, parse } from 'node:path'
import { fileURLToPath } from 'node:url'

const watchers = new Map()

function selectedProjects(options) {
  const selected = new Map()
  if (options?.pirtenAutoEnabled !== true || options.enabled === false || options.mode === 'paused' ||
      options.pirtenGuardEnabled === false) return selected
  const paths = typeof options.pirtenAutoProject === 'string' ? options.pirtenAutoProject.split(/\r?\n/) : []
  paths.forEach((line, index) => {
    const path = line.trim()
    if (!path) return
    const label = '[magpie-turn-guard] 项目行 ' + (index + 1)
    try {
      const project = isAbsolute(path) && realpathSync(path)
      if (!project || project === parse(project).root) throw new Error('invalid path')
      if (!selected.has(project)) selected.set(project, label)
    } catch {
      console.error(label, '目录无效，请填写可访问的绝对路径')
    }
  })
  return selected
}

function startWatcher(project, label, desktop) {
  const extra = process.platform === 'win32' ? [] : ['/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin', join(homedir(), '.local/bin'),
    '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS', '/Applications/Codex.app/Contents/Resources']
  const script = fileURLToPath(new URL('./pirten-auto.py', import.meta.url))
  const args = ['-I', '-u', script, '--managed']
  if (desktop) args.push(desktop)
  // Windows 安装的 Python 通常是 python.exe，而不是 python3。
  const python = process.platform === 'win32' ? 'python' : 'python3'
  const child = spawn(python, [...args, project], {
    cwd: homedir(), env: { ...process.env, PATH: [process.env.PATH, ...extra].filter(Boolean).join(delimiter) },
    stdio: ['pipe', 'pipe', 'ignore'],
  })
  const entry = { child, label, desktop }
  watchers.set(project, entry)
  child.stdout.setEncoding('utf8')
  child.stdout.on('data', chunk => console.log(entry.label, chunk.trim()))
  child.once('error', () => console.error(entry.label, '启动失败，请检查 Python 3 和 Codex CLI'))
  child.once('close', code => {
    if (watchers.get(project) === entry) watchers.delete(project)
    if (code === 3) console.error(entry.label, '自动交接已停止，请先用 pirten-auto.py --risk-status 核对，勿重发。')
    else if (code) console.error(entry.label, '自动续跑监听退出，请检查项目、交接规则和本机环境')
  })
}

export default async function turnGuard(input, options = {}) {
  const selected = selectedProjects(options)
  const desktop = options?.pirtenDesktop !== true ? null : options.pirtenDesktopAuto === true ? '--show-thread' : '--desktop'
  for (const [project, entry] of watchers) {
    if (selected.has(project) && entry.desktop === desktop) {
      entry.label = selected.get(project)
    } else {
      watchers.delete(project)
      entry.child.stdin.end()
    }
  }
  for (const [project, label] of selected) {
    if (!watchers.has(project)) startWatcher(project, label, desktop)
  }
  return {}
}
