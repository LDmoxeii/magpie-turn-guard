import test from "node:test";
import { onRequest, submittedHistory } from './pirten-history.hooks.js';
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { handle, lastInputTokens, stageFor, stateFile, thresholds, transcriptTurns } from "./pirten-budget-hook.mjs";

function workspace(t) {
  const dir = mkdtempSync(join(tmpdir(), "pirten-budget-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function transcript(dir, tokens, extraLines = []) {
  const file = join(dir, "rollout-test.jsonl");
  const lines = [
    JSON.stringify({ timestamp: "2026-12-30T00:00:00Z", type: "session_meta", payload: {} }),
    ...extraLines,
    JSON.stringify({ timestamp: "2026-12-30T00:00:02Z", type: "event_msg",
      payload: { type: "token_count", info: { last_token_usage: { input_tokens: tokens } } } }),
  ];
  writeFileSync(file, `${lines.join("\n")}\n`);
  return file;
}

function envFor(dir, overrides = {}) {
  return { PIRTEN_BUDGET_STATE_DIR: join(dir, "state"), ...overrides };
}

test('interactive mode scopes the real budget hook to the current Pirten turn, never exec or GM', t => {
  const dir = workspace(t);
  const script = fileURLToPath(new URL('./pirten-budget-hook.mjs', import.meta.url));
  function invoke(source, model, tokens, event = 'PreToolUse', provider = 'codey_router') {
    const file = transcript(dir, tokens);
    const rows = readFileSync(file, 'utf8').split('\n');
    rows[0] = JSON.stringify({ type: 'session_meta', payload: { id: 'demo', source, model_provider: provider } });
    rows.splice(1, 0, JSON.stringify({ type: 'turn_context', payload: { turn_id: 'turn', model: 'route-test/pirten/m' } }));
    writeFileSync(file, rows.join('\n'));
    const input = { session_id: 'demo', turn_id: 'turn', hook_event_name: event, transcript_path: file, model };
    const child = spawnSync(process.execPath, [script, '--interactive'], {
      input: JSON.stringify(input), encoding: 'utf8', env: { ...process.env, ...envFor(dir) },
    });
    assert.equal(child.status, 0);
    assert.equal(child.stderr, '');
    return child.stdout && JSON.parse(child.stdout);
  }
  assert.equal(invoke('vscode', 'route-test/other/m', 243000), '');
  assert.equal(invoke('exec', 'pirten/m', 243000), '');
  assert.equal(invoke('appServer', 'route-test/pirten/m', 185000).hookSpecificOutput.hookEventName, 'PreToolUse');
  assert.equal(invoke('vscode', 'pirten/m', 220000).hookSpecificOutput.permissionDecision, 'deny');
  assert.equal(invoke('vscode', undefined, 243000, 'Stop').decision, 'block');
  assert.equal(invoke('cli', 'm', 180000, 'PreCompact', 'pirten').continue, false);
});

test("lastInputTokens reads the latest token_count and falls back to token_usage_record", (t) => {
  const dir = workspace(t);
  const file = transcript(dir, 152606);
  assert.equal(lastInputTokens(file), 152606);

  const usageOnly = join(dir, "usage-only.jsonl");
  writeFileSync(usageOnly, `${JSON.stringify({ type: "token_usage_record", payload: { usage: { input_tokens: 98765 } } })}\n`);
  assert.equal(lastInputTokens(usageOnly), 98765);
  assert.equal(lastInputTokens(join(dir, "missing.jsonl")), null);
});

test("thresholds can be overridden and stay ordered", () => {
  assert.deepEqual(thresholds({}), { prepare: 160000, warn: 185000, force: 220000, repeat: 15000,
    prepareTurns: 70, warnTurns: 75, forceTurns: 92, repeatTurns: 10 });
  assert.deepEqual(thresholds({ PIRTEN_BUDGET_WARN_TOKENS: "100000", PIRTEN_BUDGET_FORCE_TOKENS: "120000" }),
    { prepare: 100000, warn: 100000, force: 120000, repeat: 15000, prepareTurns: 70, warnTurns: 75, forceTurns: 92, repeatTurns: 10 });
  assert.equal(stageFor(110000, { PIRTEN_BUDGET_WARN_TOKENS: "100000", PIRTEN_BUDGET_FORCE_TOKENS: "120000" }), "warn");
  assert.equal(stageFor(99000, { PIRTEN_BUDGET_WARN_TOKENS: "100000" }), "normal");
  assert.equal(stageFor(185000, {}), "warn");
  assert.equal(stageFor(220000, {}), "force");
});

test("turn count from token_count events warns before the 100-turn cap even when tokens are low", (t) => {
  const dir = workspace(t);
  const env = envFor(dir);
  const file = join(dir, "turns.jsonl");
  const write = (count, tokens) => {
    const lines = [JSON.stringify({ type: "session_meta", payload: {} })];
    for (let index = 0; index < count; index += 1) {
      lines.push(JSON.stringify({ type: "event_msg",
        payload: { type: "token_count", info: { last_token_usage: { input_tokens: tokens } } } }));
    }
    writeFileSync(file, `${lines.join("\n")}\n`);
  };

  write(79, 120000);
  assert.equal(transcriptTurns(file), 79);
  assert.equal(stageFor(120000, {}, 69), 'normal');
  assert.equal(stageFor(120000, {}, 70), 'prepare');
  assert.equal(stageFor(120000, {}, 75), 'warn');
  assert.equal(stageFor(120000, {}, 79), 'warn');

  write(80, 120000);
  assert.equal(stageFor(120000, {}, 80), "warn");
  const warned = handle({ session_id: "s-turns", hook_event_name: "PreToolUse", transcript_path: file, tool_input: { command: "ls" } }, env);
  assert.match(warned.hookSpecificOutput.additionalContext, /80 轮/);
  assert.match(warned.hookSpecificOutput.additionalContext, /120000/);
  assert.equal(handle({ session_id: "s-turns", hook_event_name: "PreToolUse", transcript_path: file, tool_input: { command: "ls" } }, env), undefined);

  write(92, 120000);
  assert.equal(transcriptTurns(file), 92);
  assert.equal(stageFor(120000, {}, 92), "force");
  const denied = handle({ session_id: "s-turns", hook_event_name: "PreToolUse", transcript_path: file, tool_input: { command: "dotnet test" } }, env);
  assert.equal(denied.hookSpecificOutput.permissionDecision, "deny");
  assert.match(denied.hookSpecificOutput.permissionDecisionReason, /92 轮/);
  const allowed = handle({ session_id: "s-turns", hook_event_name: "PreToolUse", transcript_path: file,
    tool_input: { command: "apply_patch HANDOFF.md" } }, env);
  assert.equal(allowed, undefined);
});

test("normal sessions get no hook output but record their tokens", (t) => {
  const dir = workspace(t);
  const env = envFor(dir);
  const file = transcript(dir, 42000);
  const output = handle({ session_id: "s-normal", hook_event_name: "PreToolUse", transcript_path: file, tool_input: { command: "git status" } }, env);
  assert.equal(output, undefined);
  const state = JSON.parse(readFileSync(stateFile("s-normal", env), "utf8"));
  assert.equal(state.tokens, 42000);
  assert.equal(state.stage, "normal");
});

test("warn stage injects additionalContext once and repeats after the step", (t) => {
  const dir = workspace(t);
  const env = envFor(dir);
  let file = transcript(dir, 186000);
  const first = handle({ session_id: "s-warn", hook_event_name: "PreToolUse", transcript_path: file, tool_input: { command: "ls" } }, env);
  assert.equal(first.hookSpecificOutput.hookEventName, "PreToolUse");
  assert.match(first.hookSpecificOutput.additionalContext, /186000/);
  assert.match(first.hookSpecificOutput.additionalContext, /HANDOFF\.md/);
  assert.equal(handle({ session_id: "s-warn", hook_event_name: "PreToolUse", transcript_path: file, tool_input: { command: "ls" } }, env), undefined);

  file = transcript(dir, 205000);
  const later = handle({ session_id: "s-warn", hook_event_name: "PreToolUse", transcript_path: file, tool_input: { command: "ls" } }, env);
  assert.match(later.hookSpecificOutput.additionalContext, /205000/);
});

test("force stage denies ordinary tools but lets HANDOFF.md work through", (t) => {
  const dir = workspace(t);
  const env = envFor(dir);
  const file = transcript(dir, 225000);
  const denied = handle({ session_id: "s-force", hook_event_name: "PreToolUse", transcript_path: file, tool_input: { command: "dotnet test" } }, env);
  assert.equal(denied.hookSpecificOutput.permissionDecision, "deny");
  assert.match(denied.hookSpecificOutput.permissionDecisionReason, /225000/);
  for (const command of ['cat HANDOFF.md', '*** Update File: HANDOFF.md\n*** Delete File: work.txt']) {
    const blocked = handle({session_id:'s-force', hook_event_name:'PreToolUse', transcript_path:file, tool_input:{command}}, env);
    assert.equal(blocked.hookSpecificOutput.permissionDecision, 'deny');
  }
  assert.match(denied.hookSpecificOutput.permissionDecisionReason, /HANDOFF\.md/);

  const allowed = handle({ session_id: "s-force", hook_event_name: "PreToolUse", transcript_path: file,
    tool_input: { command: "const patch = \"*** Begin Patch\\n*** Update File: ../payment-reference-evolution/HANDOFF.md\\n...\"; await tools.apply_patch(patch)" } }, env);
  assert.equal(allowed, undefined);
});

test("Stop allows bounded delivery at warning; only force requires a terminal message", (t) => {
  const dir = workspace(t);
  const env = envFor(dir);
  const file = transcript(dir, 190000);
  assert.equal(handle({ session_id: 's-stop', hook_event_name: 'Stop', transcript_path: file,
    last_assistant_message: '都做完了，没有更多工作。' }, env), undefined);
  transcript(dir, 220000);
  const blocked = handle({ session_id: "s-stop", hook_event_name: "Stop", transcript_path: file, stop_hook_active: false,
    last_assistant_message: "都做完了，没有更多工作。" }, env);
  assert.equal(blocked.decision, "block");
  assert.match(blocked.reason, /HANDOFF\.md/);

  const accepted = handle({ session_id: "s-stop", hook_event_name: "Stop", transcript_path: file, stop_hook_active: false,
    last_assistant_message: "已写好 HANDOFF.md。下一场开场白：继续第 26 版。请新开会话阅读 HANDOFF.md 继续执行。" }, env);
  assert.equal(accepted, undefined);

  const alreadyBlocked = handle({ session_id: "s-stop", hook_event_name: "Stop", transcript_path: file, stop_hook_active: true,
    last_assistant_message: "都做完了。" }, env);
  assert.equal(alreadyBlocked, undefined);
});

test('managed Stop observes submitted input, not tool, HTTP or usage totals, and never prompts to pad', async t => {
  const dir = workspace(t);
  const old = process.env.MAGPIE_CONFIG_DIR;
  process.env.MAGPIE_CONFIG_DIR = dir;
  t.after(() => { if (old === undefined) delete process.env.MAGPIE_CONFIG_DIR; else process.env.MAGPIE_CONFIG_DIR = old; });
  const session = '12345678-1234-1234-1234-123456789abc';
  const env = envFor(dir, { MAGPIE_CONFIG_DIR: dir, PIRTEN_WORKER_MODEL: 'pirten/demo', PIRTEN_WORKER_MINIMUM: '15' });
  const stop = { session_id: session, hook_event_name: 'Stop', transcript_path: transcript(dir, 85000),
    last_assistant_message: '持续任务：COMPLETED' };
  assert.equal(handle(stop, env).continue, false);
  const body = { model: 'pirten/demo', input: [{ role: 'user', content: 'private_context' }, { role: 'user', content: 'private_task' }] };
  const ctx = { session, protocol: 'responses', origin: 'local' };
  for (let n = 0; n < 14; n++) {
    body.input.push({type:'reasoning'}, {role:'assistant'}, {type:'function_call',call_id:`a${n}`},
      {type:'custom_tool_call',call_id:`b${n}`}, {type:'custom_tool_call_output',call_id:`b${n}`},
      {type:'function_call_output',call_id:`a${n}`});
  }
  const before = structuredClone(body);
  await onRequest(body, ctx);
  await onRequest(body, ctx); // a retry is not another assistant turn
  assert.deepEqual(body, before);
  assert.deepEqual(submittedHistory(body), { assistant_turns: 14, user_messages: 2, tool_calls: 28 });
  const result = handle(stop, env);
  assert.match(result.stopReason, /14/);
  assert.equal(result.decision, undefined);
  assert.equal(handle({...stop, stop_hook_active:true}, env).continue, false);
  assert.equal(handle({...stop, last_assistant_message:'持续任务：HANDOFF｜见 HANDOFF.md'}, env), undefined);
  assert.doesNotMatch(readFileSync(join(dir,'turn-guard-input',session+'.json'),'utf8'), /private/);
  body.input.push({role:'assistant',content:'answer'}, {role:'user',content:'follow up'});
  await onRequest(body, ctx);
  assert.equal(handle(stop, env), undefined);
  assert.equal(handle(stop, {...env, PIRTEN_WORKER_MODEL:'pirten/other'}).continue, false);
  for (const item of [{type:'compaction'}, {type:'function_call',call_id:'pending'}, {type:'custom_tool_call_output',call_id:'wrong'}]) {
    await onRequest({...body,input:[...body.input,item]}, ctx);
    assert.equal(handle(stop, env).continue, false);
  }
});

test('desktop takeover of an exec worker is protected only once', t => {
  const dir = workspace(t);
  const file = transcript(dir, 205471);
  const lines = readFileSync(file,'utf8').split('\n');
  lines[0] = JSON.stringify({type:'session_meta',payload:{source:'exec',id:'desktop',model_provider:'magpie'}});
  for (const turn_id of ['first','review']) lines.push(JSON.stringify({type:'event_msg',payload:{type:'task_started',turn_id}}));
  writeFileSync(file,lines.join('\n'));
  const script = fileURLToPath(new URL('./pirten-budget-hook.mjs', import.meta.url));
  const input = JSON.stringify({session_id:'desktop',turn_id:'review',transcript_path:file,model:'pirten/demo',hook_event_name:'PreToolUse'});
  function invoke(marker) {
    const r = spawnSync(process.execPath,[script,'--interactive'],{input,encoding:'utf8',env:{...process.env,...envFor(dir),PIRTEN_EXEC_BUDGET:marker}});
    assert.equal(r.status,0,r.stderr);
    return r.stdout;
  }
  assert.equal(invoke('1'), '');
  assert.match(invoke(''),/205471/);
});

test("PreCompact refuses automatic compaction", (t) => {
  const dir = workspace(t);
  const env = envFor(dir);
  const file = transcript(dir, 160000);
  const output = handle({ session_id: "s-compact", hook_event_name: "PreCompact", transcript_path: file }, env);
  assert.equal(output.continue, false);
});