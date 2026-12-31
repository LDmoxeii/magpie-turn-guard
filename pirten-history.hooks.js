// Magpie's Node/Bun request hook, separate from the in-process middleware.
// Observe Responses input before sampling. Never return a replacement body.
import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { randomUUID } from 'node:crypto'

const sessionId = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i
const pairs = new Map(['function', 'custom_tool', 'local_shell', 'computer', 'shell', 'apply_patch']
  .map(name => [name + '_call', name + '_call_output']))
pairs.set('tool_search_call', 'tool_search_output')
const results = new Set(pairs.values())

function location(session, env) {
  const config = env.MAGPIE_CONFIG_DIR || join(env.XDG_CONFIG_HOME || join(homedir(), '.config'), 'magpie')
  return join(config, 'turn-guard-input', session + '.json')
}

// One contiguous assistant/tool group, not one turn per item. Reasoning and
// server-side tool items neither start nor split a group. A new sample is
// evidenced by submitted client tool results or another user message.
export function submittedHistory(body) {
  if (!Array.isArray(body.input) || body.previous_response_id) return null
  let assistant_turns = 0, user_messages = 0, tool_calls = 0, inReply = false
  const pending = new Map(), seen = new Set()
  for (const item of body.input) {
    if (!item || typeof item !== 'object') return null
    const { role, type, call_id: id } = item
    if (type === 'message' || !type) {
      if (role === 'user') {
        user_messages++
        inReply = false
        continue
      }
      if (role === 'developer' || role === 'system') continue
      if (role !== 'assistant') return null
    } else if (type === 'reasoning' || type === 'additional_tools' || item.execution === 'server' ||
               ['web_search_call', 'image_generation_call', 'file_search_call', 'code_interpreter_call'].includes(type)) {
      continue
    } else if (pairs.has(type)) {
      if (typeof id !== 'string' || !id || seen.has(id)) return null
      seen.add(id)
      pending.set(id, pairs.get(type))
      tool_calls++
    } else if (results.has(type)) {
      if (pending.get(id) !== type) return null
      pending.delete(id)
      inReply = false
      continue
    } else return null // compaction, references or an unsupported protocol
    if (!inReply) assistant_turns++
    inReply = true
  }
  return pending.size || !user_messages ? null : { assistant_turns, user_messages, tool_calls }
}

export async function onRequest(body, ctx) {
  if (ctx.protocol !== 'responses' || ctx.kind || !['local', 'magpie-key'].includes(ctx.origin) || ctx.options?.enabled === false ||
      ctx.options?.pirtenGuardEnabled === false || ctx.signal?.aborted ||
      !/^pirten\/[\w.-]+$/.test(body?.model) || /\/compact\/?$/.test(ctx.path || '')) return
  const session = typeof ctx.session === 'string' ? ctx.session : ctx.session?.id
  if (!sessionId.test(session)) return
  const path = location(session, process.env)
  const data = { session, model: body.model, observed_at: Date.now(), history: submittedHistory(body) }
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 })
  const temp = path + '.' + randomUUID() + '.tmp'
  writeFileSync(temp, JSON.stringify(data), { mode: 0o600, flag: 'wx' })
  renameSync(temp, path)
}

export function readSubmitted(session, model, env) {
  if (!sessionId.test(session)) return null
  let snapshot
  try {
    snapshot = JSON.parse(readFileSync(location(session, env), 'utf8'))
  } catch (error) {
    if (error.code === 'ENOENT') return null
    throw error
  }
  const history = snapshot?.history
  return snapshot?.session === session && snapshot.model === model &&
    Number.isSafeInteger(history?.assistant_turns) && history.assistant_turns >= 0 ? history : null
}
