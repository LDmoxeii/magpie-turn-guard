import test from "node:test"
import assert from "node:assert/strict"
import { onProvider } from "./turn-guard.middleware.js"

const ctx = {
  provider: { id: "pirten" }, protocol: "responses",
  options: { providers: ["pirten"], callProviders: ["pirten"], callRotateTurns: 75,
    callRotateMinutes: 0, callFoldEnabled: false, logCompactions: false },
}
function session(input, providerContext = ctx) {
  const result = onProvider({ prompt_cache_key: "test-thread", input }, providerContext)
  assert.equal(result.client_metadata.session_id, result.prompt_cache_key)
  assert.equal(result.client_metadata.thread_id, result.prompt_cache_key)
  return result.prompt_cache_key
}
const turn = [{ role: "user", content: "question" }, { role: "assistant", content: "answer" }]
const history = n => Array(n).fill(turn).flat()

test("Pirten qualification reminders count only the current rotation, before folding", () => {
  const run = n => onProvider({ input: history(n), prompt_cache_key: "test-thread" }, {
    ...ctx, options: { ...ctx.options, callFoldEnabled: true },
  })
  const first = run(11)
  assert.match(first.instructions, /若当前任务仍有实质工作/)
  assert.equal(first.prompt_cache_key, run(15).prompt_cache_key)
  assert.equal(run(74).instructions, undefined)
  const rotated = run(75)
  assert.notEqual(first.prompt_cache_key, rotated.prompt_cache_key)
  assert.match(rotated.instructions, /若任务确实需要进一步澄清/)
  assert.match(run(86).instructions, /若当前任务仍有实质工作/)
  assert.equal(rotated.prompt_cache_key, run(89).prompt_cache_key)
  assert.equal(run(90).instructions, undefined)
  assert.match(run(161).instructions, /若当前任务仍有实质工作/)
})

test("Responses compaction starts a distinct session for non-Pirten call providers", () => {
  const otherProviderContext = {
    ...ctx,
    provider: { id: "other-call-provider" },
    options: { ...ctx.options, providers: ["other-call-provider"], callProviders: ["other-call-provider"] },
  }
  const marker = { type: "compaction", encrypted_content: "summary-a" }
  const after = session([marker], otherProviderContext)
  assert.notEqual(after, session(history(70), otherProviderContext))
  assert.equal(after, session([{ ...marker, id: "optional" }, ...history(74)], otherProviderContext))
  assert.notEqual(after, session([marker, ...history(75)], otherProviderContext))
  const next = { ...marker, encrypted_content: "summary-b" }
  assert.notEqual(after, session([marker, next], otherProviderContext))
  assert.equal(session([next], otherProviderContext), session([marker, next], otherProviderContext))
})

test("Pirten compaction requests pass through without mutating vault references", () => {
  const body = {
    model: "gpt-6.3-astra",
    prompt_cache_key: "pirten-thread-id",
    client_metadata: {
      session_id: "pirten-thread-id",
      thread_id: "pirten-thread-id",
      "x-codex-turn-metadata": JSON.stringify({ session_id: "pirten-thread-id", thread_id: "pirten-thread-id" }),
    },
    input: [
      { type: "compaction", id: "cmp_1", encrypted_content: "vault-reference" },
      ...history(75),
    ],
  }
  const original = structuredClone(body)
  assert.equal(onProvider(body, ctx), undefined)
  assert.deepEqual(body, original)
})

test("ID-only compaction requests also pass through for Pirten", () => {
  const marker = { type: "compaction", id: "summary-id" }
  const body = { prompt_cache_key: "pirten-thread-id", input: [marker] }
  assert.equal(onProvider(body, ctx), undefined)
  assert.deepEqual(body, { prompt_cache_key: "pirten-thread-id", input: [marker] })
})

test("Pirten compaction requests bypass non-call strategies too", () => {
  const turnGuardContext = {
    ...ctx,
    options: { ...ctx.options, callProviders: [], maxTurns: 20 },
  }
  const body = {
    prompt_cache_key: "pirten-thread-id",
    input: [{ type: "compaction", encrypted_content: "vault-reference" }, ...history(30)],
  }
  const original = structuredClone(body)
  assert.equal(onProvider(body, turnGuardContext), undefined)
  assert.deepEqual(body, original)
})

test("ID-only compaction still scopes other providers and reasoning items do not", () => {
  const otherProviderContext = {
    ...ctx,
    provider: { id: "other-call-provider" },
    options: { ...ctx.options, providers: ["other-call-provider"], callProviders: ["other-call-provider"] },
  }
  const marker = { type: "compaction", id: "summary-id" }
  assert.notEqual(session([marker], otherProviderContext), session([], otherProviderContext))
  assert.equal(
    session([marker], otherProviderContext),
    session([marker, { type: "reasoning", encrypted_content: "other" }], otherProviderContext),
  )
  assert.equal(session([], otherProviderContext), session([{ type: "compaction" }], otherProviderContext))
})

test("Pirten requests without compaction still rotate by call count", () => {
  assert.notEqual(session(history(75)), session(history(74)))
})

test("Pirten sets the Responses output budget without modifying client input", () => {
  for (const limit of [undefined, 4096, 65535, 100000]) {
    const body = { input: turn, stream: true }
    if (limit !== undefined) body.max_output_tokens = limit
    const original = structuredClone(body)
    const result = onProvider(body, ctx)
    assert.equal(result.max_output_tokens, 65535)
    assert.equal(result.stream, true)
    assert.deepEqual(body, original)
  }
})

test("Output override respects opt-out, provider, protocol and compaction boundaries", () => {
  const body = { input: turn, max_output_tokens: 1024, prompt_cache_key: "test-thread" }
  const other = { ...ctx, provider: { id: "pirten-other" },
    options: { ...ctx.options, providers: ["pirten-other"], callProviders: ["pirten-other"] } }
  assert.equal(onProvider(body, other).max_output_tokens, 1024)
  const off = { ...ctx, options: { ...ctx.options, pirtenOutputLimitEnabled: false } }
  assert.equal(onProvider(body, off).max_output_tokens, 1024)
  assert.equal(onProvider(body, { ...ctx, path: "/v1/responses/compact" }), undefined)
  assert.equal(onProvider({ ...body, input: [{ type: "compaction" }] }, ctx), undefined)
  const chat = { messages: turn, prompt_cache_key: "test-thread", max_tokens: 1000 }
  const result = onProvider(chat, { ...ctx, protocol: "chat" })
  assert.equal(result.max_output_tokens, undefined)
  assert.equal(result.max_tokens, 1000)
})
