import test from "node:test"
import assert from "node:assert/strict"
import { onProvider } from "./turn-guard.middleware.js"

const options = { providers: ["pirten", "other"], callProviders: ["pirten", "other"], logCompactions: false }
const ctx = { provider: { id: "pirten" }, protocol: "responses", options }
const sample = "synthetic-only-".repeat(3)
const body = {
  instructions: "OPENAI_API_KEY=sk-" + sample,
  input: [
    { role: "user", content: [{ type: "input_text", text: "Authorization: Bearer " + sample }] },
    { type: "function_call", call_id: "pair", arguments: JSON.stringify({ password: sample, path: "test" }) },
    { type: "function_call_output", call_id: "pair", output: "postgres://user:" + sample + "@localhost/db" },
    { role: "assistant", content: "-----BEGIN RSA PRIVATE KEY-----\n" + sample + "\n-----END RSA PRIVATE KEY-----" },
  ],
}

test("Structured tool output and mixed case key text are masked using local fixtures", () => {
  const output = JSON.stringify({ AWS_SECRET_ACCESS_KEY: sample, accessToken: sample, note: "sk-" + sample.toUpperCase(), count: 42 })
  const result = onProvider({ input: [{ type: "function_call_output", output }] }, ctx)
  const data = JSON.parse(result.input[0].output)
  assert.equal(data.count, 42)
  assert.equal(data.note, "[REDACTED_API_KEY]")
  assert.ok(!result.input[0].output.includes(sample))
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
  for (const config of [{ ...ctx, provider: { id: "other" } }, { ...ctx, options: { ...options, pirtenRedactionEnabled: false } }]) {
    assert.deepEqual(onProvider(body, config).input, body.input)
  }
  assert.equal(onProvider({ input: [{ type: "compaction" }, ...body.input] }, ctx), undefined)
  const opaque = { type: "reasoning", encrypted_content: "Bearer " + sample }
  assert.deepEqual(onProvider({ input: [opaque] }, ctx).input, [opaque])
})

test("Pirten chat and short requests without folding are sanitized; logs omit values", () => {
  const logs = []
  const previous = console.log
  try {
    console.log = line => logs.push(line)
    const config = { ...ctx, options: { ...options, logCompactions: true, callProviders: [] } }
    const messages = [{ role: "tool", content: "TOKEN=" + sample }]
    assert.equal(onProvider({ messages }, { ...config, protocol: "chat" }).messages[0].content, "TOKEN=[REDACTED_TOKEN]")
    assert.equal(onProvider({ input: "plain text" }, config), undefined)
    assert.equal(logs.length, 1)
    assert.ok(!logs.join("").includes(sample))
  } finally {
    console.log = previous
  }
})
