import test from "node:test"
import assert from "node:assert/strict"
import { onProvider, onRequest } from "./turn-guard.middleware.js"

test("Pirten preflight rejects restricted tool outputs without altering or disclosing them", () => {
  for (const output of ["Copyright 2025 Example. All rights reserved.\nfunction example() {}", "SPDX-License-Identifier: AGPL-3.0-only", "版权所有 未经授权不得转载", "// Proprietary and confidential"]) {
    const request = { model: "pirten/model", input: [{ type: "custom_tool_call_output", output }] }
    const original = structuredClone(request)
    const context = { options: { providers: ["pirten"] }, reject: (status, message) => ({ status, message }) }
    const rejection = onRequest(request, context)
    assert.equal(rejection.status, 403)
    assert.ok(!rejection.message.includes(output))
    assert.deepEqual(request, original)
    for (const model of ["openminds/model", "omniai/model", "model"]) {
      assert.equal(onRequest({ ...request, model }, context), undefined)
    }
    for (const overrides of [{ enabled: false }, { pirtenGuardEnabled: false }, { providers: [] }]) {
      assert.equal(onRequest(request, { ...context, options: { ...context.options, ...overrides } }), undefined)
    }
  }
})

test("Pirten preflight preserves ordinary text, license discussion and opaque data", () => {
  const context = { options: { providers: ["pirten"] }, reject: () => assert.fail() }
  const input = [{ role: "user", content: "比较 GPL 和 MIT；Copyright 2025 Example" },
    { type: "reasoning", encrypted_content: "Copyright 2025 Example. All rights reserved." }]
  onRequest({ model: "pirten/model", input }, context)
})

const options = { providers: ["pirten", "other"], logCompactions: false }
const ctx = { provider: { id: "pirten" }, protocol: "responses", options }
test("Pirten distinguishes a historical footer from restricted history without leaking text", () => {
  const logs = []
  const original = console.log
  const context = { options, reject: (status, message) => ({ status, message }) }
  const input = [{ type: "custom_tool_call_output", output: "Copyright 2025 PrivateExample. All rights reserved." },
    { role: "user", content: "有更新到公网吗" }]
  try {
    console.log = message => logs.push(message)
    assert.equal(onRequest({ model: "pirten/model", input }, context), undefined)
    context.options = { ...options, logCompactions: true }
    assert.equal(onRequest({ model: "pirten/model", input }, context), undefined)
    assert.equal(logs.length, 1)
    assert.match(logs[0], /历史工具输出.*第 1 项/)
    assert.doesNotMatch(logs[0], /PrivateExample/)
    input[0].output = [input[0].output, "SPDX-License-Identifier: GPL-3.0-only"]
    const result = onRequest({ model: "pirten/model", input }, context)
    assert.equal(result.status, 403)
    assert.match(result.message, /历史工具输出.*受限许可.*安全恢复/)
    assert.doesNotMatch(result.message, /PrivateExample/)
  } finally {
    console.log = original
  }
})

const sample = "synthetic-only-".repeat(3)

test("Pirten omits complete credential headers from code, curl and history", () => {
  const lines = [
    "Authorization:",
    "authorization: Bearer ",
    "curl -H 'Authorization: Bearer [REDACTED_TOKEN]' -H 'Accept: text/plain' /ok",
    'headers = {"Authorization": "Bearer <token>", "Accept": "text/plain"}',
    "headers = {'X-API-Key': '', 'Accept': 'text/plain'}",
    'headers.Authorization = "Basic ' + sample + '"',
    'headers["Authorization"] = "Bearer " + token',
    'headers.set("Authorization", "Bearer ' + sample + '")',
    'curl -H "Authorization: " -H "Accept: text/plain" /ok',
    'Proxy-Authorization: Basic ***',
    'Authorization: Bearer $TOKEN',
    'Authorization: Token ' + sample,
    'X-Auth-Token: ' + sample,
    'Bearer ' + sample,
  ]
  const input = [{ role: "user", content: [{ type: "input_text", text: lines.join("\n") }] }]
  const result = onProvider({ input, instructions: "Authorization: Bearer " + sample }, ctx)
  const text = result.input[0].content[0].text
  assert.doesNotMatch(text + result.instructions, /authorization|bearer|basic|x-api-key|x-auth-token|synthetic-only/i)
  assert.equal(text.split("\n").length, lines.length)
  assert.ok(text.includes("-H 'Accept: text/plain' /ok"))
  assert.ok(text.includes('-H "Accept: text/plain" /ok'))
  assert.equal(text.match(/text\/plain/g).length, 4)
  assert.equal(input[0].content[0].text, lines.join("\n"))
})

test("Pirten drops empty and masked header fields in nested tool data while preserving JSON", () => {
  const headers = { Authorization: "", "X-Api-Key": null, "proxy-authorization": "Basic ***", Accept: "text/plain" }
  const json = JSON.stringify({ headers, path: "/ok" })
  const input = [
    { type: "function_call", call_id: "a", arguments: json },
    { type: "function_call_output", call_id: "a", output: { headers } },
    { role: "user", content: [{ type: "input_text", text: json }] },
  ]
  const result = onProvider({ input, headers }, ctx)
  const expected = { headers: { Accept: "text/plain" }, path: "/ok" }
  assert.deepEqual(JSON.parse(result.input[0].arguments), expected)
  assert.deepEqual(result.input[1].output.headers, expected.headers)
  assert.deepEqual(JSON.parse(result.input[2].content[0].text), expected)
  assert.equal(result.headers, headers)
  assert.equal(headers.Authorization, "")
})

const body = {
  instructions: "OPENAI_API_KEY=sk-" + sample,
  input: [
    { role: "user", content: [{ type: "input_text", text: "Authorization: Bearer " + sample }] },
    { type: "function_call", call_id: "pair", arguments: JSON.stringify({ password: sample, path: "test" }) },
    { type: "function_call_output", call_id: "pair", output: "postgres://user:" + sample + "@localhost/db" },
    { role: "assistant", content: "-----BEGIN RSA PRIVATE KEY-----\n" + sample + "\n-----END RSA PRIVATE KEY-----" },
  ],
}

test("Pirten handles header pairs and name/value lists without dropping other entries", () => {
  const headers = [
    ["Authorization", "Bearer "],
    { name: "X-API-Key", value: sample },
    { key: "Authorization", value: "" },
    ["Accept", "text/plain"],
  ]
  const output = JSON.stringify({ headers })
  const result = onProvider({ input: [{ type: "function_call_output", output }] }, ctx)
  assert.deepEqual(JSON.parse(result.input[0].output), { headers: [["Accept", "text/plain"]] })
})

test("Structured tool output and mixed case key text are masked using local fixtures", () => {
  const output = JSON.stringify({ AWS_SECRET_ACCESS_KEY: sample, accessToken: sample, note: "sk-" + sample.toUpperCase(), count: 42 })
  const result = onProvider({ input: [{ type: "function_call_output", output }] }, ctx)
  const data = JSON.parse(result.input[0].output)
  assert.equal(data.count, 42)
  assert.equal(data.note, "[REDACTED_API_KEY]")
  assert.ok(!result.input[0].output.includes(sample))
})

test("Pirten strips copied pirten_ref text while preserving reasoning encrypted_content", () => {
  const activeRef = "pirten_ref:v1:ActiveReasoningRef_123456=="
  const copiedRef = "pirten_ref:v1:CopiedFromOldLog_abcdef=="
  const input = [
    { type: "reasoning", id: "rs_1", encrypted_content: activeRef },
    { type: "function_call_output", call_id: "c1", output: `old log line ${copiedRef} ok` },
    { role: "assistant", content: [{ type: "output_text", text: `quoted ${copiedRef}` }] },
  ]
  const result = onProvider({ input, prompt_cache_key: "keep-id" }, {
    ...ctx, options: { ...options, pirtenOutputLimitEnabled: false },
  })
  assert.equal(result.prompt_cache_key, "keep-id")
  assert.equal(result.input[0].encrypted_content, activeRef)
  assert.equal(result.input[1].output, "old log line [REDACTED_PIRTEN_REF] ok")
  assert.equal(result.input[2].content[0].text, "quoted [REDACTED_PIRTEN_REF]")
})

test("Pirten redaction preserves Magpie native markers and 64-bit JSON integers", () => {
  const keyMarker = "{{OPENAI_KEY_a2b3c4d5}}"
  const dbMarker = "{{DB_PASS_m2n3p4q5}}"
  const jsonOutput = `{"snowflake":9007199254740993,"amount":12.50,"Authorization":"Bearer ${keyMarker}","password":"${dbMarker}","Accept":"text/plain"}`
  const textLines = [
    `curl -H 'Authorization: Bearer ${keyMarker}' -H 'Accept: text/plain' /ok`,
    `Authorization: Bearer ${keyMarker}`,
    `Bearer ${keyMarker}`,
    `OPENAI_API_KEY=${keyMarker}`,
    `postgres://app:${dbMarker}@localhost/db`,
  ].join("\n")
  const result = onProvider({
    input: [
      { type: "function_call_output", call_id: "c1", output: jsonOutput },
      { role: "user", content: [{ type: "input_text", text: textLines }] },
    ],
  }, { ...ctx, options: { ...options, pirtenOutputLimitEnabled: false } })

  const outJson = result.input[0].output
  assert.ok(outJson.includes('"snowflake":9007199254740993'))
  assert.ok(outJson.includes('"amount":12.50'))
  assert.ok(!/Authorization/i.test(outJson))
  assert.ok(outJson.includes(keyMarker))
  assert.ok(outJson.includes(`"password":"${dbMarker}"`))

  const outText = result.input[1].content[0].text
  assert.ok(!/Authorization|Bearer/i.test(outText))
  assert.equal(outText.match(/\{\{OPENAI_KEY_a2b3c4d5\}\}/g).length, 4)
  assert.ok(outText.includes(`postgres://app:${dbMarker}@localhost/db`))
})

test("Pirten masks history and tool data without mutating the source", () => {
  const original = structuredClone(body)
  const result = onProvider(body, ctx)
  assert.ok(!JSON.stringify(result).includes(sample))
  assert.deepEqual(body, original)
  assert.equal(result.max_output_tokens, 65535)
  assert.equal(result.input[1].call_id, result.input[2].call_id)
  assert.deepEqual(JSON.parse(result.input[1].arguments), { password: "[REDACTED_PASSWORD]", path: "test" })
  assert.match(result.input[2].output, /@localhost\/db/)
})

test("Pirten opt-out, disabled plugin, other providers and vault references", () => {
  assert.equal(onProvider(body, { ...ctx, options: { ...options, enabled: false } }), undefined)
  assert.equal(onProvider(body, { ...ctx, options: { ...options, pirtenGuardEnabled: false } }), undefined)
  assert.equal(onProvider(body, { ...ctx, provider: { id: "other" } }), undefined)
  const noRedact = onProvider(body, { ...ctx, options: { ...options, pirtenRedactionEnabled: false } })
  assert.deepEqual(noRedact.input, body.input)
  assert.equal(noRedact.max_output_tokens, 65535)
  assert.equal(
    onProvider(body, { ...ctx, options: { ...options, pirtenRedactionEnabled: false, pirtenOutputLimitEnabled: false } }),
    undefined,
  )
  assert.equal(onProvider({ input: [{ type: "compaction" }, ...body.input] }, ctx), undefined)
  const opaque = { type: "reasoning", encrypted_content: "Bearer " + sample }
  assert.deepEqual(onProvider({ input: [opaque] }, ctx).input, [opaque])
})

test("Pirten chat and short requests without folding are sanitized; logs omit values", () => {
  const logs = []
  const previous = console.log
  try {
    console.log = line => logs.push(line)
    const config = { ...ctx, options: { ...options, logCompactions: true, pirtenOutputLimitEnabled: false } }
    const messages = [{ role: "tool", content: "TOKEN=" + sample }]
    assert.equal(onProvider({ messages }, { ...config, protocol: "chat" }).messages[0].content, "TOKEN=[REDACTED_TOKEN]")
    assert.equal(onProvider({ input: "plain text" }, config), undefined)
    assert.equal(
      onProvider({ input: [{ type: "function_call_output", output: '{"token":"[REDACTED_TOKEN]"}' }] }, config),
      undefined,
    )
    assert.equal(logs.length, 1)
    assert.ok(!logs.join("").includes(sample))
  } finally {
    console.log = previous
  }
})


test("explicit aliases require selection and apply Pirten protection before folding", () => {
  const options = { providers: ["mirror"], pirtenAliases: [" MIRROR ", "*"], logCompactions: false }
  const ctx = { provider: { id: "mirror" }, options, reject: status => status, protocol: "responses" }
  const body = { model: "Mirror/demo", input: [{ role: "user", content: "SPDX-License-Identifier: AGPL-3.0-only" }] }
  assert.equal(onRequest(body, ctx), 403)
  const input = Array.from({ length: 110 }, () => [{ role: "user", content: "hi" }, { role: "assistant", content: "ok" }]).flat()
  const guarded = onProvider({ input }, ctx)
  assert.equal(guarded.max_output_tokens, 65535)
  assert.equal(guarded.input.length, input.length)
  assert.equal(onRequest({ ...body, model: "mirror2/demo" }, ctx), undefined)
  for (const change of [{ providers: ["pirten"] }, { pirtenGuardEnabled: false }, { mode: "paused" }]) {
    const disabled = { ...ctx, options: { ...options, ...change } }
    assert.equal(onRequest(body, disabled), undefined)
    assert.equal(onProvider(body, disabled), undefined)
  }
  assert.equal(onRequest(body, { ...ctx, options: { ...options, pirtenAliases: [] } }), undefined)
  assert.equal(onProvider(body, { ...ctx, path: "/responses/compact" }), undefined)
})
