"""DirectiveBuilder: generate self-contained directives JSON per action."""

import json
import os

from constants import (
    SCORE, CLASSIFY_CHANGE, MAKER_STEP0, MAKER_STEP1_RED,
    MAKER_STEP2_GREEN, CHECKER, MAKER_FIX, CODE_REVIEW, CODE_REVIEW_FIX,
    ALIGN_DOCS, CONTEXT_FILE,
)
from spec_utils import (
    derive_spec_path, derive_plan_path, read_test_command,
    read_checker_test_command, read_maker_test_command,
    coerce_roots, read_test_commands,
    read_checker_test_commands, read_maker_test_commands,
    find_spec_baseline,
)

# 只有会真正连库/跑验证的步骤才注入 context.json：MAKER 写码要连库取配置、
# CHECKER 校验要对真实数据。SCORE/CLASSIFY/CODE_REVIEW/ALIGN_DOCS 这些不碰
# 数据库的步骤注入它只会白烧 token、并误导 agent（这些步骤根本无需环境信息）。
_ENV_ACTIONS = frozenset({
    MAKER_STEP0, MAKER_STEP1_RED, MAKER_STEP2_GREEN, MAKER_FIX, CHECKER,
})


def _format_run_hint(cmds_by_repo, project_roots, verb="Run"):
    """Compose a single-repo or multi-repo 'run these commands' sentence for
    directive instructions. Single-repo keeps the legacy phrasing."""
    if len(project_roots) == 1:
        repo = project_roots[0]
        cmd = cmds_by_repo.get(repo, "mvn test")
        return f"{verb} '{cmd}' to get baseline test results."
    lines = [f"{verb} the scoped command in EACH repository:"]
    for repo in project_roots:
        lines.append(f"  - {repo}: '{cmds_by_repo.get(repo, 'mvn test')}'")
    lines.append("All repositories must be green before proceeding.")
    return "\n".join(lines)


def _append_per_repo_block(cmds_by_repo, project_roots):
    """Suffix block appended to instructions text when the module is bound
    to more than one repo. Empty string for single-repo (zero regression)."""
    if len(project_roots) <= 1:
        return ""
    lines = ["\nPer-repo scoped commands:"]
    for repo in project_roots:
        lines.append(f"  - {repo}: '{cmds_by_repo.get(repo, 'mvn test')}'")
    return "\n".join(lines)


def build(action, module_key, module, root_dir=".", rejected_drafts=None,
          accepted_drafts=None):
    change_id = module["change_id"]
    module_name = module["module_name"]
    spec_path = derive_spec_path(change_id, module_name, root_dir)
    plan_path = derive_plan_path(change_id, module_name, root_dir)
    raw_roots = module.get("project_roots")
    if raw_roots is None:
        raw_roots = module.get("project_root") or root_dir
    project_roots = [
        r if os.path.isabs(r) else os.path.normpath(os.path.join(root_dir, r))
        for r in coerce_roots(raw_roots)
    ]
    project_root = project_roots[0]
    cmd_by_repo = read_test_commands(project_roots)
    test_cmd = cmd_by_repo[project_root]
    spec_hash = module.get("spec_hash", "")
    attempt = module.get("maker_attempt", 0)
    # Delta-scoped steps must diff against the PREVIOUS spec version. A bare
    # hash is not diffable — resolving it to a file is what keeps MAKER_STEP0
    # from silently degrading to "newest backup, which is the current spec".
    prev_spec_path = find_spec_baseline(
        root_dir, module_name, module.get("prev_spec_hash", ""))

    base = {
        "action": action,
        "module": module_key,
        "attempt": attempt,
        "project_root": project_root,
        "project_roots": project_roots,
        "directives": {
            "spec_path": spec_path,
            "context": {
                "spec_hash": spec_hash,
                "project_root": project_root,
                "project_roots": project_roots,
            },
        },
    }
    d = base["directives"]

    if action == SCORE:
        d["instructions"] = (
            "Read the ENTIRE spec file fresh from line 1 to the end before "
            "scoring — even if you scored an earlier version in this session; "
            "the file may have changed. Do NOT rely on prior session memory, "
            "a diff, or targeted grep alone.\n"
            "Score it on 5 dimensions:\n"
            "1. Scenario coverage (>=5 well-formed Scenarios = strong; 0 = disqualifying)\n"
            "2. Field definition completeness (field tables with non-empty type/source/constraint)\n"
            "3. API contract completeness (HTTP method, request body, response defined)\n"
            "4. Exception scenario coverage (~20%+ of Scenarios are failures/errors)\n"
            "5. Unambiguous markers (count TBD/待定/TODO/待确认 markers; @HumanDecision does NOT count)\n"
            "Hard floor: 0 Scenarios, no field table, or API missing HTTP method = cap <90.\n"
            "Audit exhaustively, not by sampling: inspect EVERY Scenario block, "
            "rule paragraph, table/field reference, and API. List ALL gaps you "
            "find in this single pass — do not stop after the first blocking "
            "issue. The user fixes all reported gaps in one batch, so every "
            "missed gap costs another round.\n"
            "Then run cross-consistency gate (check every pair, not only the changed lines):\n"
            "- Scenario steps → field table (orphan references = FAIL)\n"
            "- API request/response → field table (mismatched = FAIL)\n"
            "- Exception triggers → main flow preconditions (contradiction = FAIL)\n"
            "Any cross-ref failure caps score at 85.\n"
            "Before writing the result, self-check your findings: every "
            "Scenario's referenced fields/APIs exist in their tables, every "
            "rule/branch has a Scenario, every API has method/request/response, "
            "every exception trigger agrees with main-flow preconditions. Add "
            "anything this check surfaces to the matching dimension."
        )
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"score": 87, "cross_consistency": "FAIL", '
            '"cross_consistency_detail": "spec.md:342 的分支判定依赖 '
            'callbackType，但 :338 请求体表未定义该字段", '
            '"dimensions": {"scenario_coverage": "spec.md:101 未定义取数失败'
            '时的降级口径；spec.md:434 未定义 SKU+仓位 键冲突的处置", '
            '"field_completeness": "ok", "api_contract": "ok", '
            '"exception_coverage": "ok", "ambiguity_markers": 3}}\n'
            "score: 0-100 integer. cross_consistency: PASS or FAIL "
            "(FAIL when any cross-ref check fails; score is then capped at 85).\n"
            "cross_consistency_detail: omit when PASS. When FAIL, list every "
            "contradiction found (one sentence each, separated by ；); each "
            "names both sides with their spec.md line refs — this is the only "
            "explanation of the cap the user ever sees.\n"
            "dimensions: for every dimension that has ANY gap, list ALL "
            "concrete gaps found in your full sweep in Chinese (exactly which "
            "scenario/field/API/edge case is missing or contradicts); write "
            "\"ok\" ONLY when the dimension has zero gaps. Do not report just "
            "one representative gap — a missed gap forces another round. "
            "Gap discipline — do NOT restate what passed (no 达标 / 本维度 ok "
            "clauses); start each gap with its spec.md line ref; keep each gap "
            "under 100 chars; separate gaps with ；.\n"
            "ambiguity_markers: count of TBD/TODO/待定/待确认 markers."
        )

    elif action == CLASSIFY_CHANGE:
        old_hash = module.get("prev_spec_hash", "")
        baseline_path = prev_spec_path
        baseline_note = ""
        # 基线在 PARTIAL 期登记，从未交付，不能当实现边界：连续两次登记
        # 会让第二次把大改（如实现搬家）吞成最后一处小改而判轻量、跳过
        # TDD。以最近一次 SYNCED 的归档快照为基线（与 MAKER_STEP0 的
        # whole-spec 口径一致）。
        if (module.get("ever_synced")
                and not module.get("prev_spec_was_synced")):
            synced_snapshot = module.get("synced_spec_snapshot", "")
            if not (synced_snapshot and os.path.isfile(synced_snapshot)):
                synced_snapshot = find_spec_baseline(
                    root_dir, module_name, module.get("synced_spec_hash", ""))
            if synced_snapshot and os.path.isfile(synced_snapshot):
                baseline_path = synced_snapshot
                old_hash = module.get("synced_spec_hash", old_hash)
                baseline_note = (
                    "Baseline is the last SYNCED snapshot: the registered "
                    "previous version was never delivered (module was PARTIAL "
                    "at registration), so every change since that SYNCED "
                    "snapshot is in scope for classification.\n")
        d["instructions"] = (
            "Read the spec file. Compare with the previous version (hash changed).\n"
            "Baseline: `context.prev_spec_path` holds the previous spec content "
            "(its md5 equals context.old_hash); when it is empty there is no "
            "earlier version on disk and the change counts as new/unknown, so "
            "classify it as 重量.\n"
            + baseline_note +
            "Classify the change magnitude:\n"
            "- 轻量 (lightweight): typo, constraint tweak, field rename, "
            "enum value add, comment/format\n"
            "- 重量 (heavy): new Scenario/field/API, business logic change, "
            "interface call-mode change"
        )
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"magnitude": "轻量", "reason": "brief explanation"}\n'
            "magnitude must be exactly 轻量 or 重量."
        )
        d["context"]["old_hash"] = old_hash
        d["context"]["prev_spec_path"] = baseline_path

    elif action == MAKER_STEP0:
        d["plan_path"] = plan_path
        # ever_synced, not the baseline's existence, decides delta vs whole:
        # spec edits before a module's first run leave a diffable text baseline
        # while no code was ever delivered, and scoping to that diff declares
        # the untouched clauses already shipped. prev_spec_was_synced extends
        # that to rapid consecutive edits: a version registered while PARTIAL
        # was never implemented either, so its rules are in scope, not
        # "prev window deviations".
        if (prev_spec_path and module.get("ever_synced")
                and module.get("prev_spec_was_synced")):
            scope = (
                "Scope: ONLY the current spec change. Diff the spec against "
                "`context.prev_spec_path` (the previous version, its md5 "
                "equals context.prev_spec_hash) to identify what THIS change "
                "requires. The plan must include ONLY tasks required by this "
                "change.\n"
                "Pre-existing spec↔code deviations NOT introduced by this "
                "change are OUT OF SCOPE: do NOT list them as tasks, do NOT "
                "plan fixes for them — the CHECKER detects them "
                "independently.\n"
            )
        else:
            if not prev_spec_path:
                reason = ("context.prev_spec_path is empty, so no previous spec "
                          "version is recoverable and the delta of this change "
                          "cannot be established")
            elif not module.get("ever_synced"):
                reason = ("this module has never reached SYNCED, so a previous "
                          "spec version on disk is only a text baseline — "
                          "unchanged wording is NOT evidence that any of it "
                          "was delivered")
            else:
                reason = ("the baseline version was registered but never "
                          "delivered: the module was still un-SYNCED when that "
                          "version was recorded, so its rules were never "
                          "implemented — unchanged wording in the baseline is "
                          "NOT evidence that any of it shipped")
            scope = (
                "Scope: the WHOLE spec — " + reason + ". The out-of-scope "
                "exemption does NOT apply: plan every spec requirement "
                "against the current code, including gaps a previous round "
                "left open. State '按全量 spec 规划（基线不可得或从未交付）' in "
                "the plan's §0 so the reviewer can tell why this run is "
                "broad.\n"
            )
        d["instructions"] = (
            "Planning Mode. Read the spec file and AGENTS.md.\n"
            + scope +
            "CRITICAL — project roots: this module may be bound to MULTIPLE "
            "repositories (see `context.project_roots` below). Every file "
            "path in the plan MUST be qualified by the repo it belongs to; "
            "if a change spans two repos, split it into one plan entry per "
            "repo. Do NOT guess paths from training data. Prefer the "
            "worktree layout `<root_dir>/<project_name>/...` when present, "
            "else the source repo path.\n"
            "Generate an implementation plan at the plan_path. The plan must include:\n"
            "- File list: each file to create/modify with its absolute path under one of the project_roots\n"
            "- Class responsibilities: one sentence per class\n"
            "- Data flow: Controller → Service → DAO → DB\n"
            "- TDD classification table: each method marked 'must TDD' or 'skip' with reason\n"
            "- File ownership matrix: which files belong to which task, no overlap\n"
            "- Test strategy: what each test class covers\n"
            "EVIDENCE RULE — every '已有/无需变更' claim (existing behavior "
            "you are NOT changing) SHOULD cite code evidence as "
            "`FilePath.java:line` (e.g. `PurchasePlanServiceImpl.java:810`) "
            "on the SAME line, so the STEP1 audit can verify it. Verify each "
            "claim against the real code with grep/read BEFORE writing it. "
            "Spec line citations (spec.md:NN) do NOT count as evidence.\n"
            "EVIDENCE PATH FORM — the cited FilePath is resolved against "
            "each entry in `context.project_roots` below. Bare file names "
            "like `Foo.java:10` FAIL when the file is not directly under a "
            "project_root (multi-module or multi-repo layouts). Use an "
            "absolute path (`/Users/.../module/src/main/java/x/Foo.java:10`) "
            "or a path prefixed by its owning repo and module directory "
            "(`<project_name>/src/main/java/x/Foo.java:10`, e.g. "
            "`zkh-opc-sna-manager/src/main/java/x/Foo.java:10`). When a "
            "module spans multiple repos, every citation must make the repo "
            "explicit — never leave it ambiguous. Never cite a file that "
            "does not exist on disk.\n"
            "EVIDENCE WORDING — do NOT use '已有' or '无需变更' as section "
            "headers or lead-in phrases (e.g. a bare line "
            "'> 已有/无需变更（附证据）：' is ambiguous). Only use the words "
            "on concrete item lines, each carrying its file:line reference.\n"
            "Do NOT write any test or implementation code."
        )
        d["context"]["prev_spec_hash"] = module.get("prev_spec_hash", "")
        d["context"]["prev_spec_path"] = prev_spec_path
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"status": "SUCCESS", "plan_path": "' + plan_path + '"}\n'
            "status: SUCCESS or FAILED. plan_path: absolute path of the plan file written."
        )

    elif action == MAKER_STEP1_RED:
        plan_ref = module.get("plan_path") or plan_path
        d["plan_path"] = plan_ref
        plan_ref_abs = (plan_ref if os.path.isabs(plan_ref)
                        else os.path.join(root_dir, plan_ref))
        cmds_by_repo = read_maker_test_commands(
            cmd_by_repo, project_roots, plan_ref_abs)
        maker_cmd = cmds_by_repo.get(project_root, test_cmd)
        d.setdefault("context", {})["test_command"] = maker_cmd
        d["context"]["test_commands_by_repo"] = cmds_by_repo
        multi_prefix = "" if len(project_roots) == 1 else (
            "RED phase covers EVERY bound repo; iterate the run-per-repo "
            "commands below and gather all failures into one report.\n")
        d["instructions"] = (
            "TDD RED Mode. Read the spec file and the plan file.\n" + multi_prefix +
            "AUDIT STEP — before writing tests, find every '已有/无需变更' "
            "claim in the plan, read the cited file:line evidence if "
            "present, and verify the code actually implements the claimed "
            "behavior. If a claim has no citation or its evidence does NOT "
            "hold (file/line wrong or behavior absent), locate the relevant "
            "code yourself with grep/read and treat the claim as a GAP: "
            "include it in this change's test coverage and list it in "
            "gap_audit with verified: false. Do not silently trust the "
            "plan's claims.\n"
            "Write test classes for all 'must TDD' methods from the plan's classification table.\n"
            "Run ONLY the new tests: '" + maker_cmd + " -Dtest=<the test classes you wrote> "
            "-Dsurefire.failIfNoSpecifiedTests=false -DfailIfNoTests=false'. "
            "Tests MUST fail with assertion failures (not compile errors).\n"
            "Do NOT write any implementation code (src/main).\n"
            "If the plan's classification table has NO 'must TDD' methods (all entries are "
            "'skip' because tests already exist), do NOT write new tests: run the full '"
            + maker_cmd + "' WITHOUT the -Dtest filter, confirm those tests pass, and "
            "declare 'tdd_skip: true' in TDD_RED_EVIDENCE."
            + _append_per_repo_block(cmds_by_repo, project_roots)
        )
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"status": "SUCCESS", "plan_path": "' + (module.get('plan_path') or plan_path) + '",\n'
            ' "tdd_red_evidence": {"test_files_written": ["/abs/path/Test.java"],\n'
            '  "red_test_output": "Tests run: 5, Failures: 5 ...",\n'
            '  "red_confirmed": true, "tdd_skip": false},\n'
            ' "gap_audit": [{"plan_item": "C1", "evidence": "PurchasePlanServiceImpl.java:810",\n'
            '   "verified": true, "note": "brief"}]}\n'
            "gap_audit: one entry per '已有/无需变更' claim in the plan "
            "(same count as claims; empty array only when the plan has no "
            "claims). evidence: the plan's file:line citation. verified: "
            "true when the code really implements it, false when the claim "
            "does NOT hold and you are converting it into a GAP.\n"
            "tdd_skip: true ONLY when the plan's classification table has no "
            "'must TDD' methods (then red_confirmed: true, test_files_written: [])."
        )

    elif action == MAKER_STEP2_GREEN:
        plan_ref = module.get("plan_path") or plan_path
        d["plan_path"] = plan_ref
        plan_ref_abs = (plan_ref if os.path.isabs(plan_ref)
                        else os.path.join(root_dir, plan_ref))
        cmds_by_repo = read_maker_test_commands(
            cmd_by_repo, project_roots, plan_ref_abs)
        maker_cmd = cmds_by_repo.get(project_root, test_cmd)
        d.setdefault("context", {})["test_command"] = maker_cmd
        d["context"]["test_commands_by_repo"] = cmds_by_repo
        d["instructions"] = (
            "TDD GREEN Mode. Read the spec, plan, and test files from Step 1.\n"
            "Write implementation code. Do NOT modify test assertions.\n"
            f"Run '{maker_cmd}'. All tests must pass.\n"
            "The scoped test only covers the plan's modules; run 'mvn clean compile' "
            "at the project root to verify the FULL project still compiles.\n"
            "While iterating on failures you may narrow the run to the failing tests: '"
            + maker_cmd + " -Dtest=<failing test classes> "
            "-Dsurefire.failIfNoSpecifiedTests=false -DfailIfNoTests=false'; "
            "the final test_results evidence MUST come from the full '" + maker_cmd + "' run.\n"
            "Never run 'mvn compile' or 'mvn test' without clean first.\n"
            "Max 3 retries on failure (fix impl, not tests)."
            + _append_per_repo_block(cmds_by_repo, project_roots)
        )
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"status": "SUCCESS", "plan_path": "' + (module.get('plan_path') or plan_path) + '",\n'
            ' "files_created": ["/abs/path/Foo.java"],\n'
            ' "files_modified": ["/abs/path/Bar.java"],\n'
            ' "test_results": {"class_name": "FooTest", "total": 7, '
            '"passed": 7, "failed": 0, "errors": 0},\n'
            ' "blockers": "none", "human_decisions": 0}\n'
            "status: SUCCESS, PARTIAL, or FAILED. files_created/files_modified: "
            "absolute paths. blockers: 'none' or a description. "
            "human_decisions: count of decisions that need human input."
        )

    elif action == CHECKER:
        d["plan_path"] = module.get("plan_path") or plan_path
        changed_files = (module.get("files_created", [])
                         + module.get("files_modified", []))
        cmds_by_repo = read_checker_test_commands(
            cmd_by_repo, project_roots, changed_files)
        # Back-compat singular view: first repo's scoped command (or unscoped
        # base if no files match — read_checker_test_command handles that).
        checker_cmd = cmds_by_repo.get(project_root, test_cmd)
        d.setdefault("context", {})["test_command"] = checker_cmd
        d["context"]["test_commands_by_repo"] = cmds_by_repo
        run_hint = _format_run_hint(cmds_by_repo, project_roots)
        per_repo_note = (
            "" if len(project_roots) == 1 else
            "When changed files span multiple repos, each repo's command is "
            "`-pl <modules>` scoped to the modules touched IN THAT REPO. Do "
            "NOT combine repos into one `-pl` list — a single mvn reactor "
            "cannot span worktrees. Run each command with `cwd` set to its "
            "own repo path.\n"
        )
        d["instructions"] = (
            "Verify spec-plan-code three-way consistency.\n"
            "Read the spec file, plan file, and the changed files listed in "
            "context (files_created / files_modified).\n"
            f"{run_hint}\n"
            + per_repo_note +
            "Check: field existence, method signatures, line references, module dependencies,\n"
            "type consistency, import completeness, task status, cross-plan dependencies.\n"
            "CRITICAL — volatile doc references are INFO, never gray-list:\n"
            "  plan.md / design.md prose often cites CODE line numbers "
            "(e.g. Foo.java:213), test counts, or a 'current baseline' "
            "stat. These shift on every refactor and go stale constantly. "
            "A stale cited line number / test count / diff-size inside "
            "plan.md or design.md is a documentation artifact, NOT a "
            "spec↔code inconsistency — classify it as INFO. Only escalate "
            "a plan/design item to SOFT_WARNING when the *described "
            "behavior* actually contradicts the code or spec. Never block "
            "SYNCED on anchor/baseline drift; re-flagging it each round "
            "never converges.\n"
            "CRITICAL — field-by-field spec↔code comparison:\n"
            "  For every field in the spec's field table, verify the corresponding "
            "code class/DTO/entity has the EXACT same field name (not just similar).\n"
            "  A renamed field (spec field 'X' vs code field 'Y') is a HARD_ERROR.\n"
            "  A field present in spec but absent in code is a HARD_ERROR.\n"
            "  This is your primary check — do NOT skip it even if tests pass.\n"
            "CRITICAL — this may be a 轻量 path (field rename, enum add, comment/format), "
            "where CHECKER is the ONLY gate before SYNCED (no MAKER TDD loop follows).\n"
            "  A missed discrepancy means wrong code merges silently.\n"
            "  If you are unsure whether a mismatch is intentional, report it "
            "as SOFT_WARNING rather than staying silent.\n"
            "CRITICAL — retry/repair safety: if this is a retry (previous output "
            "had format issues), re-read all files fresh. Do NOT weaken your "
            "analysis — inconsistencies you miss here get silently merged to SYNCED.\n"
            "Classify each discrepancy as HARD_ERROR (compile/logic failure),\n"
            "SOFT_WARNING (logic error/description inaccurate), or INFO (precision suggestion).\n"
            "Do NOT modify any files.\n"
            "IMPORTANT: All descriptions MUST be written in Chinese."
            + _append_per_repo_block(cmds_by_repo, project_roots)
        )
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"status": "INCONSISTENT",\n'
            ' "discrepancy_count": 3, "hard_error_count": 1, '
            '"soft_warning_count": 1, "info_count": 1,\n'
            ' "discrepancies": [\n'
            '  {"severity": "HARD_ERROR", "type": "test-coverage", '
            '"description": "src/Foo.java:42 ..."},\n'
            '  {"severity": "SOFT_WARNING", "type": "plan deviation", '
            '"description": "..."},\n'
            '  {"severity": "INFO", "type": "precision", '
            '"description": "..."}\n'
            ' ],\n'
            ' "test_results": {"class_name": "FooTest", "total": 7, '
            '"passed": 7, "failed": 0, "errors": 0},\n'
            ' "coverage": {"tested": 5, "total": 6}}\n'
            "CRITICAL: test_results.class_name is REQUIRED. If the test "
            "framework does not provide a class name, write "
            "'\"class_name\": \"unknown\"'. Omitting class_name will trigger "
            "a format error and rerun.\n"
            "Counts must exactly match the discrepancies array: "
            "discrepancy_count = array length, hard_error_count = number of "
            "HARD_ERROR items, etc. severity must be exactly one of "
            "HARD_ERROR, SOFT_WARNING, INFO. description must include file:line."
        )
        d["context"]["files_created"] = module.get("files_created", [])
        d["context"]["files_modified"] = module.get("files_modified", [])
        d["context"]["test_command"] = checker_cmd

    elif action == MAKER_FIX:
        d["plan_path"] = module.get("plan_path") or plan_path
        hard_errors = module.get("hard_errors", [])
        accepted_lines = "\n".join(
            f"- [{a.get('id')}] {a.get('summary', '')}" for a in (accepted_drafts or [])
        ) if accepted_drafts else ""
        if hard_errors and accepted_lines:
            fix_items = (
                "Fix these discrepancies:\n"
                "HARD_ERROR (spec says code is wrong):\n"
                + "\n".join(f"  [{e.get('type','?')}] {e.get('description','')}"
                           for e in hard_errors)
                + "\nSOFT_WARNING (user accepted these gray-list items):\n"
                + accepted_lines
            )
        elif hard_errors:
            fix_items = (
                "Fix these HARD_ERROR discrepancies:\n"
                + "\n".join(f"  [{e.get('type','?')}] {e.get('description','')}"
                           for e in hard_errors)
            )
        elif accepted_lines:
            fix_items = (
                "Fix these gray-list items the user accepted:\n" + accepted_lines
            )
        else:
            fix_items = "No specific discrepancies reported."
        d["instructions"] = (
            "Fix Mode.\n"
            "Do NOT redesign, add features, or modify spec files.\n"
            "If fix requires test changes: mini TDD cycle (RED first, then GREEN).\n"
            f"{fix_items}\n"
            "Run 'mvn compile -DskipTests' to verify compilation."
        )
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"status": "SUCCESS",\n'
            ' "fixed_items": ["fixed item description"],\n'
            ' "remaining_items": ["unfixed item description"],\n'
            ' "files_created": ["/abs/path/NewTest.java"],\n'
            ' "files_modified": ["/abs/path/Foo.java"],\n'
            ' "build_result": "BUILD SUCCESS"}\n'
            "status: SUCCESS or FAILED. "
            'build_result: exactly "BUILD SUCCESS" or "BUILD FAILURE", '
            "no annotations.\n"
            "files_created / files_modified: every file this fix actually "
            "edited, absolute paths, test files included — declare them even "
            "when the plan does not list them."
        )
        d["context"]["hard_errors"] = hard_errors
        d["context"]["accepted_warnings"] = (accepted_drafts or [])
        d["context"]["test_command"] = test_cmd

    elif action == CODE_REVIEW:
        d["plan_path"] = module.get("plan_path") or plan_path
        d["instructions"] = (
            "Review the code changes for production readiness.\n"
            "Check: logic bugs, security, architecture, test soundness, spec-Scenario coverage.\n"
            "Classify each issue as Critical, Important, or Minor.\n"
            "Do NOT modify any files."
        )
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"issues": [\n'
            '  {"severity": "critical", '
            '"text": "src/Foo.java:42 — description"},\n'
            '  {"severity": "important", "text": "..."}\n'
            ' ]}\n'
            "severity must be exactly one of critical, important, minor. "
            "Empty array (\"issues\": []) when no issues found."
        )
        d["context"]["files_created"] = module.get("files_created", [])
        d["context"]["files_modified"] = module.get("files_modified", [])

    elif action == CODE_REVIEW_FIX:
        d["plan_path"] = module.get("plan_path") or plan_path
        review_issues = module.get("review_issues", [])
        d["instructions"] = (
            "Fix Mode. Fix the reported Critical and Important review issues.\n"
            "Do NOT add new features or modify spec files.\n"
            "Run 'mvn compile -DskipTests' to verify compilation."
        )
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"status": "SUCCESS",\n'
            ' "fixed_items": ["fixed item description"],\n'
            ' "remaining_items": ["unfixed item description"],\n'
            ' "files_created": ["/abs/path/NewTest.java"],\n'
            ' "files_modified": ["/abs/path/Foo.java"],\n'
            ' "build_result": "BUILD SUCCESS"}\n'
            "status: SUCCESS or FAILED. "
            'build_result: exactly "BUILD SUCCESS" or "BUILD FAILURE", '
            "no annotations.\n"
            "files_created / files_modified: every file this fix actually "
            "edited, absolute paths, test files included — a review fix often "
            "lands outside the plan, and undeclared files stay out of the "
            "final test scope."
        )
        d["context"]["review_issues"] = review_issues
        d["context"]["test_command"] = test_cmd

    elif action == ALIGN_DOCS:
        d["plan_path"] = module.get("plan_path") or plan_path
        changed_files = (module.get("files_created", [])
                         + module.get("files_modified", []))
        rejected = rejected_drafts or []
        rejected_lines = "\n".join(
            f"- [{r.get('id')}] {r.get('summary', '')}" for r in rejected
        )
        d["instructions"] = (
            "The user rejected checker warnings — the code is correct, "
            "but documents are outdated.\n"
            "Read the code files listed below (files_created / files_modified). "
            f"Update {spec_path}, design.md (or create if missing), and plan.md "
            "to accurately reflect the actual implementation.\n"
            "Document split:\n"
            f"- {spec_path}: contract-level information ONLY — field tables "
            "(types, constraints, sources), API signatures, state machines, "
            "business rules, Scenario steps. Do NOT write implementation "
            "details into it. It is the ONLY spec file you may write — never "
            "touch another change's spec or the domain main spec.\n"
            "- design.md: implementation details — transaction boundaries, "
            "IO locations (e.g. OSS download before @Transactional), algorithm "
            "parameters, technical decisions, data flow, rationale. Located at "
            f"openspec/changes/{change_id}/design.md. Create it if it does not "
            "exist.\n"
            "- plan.md: update task descriptions, file references, file "
            "ownership matrix, data flow, and TDD classifications if they "
            "are out of date.\n"
            "Rejected warnings you MUST resolve:\n"
            f"{rejected_lines or '(none listed)'}\n"
            "For each rejected warning, determine which document it belongs to:\n"
            "- Contract delta (field type, API signature, Scenario, state "
            "machine, business rule) → update spec.md\n"
            "- Implementation detail (transaction boundary, IO location, "
            "algorithm parameter, technical decision) → write into design.md\n"
            "In both cases the code wins: change the document to match the "
            "EXACT code behavior. Do NOT keep text that still contradicts "
            "the code.\n"
            "Rules:\n"
            "- Do NOT modify any code files.\n"
            "- IMPORTANT: All descriptions MUST be written in Chinese.\n"
            "- Keep the original structure and level of detail."
        )
        d["output_format"] = (
            "Write to .loop/result.md ONLY a single JSON object — no markdown, "
            "no code fences, no commentary:\n"
            '{"status": "SUCCESS",\n'
            ' "updated_files": ["openspec/changes/.../spec.md", '
            '"openspec/changes/.../design.md"],\n'
            ' "alignment_report": [{"id": 8, "aligned": true, '
            '"note": "spec L111 changed 15000 -> 2000"}]}\n'
            "status: SUCCESS or FAILED. "
            "updated_files: relative paths of spec.md, design.md, and/or "
            "plan.md files updated. "
            "alignment_report: one entry per rejected warning id; "
            "aligned=false only when the warning was not applicable "
            "and explain why in note."
        )
        d["context"]["files_created"] = module.get("files_created", [])
        d["context"]["files_modified"] = module.get("files_modified", [])
        d["context"]["rejected_drafts"] = rejected

    # 环境上下文（数据库/Nacos/网关）只对会真正连库/跑验证的 MAKER/CHECKER
    # 步骤注入；gitignored，setup 时可选写入。agent 侧由 LOOP_AGENT_PROMPT 告知用法。
    if action in _ENV_ACTIONS:
        ctx_path = os.path.join(root_dir, CONTEXT_FILE)
        if os.path.exists(ctx_path):
            try:
                with open(ctx_path) as f:
                    d["context"]["environment"] = json.load(f)
            except (OSError, ValueError) as e:
                d["context"]["environment_error"] = f"invalid context.json: {e}"

    return base
