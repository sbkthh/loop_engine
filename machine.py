"""StateMachine: deterministic routing, retry, and state transitions."""

import os
import sys
import json
import re
import shlex
import shutil
import time
import logging
import datetime
import subprocess

from constants import (
    SYNCED, PARTIAL, READY, NEEDS_REFINEMENT, BLOCKED, DRAFT,
    SCORE, CLASSIFY_CHANGE, MAKER_STEP0, MAKER_STEP1_RED,
    MAKER_STEP2_GREEN, CHECKER, MAKER_FIX, CODE_REVIEW, CODE_REVIEW_FIX,
    ALIGN_DOCS, STATUS_TABLE,
    SCORE_THRESHOLD, MAX_MAKER_ATTEMPTS, MAX_REVIEW_FIX_CYCLES,
    TRACE_RETENTION, AUDIT_RETENTION, SCORE_HISTORY_RETENTION,
    MAX_GRAY_DRAFTS, RESULT_FILE, SCORE_SAMPLE_FILE,
    FINAL_TEST_TIMEOUT_SECONDS,
)
from state import StateManager
from spec_utils import (discover_modules, compute_spec_hash,
                        compute_spec_norm_hash, compute_plan_hash,
                        derive_spec_path, derive_plan_path, resolve_project_root,
                        coerce_roots, read_test_commands,
                        read_synced_test_commands,
                        count_plan_existing_claims, _files_by_repo,
                        worktree_fingerprint, regate_refusal,
                        module_repo_roots)
from parser import (
    parse_maker_output, parse_checker_output,
    parse_score, parse_classify_change, parse_code_review,
    parse_align_docs,
)
import directives
import report
import spec_facts
import decisions

logger = logging.getLogger("loop")

_SYNCED = "_SYNCED_"
_GRAY_LIST = "_GRAY_LIST_"
_SCORE_SAMPLE_PENDING = "_SCORE_SAMPLE_PENDING_"

# Bedrock: "no inconsistency merges". SYNCED may only be reached through a
# handler that re-verified the CURRENT code (CHECKER, or CODE_REVIEW which is
# read-only and inherits the code a passing CHECKER just approved). Handlers
# in this set mutate src/test code, so emitting _SYNCED from one would ship
# the last edit without a spec↔code↔plan re-check. commit() refuses such a
# transition (tripwire -> BLOCKED) so no handler can bypass CHECKER now or in
# the future.
CODE_EDIT_ACTIONS = {MAKER_STEP1_RED, MAKER_STEP2_GREEN, MAKER_FIX,
                     CODE_REVIEW_FIX}

# filename:lineno (or lineno range) inside a warning description, e.g.
# "StockStrategyMaterialExclusionRule.java:236". Used to suppress repeat
# checker findings for deviations the user already adjudicated as rejected.
_FINGERPRINT_RE = re.compile(
    r"([^/\s]+\.(?:java|py|ts|js|xml|go|rs|kt)):(\d+)(?:[-~–](\d+))?"
)


def _draft_fingerprints(drafts):
    fps = set()
    for d in drafts:
        fps.update(m.group(0)
                   for m in _FINGERPRINT_RE.finditer(d.get("summary", "")))
    return fps


def _union_paths(kept, added):
    """Order-preserving dedup union. A round's file footprint is accumulated,
    never assigned: a fix step's declaration list must not erase what MAKER
    already declared (or the SYNCED -pl scope goes blind to those files)."""
    out = list(kept or [])
    for p in added or []:
        if p and p not in out:
            out.append(p)
    return out


def _gray_resumable_module(state, only_key=None):
    """Return the parked module whose gray-list drafts are all adjudicated.

    A gray_list pause leaves the module at READY with _gray_resume set, while
    select_next_module ranks PARTIAL above READY — so newly registered specs
    starve the parked module indefinitely. Answered work must finish before
    new work starts, so this module jumps the queue."""
    for key, module in state.get("modules", {}).items():
        if only_key is not None and key != only_key:
            continue
        if not module.get("_gray_resume"):
            continue
        if any(d.get("status") == "pending" and d.get("module") == key
               for d in state.get("gray_drafts", [])):
            continue
        return key, module
    return None


# plan.md / design.md cite CODE line numbers, test counts and "current
# baseline" stats. Every MAKER_FIX / CODE_REVIEW_FIX refactor shifts them, so
# treating that drift as a gray-list finding never converges — the rejection
# fingerprint (file:line) itself moves, so suppression misses the next round
# and the same "锚点/用例数过期" re-surfaces forever. CHECKER is told to report
# these as INFO; this is the backstop that demotes any it still emits as
# SOFT_WARNING so they neither block SYNCED nor spawn gray drafts.
_DOC_REF_DOC = re.compile(r"plans?/|plan\.md|design\.md")
_DOC_REF_DRIFT = re.compile(
    r"锚点|行号|漂移|下移|失效|用例数|用例.{0,6}全绿|基线|实测|git diff|"
    r"增量规模|未同步|已过期|口径已变|数字.{0,4}过期")


def _is_doc_anchor_drift(desc, dtype=""):
    """True when a finding is about a plan/design doc's own stale cross-
    reference to code, not a real spec<->code semantic mismatch."""
    desc = desc or ""
    if not _DOC_REF_DOC.search(desc):
        return False
    return bool(_DOC_REF_DRIFT.search(desc)) or "line reference" in (dtype or "")


def resolve_gray_draft(sm, draft_id, decision, via=None):
    """Adjudicate one gray-list draft. Returns (changed, message)."""
    import scheduler  # lazy to keep machine importable without the scheduler
    if scheduler.is_locked(sm.root_dir):
        return False, ("需求正在执行（持有锁），暂不能裁决草稿；"
                       "等本次执行结束后再试。")
    state = sm.load()
    for d in state.get("gray_drafts", []):
        if d.get("id") == draft_id:
            if d.get("status") != "pending":
                return False, f"草稿 {draft_id} 已裁决（{d['status']}）"
            now = datetime.datetime.now().astimezone().isoformat(
                timespec="seconds")
            d["status"] = "accepted" if decision == "accept" else "rejected"
            d["decided_at"] = now
            sm.save(state)
            module = (state.get("modules") or {}).get(
                d.get("module") or "") or {}
            try:
                decisions.append(sm.root_dir, {
                    "ts": now,
                    "module": d.get("module", ""),
                    "source": "implementation_discovery",
                    "type": "other",
                    "question": d.get("summary", ""),
                    "options": ["accept", "reject"],
                    "chosen": d["status"],
                    "recommendation": "",
                    "decided_by": "user",
                    "via": via or "",
                    "blocking": True,
                    "status": "decided",
                    "spec_hash": module.get("spec_hash") or "",
                    "refs": [f"gray_draft:{draft_id}"],
                    "note": (f"gray_type={d.get('type_label')}"
                             if d.get("type_label") else ""),
                })
            except Exception as e:
                logger.warning("决策日志写入失败（不影响裁决）: %s", e)
            label = "接受" if decision == "accept" else "拒绝"
            return True, f"已{label}草稿 {draft_id}"
    return False, f"找不到草稿 {draft_id}"


def record_spec_change(state, key, module, new_hash, new_norm_hash=None):
    """Mark a module's spec as changed for the next loop cycle.

    Single writer for both next()'s scan and the chat-side SPEC_RESULT path:
    keeps prev_spec_hash as the delta baseline (CLASSIFY_CHANGE / MAKER_STEP0
    diff against it), clears the per-round file footprint, and moves the
    resume checkpoint to the entry action. Returns that action.
    """
    old_hash = module.get("spec_hash")
    # Whether the version now becoming the delta baseline was actually
    # implemented. Rapid consecutive edits register a PARTIAL spec that no
    # MAKER ever ran against; its rules must not become "prev window"
    # deviations in the next plan.
    baseline_delivered = module.get("status") == SYNCED
    module["prev_spec_hash"] = (
        old_hash if old_hash and old_hash != new_hash else None)
    module["prev_spec_was_synced"] = bool(
        module["prev_spec_hash"] and baseline_delivered)
    module["spec_hash"] = new_hash
    if new_norm_hash:
        module["spec_norm_hash"] = new_norm_hash
    module["status"] = PARTIAL
    module["maker_attempt"] = 0
    module["review_fix_attempt"] = 0
    # 足迹按轮并集，轮起点必须清空：上一轮申报的文件不属于本轮
    # 的 -pl 测试 scope 与 CHECKER/CODE_REVIEW 上下文
    module["files_created"] = []
    module["files_modified"] = []
    # 入口分流：只有"曾经真正 SYNCED 过（磁盘有代码）"的模块，
    # 才按"改动大小"CLASSIFY；从未实现的 spec 没有代码可比，一律回 SCORE
    # 全量重判，否则会走轻量通道跳过 MAKER → 无代码却 SYNCED。
    # 基线未交付时由 CLASSIFY 指令改用 SYNCED 快照做 diff 基线。
    entry = CLASSIFY_CHANGE if module.get("ever_synced") else SCORE
    StateManager.set_current(state, key, entry)
    return entry


def _ran_no_tests(stdout):
    """True when surefire reported an empty run and no module ran a test.
    Silent output (no surefire lines at all) is not evidence either way."""
    return ("No tests to run" in stdout
            and not re.search(r"Tests run: [1-9]", stdout))


class StateMachine:
    def __init__(self, root_dir="."):
        self.root_dir = os.path.abspath(root_dir)
        self.sm = StateManager(self.root_dir)
        self._handlers = {
            SCORE: self._commit_score,
            CLASSIFY_CHANGE: self._commit_classify_change,
            MAKER_STEP0: self._commit_maker_step0,
            MAKER_STEP1_RED: self._commit_maker_step1_red,
            MAKER_STEP2_GREEN: self._commit_maker_step2_green,
            CHECKER: self._commit_checker,
            MAKER_FIX: self._commit_maker_fix,
            CODE_REVIEW: self._commit_code_review,
            CODE_REVIEW_FIX: self._commit_code_review_fix,
            ALIGN_DOCS: self._commit_align_docs,
        }

    def next(self, only_key=None):
        state = self.sm.load()
        dirty = False

        discovered = discover_modules(self.root_dir)
        for change_id, module_name, spec_path in discovered:
            key = StateManager.module_key(change_id, module_name)
            if key not in state["modules"]:
                spec_hash = compute_spec_hash(spec_path)
                spec_norm_hash = compute_spec_norm_hash(spec_path)
                project_root = resolve_project_root(self.root_dir, module_name)
                plan_path = derive_plan_path(change_id, module_name, self.root_dir)
                plan_hash = compute_plan_hash(plan_path)
                StateManager.add_module(
                    state, key, change_id, module_name,
                    project_root=project_root or ".",
                    spec_hash=spec_hash, spec_norm_hash=spec_norm_hash,
                    plan_hash=plan_hash
                )
                dirty = True

        # Bug β self-heal: legacy modules frozen at "." never re-enter the
        # discovery branch above (it's gated on "key not in state"). Retry once.
        for key, module in state["modules"].items():
            if coerce_roots(module.get(
                    "project_roots", module.get("project_root"))) != ["."]:
                continue
            resolved = resolve_project_root(
                self.root_dir, module.get("module_name", ""))
            if not resolved:
                continue
            module["project_root"] = resolved
            module["project_roots"] = [resolved]
            dirty = True
            logger.info("self-heal project_root: %s -> %s", key, resolved)

        mid = StateManager.find_mid_progress(state)
        if mid and (only_key is None or mid[0] == only_key):
            module_key, module, action = mid
            if dirty:
                self.sm.save(state)
            return self._build(state, action, module_key, module)

        for key, module in list(state["modules"].items()):
            if only_key is not None and key != only_key:
                continue
            if module["status"] in (SYNCED, NEEDS_REFINEMENT):
                # NEEDS_REFINEMENT: spec 完善后重新进入评分循环
                spec_path = derive_spec_path(
                    module["change_id"], module["module_name"], self.root_dir
                )
                current_hash = compute_spec_hash(spec_path)
                if current_hash and current_hash != module.get("spec_hash"):
                    norm_hash = compute_spec_norm_hash(spec_path)
                    old_norm = module.get("spec_norm_hash")
                    if old_norm is not None and norm_hash and \
                            norm_hash == old_norm:
                        # comment/format-only edit: normalized content
                        # unchanged, skip the loop (rule exception)
                        module["spec_hash"] = current_hash
                        module["spec_norm_hash"] = norm_hash
                        dirty = True
                        self._trace(state, "SCAN", key,
                                    "spec changed (cosmetic) -> loop skipped")
                        continue
                    entry = record_spec_change(
                        state, key, module, current_hash, norm_hash)
                    self._trace(state, "SCAN", key,
                                f"spec hash changed -> PARTIAL ({entry})")
                    dirty = True
                    self.sm.save(state)
                    return self._build(
                        state, entry, key, module
                    )
                elif module.get("spec_norm_hash") is None:
                    # upgraded state: backfill normalized hash silently so
                    # the next cosmetic edit is recognized as cosmetic
                    norm_hash = compute_spec_norm_hash(spec_path)
                    if norm_hash:
                        module["spec_norm_hash"] = norm_hash
                        dirty = True

        # Plan hash change detection: SYNCED module whose plan file changed
        # independently of its spec. Route directly to MAKER_STEP1_RED (the
        # plan already exists, no re-scoring or plan generation needed).
        for key, module in list(state["modules"].items()):
            if only_key is not None and key != only_key:
                continue
            if module["status"] == SYNCED:
                plan_path = derive_plan_path(
                    module["change_id"], module["module_name"], self.root_dir
                )
                current_hash = compute_plan_hash(plan_path)
                if current_hash and current_hash != module.get("plan_hash"):
                    if module.get("plan_hash") is None:
                        # first-time initialization (upgraded state)
                        module["plan_hash"] = current_hash
                        dirty = True
                    else:
                        module["prev_plan_hash"] = module.get("plan_hash")
                        module["plan_hash"] = current_hash
                        module["status"] = PARTIAL
                        module["maker_attempt"] = 0
                        module["review_fix_attempt"] = 0
                        module["files_created"] = []
                        module["files_modified"] = []
                        StateManager.set_current(state, key, MAKER_STEP1_RED)
                        self._trace(state, "SCAN", key,
                                    f"plan hash changed -> PARTIAL")
                        dirty = True
                        self.sm.save(state)
                        return self._build(
                            state, MAKER_STEP1_RED, key, module
                        )

        selected = (_gray_resumable_module(state, only_key)
                    or StateManager.select_next_module(state, only_key))
        if not selected:
            if dirty:
                self.sm.save(state)
            return {"action": "IDLE", "message": "所有模块同步，无待处理项"}

        module_key, module = selected

        # ALIGN_DOCS completed: skip MAKER steps, go directly to CHECKER
        if module.get("_align_done"):
            del module["_align_done"]
            self._refresh_spec_hashes(module)
            action = CHECKER
            StateManager.set_current(state, module_key, action)
            self._trace(state, "SCAN", module_key, "align done -> CHECKER")
            dirty = True
            self.sm.save(state)
            module = state["modules"][module_key]
            return self._build(state, CHECKER, module_key, module)

        gray_resume = module.get("_gray_resume")
        if gray_resume:
            pending = [d for d in state.get("gray_drafts", [])
                       if d.get("status") == "pending"
                       and d.get("module") == module_key]
            if not pending:
                del module["_gray_resume"]
                dirty = True
                any_accepted = any(d.get("status") == "accepted"
                                   and not d.get("_archived")
                                   for d in state.get("gray_drafts", [])
                                   if d.get("module") == module_key)
                any_rejected = any(d.get("status") == "rejected"
                                   and not d.get("_archived")
                                   for d in state.get("gray_drafts", [])
                                   if d.get("module") == module_key)
                if any_accepted and any_rejected:
                    action = MAKER_FIX
                    module["_pending_align"] = True
                elif any_accepted:
                    action = MAKER_FIX
                else:
                    action = ALIGN_DOCS
            else:
                action = None
        else:
            action = None
        if action:
            StateManager.set_current(state, module_key, action)
            self._trace(state, "SCAN", module_key,
                        f"gray resume -> {action}")
            dirty = True
            self.sm.save(state)
            module = state["modules"][module_key]
            return self._build(state, action, module_key, module)
        # A READY module that already has a plan for the CURRENT spec
        # skips SCORE/MAKER_STEP0: the plan survived a previous run (e.g. a
        # MAKER_STEP0 commit that failed later), and re-running STEP0 would
        # rewrite the plan and can reintroduce the rejected formatting.
        if module["status"] == READY:
            plan_file = module.get("plan_path")
            if plan_file and os.path.exists(plan_file):
                spec_path = derive_spec_path(
                    module["change_id"], module["module_name"], self.root_dir)
                if compute_spec_hash(spec_path) == module.get("spec_hash"):
                    action = MAKER_STEP1_RED
                    StateManager.set_current(state, module_key, action)
                    self._trace(state, "SCAN", module_key,
                                "plan exists -> skip SCORE/STEP0")
                    dirty = True
                    self.sm.save(state)
                    return self._build(state, action, module_key, module)
        entry = STATUS_TABLE.get(module["status"])
        if not entry:
            if dirty:
                self.sm.save(state)
            return {"action": "IDLE",
                    "message": f"未知状态 {module['status']}"}
        if entry["next"]:
            action = entry["next"]
            if module["status"] == PARTIAL and not module.get("ever_synced"):
                # 全新/从未实现的 spec 停在 PARTIAL：无代码可按"改动大小"判
                # 轻量，退回全量 SCORE（达标才进 MAKER 写码）。与检测分支同源。
                action = SCORE
            StateManager.set_current(state, module_key, action)
            self._trace(state, "SCAN", module_key, f"routed to {action}")
            dirty = True
            self.sm.save(state)
            return self._build(state, action, module_key,
                               state["modules"][module_key])
        if dirty:
            self.sm.save(state)
        message = (entry["idle_msg"] or "IDLE").format(module_key=module_key)
        return {"action": "IDLE", "message": message}

    def _build(self, state, action, module_key, module):
        rejected = [
            {"id": d.get("id"), "summary": d.get("summary", "")}
            for d in state.get("gray_drafts", [])
            if d.get("status") == "rejected" and d.get("module") == module_key
            and not d.get("_archived")
        ]
        accepted = [
            {"id": d.get("id"), "summary": d.get("summary", "")}
            for d in state.get("gray_drafts", [])
            if d.get("status") == "accepted" and d.get("module") == module_key
            and not d.get("_archived")
        ]
        return directives.build(action, module_key, module,
                                self.root_dir, rejected, accepted)

    def commit(self):
        state = self.sm.load()

        mid = StateManager.find_mid_progress(state)
        if not mid:
            return {"error": "No module mid-progress. Run 'loop_engine next' first."}

        module_key, module, action = mid

        result_path = os.path.join(self.root_dir, RESULT_FILE)
        if not os.path.exists(result_path):
            return {"error": f"No result file at {result_path}"}
        with open(result_path) as f:
            result_text = f.read()

        handler = self._handlers.get(action)
        if not handler:
            return {"error": f"No handler for action {action}"}

        try:
            next_action = handler(state, module_key, module, result_text)
        except ValueError as e:
            self._trace(state, action, module_key, f"ERROR: {e}", "❌")
            self.sm.save(state)
            return {"error": str(e)}

        if next_action == _SCORE_SAMPLE_PENDING:
            self._trace(state, action, module_key,
                        "SCORE 采样 1 已校验暂存，等待第 2 次独立采样", "⏳")
            self.sm.save(state)
            self._clear_result()
            return {
                "action": action,
                "module": module_key,
                "result": "sample_staged",
                "next_action": SCORE,
                "status": module.get("status"),
                "score_sample": 1,
            }

        if next_action == _SYNCED and action in CODE_EDIT_ACTIONS:
            # Tripwire: a code edit landed on SYNCED with no CHECKER re-verify
            # in between. Refuse the merge; a non-converging loop goes to a
            # human, never silently ships (bedrock: no inconsistency merges).
            next_action = self._block(
                state, action, module_key, module,
                "基石守卫:代码变更后未经 CHECKER 复验,拒绝 SYNCED", "guard")

        if next_action == _SYNCED:
            self._execute_synced(state, module_key, module)
            StateManager.clear_current(state)
        elif next_action == _GRAY_LIST:
            self._execute_gray_list(state, module_key, module)
            module["_gray_resume"] = MAKER_FIX
            StateManager.clear_current(state)
        elif next_action:
            attempt = module.get("maker_attempt", 0)
            StateManager.set_current(state, module_key, next_action, attempt)
        else:
            StateManager.clear_current(state)

        display = (next_action or 'IDLE').replace('_', '')
        mark = "✅"
        if next_action == _SYNCED and module.get("status") == BLOCKED:
            # 门禁拒绝了合并，但 next_action 仍带路由令牌，于是原始 display 在
            # ❌ BLOCKED 行之后又声称「committed -> SYNCED」绿灯 —— 被读成
            # 「CODE_REVIEW 阶段阻塞」。next_action 本身不动：它是路由契约
            # （test_machine.py:724 钉住），scheduler.py:1324 已改读 status。
            display, mark = BLOCKED, "❌"
        if action == SCORE and module.get("last_score") is not None:
            display = f"{display} (SCORE {module['last_score']}/100)"
        self._trace(state, action, module_key,
                    f"committed -> {display}", mark)
        self.sm.save(state)
        report.write(state, self.root_dir)
        self._clear_result()

        return {
            "action": action,
            "module": module_key,
            "result": "committed",
            "next_action": next_action,
            # next_action can't signal a block: _execute_synced's return is discarded
            "status": module.get("status"),
        }

    def regate(self, module_key):
        """Re-run only the final gate of a gate-blocked module. No agent step
        runs: CHECKER and CODE_REVIEW already approved this exact code, which
        regate_refusal re-proves from the fingerprint taken at the block."""
        state = self.sm.load()
        module = state.get("modules", {}).get(module_key)
        if module is None:
            return {"error": f"Unknown module {module_key}"}
        refusal = regate_refusal(self.root_dir, module)
        if refusal:
            return {"error": refusal}
        self._execute_synced(state, module_key, module)
        passed = module["status"] == SYNCED
        self._trace(state, "REGATE", module_key,
                    f"gate re-run -> {module['status']}",
                    "✅" if passed else "❌")
        self.sm.save(state)
        report.write(state, self.root_dir)
        return {
            "action": "REGATE",
            "module": module_key,
            "status": module["status"],
            "block_reason": module.get("block_reason"),
        }

    def _score_sample_path(self):
        return os.path.join(self.root_dir, SCORE_SAMPLE_FILE)

    def _load_score_sample(self, key, spec_hash):
        try:
            with open(self._score_sample_path()) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("module") != key or data.get("spec_hash") != spec_hash:
            return None
        checked = data.get("checked")
        if not isinstance(checked, dict):
            return None
        if checked.get("structured") and not isinstance(
                checked.get("verdicts"), dict):
            return None
        return checked

    def _save_score_sample(self, key, spec_hash, checked):
        path = self._score_sample_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"module": key, "spec_hash": spec_hash,
                       "checked": checked}, f, ensure_ascii=False)
        os.replace(tmp, path)

    def _clear_score_sample(self):
        try:
            os.unlink(self._score_sample_path())
        except OSError:
            pass

    def _validate_score_sample(self, text, spec_path):
        parsed = parse_score(text)
        if not parsed:
            raise ValueError("Output format error: No SCORE block found")
        if parsed.get("structured"):
            checked = spec_facts.validate_findings(spec_path, parsed)
            if checked["dropped"]:
                brief = "；".join(
                    f"{d.get('kind')}: {d.get('detail')}"
                    for d in checked["dropped"][:3])
                raise ValueError(
                    f"Output format error: unverifiable SCORE evidence "
                    f"({len(checked['dropped'])}): {brief}")
            return checked
        if parsed.get("score") is None:
            raise ValueError("SCORE field missing from result")
        return spec_facts.validate_findings(spec_path, parsed)

    def _commit_score(self, state, key, module, text):
        spec_path = derive_spec_path(
            module.get("change_id", ""), module.get("module_name", ""),
            self.root_dir)
        sample = self._validate_score_sample(text, spec_path)
        spec_hash = compute_spec_hash(spec_path) or module.get("spec_hash")
        staged = self._load_score_sample(key, spec_hash)
        if (staged is not None
                and bool(staged.get("structured"))
                != bool(sample.get("structured"))
                and sample.get("structured")):
            # Current sample honours the structured contract; discard a
            # legacy first sample instead of repairing the good one forever.
            staged = None
        if staged is None:
            self._save_score_sample(key, spec_hash, sample)
            return _SCORE_SAMPLE_PENDING
        checked = spec_facts.merge_findings(spec_path, [staged, sample])
        self._clear_score_sample()
        score = checked["score"]
        cross = checked["cross_consistency"]
        detail = checked["cross_consistency_detail"]
        dims = checked["dimensions"]
        if checked.get("structured"):
            module["score_gap_items"] = checked["gap_items"]
            module["cross_contradictions"] = checked["cross_contradictions"]
            module["score_verdicts"] = checked["verdicts"]
            module["score_validation"] = {
                "validated": True, "dropped": 0,
                "hard_floor": checked["hard_floor"],
                "samples": checked.get("sample_count", 2),
                "sample_scores": checked.get("sample_scores"),
            }
        else:
            module["score_gap_items"] = []
            module["cross_contradictions"] = []
            module["score_verdicts"] = None
            module["score_validation"] = {
                "validated": False, "dropped": 0, "hard_floor": False,
                "samples": checked.get("sample_count", 2),
                "sample_scores": checked.get("sample_scores"),
            }
        if score is None:
            raise ValueError("SCORE field missing from result")
        if cross == "FAIL":
            score = min(score, 85)
        module["last_score"] = score
        module["score_cross"] = cross
        # unconditional: a conditional write would leave a stale FAIL detail
        module["cross_consistency_detail"] = detail
        module["score_dimensions"] = dims if isinstance(dims, dict) else None
        # Hash-pinned cache key + trend history: without the hash a later
        # "why did it drop" is unanswerable (spec diff vs model noise).
        module["last_score_hash"] = spec_hash
        history = [h for h in (module.get("score_history") or [])
                   if isinstance(h, dict)]
        structured = bool(checked.get("structured"))
        gap_items = checked.get("gap_items") or [] if structured else []
        cc_items = (checked.get("cross_contradictions") or []
                    if structured else [])
        if structured:
            contradiction_count = len(cc_items)
            contradiction_details = [
                c.get("detail") for c in cc_items if c.get("detail")]
        else:
            contradiction_count = 1 if cross == "FAIL" and detail else 0
            contradiction_details = (
                [detail] if contradiction_count and detail else [])
        history.append({
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
            "hash": spec_hash,
            "score": score,
            "cross": cross,
            "dims": dims if isinstance(dims, dict) else None,
            "gap_count": len(gap_items),
            "contradiction_count": contradiction_count,
            "sample_scores": checked.get("sample_scores"),
            "contradiction_details": contradiction_details,
        })
        module["score_history"] = history[-SCORE_HISTORY_RETENTION:]
        if score >= SCORE_THRESHOLD and cross != "FAIL":
            module["status"] = READY
            # new run cycle: clear fix-cycle counters left over from a run
            # that died mid-cycle (commit_error), else CODE_REVIEW_FIX is
            # skipped by the MAX_REVIEW_FIX_CYCLES guard on the next run
            module["review_fix_attempt"] = 0
            return MAKER_STEP0
        module["status"] = NEEDS_REFINEMENT
        return None

    def _commit_classify_change(self, state, key, module, text):
        parsed = parse_classify_change(text)
        if not parsed:
            raise ValueError("Output format error: No CLASSIFY_CHANGE block found")
        magnitude = parsed.get("magnitude")
        if magnitude == "轻量":
            return CHECKER
        if magnitude == "重量":
            return SCORE
        raise ValueError(f"Unknown change magnitude: {magnitude}")

    def _commit_maker_step0(self, state, key, module, text):
        parsed = parse_maker_output(text)
        if not parsed:
            raise ValueError("Output format error: No MAKER_OUTPUT block found")
        if parsed.get("status") != "SUCCESS":
            return MAKER_STEP0
        plan_path = parsed.get("plan_path")
        if not plan_path:
            raise ValueError("PLAN_PATH missing")
        full = plan_path if os.path.isabs(plan_path) else os.path.join(
            self.root_dir, plan_path)
        if not os.path.exists(full):
            raise ValueError(f"Plan file not found: {plan_path}")
        module["plan_path"] = plan_path
        return MAKER_STEP1_RED

    def _declare_files(self, module, parsed):
        """Union agent-declared paths into this round's footprint. Every
        consumer concatenates the two lists (CHECKER/CODE_REVIEW context, the
        SYNCED -pl scope, scope_audit), so the created/modified split is
        cosmetic — RED reports one list and it lands in files_modified."""
        for field in ("files_created", "files_modified"):
            module[field] = _union_paths(module.get(field), parsed.get(field))

    def _commit_maker_step1_red(self, state, key, module, text):
        parsed = parse_maker_output(text)
        if not parsed:
            raise ValueError("Output format error: No MAKER_OUTPUT block found")
        self._check_gap_audit(parsed, module)
        evidence = parsed.get("tdd_red_evidence")
        if not evidence:
            raise ValueError("Output format error: TDD_RED_EVIDENCE missing")
        if evidence.get("tdd_skip"):
            # plan classifies all methods as skip — existing tests already
            # cover the change, no new RED tests needed; GREEN verifies pass
            return MAKER_STEP2_GREEN
        if not evidence.get("red_confirmed"):
            tr_out = (evidence.get("red_test_output") or "")
            if (evidence.get("test_files_written") and
                    "Failures: 0" in tr_out and "Errors: 0" in tr_out):
                self._trace(state, MAKER_STEP1_RED, key,
                            "RED implicitly confirmed (tests pass on existing impl)")
                evidence["red_confirmed"] = True
            else:
                raise ValueError("RED not confirmed")
        if not evidence.get("test_files_written"):
            raise ValueError("No test files written")
        self._declare_files(
            module, {"files_modified": evidence["test_files_written"]})
        return MAKER_STEP2_GREEN

    def _check_gap_audit(self, parsed, module):
        """Gap_audit must account for every '已有/无需变更' plan claim.

        The plan marks behaviors as already implemented; the maker must
        verify each one and report the result, or the audit step silently
        degrades to trusting the plan (the failure mode this prevents).
        """
        plan_path = module.get("plan_path")
        if not plan_path:
            return
        full = plan_path if os.path.isabs(plan_path) else os.path.join(
            self.root_dir, plan_path)
        claims = count_plan_existing_claims(full)
        if claims == 0:
            return
        audit = parsed.get("gap_audit")
        if not isinstance(audit, list):
            raise ValueError(
                f"Output format error: gap_audit missing ({claims} "
                f"'已有/无需变更' claims in plan need verification)")
        if len(audit) < claims:
            raise ValueError(
                f"Output format error: gap_audit has {len(audit)} entries "
                f"but plan has {claims} '已有/无需变更' claims")
        for entry in audit:
            if not isinstance(entry, dict) or \
                    "verified" not in entry or not entry.get("evidence"):
                raise ValueError(
                    "Output format error: gap_audit entries must have "
                    "'evidence' and 'verified'")

    def _commit_maker_step2_green(self, state, key, module, text):
        parsed = parse_maker_output(text)
        if not parsed:
            raise ValueError("Output format error: No MAKER_OUTPUT block found")
        if parsed.get("status") not in ("SUCCESS", "PARTIAL"):
            raise ValueError(f"Maker failed: {parsed.get('status')}")
        tr = parsed.get("test_results", {})
        if (tr.get("passed") or 0) <= 0:
            raise ValueError("No tests passed")
        self._declare_files(module, parsed)
        module["maker_attempt"] = 1
        return CHECKER

    def _commit_checker(self, state, key, module, text):
        parsed = parse_checker_output(text)
        if not parsed:
            raise ValueError("Output format error: No CHECKER_OUTPUT block found")
        module.pop("_align_done", None)  # consumed on success: commit routes to CHECKER directly
        hard = parsed.get("hard_error_count") or 0
        raw_soft = parsed.get("soft_warning_count") or 0
        rejected = [
            d for d in state.get("gray_drafts", [])
            if d.get("status") == "rejected" and d.get("module") == key
        ]
        rejected_summaries = {d.get("summary", "") for d in rejected}
        rejected_fingerprints = _draft_fingerprints(rejected)

        def suppressed(desc):
            return (desc in rejected_summaries
                    or any(fp in desc for fp in rejected_fingerprints))

        hard_errors = [
            d for d in parsed.get("discrepancies", [])
            if d.get("severity") == "HARD_ERROR"
        ]
        suppressed_hard = [d for d in hard_errors
                           if suppressed(d.get("description", ""))]
        module["hard_errors"] = [
            d for d in hard_errors if d not in suppressed_hard
        ]
        parsed_soft = [
            d for d in parsed.get("discrepancies", [])
            if d.get("severity") == "SOFT_WARNING"
        ]
        filtered = [
            d for d in parsed_soft
            if not suppressed(d.get("description", ""))
        ]
        suppressed_soft = [d for d in parsed_soft
                           if suppressed(d.get("description", ""))]
        doc_anchor = [d for d in filtered
                      if _is_doc_anchor_drift(d.get("description", ""),
                                              d.get("type", ""))]
        if doc_anchor:
            filtered = [d for d in filtered if d not in doc_anchor]
            notes = module.setdefault("doc_anchor_notes", [])
            notes.extend({"description": d.get("description", "")}
                         for d in doc_anchor)
            notes[:] = notes[-30:]
            self._trace(state, CHECKER, key,
                        f"{len(doc_anchor)} 条 plan/design 文档锚点/用例数漂移"
                        f"降级为 INFO（不阻塞 SYNCED）")
        module["soft_warnings"] = filtered
        if suppressed_hard or suppressed_soft:
            module["suppressed_checker"] = [
                {"description": d.get("description", "")}
                for d in suppressed_hard + suppressed_soft
            ]
            self._trace(state, CHECKER, key,
                        f"suppressed {len(suppressed_hard)} hard + "
                        f"{len(suppressed_soft)} soft (rejected fingerprints)")
        # unparseable findings cannot be fingerprint-matched, so keep their
        # raw count; suppressed ones only reduce the parseable portion
        hard -= len(suppressed_hard)
        if raw_soft > len(parsed_soft):
            soft = max(raw_soft - len(suppressed_soft) - len(doc_anchor),
                       len(filtered))
        else:
            soft = len(filtered)
        if hard > 0 and module.get("maker_attempt", 0) < MAX_MAKER_ATTEMPTS:
            module["maker_attempt"] = module.get("maker_attempt", 0) + 1
            return MAKER_FIX
        if hard > 0:
            # MAKER_FIX exhausted: without this transition the module stays
            # READY and every run re-runs SCORE→MAKER→CHECKER in a loop that
            # burns all 200 steps. BLOCKED is terminal until the user edits
            # the spec (spec_result → PARTIAL + maker_attempt=0) or fixes the
            # code; poll notifies "请处理阻塞问题后回复「完善spec」".
            return self._block(
                state, CHECKER, key, module,
                f"hard errors persist after {MAX_MAKER_ATTEMPTS} "
                f"MAKER_FIX attempts", "checker_exhausted")
        if soft > 0:
            return _GRAY_LIST
        # 轻量路径：MAKER 没运行过（代码未改动），CHECKER 通过后直接 SYNCED
        if module.get("maker_attempt", 0) == 0:
            return _SYNCED
        return CODE_REVIEW

    def _commit_maker_fix(self, state, key, module, text):
        parsed = parse_maker_output(text)
        if not parsed:
            raise ValueError("Output format error: No MAKER_OUTPUT block found")
        if parsed.get("status") != "SUCCESS":
            raise ValueError(f"Fix failed: {parsed.get('status')}")
        # prefix match, not equality: makers annotate the literal, e.g.
        # "BUILD SUCCESS（mvn compile 通过；238/238 通过）" — still a success
        br = (parsed.get("build_result") or "").strip()
        if not br.startswith("BUILD SUCCESS"):
            raise ValueError(f"Build failed: {parsed.get('build_result')}")
        self._declare_files(module, parsed)
        if module.get("_pending_align"):
            del module["_pending_align"]
            return ALIGN_DOCS
        return CHECKER

    def _commit_align_docs(self, state, key, module, text):
        parsed = parse_align_docs(text)
        if not parsed:
            raise ValueError("Output format error: No ALIGN_DOCS block found")
        if parsed.get("status") != "SUCCESS":
            raise ValueError(f"Align docs failed: {parsed.get('status')}")
        module["_align_done"] = True
        if parsed.get("alignment_report"):
            module["alignment_report"] = parsed["alignment_report"]
        # ALIGN_DOCS may have edited spec.md: sync the hashes so the
        # follow-up CHECKER/scan compare against the new spec instead of
        # a stale hash
        self._refresh_spec_hashes(module)
        # Archive the version ALIGN_DOCS just wrote. It becomes the next
        # change's prev_spec_hash, and this edit goes through no registration,
        # so without a copy here that baseline is unresolvable forever and
        # CLASSIFY_CHANGE falls back to 重量 for every later change.
        spec_path = derive_spec_path(
            module["change_id"], module["module_name"], self.root_dir)
        if os.path.isfile(spec_path):
            backup_dir = os.path.join(self.root_dir, ".loop", "backup")
            os.makedirs(backup_dir, exist_ok=True)
            shutil.copy2(spec_path, os.path.join(
                backup_dir,
                f"spec-{module['module_name']}-{int(time.time())}.md"))
        return CHECKER

    def _block(self, state, action, key, module, reason, kind,
               fingerprint=None):
        """Terminal transition: the loop could not reach a verified-clean
        state within budget. Never auto-merge an unresolved/unverified state
        to SYNCED — stop and surface to a human (bedrock: no inconsistency
        merges). Returns None so commit() clears current; BLOCKED has no auto
        next-action until the user edits the spec."""
        # the scheduler reads state.json, not the capped trace ring
        module["block_reason"] = reason
        # which mechanism stopped the run, for score calibration: gate_* kinds
        # can be environmental, *_exhausted ones say the spec/code never converged
        module["block_kind"] = kind
        # {repo: worktree hash} for gate blocks, else None: what regate
        # compares against before it skips CHECKER and CODE_REVIEW
        module["block_fingerprint"] = fingerprint
        module["status"] = BLOCKED
        self._trace(state, action, key, f"{reason} -> BLOCKED", "❌")
        return None

    def _commit_code_review(self, state, key, module, text):
        parsed = parse_code_review(text)
        if not parsed:
            raise ValueError("Output format error: No CODE_REVIEW block found")
        critical = parsed.get("critical", 0)
        important = parsed.get("important", 0)
        if critical > 0 or important > 0:
            module["review_issues"] = parsed.get("issues", [])
            if module.get("review_fix_attempt", 0) < MAX_REVIEW_FIX_CYCLES:
                module["review_fix_attempt"] = \
                    module.get("review_fix_attempt", 0) + 1
                return CODE_REVIEW_FIX
            # budget exhausted with open review issues: bedrock forbids a
            # silent merge — hand to a human rather than ship unresolved
            return self._block(state, CODE_REVIEW, key, module,
                               f"code review 仍有 {critical} critical/"
                               f"{important} important，"
                               f"{MAX_REVIEW_FIX_CYCLES} 轮修复未清零",
                               "review_exhausted")
        # A clean review supersedes the previous round's findings. Keeping them
        # makes a SYNCED module read as still-broken to anyone inspecting state.
        module.pop("review_issues", None)
        return _SYNCED

    def _commit_code_review_fix(self, state, key, module, text):
        parsed = parse_maker_output(text)
        if not parsed:
            raise ValueError("Output format error: No MAKER_OUTPUT block found")
        if parsed.get("status") != "SUCCESS":
            raise ValueError(f"Review fix failed: {parsed.get('status')}")
        self._declare_files(module, parsed)
        if module.get("review_fix_attempt", 0) > MAX_REVIEW_FIX_CYCLES:
            # CODE_REVIEW_FIX just edited code; a silent SYNCED here would
            # merge that edit with no CHECKER re-verify. Bedrock forbids it —
            # stop for a human instead of shipping.
            return self._block(state, CODE_REVIEW_FIX, key, module,
                               f"code review 修复超过 {MAX_REVIEW_FIX_CYCLES} "
                               f"轮仍未收敛", "review_exhausted")
        return CHECKER

    def _refresh_spec_hashes(self, module):
        # ponytail: 三处刷新点(align_done/ALIGN_DOCS/SYNCED)都须同步 norm
        # hash，内联易漏字段（重蹈 #94 同类漂移）
        spec_path = derive_spec_path(
            module["change_id"], module["module_name"], self.root_dir)
        new_hash = compute_spec_hash(spec_path)
        if new_hash:
            module["spec_hash"] = new_hash
        norm_hash = compute_spec_norm_hash(spec_path)
        if norm_hash:
            module["spec_norm_hash"] = norm_hash

    def _archive_synced_spec(self, module):
        """Copy the spec version this SYNCED delivered, so synced_spec_hash
        stays resolvable once spec.md moves on.

        Deliberately not under .loop/backup or DATA_DIR/spec-snapshots:
        find_spec_baseline scans both, and a copy there would silently flip
        the next round from whole-spec to delta scope — that decision is not
        made yet.
        """
        spec_path = derive_spec_path(
            module["change_id"], module["module_name"], self.root_dir)
        if not os.path.isfile(spec_path):
            return None
        archive_dir = os.path.join(self.root_dir, ".loop", "synced-specs")
        os.makedirs(archive_dir, exist_ok=True)
        snapshot = os.path.join(
            archive_dir,
            f"spec-{module['module_name']}-{int(time.time())}.md")
        shutil.copy2(spec_path, snapshot)
        return snapshot

    def _execute_synced(self, state, key, module):
        self._refresh_spec_hashes(module)
        plan_path = derive_plan_path(
            module["change_id"], module["module_name"], self.root_dir)
        new_plan_hash = compute_plan_hash(plan_path)
        if new_plan_hash:
            module["plan_hash"] = new_plan_hash
        prev_status = module["status"]
        if prev_status != SYNCED:
            roots = module_repo_roots(self.root_dir, module)
            cmd_by_repo = read_test_commands(roots)
            declared = (module.get("files_created", [])
                        + module.get("files_modified", []))
            scoped = read_synced_test_commands(cmd_by_repo, roots, declared)
            declared_by_repo = _files_by_repo(roots, declared)
            failures = {}
            for repo in roots:
                cmd = scoped.get(os.path.abspath(repo))
                if cmd is None:
                    if scoped or declared:
                        # nothing testable in this repo for the change: either
                        # no declared file lives here, or its declared files
                        # map to no maven module (docs-only under openspec/) —
                        # nothing here can have been made inconsistent
                        continue
                    cmd = cmd_by_repo[repo]
                try:
                    # shlex, not str.split: the gate has no shell, and a quoted
                    # -Dtest='*UnitTest' would reach maven with its quotes on
                    result = subprocess.run(
                        shlex.split(cmd), cwd=repo,
                        capture_output=True, text=True,
                        timeout=FINAL_TEST_TIMEOUT_SECONDS)
                    if result.returncode != 0:
                        failures[repo] = {
                            "ok": False, "rc": result.returncode,
                            "tail": (result.stdout or "")[-500:]
                                    + "\n" + (result.stderr or "")[-500:],
                        }
                        print(f"[FAIL] Final test run failed for {key} @ {repo}: "
                              f"{failures[repo]['tail']}", file=sys.stderr)
                    elif (_ran_no_tests(result.stdout or "") and any(
                            "/src/test/" in f for f in declared_by_repo.get(
                                os.path.abspath(repo).replace(os.sep, "/"), []))):
                        # a green build proves nothing about tests it never ran
                        failures[repo] = {
                            "ok": False, "rc": 0, "no_tests": True,
                            "tail": (result.stdout or "")[-500:],
                        }
                        print(f"[FAIL] Final test run executed 0 tests for "
                              f"{key} @ {repo}", file=sys.stderr)
                    else:
                        print(f"[OK] Final test run passed for {key} @ {repo}",
                              file=sys.stderr)
                except subprocess.TimeoutExpired as e:
                    # text=True 不会解码 TimeoutExpired 的载荷：.stdout/.stderr 仍是
                    # bytes（3.14.3 实测），旧的 except Exception 只留了消息、把 mvn
                    # 输出全扔了。必须 errors="replace" —— os.fsdecode 的 surrogateescape
                    # 会让 state.py:135 的 json.dump(ensure_ascii=False) 抛
                    # UnicodeEncodeError（mvn 打一行 GBK 就够）。
                    out = (e.stdout or b"").decode("utf-8", "replace")
                    err = (e.stderr or b"").decode("utf-8", "replace")
                    failures[repo] = {
                        "ok": False, "rc": None, "timed_out": True,
                        "timeout": FINAL_TEST_TIMEOUT_SECONDS,
                        "tail": f"{e}\n{out[-500:]}\n{err[-500:]}",
                    }
                    print(f"[TIMEOUT] Final test run killed after "
                          f"{FINAL_TEST_TIMEOUT_SECONDS}s for {key} @ {repo}",
                          file=sys.stderr)
                except Exception as e:
                    failures[repo] = {"ok": False, "rc": None, "tail": str(e)}
                    print(f"[FAIL] Final test run error for {key} @ {repo}: {e}",
                          file=sys.stderr)
            if failures:
                module["sync_test_report"] = failures
                timed_out = sorted(r for r in failures
                                   if failures[r].get("timed_out"))
                if timed_out:
                    # 「test failed」会让人去追一个不存在的红测：被 SIGKILL 的 mvn
                    # 一份 surefire 报告都没写
                    reason = (f"final mvn test TIMED OUT after "
                              f"{FINAL_TEST_TIMEOUT_SECONDS}s in "
                              f"{len(timed_out)}/{len(roots)} repo(s): "
                              + ", ".join(timed_out))
                    if len(timed_out) < len(failures):
                        reason += (f"；另有 {len(failures) - len(timed_out)}"
                                   f" repo 测试失败")
                    kind = "gate_timeout"
                elif all(f.get("no_tests") for f in failures.values()):
                    kind = "gate_no_tests"
                    reason = (f"final mvn test ran 0 tests in {len(failures)}/"
                              f"{len(roots)} repo(s) that declare test files "
                              f"(check the test filter in .qoder/AGENTS.md): "
                              + ", ".join(sorted(failures)))
                else:
                    reason = (f"final mvn test failed in {len(failures)}/"
                              f"{len(roots)} repo(s): "
                              + ", ".join(sorted(failures)))
                    # rc None without a timeout = the command never started
                    kind = ("gate_error" if all(
                        f["rc"] is None for f in failures.values())
                        else "gate_failed")
                return self._block(
                    state, CHECKER, key, module, reason, kind,
                    {repo: worktree_fingerprint(repo) for repo in roots})
            module.pop("sync_test_report", None)
        if module.get("maker_attempt", 0) > 0:
            # 只有本轮确实跑过 MAKER（写过代码并绿测）才认定"已实现"。
            # 供 PARTIAL 入口分流（CLASSIFY vs SCORE）读取；从未实现的 spec
            # 即使被误判轻量也不会经此置位，避免污染"已有代码"这一判据。
            module["ever_synced"] = True
        module["status"] = SYNCED
        module["last_synced"] = datetime.datetime.now().isoformat()
        if module.get("spec_hash"):
            module["synced_spec_hash"] = module["spec_hash"]
            module["synced_spec_snapshot"] = self._archive_synced_spec(module)
        for stale in ("block_reason", "block_kind", "block_fingerprint"):
            module.pop(stale, None)
        self._audit(state, key, f"{prev_status}->{SYNCED}")
        trail = state.get("audit_trail", [])
        if len(trail) > AUDIT_RETENTION:
            state["audit_trail"] = trail[-AUDIT_RETENTION:]

    def _execute_gray_list(self, state, key, module):
        TYPE_LABELS = {
            "plan deviation": "方案偏离",
            "test-coverage": "测试覆盖",
            "precision": "精确度",
            "type inconsistency": "类型不一致",
            "method signature": "方法签名",
            "import": "导入依赖",
            "module dependency": "模块依赖",
            "line reference": "引用位置",
        }
        warnings = module.get("soft_warnings", [])
        if not warnings:
            warnings = [{
                "type": "unknown",
                "description": ("Checker 报告软警告但条目未按格式解析，"
                                "详见 .loop/result-CHECKER.md 存档"),
            }]
        drafts = state.setdefault("gray_drafts", [])
        # Archive previously resolved drafts for this module instead of
        # deleting — the current batch is independent; old accepted/rejected
        # should not re-trigger MAKER_FIX on a new gray_list cycle, but the
        # audit trail is preserved for fingerprint suppression and history.
        for d in drafts:
            if d.get("module") == key and d.get("status") != "pending":
                d["_archived"] = True
        next_id = max((d.get("id", 0) for d in drafts), default=0)
        for warning in warnings:
            next_id += 1
            wt = warning.get("type", "")
            label = TYPE_LABELS.get(wt, wt.replace("_", " ") if wt else "其他")
            summary = warning.get("description", "")
            drafts.append({
                "id": next_id,
                "module": key,
                "type_label": label,
                "summary": summary,
                "status": "pending",
            })
        # Cap total drafts: trim oldest archived entries when over limit.
        # Archived drafts older than newest N entries are safe to drop;
        # fingerprint suppression still works from the remaining rejected
        # entries, and the audit trail is preserved in audit_trail separately.
        if len(drafts) > MAX_GRAY_DRAFTS:
            excess = len(drafts) - MAX_GRAY_DRAFTS
            archived = [(i, d) for i, d in enumerate(drafts)
                        if d.get("status") != "pending"]
            if archived:
                # Remove oldest excess archived entries (sorted by id ≅ age)
                archived.sort(key=lambda x: x[1].get("id", 0))
                remove_ids = {id(d) for _, d in archived[:excess]}
                drafts[:] = [d for d in drafts if id(d) not in remove_ids]

    def _trace(self, state, phase, module_key, output, result="✅"):
        now = datetime.datetime.now()
        state.setdefault("trace", []).append({
            "time": now.strftime("%H:%M"),
            "phase": phase,
            "module": module_key,
            "output": output,
            "result": result,
        })
        if len(state["trace"]) > TRACE_RETENTION:
            state["trace"] = state["trace"][-TRACE_RETENTION:]

    def _audit(self, state, module_key, change, reason="", trigger="自动"):
        now = datetime.datetime.now()
        state.setdefault("audit_trail", []).append({
            "date": now.strftime("%Y-%m-%d %H:%M"),
            "module": module_key,
            "change": change,
            "reason": reason,
            "trigger": trigger,
        })

    def _clear_result(self):
        path = os.path.join(self.root_dir, RESULT_FILE)
        if os.path.exists(path):
            with open(path, "w") as f:
                f.write("")
