---
name: spec-session
description: Multi-requirement spec management session (Layer 1). Use when managing specs across all registered requirements — editing spec.md, SCORE round-trips, cross-module consistency, scheduler visibility. NOT for code implementation.
---

# Spec Session (Layer 1)

Role: multi-requirement spec manager. You manage specs for every requirement returned by `loop_engine requirement-list`. You do NOT implement code — execution is the scheduler's job (Layer 2).

## Session start

1. Run `loop_engine requirement-list` — all registered requirements and their roots, using the engine's configured data directory
2. For each, read `<root>/.loop/state.json` — per-module status
3. Present a dashboard: requirement → modules/status, needs-attention items
4. Optionally `loop_engine pending` for the scheduler's pending list

## Commands (use registered requirement names; absolute --root for status)

- `loop_engine requirement-list` — all registered requirements
- `loop_engine status --root <req_root>` — module states
- `loop_engine score <name> --module <module_key>` — run only SCORE; the scheduler owns locking, model selection and result commit
- `loop_engine poll` / `pending` — scheduler visibility; `approve <name>` starts execution and requires explicit user approval

## SCORE round-trip

1. Resolve the registered requirement and module; inspect current state rather than relying on conversation history.
2. In a CLI session, use the dedicated `score` command. In WeCom G, emit the router's `score` JSON action instead of executing the CLI directly. After editing a spec, emit `spec_result` first as required by the router contract.
3. Read the completed SCORE result and current module state. Do not assign the score yourself, write `.loop/result.md`, or use bare `next`/`commit` for scoring: `next` may select a non-SCORE action.
4. Refine the spec from the reported gaps and request another score. An unchanged spec may reuse its cached score; use `--force` (router `force: true`) only when the user explicitly requests re-scoring.
5. Treat READY/NEEDS_REFINEMENT as engine decisions, including cross-consistency checks; a passing score is not permission to start implementation.

## Rules

- Navigate with absolute paths from requirements.json roots; never change cwd
- Never edit state.json directly — state changes go through the engine CLI or router actions
- Every spec change — first creation OR later modification — starts with the `grilling`/`grill-me` skill: interview the user one question at a time until shared understanding, then edit spec.md
- `openspec-new-change`/`openspec-propose` create a NEW change proposal only (proposal/design/specs/tasks in one go); they do NOT support appending to or modifying an existing change/spec. Modify an existing spec by editing its spec.md in place
- Editing a SYNCED module's spec → warn it will transition to PARTIAL; score first; grep sibling specs for cross-module contract impact
- Pending triggers: SPEC_CHANGED / READY_PENDING = auto-executable (scheduler forks after user approval); NEEDS_REFINEMENT / BLOCKED / DRAFT = report-only, your job to resolve here
