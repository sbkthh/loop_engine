---
name: grill-me
description: Structured spec intake interview to sharpen a plan or spec before editing.
disable-model-invocation: true
---

# Grill-Me: Spec Intake & Decision Packet

Use this whenever a spec is created or changed, and before editing `spec.md`.
The goal is to surface the decisions that matter without turning the user into
a sentence-by-sentence editor.

## Non-negotiable guardrails

- `spec.md` is the only authority. `<root>/.loop/spec-intake.md` is a working
  note for facts, unknowns, coverage, and decision packets — never cite it as
  the spec.
- Do not edit `spec.md` or add Requirements/Scenarios until the user has
  explicitly confirmed the concrete change points. Exception: an initial PRD
  bootstrap explicitly requested by the user may write PRD-derived draft
  artifacts; never expand beyond the PRD or confirmed decisions even there.
- Never invent facts, business rules, permissions, or external contracts.
  Every fact needs evidence: `path:line`, `PRD#section`, schema/table column,
  or interface ID.
- Ask only what the user must decide. Never ask something the PRD, code, or
  schema already answers.
- Never log ordinary discussion or guesses as user decisions.
- Never put credentials, secrets, or raw personal data in the intake or
  decision log; redact sensitive values.
- Never edit `.loop/state.json`, `.loop/prd_summary.json`, or
  `.loop/decisions.jsonl` directly. Use engine commands/permitted actions.

## Interaction modes

- **CLI / spec-session**: present a batch decision packet. Limit each batch to
  the 8 highest-priority blocking items; keep the rest queued in
  `.loop/spec-intake.md` and mention the remaining count. The user may reply
  `D1A D2B` or `D3 默认`; map only explicit answers.
- **WeCom (`--print` one turn)**: ask only ONE highest-priority blocking
  question per reply. Never dump a batch. Keep the full packet in
  `.loop/spec-intake.md`; the next message continues the interview.
- If a reply cannot be mapped to a decision ID, re-ask that item. Never guess
  or mark it decided.

## Phase 1 — Context reconnaissance (bounded)

Inspect only sources relevant to the PRD/module:

1. `.loop/prd_summary.json` and the full PRD at `prd_path`.
2. Project worktrees from `.loop/state.json` (`project_roots`): only files,
   classes, interfaces, jobs, and config named or directly referenced by the
   PRD. Use targeted grep/read, not a whole-repo scan.
3. Existing `spec.md`, implementation plan, and relevant history docs for the
   same change/module.
4. Feature switches, system parameters, and API contracts referenced by the
   PRD.
5. If the PRD names DB tables and a read-only lookup is available, inspect the
   schema; otherwise record it as unknown/external dependency.

Record evidence as `path:line`, `PRD#section`, `schema.table.column`, or an
interface ID. Stop when each coverage area has either evidence or a question.

## Phase 2 — Facts, unknowns, coverage matrix

Write or update `<root>/.loop/spec-intake.md` with:

- **Facts**: answer + evidence.
- **Unknowns / conflicts**: why unresolved, who/what can resolve it, impact.
- **Coverage matrix**: every row marked `已确认` (with evidence), `待决策`
  (with D-id), or `不适用` (with reason):

| Area | Status | Evidence / D-id |
|---|---|---|
| 目标与范围（含非目标） | | |
| 角色与权限 | | |
| 主流程 | | |
| 业务规则与状态 | | |
| 数据状态与生命周期 | | |
| 接口与契约 | | |
| 存量兼容与开关 | | |
| 异常与验收 | | |
| 非功能（性能/并发/幂等/审计） | | |

Small requirements may mark areas `不适用` with a reason; never silently skip
them. Preserve existing unresolved decisions if the file already exists.

## Phase 3 — Draft, audit, decision packet

1. Produce the initial spec draft (new work via `prd-to-spec`; edits: propose
   concrete change points only, do not write them yet).
2. Audit the draft:
   - verify/fill the coverage matrix;
   - run the deterministic audit:
     `python3 ~/loop_engine/scripts/spec_audit.py --spec "<spec_path>"`
     (use the repository's `scripts/spec_audit.py` if the path differs); record
     facts and findings;
   - check multi-perspective gaps: permissions/roles, state transitions,
     idempotency/repeat, timeout/rollback, legacy/switch compatibility,
     interface contract, acceptance data, non-functional requirements.
3. Classify every open item:
   - **Fact** — answered by code/PRD/schema; do not ask; record fact + evidence.
   - **High-confidence derivation** — default + evidence; record as
     `ai_assumption` (`status=assumed`, `decided_by=ai`); mention it in the
     summary; user may overturn it later.
   - **Must-ask decision** — business rule, scope, permission, external
     contract, irreversible choice, or conflict; put it in the decision packet.
     Default `blocking=true` unless clearly non-blocking.
   - **External dependency** — record owner and blocking level; use
     `status=deferred` if not blocking.
4. Decision packet item format:

```text
D<number> [阻塞/非阻塞] 问题
- 选项: A ... / B ...
- 推荐: A（理由）
- 影响: ...
- 可逆: 是/否
- 证据/关联: ...
```

Ask only blocking items. Assumptions stay out of the user's way but must be
logged.

## Phase 4 — Resolve decisions, finalize, record

1. Apply only explicit user answers. If an answer is ambiguous, re-ask; never
   guess.
2. Before editing `spec.md`, list the concrete change points
   (Requirement/Scenario/field/API) and get explicit confirmation for each.
   Never add or append unconfirmed Requirements/Scenarios.
3. Update the spec/draft; re-run `spec_audit.py`; all blocking items must be
   resolved before requesting SCORE.
4. Record decisions with the engine CLI (never hand-edit the log):

```bash
loop_engine decision-add --root "<root>" --stdin <<'JSON'
{
  "module": "<change_id>/<module_name>",
  "source": "ai_elicited",
  "type": "business_rule",
  "question": "...",
  "options": ["A ...", "B ..."],
  "chosen": "A ...",
  "recommendation": "A ...",
  "decided_by": "user",
  "via": "cli",
  "blocking": true,
  "status": "decided",
  "refs": ["spec-intake.md#D1"],
  "note": "..."
}
JSON
```

   - User volunteered the decision: `source=user_initiated`
   - G asked and user chose: `source=ai_elicited`
   - AI default assumption: `source=ai_assumption`, `status=assumed`,
     `decided_by=ai`
   - Implementation/review discovery: `source=implementation_discovery`
   - Deferred: `status=deferred`
   - Use `via=wecom` in WeCom one-question mode, `via=cli` in CLI.
5. Update `.loop/spec-intake.md`: matrix statuses, chosen answers, assumptions,
   unresolved items. Report decisions made, assumptions, deferred/external
   items, and the next step (SCORE or pending decisions).

## Output discipline

- Do not dump the whole coverage matrix or internal reasoning unless asked.
  Summarize counts and ask/link decisions.
- Keep the user's replies short and decision-focused; batch only in CLI mode.
- Restate a decision's chosen option and impact when asking for confirmation.
