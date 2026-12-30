import { randomUUID } from 'node:crypto'
import { renameSync, unlinkSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

// The sandbox permits local stylesheets. Publish only integer counters, never request strings.
export function publish(name, counters) {
  const path = fileURLToPath(new URL('./page/' + name + '.css', import.meta.url))
  const temp = path + '.' + randomUUID() + '.tmp'
  const rules = Object.entries(counters).map(([key, value]) =>
    '--guard-' + key + ':' + (Number.isSafeInteger(value) ? value : -1) + ';')
  try {
    writeFileSync(temp, ':root{' + rules.join('') + '}', { mode: 0o600, flag: 'wx' })
    renameSync(temp, path)
  } catch {
    try { unlinkSync(temp) } catch {}
  }
}
