"""Constants: state names, thresholds, delimiters, path templates."""

import os

# One place names the per-machine data dir: the requirement registry, pending
# and schedule state, logs, sessions, spec snapshots and the personal
# agent_models.json all hang off it. Set LOOP_ENGINE_DATA_DIR before launching
# to relocate the whole set (a WSL home, a second account); callers join
# subpaths so nothing gets left behind on the default. Evaluated at import, so
# it is a launch-time setting, not a per-call one. Deliberately not
# backend-aware — pi moves skills/agents only.
DATA_DIR = os.environ.get("LOOP_ENGINE_DATA_DIR") or os.path.expanduser(
    "~/.qoder/loop_engine")

# Module statuses (macro phase of a module's lifecycle)
SYNCED = "SYNCED"
PARTIAL = "PARTIAL"
READY = "READY"
NEEDS_REFINEMENT = "NEEDS_REFINEMENT"
BLOCKED = "BLOCKED"
DRAFT = "DRAFT"

ALL_STATUSES = (SYNCED, PARTIAL, READY, NEEDS_REFINEMENT, BLOCKED, DRAFT)

# Agent actions (specific steps the LLM executes)
SCORE = "SCORE"
CLASSIFY_CHANGE = "CLASSIFY_CHANGE"
MAKER_STEP0 = "MAKER_STEP0"
MAKER_STEP1_RED = "MAKER_STEP1_RED"
MAKER_STEP2_GREEN = "MAKER_STEP2_GREEN"
CHECKER = "CHECKER"
MAKER_FIX = "MAKER_FIX"
CODE_REVIEW = "CODE_REVIEW"
CODE_REVIEW_FIX = "CODE_REVIEW_FIX"
ALIGN_DOCS = "ALIGN_DOCS"

ALL_ACTIONS = (
    SCORE, CLASSIFY_CHANGE, MAKER_STEP0, MAKER_STEP1_RED,
    MAKER_STEP2_GREEN, CHECKER, MAKER_FIX, CODE_REVIEW, CODE_REVIEW_FIX,
    ALIGN_DOCS,
)

# Keys agent_models.json may name a step by: the loop's actions plus the two
# chat turns, which have no action of their own. ALL_ACTIONS finally gets a
# consumer here, so an eleventh action that nobody wired up fails
# tests/test_constants.py instead of silently defaulting.
CHAT_STEP = "CHAT"                        # G 问答轮（wecom_server/router._run_llm_turn）
CLASSIFY_STEP = "CLASSIFY_REQUIREMENT"    # 需求归属分类（一次性会话，不续跑）
ALL_STEP_KEYS = ALL_ACTIONS + (CHAT_STEP, CLASSIFY_STEP)

# Declarative truth table: single source for status semantics consumed by
# machine.py (routing), scheduler.py (triggers/auto-exec), router.py
# (prefix permissions). Dict insertion order = priority order (highest first).
STATUS_TABLE = {
    PARTIAL: {
        "next": CLASSIFY_CHANGE,
        "auto_exec": True,
        "trigger": "SPEC_CHANGED",
        "label": "Spec变更",
        "idle_msg": None,
        "prefixes": frozenset({"APPROVE", "SPEC_RESULT"}),
    },
    READY: {
        "next": SCORE,
        "auto_exec": True,
        "trigger": "READY_PENDING",
        "label": "待执行",
        "idle_msg": None,
        "prefixes": frozenset({"APPROVE", "SPEC_RESULT"}),
    },
    NEEDS_REFINEMENT: {
        "next": SCORE,
        "auto_exec": False,
        "trigger": "NEEDS_REFINEMENT",
        "label": "待完善",
        "idle_msg": None,
        "prefixes": frozenset({"SPEC_RESULT"}),
    },
    BLOCKED: {
        "next": None,
        "auto_exec": False,
        "trigger": "BLOCKED",
        "label": "阻塞",
        "idle_msg": "模块 {module_key} 被阻塞",
        "prefixes": frozenset({"SPEC_RESULT"}),
    },
    DRAFT: {
        "next": None,
        "auto_exec": False,
        "trigger": "DRAFT",
        "label": "新模块",
        "idle_msg": "模块 {module_key} 尚未登记执行（DRAFT）："
                    "spec 完整后通过规范流程登记",
        "prefixes": frozenset({"SPEC_RESULT"}),
    },
    SYNCED: {
        "next": None,
        "auto_exec": False,
        "trigger": None,
        "label": "同步",
        "idle_msg": "所有模块同步，无待处理项",
        "prefixes": frozenset({"SPEC_RESULT"}),
    },
}

# Priority order for module selection (highest first), derived from table
PRIORITY_ORDER = tuple(STATUS_TABLE)

# block_kind values the final gate writes. Every agent step had already passed
# when one of these fired, so the block can be lifted by re-running the gate
# alone; *_exhausted and guard blocks mean the spec/code never converged.
GATE_BLOCK_KINDS = frozenset(
    {"gate_error", "gate_timeout", "gate_no_tests", "gate_failed"})

# Thresholds
SCORE_THRESHOLD = 90
MAX_MAKER_ATTEMPTS = 3
MAX_REVIEW_FIX_CYCLES = 2

# Timeout budgets (seconds). FINAL_TEST_TIMEOUT_SECONDS bounds the one mvn run
# _execute_synced does per bound repo before SYNCED. Hung-call backstop, not a
# task budget: on 2026-09-28 the stock-strategy gate was SIGKILLed at the old
# hardcoded 600s having written zero surefire reports, turning green code into
# a terminal BLOCKED. Its re-run on byte-identical code took 116s end to end
# (clean+compile ~100s, 299 tests in the last ~14s), so the incident was
# contention or a hang, not suite growth — 1800 is headroom (~15x) over the
# measured healthy run, not a figure derived from the failure.
FINAL_TEST_TIMEOUT_SECONDS = 1800
# ponytail: 数据天花板，非强制约束 —— 3 是今日所有已注册模块绑定仓库数的最大值
# （outbound-optimization-v1/special-paper-print）。用来给 scheduler.COMMIT_TIMEOUT_SECONDS
# 定尺寸，保证内层（可诊断）超时永远先于外层 kill 触发；tests 钉住该不变式。
MAX_GATE_REPOS = 3

# Retention limits
TRACE_RETENTION = 20
AUDIT_RETENTION = 30
SCORE_HISTORY_RETENTION = 10
MAX_GRAY_DRAFTS = 100  # per state.json, total draft entries capped (archived trimmed first)

# File names (relative to root dir)
STATE_FILE = ".loop/state.json"
RESULT_FILE = ".loop/result.md"
SCORE_SAMPLE_FILE = ".loop/score-sample.json"
CONTEXT_FILE = ".loop/context.json"

# Path templates (relative to root dir)
SPEC_PATH_TEMPLATE = "openspec/changes/{change_id}/specs/{module_name}/spec.md"
PLAN_PATH_TEMPLATE = "plans/{change_id}/{module_name}-plan.md"
REPORT_PATH_TEMPLATE = "LOOP_REPORT.md"

# Glob pattern for spec discovery
SPEC_GLOB = "openspec/changes/*/specs/*/spec.md"
