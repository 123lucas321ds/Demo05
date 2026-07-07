export const meta = {
  name: 'sc2-self-optimization-loop',
  description:
    'Five-agent SC2 strategy self-optimization loop. Config via args: {difficulty, map, opponent, player_race, runs, parallel, games}.',
  phases: [
    { title: 'Orchestrator', detail: 'config confirmation + round init + abnormal decisions' },
    { title: 'Tree Architect', detail: 'strategy plan → config' },
    { title: 'Code Auditor', detail: 'static review + smoke test' },
    { title: 'Experiment', detail: 'main.py --runs N --parallel N' },
    { title: 'Run Analyst', detail: '5 parallel agents + synthesis' },
    { title: 'Tree Curator', detail: '2-agent cross-validated strategy plan + loop control' },
  ],
};

// ═══════════════════════════════════════════════════════════════════
// CONFIG (parameterized via args)
// ═══════════════════════════════════════════════════════════════════
const PYTHON = args?.python || 'D:/Anaconda/anaconda/envs/SC2/python.exe';
const DIFFICULTY = args?.difficulty || 'VeryEasy';
const MAP = args?.map || 'Simple64';
const OPPONENT = args?.opponent || 'Terran';
const PLAYER_RACE = args?.player_race || 'Terran';
const RUNS = args?.runs || 5;
const PARALLEL = Math.min(args?.parallel || 4, 4);  // cap at 4 to avoid hardware saturation
const GAMES = args?.games || 1;
const MAX_ROUNDS = args?.max_rounds || 0;  // 0 = unlimited, run until loop_control says stop

function raceCode(race) {
  const value = String(race || '').toLowerCase();
  if (value === 'terran') return 't';
  if (value === 'zerg') return 'z';
  if (value === 'protoss') return 'p';
  if (value === 'random') return 'r';
  return value.slice(0, 1) || 'x';
}

const CONFIG_ID = `${raceCode(PLAYER_RACE)}v${raceCode(OPPONENT)}_${DIFFICULTY.toLowerCase()}_${MAP.toLowerCase()}`;

// ── constants ──
const DOC = 'doc/四智能体职责与构建细节.md';
const CONFIG = `bots/configs/${CONFIG_ID}.json`;
const RESULTS = `results/experiments/${CONFIG_ID}`;
const MAX_TA_RETRIES = 2;
const MAX_CA_RETRIES = 2;
const EXPLORATION_MIN_ROUTES = 3;
const EXPLORATION_MIN_GAMES_PER_ROUTE = 10;
const EXPLORATION_MIN_WIN_RATE = 0.6;

// ═══════════════════════════════════════════════════════════════════
// CONCURRENCY GUARD — refuse to start if this config is already running
// ═══════════════════════════════════════════════════════════════════
const lockFile = `results/experiments/${CONFIG_ID}/.running`;
const lockCheck = await agent(
  `Check if the file "${lockFile}" exists using Bash: \`ls ${lockFile} 2>/dev/null && echo "LOCKED" || echo "FREE"\`.\nReturn {locked: boolean}.`,
  { model: 'haiku', label: 'lock-check', schema: { type: 'object', properties: { locked: { type: 'boolean' } }, required: ['locked'] } }
);

if (lockCheck?.locked) {
  log(`\n╔══════════════════════════════════════════╗`);
  log(`║  CONFIG "${CONFIG_ID}" IS ALREADY RUNNING ║`);
  log(`║  Stop the existing workflow first, or    ║`);
  log(`║  wait for it to complete, then retry.    ║`);
  log(`╚══════════════════════════════════════════╝`);
  throw new Error(`Config ${CONFIG_ID} already running. Aborting to prevent concurrent modification.`);
}

// Create lock file
await agent(
  `Run Bash: \`mkdir -p results/experiments/${CONFIG_ID} && touch ${lockFile}\` to create the lock file.`,
  { model: 'haiku', label: 'lock-create' }
);

// Ensure the derived config exists before Tree Architect / Code Auditor read it.
await agent(
  `Run Bash: \`mkdir -p bots/configs && test -f ${CONFIG} || cp bots/configs/base.json ${CONFIG}\` to initialize the derived config if missing.`,
  { model: 'haiku', label: 'config-init' }
);

// ═══════════════════════════════════════════════════════════════════
// CONFIG CONFIRMATION (before anything else)
// ═══════════════════════════════════════════════════════════════════
log('╔══════════════════════════════════════════╗');
log('║  SC2 Self-Optimization Loop — CONFIG   ║');
log('╠══════════════════════════════════════════╣');
log(`║  Player:     ${PLAYER_RACE.padEnd(28)} ║`);
log(`║  Opponent:   ${OPPONENT.padEnd(28)} ║`);
log(`║  Difficulty: ${DIFFICULTY.padEnd(28)} ║`);
log(`║  Map:        ${MAP.padEnd(28)} ║`);
log(`║  Runs:       ${String(RUNS).padEnd(28)} ║`);
log(`║  Parallel:   ${String(PARALLEL).padEnd(28)} ║`);
log(`║  Games/run:  ${String(GAMES).padEnd(28)} ║`);
log(`║  Max rounds: ${(MAX_ROUNDS === 0 ? 'unlimited' : String(MAX_ROUNDS)).padEnd(28)} ║`);
log(`║  Config ID:  ${CONFIG_ID.padEnd(28)} ║`);
log('╠══════════════════════════════════════════╣');
log(`║  Budget:     ${String(Math.round((budget.total || 0) / 1_000_000)).padEnd(27)}M ║`);
log(`║  Min routes: ${String(EXPLORATION_MIN_ROUTES).padEnd(28)} ║`);
log(`║  Route ≥     ${String(EXPLORATION_MIN_GAMES_PER_ROUTE).padEnd(27)}g ║`);
log(`║  Route WR ≥  ${String(Math.round(EXPLORATION_MIN_WIN_RATE * 100)).padEnd(27)}% ║`);
log('╚══════════════════════════════════════════╝');

const confirmed = await agent(`
  你是 §5 Orchestrator。工作流即将启动，配置如下：

  - 我方: ${PLAYER_RACE}  |  敌方: ${OPPONENT}
  - 难度: ${DIFFICULTY}  |  地图: ${MAP}
  - 每轮 ${RUNS} 局 × ${PARALLEL} 并行 × ${GAMES} game/run
  - 实验隔离目录: ${RESULTS}
  - 终止条件: 3 条兵种路线各 ≥${EXPLORATION_MIN_GAMES_PER_ROUTE} 局 ≥${Math.round(EXPLORATION_MIN_WIN_RATE * 100)}% 胜率

  如果配置正确，回复 {confirm: true, summary: "..."}。
  如果需要修改配置，回复 {confirm: false, reason: "指出需要改什么"}。
`, { label: 'orchestrator-config-confirm', schema: { type: 'object', properties: { confirm: { type: 'boolean' }, summary: { type: 'string' } }, required: ['confirm'] } });

if (!confirmed?.confirm) {
  log(`CONFIG REJECTED: ${confirmed?.summary || 'user declined'}`);
  log('请修改 args 后重新启动工作流。');
  throw new Error('Config not confirmed. Adjust args and retry.');
}
log(`CONFIG CONFIRMED: ${confirmed.summary}`);

// ── schemas ──
const DECISION_SCHEMA = {
  type: 'object',
  properties: {
    action: { type: 'string', enum: ['proceed', 'retry_ta', 'abort'] },
    reason: { type: 'string' },
  },
  required: ['action', 'reason'],
};

const VERDICT_SCHEMA = {
  type: 'object',
  properties: {
    verdict: { type: 'string', enum: ['PASS', 'PASS_WITH_WARNINGS', 'FAIL'] },
    findings: { type: 'array', items: { type: 'object' } },
    suggested_fixes: { type: 'array', items: { type: 'string' } },
  },
  required: ['verdict'],
};

const SHELL_RESULT = {
  type: 'object',
  properties: {
    exitCode: { type: 'integer' },
    passed: { type: 'boolean' },
    tail: { type: 'string' },
  },
  required: ['exitCode', 'passed'],
};

const FINDING_SCHEMA = {
  type: 'object',
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          severity: { type: 'string', enum: ['P0', 'P1', 'P2'] },
          confidence: { type: 'string', enum: ['confirmed', 'likely', 'single_agent_finding'] },
          title: { type: 'string' },
          runs_affected: { type: 'array', items: { type: 'string' } },
          root_cause: { type: 'string' },
          suggested_followup: { type: 'string' },
        },
        required: ['severity', 'confidence', 'title', 'root_cause'],
      },
    },
    domain_summary: { type: 'string' },
  },
  required: ['findings'],
};

const PLAN_SCHEMA = {
  type: 'object',
  properties: {
    summary: { type: 'string' },
    fixes: { type: 'array', items: { type: 'object' } },
    strategy_changes: { type: 'array', items: { type: 'object' } },
    deferred: { type: 'array', items: { type: 'object' } },
    escalations: { type: 'array', items: { type: 'object' } },
    loop_control: {
      type: 'object',
      properties: {
        continue: { type: 'boolean' },
        stop_reason: { type: 'string' },
        stop_detail: { type: 'string' },
      },
      required: ['continue'],
    },
  },
  required: ['loop_control'],
};

// ── helpers ──
function expId(round) { return `round_${String(round).padStart(2, '0')}`; }

async function runShell(label, command, checkPattern) {
  const fullCmd = `${command}; echo "WF_EXIT:$?"`;
  const result = await agent(
    `Run this Bash command with timeout=600000ms. Wait for it to finish.\n\`\`\`bash\n${fullCmd}\n\`\`\`\n\n` +
    `After it completes:\n` +
    `1. Check the exit code from "WF_EXIT:N" in the stdout.\n` +
    `2. If the command writes to a log file (like process.log or run_summary.json), Read the relevant file to check for "${checkPattern || 'SUCCESS'}".\n` +
    `3. Read round_summary.json, experiment_summary.json, or run_summary.json if they exist to determine if the run succeeded.\n` +
    `Return {exitCode: N, passed: boolean, tail: "key output lines"}.`,
    { model: 'haiku', label, schema: SHELL_RESULT }
  );
  return result || { exitCode: -1, passed: false, tail: '' };
}

// ═══════════════════════════════════════════════════════════════════
// MAIN LOOP
// ═══════════════════════════════════════════════════════════════════
let round = 1;
let continueLoop = true;

while (continueLoop && budget.remaining() > 500_000 && (MAX_ROUNDS === 0 || round <= MAX_ROUNDS)) {
  log(`\n━━━ Round ${round} ━━━`);

  const prevRound = round > 1 ? expId(round - 1) : null;
  const ROUND_ID = expId(round);
  const SMOKE_ROUND_ID = `${ROUND_ID}_smoke`;
  const EXP_DIR = `${RESULTS}/${ROUND_ID}`;
  const SMOKE_DIR = `${RESULTS}/${SMOKE_ROUND_ID}`;
  const prevExpDir = prevRound ? `${RESULTS}/${prevRound}` : null;

  // ── Round init (lightweight: no Orchestrator agent unless abnormal) ──
  if (round > 1) {
    // Normal path: read previous loop_control from filesystem
    const prevPlanOk = await agent(
      `Read ${prevExpDir}/strategy_update_plan.json. Extract only the loop_control field. Return {continue, stop_reason, stop_detail}. If file doesn't exist, return {continue: false, stop_reason: "missing_plan"}.`,
      { model: 'haiku', label: 'read-prev-plan', schema: { type: 'object', properties: { continue: { type: 'boolean' }, stop_reason: { type: 'string' }, stop_detail: { type: 'string' } }, required: ['continue'] } }
    );
    if (!prevPlanOk?.continue) {
      log(`Loop terminated by previous round: ${prevPlanOk?.stop_reason || 'unknown'}`);
      break;
    }
  }

  // ── Tree Architect ──
  phase('Tree Architect');
  const taContext = round === 1
    ? `这是首轮。没有 strategy_update_plan.json。确保 ${CONFIG} 中 BASE1_OPENING 的 transition 使用 "all"（同时要求 buildings_ready 和 minerals_gte）。`
    : `读取 ${prevExpDir}/strategy_update_plan.json 作为修复依据。按其中的 fixes[] 和 strategy_changes[] 修改 ${CONFIG}。`;

  const taResult = await agent(`
    你是 §1 Tree Architect。读取 ${DOC} §1 了解你的职责。
    ${taContext}
    只修改 ${CONFIG}，不修改任何 Python 文件。输出变更摘要。
  `, { label: 'tree-architect' });

  if (!taResult) {
    log('Tree Architect: agent call failed');
    const taAbort = await agent(`你是 §5 Orchestrator。Tree Architect 调用失败。判断：abort 还是 retry？`, { label: 'orchestrator-ta-fail', schema: DECISION_SCHEMA });
    if (taAbort?.action === 'abort') break;
    continue; // retry this round
  }

  // ── Code Auditor: Static Review ──
  phase('Code Auditor');
  let caPassed = false;
  let caRetries = 0;

  while (!caPassed && caRetries <= MAX_CA_RETRIES) {
    const review = await agent(`
      你是 §2 Code Auditor（静态审查）。读取 ${DOC} §2 了解你的职责。读取 ${CONFIG}。
      执行 JSON 加载验证，按 §2.4 审查清单检查。输出 verdict 和 findings。
    `, { label: `code-auditor${caRetries > 0 ? '-r' + caRetries : ''}`, schema: VERDICT_SCHEMA });

    if (!review) {
      log('Code Auditor: agent call failed');
      break;
    }

    log(`Code Auditor: ${review.verdict} (${(review.findings || []).length} findings)`);

    if (review.verdict === 'PASS' || review.verdict === 'PASS_WITH_WARNINGS') {
      caPassed = true;
      break;
    }

    // ── Abnormal: CA FAIL → Orchestrator decides ──
    const caDecision = await agent(`
      你是 §5 Orchestrator。Code Auditor 静态审查 FAIL（第 ${caRetries + 1}/${MAX_CA_RETRIES} 次）。
      Findings: ${JSON.stringify((review.findings || []).slice(0, 3)).slice(0, 600)}。
      判断：retry_ta 还是 abort？
    `, { label: 'orchestrator-ca-fail', schema: DECISION_SCHEMA });

    if (caDecision?.action !== 'retry_ta' || caRetries >= MAX_CA_RETRIES) {
      log(`Orchestrator: abort — ${caDecision?.reason || 'max retries'}`);
      continueLoop = false;
      break;
    }

    log(`Orchestrator: retry TA (${caRetries + 1}/${MAX_CA_RETRIES})`);
    await agent(`
      你是 §1 Tree Architect。Code Auditor 发现: ${JSON.stringify(review.findings).slice(0, 1000)}。修正 ${CONFIG} 中的这些问题。
    `, { label: 'ta-ca-fix' });
    caRetries++;
  }
  if (!continueLoop) break;
  if (!caPassed) { continueLoop = false; break; }

  // ── Code Auditor: Smoke Test (via haiku sub-agent that runs Bash) ──
  phase('Code Auditor');
  const smoke = await runShell(
    'smoke-test',
    `${PYTHON} main.py --config-id ${CONFIG_ID} --round-id ${SMOKE_ROUND_ID} --runs 1 --parallel 1 --games 1 --difficulty ${DIFFICULTY} --map ${MAP} --opponent-race ${OPPONENT} --python ${PYTHON}`,
    'RUN_FINISHED'
  );

  const smokeOk = smoke.passed && String(smoke.exitCode) === '0';

  // ── Normal: smoke PASS → encode the cleanup + proceed path ──
  if (smokeOk) {
    log(`Smoke test: PASS`);
    await runShell('clean-smoke', `rm -rf ${SMOKE_DIR}`);
    log('Orchestrator: smoke logs cleaned');
  } else {
    // ── Abnormal: smoke FAIL → Orchestrator diagnoses ──
    log(`Smoke test: FAIL (exit=${smoke.exitCode})`);
    const smokeDecision = await agent(`
      你是 §5 Orchestrator。烟雾测试失败。exit_code=${smoke.exitCode}。
      output: ${(smoke.tail || '').slice(-500)}。
      判断：retry_ta（配置问题）、abort（环境/SC2问题）。
    `, { label: 'orchestrator-smoke-fail', schema: DECISION_SCHEMA });

    if (smokeDecision?.action === 'abort') {
      log(`Orchestrator: abort smoke — ${smokeDecision.reason}`);
      // Keep smoke logs for debugging
      continueLoop = false;
      break;
    }
    // retry_ta: skip this round, config needs fixing
    log(`Orchestrator: smoke failed — config needs TA fix. Retry workflow.`);
    continueLoop = false;
    break;
  }

  // ── Experiment ──
  phase('Experiment');
  log(`Experiment: ${expId(round)} (5 runs × parallel 5)...`);
  const experiment = await runShell(
    'experiment',
    `${PYTHON} main.py --config-id ${CONFIG_ID} --round-id ${ROUND_ID} --runs ${RUNS} --parallel ${PARALLEL} --games ${GAMES} --difficulty ${DIFFICULTY} --map ${MAP} --opponent-race ${OPPONENT} --python ${PYTHON}`,
    'RUN_FINISHED'
  );

  const runsOk = (experiment.tail || '').match(/RUN_FINISHED/g)?.length || 0;
  const expOk = experiment.passed && String(experiment.exitCode) === '0' && runsOk >= RUNS;
  log(`Experiment: ${runsOk}/5 runs (exit=${experiment.exitCode})`);

  // ── Abnormal: experiment partial/no results → Orchestrator decides ──
  if (!expOk && runsOk === 0) {
    const expDecision = await agent(`
      你是 §5 Orchestrator。实验完全失败。exit=${experiment.exitCode}。tail: ${(experiment.tail || '').slice(-500)}。
      判断：abort 还是重试一次？
    `, { label: 'orchestrator-exp-fail', schema: DECISION_SCHEMA });
    if (expDecision?.action === 'abort') { continueLoop = false; break; }
    // retry: continue loop (will re-run this round)
    continue;
  }

  // ── Run Analyst: 5 Parallel Diagnostic Agents + Synthesis ──
  phase('Run Analyst');
  log('Run Analyst: launching 5 parallel agents...');

  const diagnosticResults = await parallel([
    () => agent(`你是 Run Analyst Agent A（军队稳定性）。读 ${DOC} §3.7-A。读 ${EXP_DIR}/run_00{1,2,3,4,5}/game_001/events.jsonl。分析 army 振荡。`, { label: 'A-army', schema: FINDING_SCHEMA }),
    () => agent(`你是 Run Analyst Agent B（宏观效率与参数校准）。读 ${DOC} §3.7-B。读 ${EXP_DIR}/run_00{1,2,3,4,5}/game_001/events.jsonl。分析效率+校准参数→tuning_recommendations[]。`, { label: 'B-macro-tune', schema: FINDING_SCHEMA }),
    () => agent(`你是 Run Analyst Agent C（阶段转换与Phase结构）。读 ${DOC} §3.7-C。读 ${EXP_DIR}/run_00{1,2,3,4,5}/game_001/events.jsonl。分析转换+结构→structure_recommendations[]。`, { label: 'C-transition-structure', schema: FINDING_SCHEMA }),
    () => agent(`你是 Run Analyst Agent D（恢复系统）。读 ${DOC} §3.7-D。读 ${EXP_DIR}/run_00{1,2,3,4,5}/game_001/events.jsonl。分析 RECOVERY_MATCH。`, { label: 'D-recovery', schema: FINDING_SCHEMA }),
    () => agent(`你是 Run Analyst Agent E（策略覆盖率与目标完成度）。读 ${DOC} §3.7-E。读 ${CONFIG} + ${EXP_DIR}/run_00{1,2,3,4,5}/game_001/summary.json。分析 goal+覆盖→branch_coverage。`, { label: 'E-goal-coverage', schema: FINDING_SCHEMA }),
  ]);

  const valid = diagnosticResults.filter(Boolean);
  log(`Run Analyst: ${valid.length}/5 agents completed`);

  if (valid.length < 3) {
    log('Run Analyst: insufficient results — aborting round');
    continueLoop = false;
    break;
  }

  // Synthesis (merges all agent outputs into audit.json)
  await agent(`
    你是 Run Analyst 交叉验证合成器。读 ${DOC} §3.8。
    5 个 agent 发现: ${valid.map((r, i) => `[${String.fromCharCode(65 + i)}] ${JSON.stringify(r).slice(0, 1500)}`).join('\n')}
    交叉验证 → 去重 → 分级。
    合并 A-D 的 findings + B 的 tuning_recommendations + C 的 structure_recommendations + E 的 branch_coverage。
    写 ${EXP_DIR}/audit.json + audit.md（§3.5.1 schema）。
  `, { label: 'synthesis' });

  log('Run Analyst: audit.json + audit.md written');

  // ── Tree Curator: Dual-Agent Cross-Validation (§4.11) ──
  phase('Tree Curator');
  const prevAuditRef = prevExpDir ? `上轮 audit: ${prevExpDir}/audit.json` : '首轮，无上轮 audit';

  log('Tree Curator: launching 2 parallel agents...');
  const curatorResults = await parallel([
    () => agent(`
      你是 §4 Tree Curator（策略自优化引擎，Agent 1/2）。读 ${DOC} §4。
      本轮 audit: ${EXP_DIR}/audit.json。${prevAuditRef}。当前 config: ${CONFIG}。
      被动: 提取 P0/P1 → fixes[]。主动: 评估策略树 → strategy_changes[]。
      遵守单轮变更预算。输出 loop_control。
    `, { label: 'curator-1', schema: PLAN_SCHEMA }),
    () => agent(`
      你是 §4 Tree Curator（策略自优化引擎，Agent 2/2）。读 ${DOC} §4。
      本轮 audit: ${EXP_DIR}/audit.json。${prevAuditRef}。当前 config: ${CONFIG}。
      从不同角度独立分析。输出 fixes[]、strategy_changes[]、loop_control。
    `, { label: 'curator-2', schema: PLAN_SCHEMA }),
  ]);

  const validCurators = curatorResults.filter(Boolean);
  if (validCurators.length < 2) {
    log(`Tree Curator: only ${validCurators.length}/2 agents completed — aborting`);
    continueLoop = false;
    break;
  }

  // Cross-validation synthesis
  const curator = await agent(`
    你是 Tree Curator 交叉验证合成器。读 ${DOC} §4.11。

    Agent 1 计划: ${JSON.stringify(validCurators[0]).slice(0, 3000)}
    Agent 2 计划: ${JSON.stringify(validCurators[1]).slice(0, 3000)}

    分歧处理（§4.11）：
    - 两者一致 → confirmed，直接采纳
    - 仅一个提出 → single_agent_proposal，降级或 defer
    - 分类不同 → 取更保守方案
    - loop_control 不同 → 保守停止

    合成最终 strategy_update_plan.json → 写 ${EXP_DIR}/。
  `, { label: 'curator-synthesis', schema: PLAN_SCHEMA });

  if (!curator) {
    log('Tree Curator: synthesis failed');
    continueLoop = false;
    break;
  }

  const lc = curator.loop_control || {};
  const exploration = lc.exploration || {};
  log(`Tree Curator: ${(curator.fixes || []).length} fixes, ${(curator.strategy_changes || []).length} changes, ${(curator.escalations || []).length} escalations, continue=${lc.continue}, routes=${exploration.validated_routes || 0}/${EXPLORATION_MIN_ROUTES} (≥${EXPLORATION_MIN_GAMES_PER_ROUTE}g, ≥${Math.round(EXPLORATION_MIN_WIN_RATE * 100)}% WR) (2-agent cross-validated)`);

  // ── Loop control (encoded in JS) ──
  continueLoop = lc.continue === true;

  // Guard: refuse to stop if minimum exploration threshold not met
  if (!continueLoop && lc.stop_reason !== 'escalated' && !exploration.threshold_met) {
    log(`Tree Curator: stop blocked — only ${exploration.validated_routes || 0}/${EXPLORATION_MIN_ROUTES} routes validated (≥${EXPLORATION_MIN_GAMES_PER_ROUTE}g, ≥${Math.round(EXPLORATION_MIN_WIN_RATE * 100)}% WR each). Forcing continue.`);
    continueLoop = true;
  }

  if (!continueLoop && (curator.escalations || []).length > 0 && (curator.fixes || []).length === 0 && (curator.strategy_changes || []).length === 0) {
    log('Tree Curator: all remaining issues escalated — loop exhausted');
  }

  // ── Orchestrator: round-end (only if abnormal) ──
  if (!continueLoop || (curator.escalations || []).length > 2) {
    await agent(`
      你是 §5 Orchestrator。Round ${round} 结束。continue=${continueLoop}。
      fixes: ${(curator.fixes || []).length}。changes: ${(curator.strategy_changes || []).length}。escalations: ${(curator.escalations || []).length}。
      stop_reason: ${lc.stop_reason || 'N/A'}（2-agent cross-validated）。
      ${!continueLoop ? '向人类报告停止原因并建议后续动作。' : 'escalations 较多，提醒人类。'}
    `, { label: 'orchestrator-round-end' });
  }

  if (MAX_ROUNDS > 0 && round >= MAX_ROUNDS) {
    log(`\n━━━ MAX ROUNDS (${MAX_ROUNDS}) REACHED ━━━`);
    continueLoop = false;
  }

  if (!continueLoop) {
    log(`\n━━━ LOOP TERMINATED: ${lc.stop_reason || 'unknown'} ━━━`);
    break;
  }

  log(`→ Round ${round + 1}`);
  round++;
}

// Release lock
await agent(
  `Run Bash: \`rm -f ${lockFile}\` to release the lock file.`,
  { model: 'haiku', label: 'lock-release' }
);

log(`\nWorkflow complete: ${round} round(s).`);
if (budget.remaining() <= 500_000) log('Budget too low to continue.');
