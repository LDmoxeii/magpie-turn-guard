import test from "node:test"
import assert from "node:assert/strict"
import { onProvider } from "./turn-guard.middleware.js"

const ctx = {
  provider: { id: "pirten" }, protocol: "responses",
  options: { providers: ["pirten"], callProviders: ["pirten"], callRotateTurns: 75,
    callRotateMinutes: 0, callFoldEnabled: false, logCompactions: false },
}
function session(input) {
  const result = onProvider({ prompt_cache_key: "test-thread", input }, ctx)
  assert.equal(result.client_metadata.session_id, result.prompt_cache_key)
  assert.equal(result.client_metadata.thread_id, result.prompt_cache_key)
  return result.prompt_cache_key
}
const turn = [{ role: "user", content: "question" }, { role: "assistant", content: "answer" }]
const history = n => Array(n).fill(turn).flat()

test("Responses compaction starts a distinct session even when visible turns reset", () => {
  const marker = { type: "compaction", encrypted_content: "summary-a" }
  const after = session([marker])
  assert.notEqual(after, session(history(70)))
  assert.equal(after, session([{ ...marker, id: "optional" }, ...history(74)]))
  assert.notEqual(after, session([marker, ...history(75)]))
  const next = { ...marker, encrypted_content: "summary-b" }
  assert.notEqual(after, session([marker, next]))
  assert.equal(session([next]), session([marker, next]))
})

test("ID-only markers work and ordinary reasoning items do not rotate sessions", () => {
  const marker = { type: "compaction", id: "summary-id" }
  assert.notEqual(session([marker]), session([]))
  assert.equal(session([marker]), session([marker, { type: "reasoning", encrypted_content: "other" }]))
  assert.equal(session([]), session([{ type: "compaction" }]))
})
