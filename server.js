import { spawn } from 'node:child_process'
import { homedir } from 'node:os'
import { delimiter, isAbsolute, join } from 'node:path'
import { fileURLToPath } from 'node:url'

let watcher

export default async function turnGuard(input, options = {}) {
  if (watcher) {
    watcher.stdin.end()
    watcher = undefined
  }
  const project = options?.pirtenAutoProject?.trim()
  if (options?.pirtenAutoEnabled !== true || options.enabled === false || options.mode === 'paused' ||
      options.pirtenGuardEnabled === false || !options.providers?.some(id => ['pirten', '*'].includes(id.toLowerCase()))) return {}
  if (!project || !isAbsolute(project)) throw new Error('请设置 Pirten 自动续跑项目的绝对路径')
  const extra = ['/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin', join(homedir(), '.local/bin'),
    '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS', '/Applications/Codex.app/Contents/Resources']
  const script = fileURLToPath(new URL('./pirten-auto.py', import.meta.url))
  const child = spawn('python3', ['-I', '-u', script, '--managed', project], {
    cwd: homedir(), env: { ...process.env, PATH: [process.env.PATH, ...extra].filter(Boolean).join(delimiter) },
    stdio: ['pipe', 'pipe', 'ignore'],
  })
  watcher = child
  child.stdout.on('data', chunk => console.log('[magpie-turn-guard]', chunk.toString().trim()))
  child.on('error', () => console.error('[magpie-turn-guard] 启动失败，请检查 Python 3 和 Codex CLI'))
  child.on('exit', code => {
    if (watcher === child) watcher = undefined
    if (code) console.error('[magpie-turn-guard] 自动续跑监听退出，请检查项目、交接规则和本机环境')
  })
  return {}
}
