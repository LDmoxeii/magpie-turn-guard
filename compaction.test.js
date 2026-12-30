import test from "node:test"
import assert from "node:assert/strict"
import { onProvider, onEvent, onResponse } from "./turn-guard.middleware.js"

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
  const turnCapCtx = {
    provider: { id: "turn-cap", origin: "https://api.example.com" },
    protocol: "responses",
    options: { providers: ["turn-cap"], maxTurns: 20, keepRecentTurns: 10, logCompactions: false },
  }
  const folded = onProvider({ prompt_cache_key: "tc-thread", max_output_tokens: 4096, input: history(25) }, turnCapCtx)
  assert.ok(folded && folded.input.length < history(25).length)
  assert.notEqual(folded.prompt_cache_key, "tc-thread")
  assert.equal(folded.max_output_tokens, 4096)

  const chatFolded = onProvider({ messages: history(25) }, { ...turnCapCtx, protocol: "chat" })
  assert.ok(chatFolded && chatFolded.messages.length < history(25).length)

  assert.equal(
    onProvider({ input: history(25) }, { provider: { id: "turn-cap", origin: "https://api.example.com" }, protocol: "responses", options: {} }),
    undefined,
  )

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

test("Pirten protection follows the pirten/ model prefix instead of the provider id", () => {
  const renamed = {
    provider: { id: "renamed-pirten" },
    protocol: "responses",
    options: { providers: ["renamed-pirten"], logCompactions: false },
  }
  const body = { model: "pirten/gpt-6.3-astra", prompt_cache_key: "orig", input: history(92) }
  const snapshot = structuredClone(body)
  const result = onProvider(body, renamed)
  assert.equal(result.max_output_tokens, 65535)
  assert.equal(result.prompt_cache_key, "orig")
  assert.equal(result.input, body.input)
  assert.deepEqual(body, snapshot)

  // Even when the provider list no longer names the provider, a pirten/ model stays protected.
  const unlisted = { ...renamed, options: { ...renamed.options, providers: [] } }
  const protectedBody = onProvider(body, unlisted)
  assert.equal(protectedBody.max_output_tokens, 65535)
  assert.equal(protectedBody.input, body.input)

  // Other providers and non-pirten models still use the regular turn-guard folding path.
  const turnCap = {
    provider: { id: "turn-cap" },
    protocol: "responses",
    options: { providers: ["turn-cap"], maxTurns: 20, keepRecentTurns: 10, logCompactions: false },
  }
  const folded = onProvider({ model: "gpt-other", input: history(25) }, turnCap)
  assert.ok(folded && folded.input.length < history(25).length)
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

test("Pirten emits read-only handoff threshold logs without mutating requests or logging text", () => {
  const logged = []
  const origLog = console.log
  console.log = (...args) => logged.push(args.join(" "))
  try {
    const logCtx = {
      provider: { id: "pirten" },
      protocol: "responses",
      options: { providers: ["pirten"], pirtenGuardEnabled: true, pirtenOutputLimitEnabled: false, logCompactions: true },
    }
    // Below 78 turns and below 180K tokens -> no warning
    assert.equal(onProvider({ input: history(40) }, logCtx), undefined)
    assert.equal(logged.length, 0)

    // At 78 turns -> official handoff point reminder, zero mutation
    const body78 = {
      prompt_cache_key: "pirten-stay-same",
      client_metadata: { session_id: "pirten-stay-same" },
      input: [...history(78), { role: "user", content: "PRIVATE_SENTINEL_PHRASE_DO_NOT_LOG" }],
    }
    const snap78 = structuredClone(body78)
    assert.equal(onProvider(body78, logCtx), undefined)
    assert.deepEqual(body78, snap78)
    assert.equal(logged.length, 1)
    assert.match(logged[0], /\[magpie-turn-guard\] pirten handoff point: 78 turns/)
    assert.ok(!logged[0].includes("PRIVATE_SENTINEL_PHRASE_DO_NOT_LOG"))

    // At 92 turns -> CRITICAL warning, still zero mutation
    assert.equal(onProvider({ input: history(92) }, logCtx), undefined)
    assert.equal(logged.length, 2)
    assert.match(logged[1], /\[magpie-turn-guard\] pirten CRITICAL: 92 turns/)

    // Reasoning encrypted_content should not false-trigger 180K token warning
    const encryptedBody = {
      input: [
        { role: "user", content: "hi" },
        { type: "reasoning", encrypted_content: "A".repeat(700000) },
        { role: "assistant", content: "ok" },
      ],
    }
    assert.equal(onProvider(encryptedBody, logCtx), undefined)
    assert.equal(logged.length, 2)

    // Genuine >=180K token text -> triggers handoff warning
    const hugeTextBody = {
      input: [
        { role: "user", content: "x".repeat(800000) },
        { role: "assistant", content: "ok" },
      ],
    }
    assert.equal(onProvider(hugeTextBody, logCtx), undefined)
    assert.equal(logged.length, 3)
    assert.match(logged[2], /\[magpie-turn-guard\] pirten handoff point:/)
  } finally {
    console.log = origLog
  }
})

test('managed risk signals survive disabled diagnostics, preserve replies and omit error text', t => {
  const logs = []
  t.mock.method(console, 'log', line => logs.push(line))
  const context = { ...ctx, options: { ...ctx.options, pirtenAutoEnabled: true }, state: {} }
  onProvider({ model: 'pirten/mock', input: [] }, context)
  const event = { type: 'response.failed', response: { error: { code: 'content_policy_violation', message: 'private detail' } } }
  const before = structuredClone(event)
  assert.equal(onEvent(event, context), undefined)
  assert.equal(onResponse({ status: 'failed', error: event.response.error }, context), undefined)
  assert.deepEqual(event, before)
  assert.deepEqual(logs, ['[magpie-turn-guard] PIRTEN_RISK policy'])
  context.state = {}
  context.status = 401
  onProvider({ model: 'pirten/mock', input: [{ type: 'compaction' }] }, context)
  onResponse({}, context)
  assert.equal(logs[1], '[magpie-turn-guard] PIRTEN_RISK access')
  context.status = 200
  context.state = {}
  onProvider({ model: 'pirten/mock', input: [] }, context)
  onResponse({ error: { code: 'account_suspended' } }, context)
  assert.equal(logs.pop(), '[magpie-turn-guard] PIRTEN_RISK access')
  context.status = 403
  context.state = {}
  context.provider = { id: 'other' }
  onProvider({ model: 'other/mock' }, context)
  onResponse({}, context)
  assert.equal(logs.length, 2)
})

test("structured errors produce one safe hint and never replay or rewrite output", t => {
  const logs = []
  t.mock.method(console, "log", message => logs.push(message))
  const context = { ...ctx, state: {}, options: { ...ctx.options, logCompactions: true } }
  onProvider({ input: history(70) }, context)
  const error = { code: "invalid_vault_reference", message: "private" }
  assert.equal(onEvent({ type: "response.output_text.delta", delta: error.message }, context), undefined)
  assert.equal(onEvent({ type: "response.failed", response: { error } }, context), undefined)
  context.status = 400
  assert.equal(onResponse({ error }, context), undefined)
  assert.equal(logs.length, 1)
  assert.match(logs[0], /历史引用失效/)
  assert.doesNotMatch(logs[0], /private/)
  onProvider({ input: history(2) }, context)
  onResponse({ error: { code: "context_length_exceeded" } }, context)
  assert.match(logs[1], /HANDOFF/)
})
