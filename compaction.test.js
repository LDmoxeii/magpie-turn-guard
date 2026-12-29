import test from "node:test"
import assert from "node:assert/strict"
import { onProvider } from "./turn-guard.middleware.js"

const ctx = {
  provider: { id: "pirten" },
  protocol: "responses",
  options: { providers: ["pirten"], logCompactions: false },
}
const turn = [{ role: "user", content: "question" }, { role: "assistant", content: "answer" }]
const history = n => Array(n).fill(turn).flat()

test("Pirten never folds history, rotates session metadata, or injects reminders", () => {
  const clientMetadata = {
    session_id: "orig-pirten-thread",
    thread_id: "orig-pirten-thread",
    "x-codex-turn-metadata": JSON.stringify({ session_id: "orig-pirten-thread", thread_id: "orig-pirten-thread" }),
  }
  const longInput = history(92)
  const body = {
    model: "gpt-6.3-astra",
    prompt_cache_key: "orig-pirten-thread",
    client_metadata: clientMetadata,
    input: longInput,
  }
  const original = structuredClone(body)
  const legacyNoiseCtx = {
    ...ctx,
    options: {
      ...ctx.options,
      pirtenComplianceMode: false,
      callFoldEnabled: true,
      callRotateTurns: 20,
      callRotateMinutes: 15,
      pirtenQualityAssistEnabled: true,
      maxTurns: 20,
    },
  }
  const result = onProvider(body, legacyNoiseCtx)
  assert.equal(result.prompt_cache_key, "orig-pirten-thread")
  assert.deepEqual(result.client_metadata, clientMetadata)
  assert.equal(result.input, longInput)
  assert.equal(result.instructions, undefined)
  assert.equal(result.max_output_tokens, 65535)
  assert.deepEqual(body, original)

  const zeroMutateCtx = {
    ...legacyNoiseCtx,
    options: { ...legacyNoiseCtx.options, pirtenOutputLimitEnabled: false },
  }
  assert.equal(onProvider(body, zeroMutateCtx), undefined)
  assert.equal(onProvider({ ...body, max_output_tokens: 65535 }, legacyNoiseCtx), undefined)

  const turnPolicyCtx = {
    ...ctx,
    options: { ...ctx.options, maxTurns: 20, pirtenOutputLimitEnabled: false },
  }
  assert.equal(onProvider(body, turnPolicyCtx), undefined)
  const tokenPolicyCtx = {
    ...ctx,
    options: { ...ctx.options, tokenProviders: ["pirten"], openMindsTokenBudget: 100000, pirtenOutputLimitEnabled: false },
  }
  assert.equal(onProvider(body, tokenPolicyCtx), undefined)
})

test("Pirten guard toggle and legacy callGuardEnabled=false disable all Pirten handling", () => {
  const body = {
    input: [{ role: "user", content: [{ type: "input_text", text: "Authorization: Bearer secret-token-123456" }] }],
    max_output_tokens: 4096,
  }
  assert.equal(onProvider(body, { ...ctx, options: { ...ctx.options, pirtenGuardEnabled: false } }), undefined)
  assert.equal(onProvider(body, { ...ctx, options: { ...ctx.options, callGuardEnabled: false } }), undefined)
  const reEnabled = onProvider(body, {
    ...ctx,
    options: { ...ctx.options, callGuardEnabled: false, pirtenGuardEnabled: true },
  })
  assert.equal(reEnabled.max_output_tokens, 65535)
  assert.doesNotMatch(reEnabled.input[0].content[0].text, /secret-token-123456/)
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
    options: { ...ctx.options, maxTurns: 20, tokenProviders: ["pirten"] },
  }
  const body = {
    prompt_cache_key: "pirten-thread-id",
    input: [{ type: "compaction", encrypted_content: "vault-reference" }, ...history(30)],
  }
  const original = structuredClone(body)
  assert.equal(onProvider(body, turnGuardContext), undefined)
  assert.deepEqual(body, original)
})

test("Non-Pirten providers keep turn-guard and token-guard folding unaffected", () => {
  const xingchiCtx = {
    provider: { id: "xingchiapi", origin: "https://api.xingchiapi.com" },
    protocol: "responses",
    options: { providers: ["xingchiapi"], maxTurns: 20, keepRecentTurns: 10, logCompactions: false },
  }
  const folded = onProvider({ prompt_cache_key: "xc-thread", max_output_tokens: 4096, input: history(25) }, xingchiCtx)
  assert.ok(folded && folded.input.length < history(25).length)
  assert.notEqual(folded.prompt_cache_key, "xc-thread")
  assert.equal(folded.max_output_tokens, 4096)

  const chatFolded = onProvider({ messages: history(25) }, { ...xingchiCtx, protocol: "chat" })
  assert.ok(chatFolded && chatFolded.messages.length < history(25).length)

  const omniaiCtx = {
    provider: { id: "omniai", origin: "https://sub.omniai.cc" },
    protocol: "responses",
    options: { providers: ["omniai"], maxTurns: 20, keepRecentTurns: 10, logCompactions: false },
  }
  const omniaiInput = [
    { role: "user", content: [{ type: "input_text", text: "Authorization: Bearer keep-for-omniai-123456" }] },
    ...history(25),
  ]
  const omniaiFolded = onProvider({ prompt_cache_key: "oa-thread", max_output_tokens: 4096, input: omniaiInput }, omniaiCtx)
  assert.ok(omniaiFolded && omniaiFolded.input.length < omniaiInput.length)
  assert.equal(omniaiFolded.max_output_tokens, 4096)
  assert.ok(JSON.stringify(omniaiFolded).includes("keep-for-omniai-123456"))

  const bigTurn = [{ role: "user", content: "q".repeat(12000) }, { role: "assistant", content: "a".repeat(12000) }]
  const openMindsInput = Array(40).fill(bigTurn).flat()
  const openMindsCtx = {
    provider: { id: "openminds" },
    protocol: "responses",
    options: { providers: ["openminds"], tokenProviders: ["openminds"], openMindsTokenBudget: 100000, logCompactions: false },
  }
  const tokenFolded = onProvider({ prompt_cache_key: "om-thread", input: openMindsInput }, openMindsCtx)
  assert.ok(tokenFolded && tokenFolded.input.length < openMindsInput.length)
  assert.equal(tokenFolded.max_output_tokens, undefined)
})

test("Pirten sets the Responses output budget without modifying client input", () => {
  for (const limit of [undefined, 4096, 65535, 100000]) {
    const body = { input: turn, stream: true }
    if (limit !== undefined) body.max_output_tokens = limit
    const original = structuredClone(body)
    const result = onProvider(body, ctx)
    if (limit === 65535) {
      assert.equal(result, undefined)
    } else {
      assert.equal(result.max_output_tokens, 65535)
      assert.equal(result.stream, true)
    }
    assert.deepEqual(body, original)
  }
})

test("Output override respects opt-out, provider, protocol and compaction boundaries", () => {
  const body = { input: turn, max_output_tokens: 1024, prompt_cache_key: "test-thread" }
  const other = {
    ...ctx,
    provider: { id: "pirten-other" },
    options: { ...ctx.options, providers: ["pirten-other"] },
  }
  assert.equal(onProvider(body, other), undefined)
  const off = { ...ctx, options: { ...ctx.options, pirtenOutputLimitEnabled: false } }
  assert.equal(onProvider(body, off), undefined)
  assert.equal(onProvider(body, { ...ctx, path: "/v1/responses/compact" }), undefined)
  assert.equal(onProvider({ ...body, input: [{ type: "compaction" }] }, ctx), undefined)
  const chat = { messages: turn, prompt_cache_key: "test-thread", max_tokens: 1000 }
  assert.equal(onProvider(chat, { ...ctx, protocol: "chat" }), undefined)
})
