#!/usr/bin/env node
// Shared budget policy for automatic exec and opt-in interactive Pirten sessions.
// Reads the session transcript (rollout jsonl) for the
// latest model input token count and talks to the model through hookSpecificOutput.additionalContext.
import { closeSync, mkdirSync, openSync, readFileSync, readSync, renameSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const LIMIT_TOKENS = 250_000;
export const LIMIT_TURNS = 100;
const DEFAULTS = Object.freeze({
  warn: 185_000, force: 220_000, repeat: 15_000,
  warnTurns: 80, forceTurns: 92, repeatTurns: 10,
});
const MAX_TAIL_BYTES = 8 * 1024 * 1024;

function positiveInt(raw, fallback) {
  const value = Number(raw);
  return Number.isSafeInteger(value) && value > 0 ? value : fallback;
}

export function thresholds(env = process.env) {
  const warn = positiveInt(env.PIRTEN_BUDGET_WARN_TOKENS, DEFAULTS.warn);
  const force = Math.max(positiveInt(env.PIRTEN_BUDGET_FORCE_TOKENS, DEFAULTS.force), warn + 1);
  const repeat = positiveInt(env.PIRTEN_BUDGET_REPEAT_TOKENS, DEFAULTS.repeat);
  const warnTurns = positiveInt(env.PIRTEN_BUDGET_WARN_TURNS, DEFAULTS.warnTurns);
  const forceTurns = Math.max(positiveInt(env.PIRTEN_BUDGET_FORCE_TURNS, DEFAULTS.forceTurns), warnTurns + 1);
  const repeatTurns = positiveInt(env.PIRTEN_BUDGET_REPEAT_TURNS, DEFAULTS.repeatTurns);
  return { warn, force, repeat, warnTurns, forceTurns, repeatTurns };
}

// Latest model input size for the session: token_usage_record (written as the response lands) or
// event_msg/token_count. Both carry the real provider-reported input token count.
export function lastInputTokens(transcriptPath) {
  if (!transcriptPath) return null;
  let size;
  try {
    size = statSync(transcriptPath).size;
  } catch {
    return null;
  }
  const length = Math.min(size, MAX_TAIL_BYTES);
  const buffer = Buffer.alloc(length);
  const fd = openSync(transcriptPath, "r");
  try {
    readSync(fd, buffer, 0, length, size - length);
  } finally {
    closeSync(fd);
  }
  const lines = buffer.toString("utf8").split(/\r?\n/);
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const line = lines[index];
    if (!line.includes('"token_count"') && !line.includes('"token_usage_record"')) continue;
    let record;
    try {
      record = JSON.parse(line);
    } catch {
      continue;
    }
    const payload = record.payload || {};
    let tokens = null;
    if (record.type === "event_msg" && payload.type === "token_count") {
      tokens = payload.info?.last_token_usage?.input_tokens;
    } else if (record.type === "token_usage_record") {
      tokens = payload.usage?.input_tokens;
    }
    if (Number.isSafeInteger(tokens) && tokens >= 0) return tokens;
  }
  return null;
}

// Model responses so far. Pirten counts one 轮 per model response and rejects the 100th call,
// and the rollout writes exactly one event_msg/token_count per model response.
export function transcriptTurns(transcriptPath) {
  if (!transcriptPath) return null;
  let text;
  try {
    text = readFileSync(transcriptPath, "utf8");
  } catch {
    return null;
  }
  let turns = 0;
  for (const line of text.split(/\r?\n/)) {
    if (!line.includes('"token_count"')) continue;
    let record;
    try {
      record = JSON.parse(line);
    } catch {
      continue;
    }
    if (record.type === "event_msg" && record.payload?.type === "token_count") turns += 1;
  }
  return turns;
}

export function stageFor(tokens, env = process.env, turns = null) {
  const { warn, force, warnTurns, forceTurns } = thresholds(env);
  if (tokens >= force || (Number.isSafeInteger(turns) && turns >= forceTurns)) return "force";
  if (tokens >= warn || (Number.isSafeInteger(turns) && turns >= warnTurns)) return "warn";
  return "normal";
}

export function stateFile(sessionId, env = process.env) {
  const root = env.PIRTEN_BUDGET_STATE_DIR || join(env.LOCALAPPDATA || env.TEMP || tmpdir(), "Pirten", "codex-auto-budget");
  return join(root, `${encodeURIComponent(sessionId || "unknown")}.json`);
}

function readState(file) {
  try {
    const state = JSON.parse(readFileSync(file, "utf8"));
    return state && typeof state === "object" ? state : {};
  } catch {
    return {};
  }
}

function writeState(file, state) {
  mkdirSync(dirname(file), { recursive: true });
  const temporary = `${file}.${process.pid}.tmp`;
  writeFileSync(temporary, `${JSON.stringify(state)}\n`);
  renameSync(temporary, file);
}

function turnSuffix(turns) {
  return Number.isSafeInteger(turns) ? `；模型回复已 ${turns} 轮（Pirten ${LIMIT_TURNS} 轮上限）` : "";
}

export function warnMessage(tokens, turns = null) {
  return `【上下文预算预警】本会话模型输入已 ${tokens} tokens（Pirten 硬上限 ${LIMIT_TOKENS}，只剩约 ${Math.max(0, LIMIT_TOKENS - tokens)}）${turnSuffix(turns)}。`
    + "请开始收尾：完成当前这一步后不要再开新工作或读大文件；按 AGENTS.md 写好 HANDOFF.md 五节（§4 第一条指令前单独一行「下一场开场白：…」），"
    + "收尾消息也附上这一行并提示新开会话阅读 HANDOFF.md 继续执行，写完即停。";
}

export function forceMessage(tokens, turns = null) {
  return `【上下文预算硬限】本会话模型输入已 ${tokens} tokens，距 Pirten ${LIMIT_TOKENS} 上限只剩约 ${Math.max(0, LIMIT_TOKENS - tokens)} tokens${turnSuffix(turns)}。`
    + "现在不能再做普通工作：只能用 apply_patch 一次性更新 HANDOFF.md（五节齐全，「下一场开场白：…」行放在 §4 第一条指令前），"
    + "然后用一条简短的最终消息收尾并附上该行。";
}

export function isHandoffCall(input) {
  try {
    return JSON.stringify(input?.tool_input ?? "").includes("HANDOFF.md");
  } catch {
    return false;
  }
}

export function handoffMessage(message) {
  const text = String(message || "");
  return /\bHANDOFF\.md\b/i.test(text) || /^持续任务[：:]\s*(?:COMPLETED|BLOCKED|PAUSED)\b/m.test(text);
}

function shouldWarn(state, tokens, turns, thr) {
  if (!Number.isSafeInteger(state.warnedAt) || state.warnedAt > tokens) return true;
  if (tokens - state.warnedAt >= thr.repeat) return true;
  if (!Number.isSafeInteger(turns)) return false;
  if (!Number.isSafeInteger(state.warnedTurnsAt) || state.warnedTurnsAt > turns) return true;
  return turns - state.warnedTurnsAt >= thr.repeatTurns;
}

function markWarned(state, tokens, turns) {
  state.warnedAt = tokens;
  if (Number.isSafeInteger(turns)) state.warnedTurnsAt = turns;
}

// Returns the hook stdout JSON object for one hook event, or undefined when nothing should be said.
export function handle(input, env = process.env) {
  const tokens = lastInputTokens(input?.transcript_path);
  if (tokens == null) return undefined;
  const turns = transcriptTurns(input?.transcript_path);
  const thr = thresholds(env);
  const stage = stageFor(tokens, env, turns);
  const event = input?.hook_event_name;
  const file = input?.session_id ? stateFile(input.session_id, env) : null;
  const state = file ? readState(file) : {};
  let output;

  if (event === "PreToolUse") {
    if (stage === "force") {
      if (!isHandoffCall(input)) {
        output = {
          hookSpecificOutput: {
            hookEventName: "PreToolUse",
            permissionDecision: "deny",
            permissionDecisionReason: forceMessage(tokens, turns),
          },
        };
      }
    } else if (stage === "warn" && shouldWarn(state, tokens, turns, thr)) {
      markWarned(state, tokens, turns);
      output = { hookSpecificOutput: { hookEventName: "PreToolUse", additionalContext: warnMessage(tokens, turns) } };
    }
  } else if (event === "PostToolUse") {
    if (stage !== "normal" && shouldWarn(state, tokens, turns, thr)) {
      markWarned(state, tokens, turns);
      output = {
        hookSpecificOutput: {
          hookEventName: "PostToolUse",
          additionalContext: stage === "force" ? forceMessage(tokens, turns) : warnMessage(tokens, turns),
        },
      };
    }
  } else if (event === "Stop") {
    if (stage !== "normal" && !input.stop_hook_active && !handoffMessage(input.last_assistant_message)) {
      output = { decision: "block", reason: stage === "force" ? forceMessage(tokens, turns) : warnMessage(tokens, turns) };
    }
  } else if (event === "PreCompact") {
    output = {
      continue: false,
      stopReason: "上下文预算由 pirten-budget-hook 监控：不自动压缩，请按交接规则写 HANDOFF.md 后收尾。",
      systemMessage: "已阻止自动压缩；请写 HANDOFF.md 后收尾。",
    };
  }

  if (file) {
    state.tokens = tokens;
    if (Number.isSafeInteger(turns)) state.turns = turns;
    state.stage = stage;
    state.updatedAt = new Date().toISOString();
    writeState(file, state);
  }
  return output;
}

// Project hooks are additive: exec already has its own injection. Check the
// active model, not the first turn's model or a project-wide provider setting.
export function interactivePirten(input) {
  if (!input?.transcript_path || input.agent_id) return false;
  const text = readFileSync(input.transcript_path, 'utf8');
  const first = JSON.parse(text.split('\n', 1)[0]);
  const meta = first.payload;
  if (first.type !== 'session_meta' || !['vscode', 'appServer', 'cli'].includes(meta?.source) ||
      meta.id !== input.session_id) return false;
  let model = input.model;
  if (!model && input.turn_id) {
    for (const line of text.split('\n').reverse()) {
      if (!line.includes('"turn_context"')) continue;
      const record = JSON.parse(line);
      if (record.type === 'turn_context' && record.payload?.turn_id === input.turn_id) {
        model = record.payload.model;
        break;
      }
    }
  }
  if (typeof model !== 'string') return false;
  return /^(?:route-[A-Za-z0-9-]+\/)?pirten\/[A-Za-z0-9_.-]+$/.test(model) ||
    (meta.model_provider === 'pirten' && /^[A-Za-z0-9_.-]+$/.test(model));
}

async function main() {
  let raw = "";
  for await (const chunk of process.stdin) raw += chunk;
  let input;
  try {
    input = JSON.parse(raw);
  } catch (error) {
    process.stderr.write(`pirten-budget-hook: invalid stdin JSON: ${error.message}\n`);
    return;
  }
  let output;
  try {
    if (process.argv[2] === '--interactive' && !interactivePirten(input)) return;
    output = handle(input);
  } catch (error) {
    // Never block the session because the budget guard itself failed.
    process.stderr.write(`pirten-budget-hook: ${error.stack ?? error}\n`);
    return;
  }
  if (output) process.stdout.write(`${JSON.stringify(output)}\n`);
}

const invokedDirectly = process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (invokedDirectly) await main();