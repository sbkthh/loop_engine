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
- `loop_engine decision-add --root <req_root> ...` — append explicit decisions/assumptions to `.loop/decisions.jsonl`
- `loop_engine decisions --root <req_root> [--json]` — view decision log and stats

## Spec intake and decisions

1. Every spec change — first creation or later modification — starts with `grill-me` (read `../grill-me/SKILL.md` relative to this file): bounded recon → `<root>/.loop/spec-intake.md` with facts, unknowns, coverage matrix, and decision packet.
2. Interaction mode:
   - **CLI/spec-session**: present a batch decision packet (max 8 highest-priority blocking items; queue the rest in the intake file).
   - **WeCom G** (`--print` one turn): ask only ONE highest-priority blocking question per reply; keep the full packet in `.loop/spec-intake.md`; never dump a batch.
3. Record only explicit user decisions and clearly marked AI assumptions with `loop_engine decision-add` (`source=user_initiated|ai_elicited|ai_assumption|implementation_discovery`). Never record guesses or ordinary chat as user decisions; never hand-edit `.loop/decisions.jsonl`.
4. Before editing `spec.md`, list the concrete change points (Requirement/Scenario/field/API) and get explicit confirmation for each; never add unconfirmed Requirements/Scenarios.
5. Before requesting another SCORE, run the deterministic audit on each changed spec:
   `python3 ~/loop_engine/scripts/spec_audit.py --spec "<spec_path>"` (or the repository's `scripts/spec_audit.py`), resolve blocking findings, and update the intake matrix. `.loop/spec-intake.md` is a working note; `spec.md` remains the authority.

## SCORE round-trip

1. Resolve the registered requirement and module; inspect current state rather than relying on conversation history.
2. In a CLI session, use the dedicated `score` command. In WeCom G, emit the router's `score` JSON action instead of executing the CLI directly. After editing a spec, emit `spec_result` first as required by the router contract.
3. Read the completed SCORE result and current module state. Do not assign the score yourself, write `.loop/result.md`, or use bare `next`/`commit` for scoring: `next` may select a non-SCORE action.
4. Refine the spec from the reported gaps and request another score. An unchanged spec may reuse its cached score; use `--force` (router `force: true`) only when the user explicitly requests re-scoring.
5. Treat READY/NEEDS_REFINEMENT as engine decisions, including cross-consistency checks; a passing score is not permission to start implementation.

## Rules

- Navigate with absolute paths from requirements.json roots; never change cwd
- Never edit state.json directly — state changes go through the engine CLI or router actions
- Every spec change — first creation OR later modification — starts with the `grilling`/`grill-me` skill: run bounded recon and update `.loop/spec-intake.md`, use a batch decision packet in CLI or one highest-priority question per turn in WeCom, then edit spec.md only after explicit confirmation
- `openspec-new-change`/`openspec-propose` create a NEW change proposal only (proposal/design/specs/tasks in one go); they do NOT support appending to or modifying an existing change/spec. Modify an existing spec by editing its spec.md in place
- Editing a SYNCED module's spec → warn it will transition to PARTIAL; score first; grep sibling specs for cross-module contract impact
- Pending triggers: SPEC_CHANGED / READY_PENDING = auto-executable (scheduler forks after user approval); NEEDS_REFINEMENT / BLOCKED / DRAFT = report-only, your job to resolve here
