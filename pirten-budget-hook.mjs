#!/usr/bin/env node
// Shared budget policy for automatic exec and opt-in interactive Pirten sessions.
// Reads the session transcript (rollout jsonl) for the
// latest model input token count and talks to the model through hookSpecificOutput.additionalContext.
import { closeSync, mkdirSync, openSync, readFileSync, readSync, renameSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { readSubmitted } from './pirten-history.hooks.js';

export const LIMIT_TOKENS = 250_000;
export const LIMIT_TURNS = 100;
const DEFAULTS = Object.freeze({
  prepare: 160_000, warn: 185_000, force: 220_000, repeat: 15_000,
  prepareTurns: 70, warnTurns: 75, forceTurns: 92, repeatTurns: 10,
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
  const prepare = Math.min(DEFAULTS.prepare, warn);
  const prepareTurns = Math.min(DEFAULTS.prepareTurns, warnTurns);
  return { prepare, warn, force, repeat, prepareTurns, warnTurns, forceTurns, repeatTurns };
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

// Conservative upper-budget signal only. Never used as evidence for minimum turns.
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
    if (record.type === 'event_msg' && record.payload?.type === 'token_count' &&
        Number.isSafeInteger(record.payload.info?.last_token_usage?.input_tokens)) turns += 1;
  }
  return turns;
}

export function stageFor(tokens, env = process.env, turns = null) {
  const { prepare, warn, force, prepareTurns, warnTurns, forceTurns } = thresholds(env);
  if (tokens >= force || (Number.isSafeInteger(turns) && turns >= forceTurns)) return "force";
  if (tokens >= warn || (Number.isSafeInteger(turns) && turns >= warnTurns)) return "warn";
  if (tokens >= prepare || (Number.isSafeInteger(turns) && turns >= prepareTurns)) return 'prepare';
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
  return Number.isSafeInteger(turns) ? `；预算信号 ${turns} 轮（本地用量/提交历史较大值，非平台审核，调用上限 ${LIMIT_TURNS}）` : "";
}

export function warnMessage(tokens, turns = null) {
  return `【上下文预算预警】本会话模型输入 ${tokens ?? '未知'} tokens（Pirten 上限 ${LIMIT_TOKENS}）${turnSuffix(turns)}。`
    + '不要开新工作或读大文件。保留交接余量，只做当前步骤有界的必要校验；原任务已满足验收条件就直接交付。'
    + '若仍有实质工作或余量不足，按 AGENTS.md 写 HANDOFF.md 五节及下一场开场白，以「持续任务：HANDOFF」明确交接；禁止凑轮。';
}

export function forceMessage(tokens, turns = null) {
  return `【上下文预算硬限】本会话模型输入 ${tokens ?? '未知'} tokens，Pirten 上限 ${LIMIT_TOKENS}${turnSuffix(turns)}。`
    + "现在不能再做普通工作：只能用 apply_patch 一次性更新 HANDOFF.md（五节齐全，「下一场开场白：…」行放在 §4 第一条指令前），"
    + "然后用一条简短的最终消息收尾并附上该行。";
}

export function isHandoffCall(input) {
  const tool = input?.tool_input;
  const text = typeof tool === 'string' ? tool : tool?.patch ?? tool?.input ?? tool?.command ?? tool?.code;
  if (typeof text !== 'string') return false;
  if (/^apply_patch\s+HANDOFF\.md$/.test(text)) return true;
  const patch = text.replaceAll('\\n', '\n');
  const files = [...patch.matchAll(/\*\*\* (Add File|Update File|Delete File|Move to): ([^\r\n]+)/g)];
  return files.length === 1 && ['Add File', 'Update File'].includes(files[0][1]) &&
    /(?:^|[\\/])HANDOFF\.md$/.test(files[0][2].trim());
}

export function handoffMessage(message) {
  const text = String(message || "");
  return /^持续任务[：:]\s*(?:COMPLETED|BLOCKED|PAUSED)\b/m.test(text) ||
    (text.includes('HANDOFF.md') && (/^持续任务[：:]\s*HANDOFF\b/m.test(text) ||
      /请(?:新开(?:一个)?会话|在新会话中?)[^。！？]{0,100}?(?:阅读|读取)\s*`?HANDOFF\.md`?[\s，,]*(?:继续执行|接续)/.test(text)));
}

function shouldWarn(state, tokens, turns, thr, stage) {
  if (state.stage !== stage || !Number.isSafeInteger(state.warnedAt) || state.warnedAt > tokens) return true;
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
  const usageRecords = transcriptTurns(input?.transcript_path);
  let history;
  try {
    history = readSubmitted(input?.session_id, env.PIRTEN_WORKER_MODEL || input?.model, env);
  } catch (error) {
    // A malformed external snapshot must not disable the independent hard ceiling.
    process.stderr.write(`pirten-budget-hook: history unavailable (${error.code || error.name})\n`);
  }
  const turns = history ? Math.max(usageRecords || 0, history.assistant_turns) : usageRecords;
  const thr = thresholds(env);
  const stage = stageFor(tokens, env, turns);
  const event = input?.hook_event_name;
  const file = input?.session_id ? stateFile(input.session_id, env) : null;
  const state = file ? readState(file) : {};
  let output;

  const advisory = () => stage === 'prepare'
    ? `【提前整理】输入 ${tokens ?? '未知'} tokens${turnSuffix(turns)}。整理当前进度，尽早完成必要验证，评估剩余工作；不因提醒交接。`
    : stage === 'force' ? forceMessage(tokens, turns) : warnMessage(tokens, turns);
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
    } else if (stage !== 'normal' && shouldWarn(state, tokens, turns, thr, stage)) {
      markWarned(state, tokens, turns);
      output = { hookSpecificOutput: { hookEventName: "PreToolUse", additionalContext: advisory() } };
    }
  } else if (event === "PostToolUse") {
    if (stage !== "normal" && shouldWarn(state, tokens, turns, thr, stage)) {
      markWarned(state, tokens, turns);
      output = {
        hookSpecificOutput: {
          hookEventName: "PostToolUse",
          additionalContext: advisory(),
        },
      };
    }
  } else if (event === "Stop") {
    const message = input.last_assistant_message || '';
    const minimum = Number(env.PIRTEN_WORKER_MINIMUM);
    const terminal = handoffMessage(message);
    if (stage === 'force' && !terminal && !input.stop_hook_active) {
      output = { decision: 'block', reason: forceMessage(tokens, turns) };
    } else if (minimum && (!terminal || /^持续任务[：:]\s*COMPLETED\b/m.test(message)) &&
               (!history || history.assistant_turns < minimum)) {
      // decision:block would create another model request. Pause for a real GM decision instead.
      const reason = history ? `已提交助手轮次 ${history.assistant_turns}，不足 ${minimum}` : '无法核实已提交助手轮次';
      output = { continue: false, stopReason: `${reason}，不作正常完成。请 GM 核对原会话；勿为补轮次重派。` };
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
    state.usage_records = usageRecords;
    state.assistant_turns = history?.assistant_turns ?? null;
    state.turns = turns;
    state.turn_id = input.turn_id;
    state.event = event;
    state.stage = stage;
    state.updatedAt = new Date().toISOString();
    writeState(file, state);
  }
  return output;
}

// The initial source is immutable across desktop takeovers. Only the process
// that injected command hooks owns them; never exclude a later turn by origin.
export function interactivePirten(input) {
  if (!input?.transcript_path || input.agent_id || process.env.PIRTEN_EXEC_BUDGET === '1') return false;
  const text = readFileSync(input.transcript_path, 'utf8');
  const first = JSON.parse(text.split('\n', 1)[0]);
  const meta = first.payload;
  if (first.type !== 'session_meta' || !['vscode', 'appServer', 'cli', 'exec'].includes(meta?.source) ||
      meta.id !== input.session_id) return false;
  if (meta.source === 'exec') {
    const starts = text.split('\n').filter(line => line.includes('"task_started"'))
      .map(line => JSON.parse(line)).filter(row => row.type === 'event_msg' && row.payload.type === 'task_started');
    if (starts.length < 2 || !input.turn_id || starts.at(-1).payload.turn_id !== input.turn_id) return false;
  }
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