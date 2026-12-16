"""Tests for machine.py — full next/commit round-trips (JSON format)."""

import sys
import os
import json
import types
import tempfile
import unittest
from unittest import mock as _mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from state import StateManager
from machine import StateMachine
from constants import (READY, SYNCED, NEEDS_REFINEMENT, DRAFT, RESULT_FILE,
                       MAKER_STEP1_RED)
import registry


def _score_json(score, cross, detail=None):
    payload = {"score": score, "cross_consistency": cross}
    if detail is not None:
        payload["cross_consistency_detail"] = detail
    return json.dumps(payload)


def _structured_score_json(verdicts=None, gaps=None, contradictions=None):
    verdicts = verdicts or {}
    gaps = gaps or {}
    dims = {}
    for key in ("scenario_coverage", "field_completeness",
                "api_contract", "exception_coverage"):
        items = gaps.get(key, [])
        verdict = verdicts.get(key, "weak" if items else "strong")
        dims[key] = {"verdict": verdict, "gaps": items}
    payload = {"dimensions": dims, "cross_contradictions": contradictions or []}
    return json.dumps(payload, ensure_ascii=False)


def _maker_step0_json(plan_path):
    return json.dumps({"status": "SUCCESS", "plan_path": plan_path})


def _maker_step1_red_json(files=None, output=None, confirmed=True, tdd_skip=False):
    return json.dumps({
        "status": "SUCCESS",
        "tdd_red_evidence": {
            "test_files_written": files or [],
            "red_test_output": output or "Tests run: 1, Failures: 1",
            "red_confirmed": confirmed,
            "tdd_skip": tdd_skip,
        },
    })


def _maker_step2_green_json(files_created=None, files_modified=None,
                            plan_path="/p.md", test_total=5, test_pass=5,
                            test_fail=0, errors=0, blockers="none", decisions=0):
    return json.dumps({
        "status": "SUCCESS",
        "files_created": files_created or [],
        "files_modified": files_modified or [],
        "plan_path": plan_path,
        "test_results": {"class_name": "FooTest", "total": test_total,
                         "passed": test_pass, "failed": test_fail,
                         "errors": errors},
        "blockers": blockers,
        "human_decisions": decisions,
    })


def _maker_fix_json(fixed_items=None, remaining_items=None,
                    build_result="BUILD SUCCESS"):
    return json.dumps({
        "status": "SUCCESS",
        "fixed_items": fixed_items or [],
        "remaining_items": remaining_items or [],
        "build_result": build_result,
    })


def _checker_consistent_json():
    return json.dumps({
        "status": "CONSISTENT",
        "discrepancy_count": 0,
        "hard_error_count": 0,
        "soft_warning_count": 0,
        "info_count": 0,
        "discrepancies": [],
        "test_results": {"class_name": "FooTest", "total": 5,
                         "passed": 5, "failed": 0, "errors": 0},
        "coverage": {"tested": 1, "total": 1},
    })


class TestResolveGrayDraft(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.sm = StateManager(self.root)
        state = self.sm.init_state()
        state["gray_drafts"] = [{"id": 1, "module": "c/m",
                                 "status": "pending"}]
        self.sm.save(state)

    def tearDown(self):
        self.tmp.cleanup()

    def test_resolves_pending_draft(self):
        from machine import resolve_gray_draft
        ok, msg = resolve_gray_draft(self.sm, 1, "accept")
        self.assertTrue(ok)
        self.assertIn("接受", msg)
        self.assertEqual(self.sm.load()["gray_drafts"][0]["status"],
                         "accepted")

    def test_refuses_while_requirement_locked(self):
        import fcntl
        from machine import resolve_gray_draft
        lock = os.path.join(self.root, ".loop", "lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            ok, msg = resolve_gray_draft(self.sm, 1, "accept")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertFalse(ok)
        self.assertIn("持有锁", msg)
        self.assertEqual(self.sm.load()["gray_drafts"][0]["status"],
                         "pending")


class TestMachineFullRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        spec_dir = os.path.join(self.root, "openspec/changes/test-change/specs/test-module")
        os.makedirs(spec_dir, exist_ok=True)
        with open(os.path.join(spec_dir, "spec.md"), "w") as f:
            f.write("# Test Spec\n\n### Requirement: Items\n\n"
                    "#### Scenario: Create item\n"
                    "- **WHEN** create item\n- **THEN** item exists\n")
        self.key = StateManager.module_key("test-change", "test-module")

    def tearDown(self):
        self.tmp.cleanup()

    def _init_module_ready(self):
        sm = StateManager(self.root)
        state = sm.init_state()
        import hashlib
        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "rb") as f:
            spec_hash = hashlib.md5(f.read()).hexdigest()
        StateManager.add_module(state, self.key, "test-change", "test-module",
                                spec_hash=spec_hash)
        state["modules"][self.key]["status"] = READY
        sm.save(state)

    def test_routes_all_statuses_from_table(self):
        """next() routes every status per STATUS_TABLE (next / idle_msg)."""
        from constants import STATUS_TABLE
        for status, entry in STATUS_TABLE.items():
            with self.subTest(status=status):
                self._init_module_ready()
                sm = StateManager(self.root)
                state = sm.load()
                state["modules"][self.key]["status"] = status
                if status == "PARTIAL":
                    # STATUS_TABLE[PARTIAL].next=CLASSIFY 只在已实现(ever_synced)
                    # 时成立；未实现模块会改判 SCORE（见专门用例）
                    state["modules"][self.key]["ever_synced"] = True
                StateManager.clear_current(state)
                sm.save(state)
                r = StateMachine(self.root).next()
                if entry["next"]:
                    self.assertEqual(r["action"], entry["next"])
                else:
                    self.assertEqual(r["action"], "IDLE")
                    self.assertIn(
                        entry["idle_msg"].format(module_key=self.key),
                        r["message"])

    def test_next_only_key_pins_target_over_higher_priority(self):
        """only_key pins selection to one module even when another module
        has higher priority (PARTIAL outranks READY)."""
        from constants import PARTIAL, SCORE
        sm = StateManager(self.root)
        state = sm.init_state()
        StateManager.add_module(state, self.key, "test-change", "test-module")
        other = StateManager.module_key("test-change", "other-module")
        StateManager.add_module(state, other, "test-change", "other-module")
        state["modules"][self.key]["status"] = READY
        state["modules"][other]["status"] = PARTIAL
        StateManager.clear_current(state)
        sm.save(state)

        # unscoped -> higher priority (other-module PARTIAL)
        r_all = StateMachine(self.root).next()
        self.assertEqual(r_all.get("module"), other)
        # scoped to self.key (READY) -> routed to SCORE
        r = StateMachine(self.root).next(only_key=self.key)
        self.assertEqual(r.get("module"), self.key)
        self.assertEqual(r["action"], SCORE)

    def test_next_only_key_returns_idle_when_target_synced(self):
        """only_key on a SYNCED module returns IDLE and must NOT pick up a
        different pending module."""
        from constants import PARTIAL
        sm = StateManager(self.root)
        state = sm.init_state()
        import hashlib
        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "rb") as f:
            spec_hash = hashlib.md5(f.read()).hexdigest()
        StateManager.add_module(state, self.key, "test-change",
                                "test-module", spec_hash=spec_hash)
        other = StateManager.module_key("test-change", "other-module")
        StateManager.add_module(state, other, "test-change", "other-module")
        state["modules"][self.key]["status"] = SYNCED
        state["modules"][other]["status"] = PARTIAL
        StateManager.clear_current(state)
        sm.save(state)

        r = StateMachine(self.root).next(only_key=self.key)
        self.assertEqual(r["action"], "IDLE")
        self.assertNotEqual(r.get("module"), other)

    def test_plan_hash_change_routes_directly_to_maker_step1(self):
        """A SYNCED module whose plan file changed (spec unchanged) routes
        to MAKER_STEP1_RED — skip SCORE and MAKER_STEP0."""
        from constants import MAKER_STEP1_RED
        import hashlib
        sm = StateManager(self.root)
        state = sm.init_state()
        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "rb") as f:
            spec_hash = hashlib.md5(f.read()).hexdigest()
        StateManager.add_module(state, self.key, "test-change",
                                "test-module", spec_hash=spec_hash,
                                plan_hash="stale_plan_hash")
        state["modules"][self.key]["status"] = SYNCED
        sm.save(state)

        plan_path = os.path.join(self.root,
            "plans/test-change/test-module-plan.md")
        os.makedirs(os.path.dirname(plan_path), exist_ok=True)
        with open(plan_path, "w") as f:
            f.write("new plan content")

        r = StateMachine(self.root).next()
        self.assertEqual(r["action"], MAKER_STEP1_RED)
        self.assertIn(self.key, r.get("module", ""))
        # state shows PARTIAL + updated hash
        state = sm.load()
        m = state["modules"][self.key]
        self.assertEqual(m["status"], "PARTIAL")
        self.assertNotEqual(m["plan_hash"], "stale_plan_hash")
        self.assertEqual(m["maker_attempt"], 0)

    def test_ready_with_valid_plan_skips_score_and_step0(self):
        """A READY module that already has a plan for the current spec
        (and the plan passes evidence audit) routes straight to
        MAKER_STEP1_RED — a retried run does not re-run SCORE/STEP0."""
        from constants import MAKER_STEP1_RED
        import hashlib
        sm = StateManager(self.root)
        state = sm.init_state()
        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "rb") as f:
            spec_hash = hashlib.md5(f.read()).hexdigest()
        StateManager.add_module(state, self.key, "test-change",
                                "test-module", spec_hash=spec_hash)
        state["modules"][self.key]["status"] = READY
        # plan exists for the current spec; evidence claims cite real files
        plan_path = os.path.join(self.root,
            "plans/test-change/test-module-plan.md")
        os.makedirs(os.path.dirname(plan_path), exist_ok=True)
        src_dir = os.path.join(self.root, "src/main/java/x")
        os.makedirs(src_dir, exist_ok=True)
        src = os.path.join(src_dir, "Foo.java")
        with open(src, "w") as f:
            f.write("\n".join(f"line{i}" for i in range(1, 30)) + "\n")
        with open(plan_path, "w") as f:
            f.write("- 已有 `src/main/java/x/Foo.java:10`，无需变更\n")
        state["modules"][self.key]["plan_path"] = plan_path
        state["modules"][self.key]["project_root"] = self.root
        sm.save(state)

        r = StateMachine(self.root).next()
        self.assertEqual(r["action"], MAKER_STEP1_RED)
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["status"], READY)

    def test_ready_with_stale_plan_falls_back_to_score(self):
        """A READY module whose plan_path exists but targets an OLD spec
        (spec hash changed since the plan was written) does NOT skip to
        MAKER_STEP1_RED — the plan must be regenerated for the new spec."""
        from constants import SCORE
        import hashlib
        sm = StateManager(self.root)
        state = sm.init_state()
        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "rb") as f:
            spec_hash = hashlib.md5(f.read()).hexdigest()
        StateManager.add_module(state, self.key, "test-change",
                                "test-module", spec_hash="stale_spec_hash")
        state["modules"][self.key]["status"] = READY
        plan_path = os.path.join(self.root,
            "plans/test-change/test-module-plan.md")
        os.makedirs(os.path.dirname(plan_path), exist_ok=True)
        with open(plan_path, "w") as f:
            f.write("- 已有功能，无需变更\n")
        state["modules"][self.key]["plan_path"] = plan_path
        sm.save(state)

        r = StateMachine(self.root).next()
        self.assertEqual(r["action"], SCORE)

    def test_plan_hash_initialized_silently_when_none(self):
        """A SYNCED module without plan_hash (upgraded state) silently
        initialises it without triggering a status change."""
        import hashlib
        sm = StateManager(self.root)
        state = sm.init_state()
        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "rb") as f:
            spec_hash = hashlib.md5(f.read()).hexdigest()
        StateManager.add_module(state, self.key, "test-change",
                                "test-module", spec_hash=spec_hash)
        state["modules"][self.key]["status"] = SYNCED
        sm.save(state)

        plan_path = os.path.join(self.root,
            "plans/test-change/test-module-plan.md")
        os.makedirs(os.path.dirname(plan_path), exist_ok=True)
        with open(plan_path, "w") as f:
            f.write("some plan content")

        r = StateMachine(self.root).next()
        self.assertEqual(r["action"], "IDLE")
        state = sm.load()
        m = state["modules"][self.key]
        self.assertEqual(m["status"], "SYNCED")
        self.assertIsNotNone(m["plan_hash"])

    def _write_result(self, content):
        result_path = os.path.join(self.root, RESULT_FILE)
        os.makedirs(os.path.dirname(result_path), exist_ok=True)
        with open(result_path, "w") as f:
            f.write(content)

    def _result_path(self):
        return os.path.join(self.root, RESULT_FILE)

    def _write_score(self, score=95, cross="PASS", detail=None):
        self._write_result(_score_json(score, cross, detail))

    def _write_maker_step0(self, plan_path):
        self._write_result(
            f"---MAKER_OUTPUT---\n{_maker_step0_json(plan_path)}\n---END_MAKER_OUTPUT---")

    def _write_maker_step1_red(self, files=None, output=None, confirmed=True, tdd_skip=False):
        self._write_result(
            f"---MAKER_OUTPUT---\n{_maker_step1_red_json(files, output, confirmed, tdd_skip)}\n"
            f"---END_MAKER_OUTPUT---")

    def _write_maker_step2_green(self, files_created=None, files_modified=None,
                                 plan_path="/p.md", **kw):
        self._write_result(
            f"---MAKER_OUTPUT---\n{_maker_step2_green_json(files_created, files_modified, plan_path, **kw)}\n"
            f"---END_MAKER_OUTPUT---")

    def _write_checker_consistent(self):
        self._write_result(
            f"---CHECKER_OUTPUT---\n{_checker_consistent_json()}\n---END_CHECKER_OUTPUT---")

    def _commit_score_samples(self, machine, first=None, second=None):
        first = first if first is not None else _score_json(95, "PASS")
        second = second if second is not None else first
        machine.next()
        self._write_result(first)
        first_result = machine.commit()
        machine.next()
        self._write_result(second)
        return first_result, machine.commit()

    def _drive_to_green(self, machine):
        """Helper: run SCORE + MAKER steps to reach CHECKER."""
        self._commit_score_samples(machine)
        machine.next()
        plan_path = "plans/test-change/test-module-plan.md"
        plan_full = os.path.join(self.root, plan_path)
        os.makedirs(os.path.dirname(plan_full), exist_ok=True)
        open(plan_full, "w").close()
        self._write_maker_step0(plan_path)
        machine.commit()
        machine.next()
        self._write_maker_step1_red(["/t/Foo.java"])
        machine.commit()
        machine.next()
        self._write_maker_step2_green(["/m/Foo.java"],
                                      plan_path="/p.md",
                                      test_total=5, test_pass=5, test_fail=0)
        machine.commit()

    def _drive_to_step1(self, machine, plan_body):
        """Drive READY module through SCORE + MAKER_STEP0 (with plan evidence
        verified) to MAKER_STEP1_RED, ready for a gap_audit commit."""
        self._commit_score_samples(machine)
        machine.next()
        plan_path = "plans/test-change/test-module-plan.md"
        plan_full = os.path.join(self.root, plan_path)
        os.makedirs(os.path.dirname(plan_full), exist_ok=True)
        with open(plan_full, "w") as f:
            f.write(plan_body)
        self._write_maker_step0(plan_path)
        r = machine.commit()
        self.assertEqual(r["next_action"], "MAKER_STEP1_RED")

    def _write_maker_step1_red_with_gap_audit(self, audit):
        payload = {
            "status": "SUCCESS",
            "tdd_red_evidence": {
                "test_files_written": ["/src/test/FooTest.java"],
                "red_test_output": "Tests run: 12, Failures: 2, Errors: 0",
                "red_confirmed": True,
                "tdd_skip": False,
            },
            "gap_audit": audit,
        }
        self._write_result(
            f"---MAKER_OUTPUT---\n{json.dumps(payload)}\n---END_MAKER_OUTPUT---")

    def test_full_round_trip(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        # Commit 4 tightens _execute_synced: any repo rc!=0 -> BLOCKED.
        # The tmp dir has no pom.xml, so stub the final mvn invocation.
        _stub = _mock.patch("machine.subprocess.run",
                            return_value=types.SimpleNamespace(
                                returncode=0, stdout="", stderr=""))
        _stub.start()
        self.addCleanup(_stub.stop)

        r = machine.next()
        self.assertEqual(r["action"], "SCORE")
        self.assertEqual(r["module"], self.key)

        _, r = self._commit_score_samples(machine)
        self.assertEqual(r["next_action"], "MAKER_STEP0")

        r = machine.next()
        self.assertEqual(r["action"], "MAKER_STEP0")

        plan_path = "plans/test-change/test-module-plan.md"
        plan_full = os.path.join(self.root, plan_path)
        os.makedirs(os.path.dirname(plan_full), exist_ok=True)
        with open(plan_full, "w") as f:
            f.write("# Plan\n")
        self._write_maker_step0(plan_path)
        r = machine.commit()
        self.assertEqual(r["next_action"], "MAKER_STEP1_RED")

        r = machine.next()
        self.assertEqual(r["action"], "MAKER_STEP1_RED")

        self._write_maker_step1_red(["/src/test/FooTest.java"])
        r = machine.commit()
        self.assertEqual(r["next_action"], "MAKER_STEP2_GREEN")

        r = machine.next()
        self.assertEqual(r["action"], "MAKER_STEP2_GREEN")

        self._write_maker_step2_green(["/src/main/Foo.java"], [],
                                      plan_path="/abs/plan.md",
                                      test_total=5, test_pass=5, test_fail=0)
        r = machine.commit()
        self.assertEqual(r["next_action"], "CHECKER")

        r = machine.next()
        self.assertEqual(r["action"], "CHECKER")

        self._write_checker_consistent()
        r = machine.commit()
        self.assertEqual(r["next_action"], "CODE_REVIEW")

        r = machine.next()
        self.assertEqual(r["action"], "CODE_REVIEW")

        self._write_result(json.dumps({"issues": []}))
        r = machine.commit()
        self.assertEqual(r["next_action"], "_SYNCED_")

        r = machine.next()
        self.assertEqual(r["action"], "IDLE")

        sm = StateManager(self.root)
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["status"], SYNCED)

    def test_code_review_issues_route_to_fix_and_are_stored(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        self._drive_to_green(machine)

        machine.next()
        self._write_checker_consistent()
        machine.commit()

        machine.next()
        self._write_result(json.dumps({
            "issues": [
                {"severity": "important",
                 "text": "Foo.java:12 — exception swallowed"},
                {"severity": "important",
                 "text": "Foo.java:20 — tx still commits"},
                {"severity": "minor",
                 "text": "Bar.java:5 — POST vs GET"},
            ],
        }))
        r = machine.commit()
        self.assertEqual(r["next_action"], "CODE_REVIEW_FIX")

        sm = StateManager(self.root)
        state = sm.load()
        issues = state["modules"][self.key].get("review_issues", [])
        self.assertEqual(len(issues), 3)
        self.assertEqual(issues[0]["severity"], "important")

    def _maker_fix_block(self, files_modified, files_created=None):
        return ("---MAKER_OUTPUT---\n" + json.dumps({
            "status": "SUCCESS", "fixed_items": [], "remaining_items": [],
            "files_created": files_created or [],
            "files_modified": files_modified,
            "build_result": "BUILD SUCCESS",
        }) + "\n---END_MAKER_OUTPUT---")

    def test_red_test_files_survive_the_green_commit(self):
        """诊断出的孔洞：清单只有 GREEN 一个写手且是赋值，RED 写完测试就没人
        记账，GREEN 再整体覆盖一次 —— 最终测试 scope 看不见 RED 的文件。"""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)
        m = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(m["files_created"], ["/m/Foo.java"])
        self.assertEqual(m["files_modified"], ["/t/Foo.java"])

    def test_fix_steps_add_to_the_footprint_instead_of_replacing_it(self):
        """越界修复今天完全不可见（一轮 9 个脏文件 vs 3 个申报）。修复步必须把
        自己改的文件并进同一份清单，供 CHECKER/CODE_REVIEW 与 SYNCED 闸使用。"""
        from constants import CHECKER
        self._init_module_ready()
        machine = StateMachine(self.root)
        state = StateManager(self.root).load()
        module = state["modules"][self.key]
        module["files_modified"] = ["/m/Foo.java"]
        r = machine._commit_maker_fix(
            state, self.key, module, self._maker_fix_block(["/m/Bar.java"]))
        self.assertEqual(r, CHECKER)
        r = machine._commit_code_review_fix(
            state, self.key, module, self._maker_fix_block(
                ["/m/Foo.java", "/t/BarTest.java"], ["/t/NewTest.java"]))
        self.assertEqual(r, CHECKER)
        self.assertEqual(module["files_modified"],
                         ["/m/Foo.java", "/m/Bar.java", "/t/BarTest.java"])
        self.assertEqual(module["files_created"], ["/t/NewTest.java"])

    def test_new_round_clears_the_previous_footprint(self):
        """清单按轮并集，轮起点（spec hash 变更）必须清零，否则上一轮的文件会
        混进本轮的 -pl scope。"""
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["status"] = SYNCED
        state["modules"][self.key]["ever_synced"] = True
        state["modules"][self.key]["files_modified"] = ["/m/Old.java"]
        sm.save(state)
        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "a") as f:
            f.write("\n## New Scenario\n")
        StateMachine(self.root).next()
        m = sm.load()["modules"][self.key]
        self.assertEqual(m["files_modified"], [])
        self.assertEqual(m["files_created"], [])

    def test_bedrock_code_review_fix_exhausted_blocks_not_synced(self):
        """CODE_REVIEW_FIX edits code; when the fix budget is exhausted it
        must go BLOCKED, never _SYNCED (that would merge the last edit with no
        CHECKER re-verify)."""
        from constants import BLOCKED, MAX_REVIEW_FIX_CYCLES
        self._init_module_ready()
        machine = StateMachine(self.root)
        sm = StateManager(self.root)
        state = sm.load()
        module = state["modules"][self.key]
        module["review_fix_attempt"] = MAX_REVIEW_FIX_CYCLES + 1
        r = machine._commit_code_review_fix(
            state, self.key, module,
            f"---MAKER_OUTPUT---\n{_maker_fix_json()}\n---END_MAKER_OUTPUT---")
        self.assertIsNone(r)
        self.assertEqual(module["status"], BLOCKED)

    def test_bedrock_code_review_open_issues_exhausted_blocks(self):
        """CODE_REVIEW still reporting critical issues after the fix budget
        must BLOCK, not silently merge unresolved issues to SYNCED."""
        from constants import BLOCKED, MAX_REVIEW_FIX_CYCLES
        self._init_module_ready()
        machine = StateMachine(self.root)
        sm = StateManager(self.root)
        state = sm.load()
        module = state["modules"][self.key]
        module["review_fix_attempt"] = MAX_REVIEW_FIX_CYCLES
        r = machine._commit_code_review(
            state, self.key, module,
            json.dumps({"issues": [{"severity": "critical",
                                    "text": "Foo.java:9 — NPE on null"}]}))
        self.assertIsNone(r)
        self.assertEqual(module["status"], BLOCKED)

    def test_bedrock_clean_code_review_still_syncs(self):
        """Guard against over-blocking: a code review with no issues still
        reaches SYNCED (CODE_REVIEW is read-only and inherits a passed
        CHECKER, so this does not bypass the bedrock)."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        sm = StateManager(self.root)
        state = sm.load()
        module = state["modules"][self.key]
        r = machine._commit_code_review(
            state, self.key, module, json.dumps({"issues": []}))
        self.assertEqual(r, "_SYNCED_")

    def test_align_docs_archives_the_spec_version_it_produced(self):
        # ALIGN_DOCS rewrites spec.md inside the loop without a registration,
        # so its version never reached .loop/backup. The next spec edit then
        # recorded a prev_spec_hash with no file, and CLASSIFY_CHANGE's
        # "baseline unavailable => 重量" rule forced a full round for a one-line
        # change (pc-receipt-control, 2026-12-03 11:26).
        from spec_utils import find_spec_baseline
        self._init_module_ready()
        machine = StateMachine(self.root)
        state = StateManager(self.root).load()
        module = state["modules"][self.key]
        spec_path = os.path.join(
            self.root, "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "w", encoding="utf-8") as f:
            f.write("aligned by ALIGN_DOCS\n")
        r = machine._commit_align_docs(state, self.key, module, json.dumps({
            "status": "SUCCESS", "updated_files": [spec_path]}))
        self.assertEqual(r, "CHECKER")
        self.assertTrue(find_spec_baseline(
            self.root, "test-module", module["spec_hash"]))

    def test_synced_records_the_delivered_spec_version(self):
        # Observability only: SYNCED stamps synced_spec_hash and keeps a copy
        # of that version. The copy must stay out of find_spec_baseline's
        # dirs, or the next round would silently switch to delta scope.
        from spec_utils import compute_spec_hash, find_spec_baseline
        self._init_module_ready()
        machine = StateMachine(self.root)
        state = StateManager(self.root).load()
        module = state["modules"][self.key]
        module["status"] = SYNCED
        module["maker_attempt"] = 1
        machine._execute_synced(state, self.key, module)
        spec_path = os.path.join(
            self.root, "openspec/changes/test-change/specs/test-module/spec.md")
        self.assertEqual(module["synced_spec_hash"],
                         compute_spec_hash(spec_path))
        self.assertEqual(compute_spec_hash(module["synced_spec_snapshot"]),
                         module["synced_spec_hash"])
        self.assertEqual(find_spec_baseline(
            self.root, "test-module", module["synced_spec_hash"]), "")

    def test_clean_code_review_clears_stale_review_issues(self):
        # pc-receipt-control: the 10:29 review's findings stayed in state after
        # the 10:38 review came back clean, so G reported fixed code as broken.
        self._init_module_ready()
        machine = StateMachine(self.root)
        state = StateManager(self.root).load()
        module = state["modules"][self.key]
        module["review_issues"] = [
            {"severity": "important", "text": "Foo.java:12 — already fixed"}]
        r = machine._commit_code_review(
            state, self.key, module, json.dumps({"issues": []}))
        self.assertEqual(r, "_SYNCED_")
        self.assertFalse(module.get("review_issues"))

    def test_synced_clears_stale_block_fields(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        state = StateManager(self.root).load()
        module = state["modules"][self.key]
        module["status"] = SYNCED
        module["maker_attempt"] = 1
        module["block_reason"] = "code review 仍有 0 critical/1 important"
        module["block_kind"] = "review_exhausted"
        module["block_fingerprint"] = {"/repo": "deadbeef"}
        machine._execute_synced(state, self.key, module)
        self.assertEqual(module["status"], SYNCED)
        for stale in ("block_reason", "block_kind", "block_fingerprint"):
            self.assertNotIn(stale, module)

    def test_bedrock_tripwire_refuses_synced_from_code_edit(self):
        """Structural guard: even if a code-editing handler regressed to
        returning _SYNCED, commit() refuses the merge and blocks instead of
        shipping an unverified edit. Proves the bedrock is enforced at the
        dispatch layer, not just per-handler."""
        from constants import BLOCKED, MAKER_FIX, PARTIAL
        self._init_module_ready()
        machine = StateMachine(self.root)
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["status"] = PARTIAL
        StateManager.set_current(state, self.key, MAKER_FIX)
        sm.save(state)
        # a result file must exist for commit() to read
        self._write_maker_step2_green(["/m/Foo.java"], plan_path="/p.md")
        # simulate a buggy handler that wrongly declares done -> SYNCED
        machine._handlers[MAKER_FIX] = lambda s, k, m, t: "_SYNCED_"
        r = machine.commit()
        self.assertNotEqual(r["next_action"], "_SYNCED_")
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["status"], BLOCKED)
        self.assertTrue(any(
            "基石守卫" in (t.get("output") or "") for t in state["trace"]))

    def test_block_persists_reason_on_module(self):
        """The reason must land on the module (state.json), not only in the
        20-entry trace ring — the scheduler reads state.json to tell the user
        *why* a module is blocked."""
        from constants import BLOCKED, CODE_REVIEW, MAX_REVIEW_FIX_CYCLES
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["review_fix_attempt"] = MAX_REVIEW_FIX_CYCLES
        StateManager.set_current(state, self.key, CODE_REVIEW, 0)
        sm.save(state)
        self._write_result(json.dumps(
            {"issues": [{"severity": "critical", "text": "Foo.java:9 — NPE"}]}))
        r = StateMachine(self.root).commit()
        self.assertIsNone(r["next_action"])
        m = sm.load()["modules"][self.key]
        self.assertEqual(m["status"], BLOCKED)
        self.assertEqual(
            m["block_reason"],
            f"code review 仍有 1 critical/0 important，"
            f"{MAX_REVIEW_FIX_CYCLES} 轮修复未清零")
        self.assertEqual(m["block_kind"], "review_exhausted")

    def test_review_fix_overrun_is_tagged_review_exhausted(self):
        from constants import (BLOCKED, CODE_REVIEW_FIX, PARTIAL,
                               MAX_REVIEW_FIX_CYCLES)
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["status"] = PARTIAL
        state["modules"][self.key]["review_fix_attempt"] = (
            MAX_REVIEW_FIX_CYCLES + 1)
        StateManager.set_current(state, self.key, CODE_REVIEW_FIX)
        sm.save(state)
        self._write_maker_step2_green(["/m/Foo.java"], plan_path="/p.md")
        StateMachine(self.root).commit()
        m = sm.load()["modules"][self.key]
        self.assertEqual(m["status"], BLOCKED)
        self.assertEqual(m["block_kind"], "review_exhausted")

    def test_tripwire_persists_block_reason(self):
        """The tripwire writes BLOCKED inline; it must record the same reason
        the trace line carries, and keep the trace text unchanged."""
        from constants import BLOCKED, MAKER_FIX, PARTIAL
        self._init_module_ready()
        machine = StateMachine(self.root)
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["status"] = PARTIAL
        StateManager.set_current(state, self.key, MAKER_FIX)
        sm.save(state)
        self._write_maker_step2_green(["/m/Foo.java"], plan_path="/p.md")
        machine._handlers[MAKER_FIX] = lambda s, k, m, t: "_SYNCED_"
        machine.commit()
        state = sm.load()
        m = state["modules"][self.key]
        self.assertEqual(m["status"], BLOCKED)
        self.assertEqual(m["block_reason"],
                         "基石守卫:代码变更后未经 CHECKER 复验,拒绝 SYNCED")
        self.assertEqual(m["block_kind"], "guard")
        entry = next(t for t in state["trace"]
                     if "基石守卫" in (t.get("output") or ""))
        self.assertTrue(entry["output"].endswith("-> BLOCKED"))
        self.assertEqual(entry["result"], "❌")

    def test_checker_hard_errors_persist_block_reason_with_marker(self):
        """CHECKER's exhausted-budget block writes status inline and forgets
        the ❌ marker; route it through _block so reason + marker are uniform."""
        from constants import BLOCKED, CHECKER, MAX_MAKER_ATTEMPTS
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["maker_attempt"] = MAX_MAKER_ATTEMPTS
        StateManager.set_current(state, self.key, CHECKER, MAX_MAKER_ATTEMPTS)
        sm.save(state)
        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1,
            "hard_error_count": 1,
            "soft_warning_count": 0,
            "info_count": 0,
            "discrepancies": [
                {"severity": "HARD_ERROR", "type": "A",
                 "description": "missing field"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 4, "failed": 1, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = StateMachine(self.root).commit()
        self.assertIsNone(r["next_action"])
        state = sm.load()
        m = state["modules"][self.key]
        self.assertEqual(m["status"], BLOCKED)
        self.assertEqual(
            m["block_reason"],
            f"hard errors persist after {MAX_MAKER_ATTEMPTS} MAKER_FIX attempts")
        self.assertEqual(m["block_kind"], "checker_exhausted")
        # no fingerprint: a quality block is never eligible for a gate re-run
        self.assertIsNone(m["block_fingerprint"])
        entry = next(t for t in state["trace"]
                     if "hard errors persist" in (t.get("output") or ""))
        self.assertTrue(entry["output"].endswith("-> BLOCKED"))
        self.assertEqual(entry["result"], "❌")

    def _drive_to_clean_review(self):
        """Drive READY→…→CODE_REVIEW and write a clean review result, leaving
        commit() ready to run the final gate. Returns the machine."""
        machine = StateMachine(self.root)
        self._drive_to_green(machine)
        self._write_checker_consistent()
        r = machine.commit()
        self.assertEqual(r["next_action"], "CODE_REVIEW")
        machine.next()
        # the declared /m/Foo.java maps to no maven module under this temp
        # root, which makes the gate skip the run; clear it so the repo-wide
        # command executes (same fixture shape as TestExecuteSyncedMultiRepo)
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["files_created"] = []
        state["modules"][self.key]["files_modified"] = []
        sm.save(state)
        self._write_result(json.dumps({"issues": []}))
        return machine

    def _commit_clean_review_with_rc(self, rc):
        """Commit a clean review with the final test run stubbed to `rc`."""
        machine = self._drive_to_clean_review()
        fake = types.SimpleNamespace(returncode=rc, stdout="boom", stderr="")
        with _mock.patch("machine.subprocess.run", return_value=fake):
            return machine.commit()

    def _commit_clean_review_with_timeout(self):
        """Commit a clean review whose final test run is killed by the budget
        — the 2026-09-28 incident's exact shape."""
        import subprocess
        from constants import FINAL_TEST_TIMEOUT_SECONDS
        machine = self._drive_to_clean_review()
        exc = subprocess.TimeoutExpired(["mvn", "clean", "test"],
                                        FINAL_TEST_TIMEOUT_SECONDS,
                                        output=b"OUT-TAIL", stderr=b"ERR-TAIL")
        with _mock.patch("machine.subprocess.run", side_effect=exc):
            return machine.commit()

    def test_commit_returns_blocked_status_when_final_tests_red(self):
        """_execute_synced blocks on a red final test run, but commit()
        discards that return and still reports next_action=_SYNCED_. The real
        post-step status must also be returned, else the scheduler pushes a
        false 「→ SYNCED」 and a false 「执行完成（成功）」."""
        from constants import BLOCKED
        self._init_module_ready()
        r = self._commit_clean_review_with_rc(1)
        self.assertEqual(r["next_action"], "_SYNCED_")
        self.assertEqual(r["status"], BLOCKED)
        self.assertEqual(StateManager(self.root).load()["modules"][self.key]
                         ["status"], BLOCKED)

    def test_commit_returns_status_synced_on_clean_sync(self):
        """Guard against over-reporting: a green final test run still reports
        status=SYNCED, so the new field cannot turn every step into a block."""
        self._init_module_ready()
        r = self._commit_clean_review_with_rc(0)
        self.assertEqual(r["next_action"], "_SYNCED_")
        self.assertEqual(r["status"], SYNCED)

    def test_commit_trace_shows_blocked_not_synced_when_gate_blocks(self):
        """The gate refused the merge, but next_action still carries the
        routing token, so the raw display claimed 「committed -> SYNCED ✅」
        right after _block's ❌ line — which reads as 「CODE_REVIEW 阶段阻塞」."""
        from constants import BLOCKED
        self._init_module_ready()
        r = self._commit_clean_review_with_rc(1)
        self.assertEqual(r["next_action"], "_SYNCED_")  # routing contract
        entry = StateManager(self.root).load()["trace"][-1]
        self.assertEqual(entry["output"], f"committed -> {BLOCKED}")
        self.assertEqual(entry["result"], "❌")

    def test_commit_trace_shows_blocked_on_gate_timeout(self):
        """The 2026-09-28 incident: green code, mvn killed by the budget,
        trace still claiming SYNCED."""
        from constants import BLOCKED
        self._init_module_ready()
        r = self._commit_clean_review_with_timeout()
        self.assertEqual(r["status"], BLOCKED)
        entry = StateManager(self.root).load()["trace"][-1]
        self.assertEqual(entry["output"], f"committed -> {BLOCKED}")
        self.assertEqual(entry["result"], "❌")

    def test_commit_trace_still_shows_synced_when_gate_passes(self):
        """Guard against over-correcting: a green gate must not look blocked.
        Green before and after the fix by design."""
        self._init_module_ready()
        self._commit_clean_review_with_rc(0)
        entry = StateManager(self.root).load()["trace"][-1]
        self.assertEqual(entry["output"], "committed -> SYNCED")
        self.assertEqual(entry["result"], "✅")

    def test_score_clears_stale_review_fix_attempt(self):
        """review_fix_attempt left over from a run that died mid-fix must
        reset on the next cycle's SCORE commit, else the
        MAX_REVIEW_FIX_CYCLES guard skips CODE_REVIEW_FIX."""
        from constants import MAX_REVIEW_FIX_CYCLES
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["review_fix_attempt"] = MAX_REVIEW_FIX_CYCLES
        sm.save(state)
        machine = StateMachine(self.root)

        _, r = self._commit_score_samples(machine)
        self.assertEqual(r["next_action"], "MAKER_STEP0")

        state = sm.load()
        self.assertEqual(state["modules"][self.key]["review_fix_attempt"], 0)

    def test_score_below_threshold(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        _, r = self._commit_score_samples(machine, _score_json(75, "PASS"))
        self.assertIsNone(r["next_action"])

        sm = StateManager(self.root)
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["status"], NEEDS_REFINEMENT)
        self.assertEqual(state["modules"][self.key]["last_score"], 75)
        self.assertTrue(any(
            t.get("output") == "committed -> IDLE (SCORE 75/100)"
            for t in state["trace"]))

    def test_score_cross_consistency_fail(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        _, r = self._commit_score_samples(machine, _score_json(95, "FAIL"))
        self.assertIsNone(r["next_action"])

        sm = StateManager(self.root)
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["status"], NEEDS_REFINEMENT)
        self.assertEqual(state["modules"][self.key]["last_score"], 85)

    def test_score_persists_cross_consistency_detail(self):
        """The FAIL gate caps the score at 85 but explains nothing today —
        the detail has to reach state.json for the scheduler to show it."""
        self._init_module_ready()
        machine = StateMachine(self.root)

        self._commit_score_samples(machine, _score_json(
            95, "FAIL", "spec.md:342 依赖 callbackType，:338 未定义"))

        state = StateManager(self.root).load()
        self.assertEqual(
            state["modules"][self.key]["cross_consistency_detail"],
            "spec.md:342 依赖 callbackType，:338 未定义")

    def test_score_pins_hash_and_appends_history(self):
        """The score carries the exact spec hash it judged and keeps a
        capped history — without both, "why did the score change" is
        unanswerable (spec diff vs model noise)."""
        from constants import SCORE_HISTORY_RETENTION
        self._init_module_ready()
        machine = StateMachine(self.root)

        for _ in range(SCORE_HISTORY_RETENTION + 2):
            self._commit_score_samples(machine, _score_json(75, "PASS"))

        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(len(module["score_history"]),
                         SCORE_HISTORY_RETENTION)
        self.assertEqual(module["last_score_hash"], module["spec_hash"])

    def test_score_history_records_hash_and_cross(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        self._commit_score_samples(
            machine, _score_json(95, "FAIL", "a vs b"))

        module = StateManager(self.root).load()["modules"][self.key]
        entry = module["score_history"][-1]
        self.assertEqual(entry["score"], 85)
        self.assertEqual(entry["cross"], "FAIL")
        self.assertEqual(entry["hash"], module["spec_hash"])
        self.assertEqual(entry["gap_count"], 0)
        self.assertEqual(entry["contradiction_count"], 1)
        self.assertEqual(entry["sample_scores"], [95, 95])
        self.assertEqual(entry["contradiction_details"], ["a vs b"])
        self.assertEqual(module["last_score_hash"], module["spec_hash"])

    def test_score_absent_detail_persists_none(self):
        """Written as None, not skipped: a conditional write would leave the
        previous cycle's FAIL detail behind on a later PASS."""
        self._init_module_ready()
        machine = StateMachine(self.root)

        self._commit_score_samples(machine, _score_json(95, "PASS"))

        state = StateManager(self.root).load()
        self.assertIsNone(
            state["modules"][self.key]["cross_consistency_detail"])

    def test_score_stages_first_sample_without_advancing_state(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        machine.next()
        self._write_result(_structured_score_json())
        r1 = machine.commit()

        self.assertEqual(r1["result"], "sample_staged")
        self.assertEqual(r1["score_sample"], 1)
        self.assertEqual(r1["next_action"], "SCORE")
        module = StateManager(self.root).load()["modules"][self.key]
        self.assertIsNone(module.get("last_score"))
        self.assertFalse(module.get("score_history"))
        self.assertEqual(module["status"], READY)
        self.assertTrue(os.path.exists(os.path.join(
            self.root, ".loop", "score-sample.json")))
        with open(self._result_path()) as f:
            self.assertEqual(f.read(), "")

        r2 = machine.next()
        self.assertEqual(r2["action"], "SCORE")

    def test_score_merges_two_samples_into_one_history_entry(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        weak_second = _structured_score_json(gaps={"api_contract": [{
            "line": 5, "quote": "Create item", "claim": "缺失败响应"}]})

        first, final = self._commit_score_samples(
            machine, _structured_score_json(), weak_second)

        self.assertEqual(first["score_sample"], 1)
        self.assertIsNone(final["next_action"])
        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 85)
        self.assertEqual(module["status"], NEEDS_REFINEMENT)
        self.assertEqual(module["score_verdicts"]["api_contract"], "weak")
        self.assertEqual(len(module["score_gap_items"]), 1)
        self.assertEqual(module["score_validation"]["samples"], 2)
        self.assertEqual(module["score_validation"]["sample_scores"], [100, 85])
        self.assertEqual(len(module["score_history"]), 1)
        history = module["score_history"][0]
        self.assertEqual(history["score"], 85)
        self.assertEqual(history["gap_count"], 1)
        self.assertEqual(history["contradiction_count"], 0)
        self.assertEqual(history["sample_scores"], [100, 85])
        self.assertEqual(history["contradiction_details"], [])
        self.assertFalse(os.path.exists(os.path.join(
            self.root, ".loop", "score-sample.json")))

    def test_score_second_sample_contradiction_overrides_first_pass(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        contradiction = _structured_score_json(contradictions=[{
            "lines": [5, 7],
            "quotes": ["Create item", "item exists"],
            "detail": "spec.md:5 与 :7 矛盾",
        }])

        _, final = self._commit_score_samples(
            machine, _structured_score_json(), contradiction)

        self.assertIsNone(final["next_action"])
        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 85)
        self.assertEqual(module["score_cross"], "FAIL")
        self.assertEqual(module["cross_consistency_detail"],
                         "spec.md:5 与 :7 矛盾")
        self.assertEqual(len(module["score_history"]), 1)
        history = module["score_history"][0]
        self.assertEqual(history["gap_count"], 0)
        self.assertEqual(history["contradiction_count"], 1)
        self.assertEqual(history["sample_scores"], [100, 85])
        self.assertEqual(history["contradiction_details"],
                         ["spec.md:5 与 :7 矛盾"])

    def test_score_invalid_second_sample_keeps_first_staged(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        machine.next()
        self._write_result(_structured_score_json())
        self.assertEqual(machine.commit()["score_sample"], 1)

        machine.next()
        self._write_result(_structured_score_json(gaps={
            "api_contract": [{
                "line": 5, "quote": "这句话不在 spec 里",
                "claim": "编造缺口"}]}))
        bad = machine.commit()
        self.assertIn("unverifiable", bad["error"])
        module = StateManager(self.root).load()["modules"][self.key]
        self.assertIsNone(module.get("last_score"))
        self.assertTrue(os.path.exists(os.path.join(
            self.root, ".loop", "score-sample.json")))

        machine.next()
        self._write_result(_structured_score_json(gaps={
            "api_contract": [{
                "line": 5, "quote": "Create item",
                "claim": "缺失败响应"}]}))
        final = machine.commit()
        self.assertIsNone(final["next_action"])
        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 85)
        self.assertEqual(module["score_validation"]["sample_scores"], [100, 85])
        self.assertEqual(len(module["score_history"]), 1)

    def test_score_spec_change_between_samples_discards_stale_first(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        machine.next()
        self._write_result(_structured_score_json())
        self.assertEqual(machine.commit()["score_sample"], 1)

        spec_path = os.path.join(
            self.root, "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "a") as f:
            f.write("- **WHEN** edit between samples\n")
        machine.next()
        self._write_result(_structured_score_json())
        restaged = machine.commit()
        self.assertEqual(restaged["score_sample"], 1)
        module = StateManager(self.root).load()["modules"][self.key]
        self.assertIsNone(module.get("last_score"))

        machine.next()
        self._write_result(_structured_score_json())
        final = machine.commit()
        self.assertEqual(final["next_action"], "MAKER_STEP0")
        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 100)

    def test_score_structured_second_sample_replaces_stale_legacy_first(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        machine.next()
        self._write_score(score=95, cross="PASS")
        self.assertEqual(machine.commit()["score_sample"], 1)

        machine.next()
        self._write_result(_structured_score_json())
        restaged = machine.commit()
        self.assertEqual(restaged["score_sample"], 1)
        module = StateManager(self.root).load()["modules"][self.key]
        self.assertIsNone(module.get("last_score"))

        machine.next()
        self._write_result(_structured_score_json())
        final = machine.commit()
        self.assertEqual(final["next_action"], "MAKER_STEP0")
        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 100)
        self.assertTrue(module["score_validation"]["validated"])

    def test_structured_score_all_strong_passes_at_100(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        _, r = self._commit_score_samples(machine, _structured_score_json())
        self.assertEqual(r["next_action"], "MAKER_STEP0")

        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 100)
        self.assertEqual(module["score_cross"], "PASS")
        self.assertEqual(module["score_dimensions"]["scenario_coverage"], "ok")
        self.assertTrue(module["score_validation"]["validated"])
        self.assertEqual(module["score_verdicts"]["api_contract"], "strong")

    def test_structured_score_adequate_fails(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        adequate = _structured_score_json(verdicts={
            k: "adequate" for k in (
                "scenario_coverage", "field_completeness",
                "api_contract", "exception_coverage")})

        _, r = self._commit_score_samples(machine, adequate)
        self.assertIsNone(r["next_action"])

        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 56)
        self.assertEqual(module["status"], NEEDS_REFINEMENT)

    def test_structured_score_weak_with_verified_gap_fails(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        weak = _structured_score_json(gaps={"scenario_coverage": [
            {"line": 5, "quote": "Create item", "claim": "缺异常场景"}]})

        _, r = self._commit_score_samples(machine, weak)
        self.assertIsNone(r["next_action"])

        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 85)
        self.assertEqual(module["score_dimensions"]["scenario_coverage"],
                         "spec.md:5 缺异常场景")
        self.assertEqual(len(module["score_gap_items"]), 1)
        self.assertEqual(module["score_gap_items"][0]["line"], 5)

    def test_structured_cross_fail_requires_verified_contradiction(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        contradiction = _structured_score_json(contradictions=[{
            "lines": [5, 7],
            "quotes": ["Create item", "item exists"],
            "detail": "spec.md:5 与 :7 矛盾",
        }])

        _, r = self._commit_score_samples(machine, contradiction)
        self.assertIsNone(r["next_action"])

        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 85)
        self.assertEqual(module["score_cross"], "FAIL")
        self.assertEqual(module["cross_consistency_detail"],
                         "spec.md:5 与 :7 矛盾")
        self.assertEqual(len(module["cross_contradictions"]), 1)

    def test_structured_unverifiable_quote_triggers_format_repair(self):
        self._init_module_ready()
        machine = StateMachine(self.root)

        machine.next()
        self._write_result(_structured_score_json(
            gaps={"scenario_coverage": [
                {"line": 5, "quote": "这句话不在 spec 里",
                 "claim": "编造缺口"}]}))
        r = machine.commit()
        self.assertIn("error", r)
        self.assertIn("Output format error", r["error"])
        self.assertIn("unverifiable", r["error"])

        module = StateManager(self.root).load()["modules"][self.key]
        self.assertIsNone(module.get("last_score"))

    def test_structured_hard_floor_caps_empty_spec_at_89(self):
        spec_path = os.path.join(
            self.root, "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "w") as f:
            f.write("# Test Spec\n\nno scenarios here\n")
        self._init_module_ready()
        machine = StateMachine(self.root)

        _, r = self._commit_score_samples(machine, _structured_score_json())
        self.assertIsNone(r["next_action"])

        module = StateManager(self.root).load()["modules"][self.key]
        self.assertEqual(module["last_score"], 89)
        self.assertTrue(module["score_validation"]["hard_floor"])

    def test_checker_hard_error_retry(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        r = machine.next()
        self.assertEqual(r["action"], "CHECKER")

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1,
            "hard_error_count": 1,
            "soft_warning_count": 0,
            "info_count": 0,
            "discrepancies": [
                {"severity": "HARD_ERROR", "type": "A",
                 "description": "missing field"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 4, "failed": 1, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "MAKER_FIX")

        sm = StateManager(self.root)
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["maker_attempt"], 2)

    def test_checker_hard_errors_exhausted_blocks_module(self):
        """MAKER_FIX budget exhausted with hard errors still present →
        module transitions to BLOCKED instead of re-running SCORE→MAKER→
        CHECKER forever (the old path left it READY and every run looped
        until MAX_TOTAL_STEPS)."""
        from constants import BLOCKED, MAX_MAKER_ATTEMPTS
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        def hard_error_result():
            return json.dumps({
                "status": "INCONSISTENT",
                "discrepancy_count": 1,
                "hard_error_count": 1,
                "soft_warning_count": 0,
                "info_count": 0,
                "discrepancies": [
                    {"severity": "HARD_ERROR", "type": "A",
                     "description": "missing field"},
                ],
                "test_results": {"class_name": "FooTest", "total": 5,
                                 "passed": 4, "failed": 1, "errors": 0},
                "coverage": {"tested": 1, "total": 1},
            })

        def write_checker_failure():
            self._write_result(
                f"---CHECKER_OUTPUT---\n{hard_error_result()}\n"
                f"---END_CHECKER_OUTPUT---")

        r = machine.next()
        self.assertEqual(r["action"], "CHECKER")
        write_checker_failure()
        r = machine.commit()
        self.assertEqual(r["next_action"], "MAKER_FIX")

        # each remaining budget slot: MAKER_FIX then another failing CHECKER
        for _ in range(MAX_MAKER_ATTEMPTS - 1):
            r = machine.next()
            self.assertEqual(r["action"], "MAKER_FIX")
            self._write_result(
                f"---MAKER_OUTPUT---\n{_maker_fix_json()}\n"
                f"---END_MAKER_OUTPUT---")
            machine.commit()
            r = machine.next()
            self.assertEqual(r["action"], "CHECKER")
            write_checker_failure()
            r = machine.commit()

        self.assertIsNone(r["next_action"])
        sm = StateManager(self.root)
        state = sm.load()
        module = state["modules"][self.key]
        self.assertEqual(module["status"], BLOCKED)
        self.assertEqual(module["maker_attempt"], MAX_MAKER_ATTEMPTS)
        # BLOCKED is terminal: no auto routing until the user edits the spec
        r = StateMachine(self.root).next()
        self.assertEqual(r["action"], "IDLE")
        self.assertIn("被阻塞", r["message"])

    def test_checker_soft_warning_gray_list(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1,
            "hard_error_count": 0,
            "soft_warning_count": 1,
            "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "B",
                 "description": "method mismatch"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "_GRAY_LIST_")

        sm = StateManager(self.root)
        state = sm.load()
        self.assertTrue(len(state["gray_drafts"]) > 0)
        module = state["modules"][self.key]
        self.assertEqual(module.get("_gray_resume"), "MAKER_FIX")

    def test_checker_gray_list_resumes_to_maker_fix_after_accept(self):
        """After all gray drafts accepted, next() resumes to MAKER_FIX."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1,
            "hard_error_count": 0,
            "soft_warning_count": 1,
            "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "B",
                 "description": "method mismatch"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "_GRAY_LIST_")

        sm = StateManager(self.root)
        state = sm.load()
        for d in state["gray_drafts"]:
            d["status"] = "accepted"
        sm.save(state)

        r = machine.next()
        self.assertEqual(r["action"], "MAKER_FIX")
        self.assertEqual(r["module"], self.key)
        state = sm.load()
        self.assertNotIn("_gray_resume", state["modules"].get(self.key, {}))

    def test_checker_gray_list_resumes_to_code_review_after_all_rejected(self):
        """After all gray drafts rejected, next() resumes to CODE_REVIEW."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1,
            "hard_error_count": 0,
            "soft_warning_count": 1,
            "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "B",
                 "description": "method mismatch"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "_GRAY_LIST_")

        sm = StateManager(self.root)
        state = sm.load()
        for d in state["gray_drafts"]:
            d["status"] = "rejected"
        sm.save(state)

        r = machine.next()
        self.assertEqual(r["action"], "ALIGN_DOCS")
        self.assertEqual(r["module"], self.key)
        state = sm.load()
        self.assertNotIn("_gray_resume", state["modules"].get(self.key, {}))

    def _park_on_gray_list(self, draft_status):
        """Construct the post-CHECKER parked state without the full round-trip:
        module A stays READY with _gray_resume, plus a competing PARTIAL module
        B (PARTIAL outranks READY in select_next_module)."""
        from constants import PARTIAL
        sm = StateManager(self.root)
        state = sm.init_state()
        StateManager.add_module(state, self.key, "test-change", "test-module")
        StateManager.add_module(state, "test-change/other-module",
                                "test-change", "other-module")
        state["modules"]["test-change/other-module"]["status"] = PARTIAL
        state["modules"][self.key].update(
            status=READY, soft_warnings=[{"type": "B",
                                          "description": "method mismatch"}],
            maker_attempt=1, _gray_resume="MAKER_FIX")
        state["gray_drafts"] = [{"id": 1, "module": self.key,
                                 "status": draft_status,
                                 "summary": "method mismatch"}]
        sm.save(state)
        return sm

    def test_gray_resume_jumps_queue_ahead_of_partial(self):
        """Adjudicated module must resume before any newly registered spec,
        otherwise PARTIAL starves it and the run drifts to another spec."""
        sm = self._park_on_gray_list("accepted")

        r = StateMachine(self.root).next()
        self.assertEqual(r["action"], "MAKER_FIX")
        self.assertEqual(r["module"], self.key)
        self.assertNotIn("_gray_resume", sm.load()["modules"][self.key])

    def test_gray_resume_waits_while_draft_still_pending(self):
        """Unanswered drafts must not be resumed: the parked module keeps its
        marker and the PARTIAL module is selected instead."""
        sm = self._park_on_gray_list("pending")

        r = StateMachine(self.root).next()
        self.assertEqual(r["module"], "test-change/other-module")
        self.assertEqual(r["action"], "SCORE")
        self.assertEqual(
            sm.load()["modules"][self.key].get("_gray_resume"), "MAKER_FIX")

    def test_align_docs_flag_consumed_by_checker_commit(self):
        """_align_done must not survive CHECKER commit, else next() re-dispatches
        a redundant CHECKER after the module reaches SYNCED."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1,
            "hard_error_count": 0,
            "soft_warning_count": 1,
            "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "B",
                 "description": "method mismatch"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "_GRAY_LIST_")

        sm = StateManager(self.root)
        state = sm.load()
        for d in state["gray_drafts"]:
            d["status"] = "rejected"
        sm.save(state)

        # ALIGN_DOCS -> CHECKER route
        r = machine.next()
        self.assertEqual(r["action"], "ALIGN_DOCS")
        self._write_result(json.dumps({
            "status": "SUCCESS",
            "updated_files": ["openspec/changes/chg/specs/m/spec.md"],
            "alignment_report": [{"id": 1, "aligned": True, "note": "ok"}],
        }))
        machine.commit()
        state = sm.load()
        self.assertTrue(state["modules"][self.key].get("_align_done"))

        # CHECKER commit consumes the flag
        self._write_checker_consistent()
        machine.commit()
        state = sm.load()
        self.assertNotIn("_align_done", state["modules"][self.key])
        # and a later next() must NOT re-dispatch CHECKER from the stale flag
        r = machine.next()
        self.assertEqual(r["action"], "CODE_REVIEW")

    def test_checker_gray_list_fallback_when_warnings_unparsed(self):
        """When SOFT_WARNING_COUNT > 0 but no parseable discrepancies,
        fall back to raw count for gray-list routing."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        # soft_warning_count=1 but discrepancies array is empty —
        # tests the raw_soft > len(parsed_soft) fallback in _commit_checker
        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1,
            "hard_error_count": 0,
            "soft_warning_count": 1,
            "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "",
                 "description": "method mismatch"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        # Note: with JSON parsing, the discrepancy IS parsed, so the
        # raw_soft > len(parsed_soft) condition is only relevant for JSON
        # output that the parser cannot parse into 'discrepancies' (shouldn't
        # happen with valid JSON). This test just verifies the GRAY_LIST routing.
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "_GRAY_LIST_")

        sm = StateManager(self.root)
        state = sm.load()
        self.assertEqual(len(state["gray_drafts"]), 1)

    def test_checker_filters_rejected_warnings(self):
        """Checker skips soft_warnings whose description matches a rejected draft."""
        from state import StateManager
        self._init_module_ready()
        machine = StateMachine(self.root)

        sm = StateManager(self.root)
        st = sm.load()
        st.setdefault("gray_drafts", []).append({
            "id": 99, "module": self.key, "status": "rejected",
            "summary": "method mismatch",
        })
        sm.save(st)

        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 2,
            "hard_error_count": 0,
            "soft_warning_count": 2,
            "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "B",
                 "description": "method mismatch"},
                {"severity": "SOFT_WARNING", "type": "C",
                 "description": "new issue"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "_GRAY_LIST_")

        state = sm.load()
        drafts = state["gray_drafts"]
        self.assertEqual(len(drafts), 2)
        archived = [d for d in drafts if d.get("_archived")]
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0]["id"], 99)
        self.assertEqual(archived[0]["status"], "rejected")
        pending = [d for d in drafts if d.get("status") == "pending"]
        self.assertEqual(len(pending), 1)
        self.assertIn("new issue", pending[0]["summary"])

    def test_checker_filters_all_rejected_skips_gray_list(self):
        """When all soft_warnings match rejected drafts, skip GRAY_LIST."""
        from state import StateManager
        self._init_module_ready()
        machine = StateMachine(self.root)

        sm = StateManager(self.root)
        st = sm.load()
        st.setdefault("gray_drafts", []).append({
            "id": 99, "module": self.key, "status": "rejected",
            "summary": "method mismatch",
        })
        sm.save(st)

        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1,
            "hard_error_count": 0,
            "soft_warning_count": 1,
            "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "B",
                 "description": "method mismatch"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "CODE_REVIEW")
        state = sm.load()
        self.assertEqual(len(state["gray_drafts"]), 1)

    def test_checker_demotes_doc_anchor_drift_skips_gray_list(self):
        """plan.md stale line-anchor / test-count drift is demoted to INFO:
        no gray draft, module advances to CODE_REVIEW."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1, "hard_error_count": 0,
            "soft_warning_count": 1, "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "plan deviation",
                 "description": ("plans/foo-plan.md:30 记「18 用例」，本轮实测 "
                                 "SoAfterConsumerTest.java 锚点漂移、用例数已过期")},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "CODE_REVIEW")

        from state import StateManager
        state = StateManager(self.root).load()
        self.assertEqual(len(state.get("gray_drafts", [])), 0)
        notes = state["modules"][self.key].get("doc_anchor_notes", [])
        self.assertEqual(len(notes), 1)

    def test_checker_keeps_spec_semantic_soft_as_gray(self):
        """A real spec.md<->code semantic mismatch must still gray-list."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1, "hard_error_count": 0,
            "soft_warning_count": 1, "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "precision",
                 "description": ("spec.md:143 soStatus 值域不完整，只枚举了 "
                                 "DocOrderHeaderStatusEnum.java:5-18 的取值")},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "_GRAY_LIST_")

    def test_checker_keeps_plan_behavior_contradiction_as_gray(self):
        """A plan.md finding about described behavior contradicting code (no
        drift vocabulary) must still gray-list, not be over-suppressed."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 1, "hard_error_count": 0,
            "soft_warning_count": 1, "info_count": 0,
            "discrepancies": [
                {"severity": "SOFT_WARNING", "type": "plan deviation",
                 "description": ("plan.md 描述先落库后校验，但代码 SoAfterConsumer.java "
                                 "先校验后落库，处理顺序与代码相反")},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        self.assertEqual(r["next_action"], "_GRAY_LIST_")

    def test_checker_fingerprint_suppresses_reworded_findings(self):
        """Rejected fingerprint (file:line) suppresses repeat findings even
        when the LLM rewords the description (exact-match filter misses it)."""
        from state import StateManager
        self._init_module_ready()
        machine = StateMachine(self.root)

        sm = StateManager(self.root)
        st = sm.load()
        st.setdefault("gray_drafts", []).append({
            "id": 99, "module": self.key, "status": "rejected",
            "summary": "Rule.java:236 weight threshold 2000 vs spec 15000",
        })
        sm.save(st)

        self._drive_to_green(machine)

        checker_json = json.dumps({
            "status": "INCONSISTENT",
            "discrepancy_count": 2,
            "hard_error_count": 1,
            "soft_warning_count": 1,
            "info_count": 0,
            "discrepancies": [
                {"severity": "HARD_ERROR", "type": "A",
                 "description": "spec L111 requires 15000 but "
                                 "Rule.java:236 uses 2000"},
                {"severity": "SOFT_WARNING", "type": "B",
                 "description": "weight mismatch at Rule.java:236 "
                                 "(spec L111/L513)"},
            ],
            "test_results": {"class_name": "FooTest", "total": 5,
                             "passed": 5, "failed": 0, "errors": 0},
            "coverage": {"tested": 1, "total": 1},
        })
        self._write_result(
            f"---CHECKER_OUTPUT---\n{checker_json}\n---END_CHECKER_OUTPUT---")
        r = machine.commit()
        # hard suppressed -> no MAKER_FIX; soft suppressed -> no GRAY_LIST
        self.assertEqual(r["next_action"], "CODE_REVIEW")
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["hard_errors"], [])
        self.assertEqual(state["modules"][self.key]["soft_warnings"], [])
        self.assertEqual(
            len(state["modules"][self.key]["suppressed_checker"]), 2)
        self.assertEqual(len(state["gray_drafts"]), 1)

    def test_commit_no_mid_progress(self):
        machine = StateMachine(self.root)
        r = machine.commit()
        self.assertIn("error", r)

    def test_commit_missing_result(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        machine.next()
        r = machine.commit()
        self.assertIn("error", r)

    def test_result_cleared_after_commit(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._commit_score_samples(machine)
        with open(self._result_path()) as f:
            self.assertEqual(f.read(), "")

    def test_synced_hash_change_detection(self):
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["status"] = SYNCED
        state["modules"][self.key]["ever_synced"] = True
        sm.save(state)

        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "a") as f:
            f.write("\n## New Scenario\n")

        machine = StateMachine(self.root)
        r = machine.next()
        self.assertEqual(r["action"], "CLASSIFY_CHANGE")

        sm = StateManager(self.root)
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["status"], "PARTIAL")
        self.assertIsNotNone(
            state["modules"][self.key].get("spec_norm_hash"))

    def test_needs_refinement_hash_change_routes_score(self):
        """NEEDS_REFINEMENT 从未实现（无 ever_synced）→ spec 完善后回 SCORE
        全量重判，绝不走 CLASSIFY（否则可能轻量跳实现→无代码 SYNCED）。"""
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["status"] = NEEDS_REFINEMENT
        sm.save(state)

        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "a") as f:
            f.write("\n## New Scenario\n")

        machine = StateMachine(self.root)
        r = machine.next()
        self.assertEqual(r["action"], "SCORE")

        sm = StateManager(self.root)
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["status"], "PARTIAL")

    def test_partiaL_never_synced_routes_score(self):
        """用户场景：全新 spec 经 spec_result 直接登记为 PARTIAL（从未实现、
        无 ever_synced）→ run_spec 时入口必须是 SCORE，不得走 CLASSIFY 轻量通道。"""
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["status"] = "PARTIAL"
        state["modules"][self.key].pop("ever_synced", None)
        state["current"] = {"module": None, "action": None, "attempt": 0}
        sm.save(state)

        machine = StateMachine(self.root)
        r = machine.next()
        self.assertEqual(r["action"], "SCORE")

    def test_partiaL_ever_synced_routes_classify(self):
        """已实现模块(ever_synced=True)停在 PARTIAL → 入口仍 CLASSIFY
        （有代码可比，允许按改动大小走轻量复验）。"""
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["status"] = "PARTIAL"
        state["modules"][self.key]["ever_synced"] = True
        state["current"] = {"module": None, "action": None, "attempt": 0}
        sm.save(state)

        machine = StateMachine(self.root)
        r = machine.next()
        self.assertEqual(r["action"], "CLASSIFY_CHANGE")

    def test_execute_synced_marks_ever_synced_only_after_maker(self):
        """_execute_synced 仅在本轮跑过 MAKER（maker_attempt>0）时置
        ever_synced；未实现的模块永远拿不到这把'轻量'钥匙。"""
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        machine = StateMachine(self.root)
        ok_run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="", stderr="")

        mod = state["modules"][self.key]
        mod["status"] = "PARTIAL"
        mod["maker_attempt"] = 0
        mod.pop("ever_synced", None)
        with _mock.patch("machine.subprocess.run", side_effect=ok_run):
            machine._execute_synced(state, self.key, mod)
        self.assertNotIn("ever_synced", state["modules"][self.key])

        mod = state["modules"][self.key]
        mod["maker_attempt"] = 1
        with _mock.patch("machine.subprocess.run", side_effect=ok_run):
            machine._execute_synced(state, self.key, mod)
        self.assertTrue(state["modules"][self.key].get("ever_synced"))

    def test_legacy_synced_module_backfills_into_classify(self):
        """存量模块（state.json 里没有 ever_synced 字段）：last_synced + plan 在盘
        + maker_attempt>=1 三条齐全 → 回填发生在 load()，spec 变更的入口因此是
        CLASSIFY_CHANGE 而不是全量 SCORE。钉的是「回填真的到了决策点」。"""
        self._init_module_ready()
        plan = os.path.join(
            self.root, "plans/test-change/test-module-plan.md")
        os.makedirs(os.path.dirname(plan), exist_ok=True)
        with open(plan, "w") as f:
            f.write("# plan\n")
        sm = StateManager(self.root)
        state = sm.load()
        mod = state["modules"][self.key]
        mod["status"] = SYNCED
        mod["last_synced"] = "2026-08-21T16:51:17"
        mod["maker_attempt"] = 1
        sm.save(state)
        with open(sm.state_path) as f:
            self.assertNotIn("ever_synced", json.load(f)["modules"][self.key])

        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "a") as f:
            f.write("\n## New Scenario\n")

        r = StateMachine(self.root).next()
        self.assertEqual(r["action"], "CLASSIFY_CHANGE")

    def test_record_spec_change_records_whether_the_baseline_was_delivered(self):
        """A spec version registered while the module is still PARTIAL was never
        implemented; the next run must not treat it as a delta baseline. The
        flag is recomputed on every registration."""
        from machine import record_spec_change
        sm = StateManager(self.root)
        state = sm.init_state()
        StateManager.add_module(state, self.key, "test-change", "test-module",
                                spec_hash="old")
        module = state["modules"][self.key]
        module["status"] = SYNCED
        module["ever_synced"] = True

        record_spec_change(state, self.key, module, "new")
        self.assertEqual(module["prev_spec_hash"], "old")
        self.assertTrue(module["prev_spec_was_synced"])

        # Second edit before the first one ever ran: status is PARTIAL now.
        record_spec_change(state, self.key, module, "newer")
        self.assertEqual(module["prev_spec_hash"], "new")
        self.assertFalse(module["prev_spec_was_synced"])

    def test_cosmetic_spec_change_skips_loop(self):
        """Comment/format-only spec edit: hashes refreshed, stays SYNCED,
        no CLASSIFY_CHANGE routing."""
        from spec_utils import compute_spec_norm_hash
        sm = StateManager(self.root)
        state = sm.init_state()
        import hashlib
        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "rb") as f:
            spec_hash = hashlib.md5(f.read()).hexdigest()
        StateManager.add_module(state, self.key, "test-change", "test-module",
                                spec_hash=spec_hash,
                                spec_norm_hash=compute_spec_norm_hash(spec_path))
        state["modules"][self.key]["status"] = SYNCED
        sm.save(state)

        with open(spec_path, "a") as f:
            f.write("\n<!-- review note -->\n")

        machine = StateMachine(self.root)
        r = machine.next()
        self.assertEqual(r["action"], "IDLE")

        state = sm.load()
        m = state["modules"][self.key]
        self.assertEqual(m["status"], "SYNCED")
        self.assertNotEqual(m["spec_hash"], spec_hash)
        self.assertEqual(m["spec_norm_hash"],
                         compute_spec_norm_hash(spec_path))
        self.assertTrue(any("cosmetic" in t.get("output", "")
                            for t in state["trace"]))

    def test_norm_hash_backfilled_when_raw_unchanged(self):
        """Upgraded state (no spec_norm_hash) with unchanged spec:
        silent backfill, no status change."""
        sm = StateManager(self.root)
        state = sm.init_state()
        import hashlib
        spec_path = os.path.join(self.root,
            "openspec/changes/test-change/specs/test-module/spec.md")
        with open(spec_path, "rb") as f:
            spec_hash = hashlib.md5(f.read()).hexdigest()
        StateManager.add_module(state, self.key, "test-change", "test-module",
                                spec_hash=spec_hash)
        state["modules"][self.key]["status"] = SYNCED
        sm.save(state)

        r = StateMachine(self.root).next()
        self.assertEqual(r["action"], "IDLE")

        state = sm.load()
        m = state["modules"][self.key]
        self.assertEqual(m["status"], "SYNCED")
        self.assertIsNotNone(m.get("spec_norm_hash"))

    def test_trace_trim(self):
        self._init_module_ready()
        machine = StateMachine(self.root)
        sm = StateManager(self.root)

        for i in range(25):
            state = sm.load()
            machine._trace(state, "TEST", self.key, f"trace row {i}")
            sm.save(state)

        state = sm.load()
        self.assertEqual(len(state["trace"]), 20)
        self.assertEqual(state["trace"][-1]["output"], "trace row 24")

    def test_red_skip_accepts_no_test_files(self):
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        StateManager.set_current(state, self.key, MAKER_STEP1_RED)
        sm.save(state)
        machine = StateMachine(self.root)

        self._write_maker_step1_red(files=[], output=(
            "Tests run: 19, Failures: 0, Errors: 0\nBUILD SUCCESS"),
            tdd_skip=True)
        r = machine.commit()
        self.assertEqual(r["next_action"], "MAKER_STEP2_GREEN")

    def test_red_skip_false_without_files_still_rejected(self):
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        StateManager.set_current(state, self.key, MAKER_STEP1_RED)
        sm.save(state)
        machine = StateMachine(self.root)

        self._write_maker_step1_red(files=[], output=(
            "Tests run: 19, Failures: 0"),
            tdd_skip=False)
        r = machine.commit()
        self.assertIn("No test files written", r.get("error", ""))

    def test_red_implicit_confirm_when_tests_pass_on_existing_impl(self):
        """red_confirmed=false with test files + 0 failures → auto-confirm."""
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        StateManager.set_current(state, self.key, MAKER_STEP1_RED)
        sm.save(state)
        machine = StateMachine(self.root)

        self._write_maker_step1_red(
            files=["/src/test/FooTest.java"],
            output="Tests run: 12, Failures: 0, Errors: 0",
            confirmed=False)
        r = machine.commit()
        self.assertEqual(r["next_action"], "MAKER_STEP2_GREEN")

    def test_red_implicit_confirm_rejected_when_tests_fail(self):
        """red_confirmed=false with test failures → still rejected."""
        self._init_module_ready()
        sm = StateManager(self.root)
        state = sm.load()
        StateManager.set_current(state, self.key, MAKER_STEP1_RED)
        sm.save(state)
        machine = StateMachine(self.root)

        self._write_maker_step1_red(
            files=["/src/test/FooTest.java"],
            output="Tests run: 12, Failures: 2, Errors: 0",
            confirmed=False)
        r = machine.commit()
        self.assertIn("RED not confirmed", r.get("error", ""))

    def _valid_claim_plan(self):
        java = os.path.join(self.root, "Foo.java")
        with open(java, "w") as f:
            f.write("a\nb\nc\n")
        return f"- C1: 已有，见 {java}:2\n"

    def test_step0_accepts_plan_without_evidence(self):
        """MAKER_STEP0 plan '已有' claim without file:line is NOT rejected
        by the engine — the audit moved to STEP1's gap_audit check."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._commit_score_samples(machine)
        machine.next()
        plan_path = "plans/test-change/test-module-plan.md"
        plan_full = os.path.join(self.root, plan_path)
        os.makedirs(os.path.dirname(plan_full), exist_ok=True)
        with open(plan_full, "w") as f:
            f.write("- C1: 已有实现，无需变更\n")
        self._write_maker_step0(plan_path)
        r = machine.commit()
        self.assertEqual(r["next_action"], "MAKER_STEP1_RED")

    def test_step1_red_requires_gap_audit_when_claims_exist(self):
        """Plan has '已有' claims → gap_audit is mandatory in RED output."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_step1(machine, self._valid_claim_plan())

        self._write_maker_step1_red(["/src/test/FooTest.java"])
        r = machine.commit()
        self.assertIn("gap_audit missing", r.get("error", ""))

    def test_step1_red_rejects_short_gap_audit(self):
        """Fewer gap_audit entries than plan claims → rejected."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_step1(machine, self._valid_claim_plan())

        self._write_maker_step1_red_with_gap_audit([])
        r = machine.commit()
        self.assertIn("gap_audit has 0 entries", r.get("error", ""))

    def test_step1_red_rejects_entries_without_evidence(self):
        """gap_audit entry missing evidence field → rejected."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        self._drive_to_step1(machine, self._valid_claim_plan())

        self._write_maker_step1_red_with_gap_audit(
            [{"plan_item": "C1", "verified": True}])
        r = machine.commit()
        self.assertIn("must have 'evidence'", r.get("error", ""))

    def test_step1_red_accepts_complete_gap_audit(self):
        """Every claim verified with evidence → proceeds to GREEN."""
        self._init_module_ready()
        machine = StateMachine(self.root)
        java = os.path.join(self.root, "Foo.java")
        plan = self._valid_claim_plan()
        self._drive_to_step1(machine, plan)

        self._write_maker_step1_red_with_gap_audit(
            [{"plan_item": "C1", "evidence": f"{java}:2",
              "verified": True, "note": "ok"}])
        r = machine.commit()
        self.assertEqual(r["next_action"], "MAKER_STEP2_GREEN")


class TestDiscoveryProjectRoot(unittest.TestCase):
    """Auto-discovered modules must get project_root from the registry."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self._orig_registry = registry.REGISTRY_PATH
        registry.REGISTRY_PATH = os.path.join(self.tmp.name, "requirements.json")
        spec_dir = os.path.join(
            self.root, "openspec/changes/test-change/specs/test-module")
        os.makedirs(spec_dir, exist_ok=True)
        with open(os.path.join(spec_dir, "spec.md"), "w") as f:
            f.write("# Spec\n\n## Scenarios\n\n1. Do it\n")
        self.key = StateManager.module_key("test-change", "test-module")

    def tearDown(self):
        registry.REGISTRY_PATH = self._orig_registry
        self.tmp.cleanup()

    def _discovered_module(self):
        StateMachine(self.root).next()
        return StateManager(self.root).load()["modules"][self.key]

    def test_worktree_mode_prefers_worktree_dir(self):
        src = os.path.join(self.tmp.name, "src-repo")
        os.makedirs(src)
        os.makedirs(os.path.join(self.root, "test-module"))
        registry.add_requirement("test-change", self.root, projects=[
            {"name": "test-module", "source": src, "branch": "feature/x"}])
        module = self._discovered_module()
        self.assertEqual(module["project_root"],
                         os.path.join(self.root, "test-module"))

    def test_direct_mode_falls_back_to_source(self):
        src = os.path.join(self.tmp.name, "src-repo")
        os.makedirs(src)
        registry.add_requirement("test-change", self.root, projects=[
            {"name": "test-module", "source": src, "branch": "feature/x"}])
        module = self._discovered_module()
        self.assertEqual(module["project_root"], src)

    def test_no_registry_match_defaults_to_dot(self):
        module = self._discovered_module()
        self.assertEqual(module["project_root"], ".")

    def test_other_requirement_root_not_matched(self):
        src = os.path.join(self.tmp.name, "src-repo")
        os.makedirs(src)
        other_root = os.path.join(self.tmp.name, "other-root")
        os.makedirs(other_root)
        registry.add_requirement("other-req", other_root, projects=[
            {"name": "test-module", "source": src}])
        module = self._discovered_module()
        self.assertEqual(module["project_root"], ".")


class TestProjectRootSelfHeal(unittest.TestCase):
    """Bug β regression: modules that already sit in state with the '.'
    sentinel (e.g. created before Commit 2's setup.py fix, or by a legacy
    add_module call) never re-enter the discovery branch — the self-heal
    loop must catch them and resolve to the real worktree once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self._orig_registry = registry.REGISTRY_PATH
        registry.REGISTRY_PATH = os.path.join(self.tmp.name, "requirements.json")
        spec_dir = os.path.join(
            self.root, "openspec/changes/test-change/specs/test-module")
        os.makedirs(spec_dir, exist_ok=True)
        with open(os.path.join(spec_dir, "spec.md"), "w") as f:
            f.write("# Spec\n\n## Scenarios\n\n1. Do it\n")
        self.key = StateManager.module_key("test-change", "test-module")

    def tearDown(self):
        registry.REGISTRY_PATH = self._orig_registry
        self.tmp.cleanup()

    def _seed_unbound_module(self):
        sm = StateManager(self.root)
        state = sm.load()
        StateManager.add_module(state, self.key, "test-change", "test-module",
                                project_root=".")
        sm.save(state)

    def _run_and_load(self):
        StateMachine(self.root).next()
        return StateManager(self.root).load()["modules"][self.key]

    def test_self_heals_stuck_dot_to_worktree(self):
        src = os.path.join(self.tmp.name, "src-repo")
        os.makedirs(src)
        worktree = os.path.join(self.root, "test-module")
        os.makedirs(worktree)
        registry.add_requirement("test-change", self.root, projects=[
            {"name": "test-module", "source": src, "branch": "feature/x"}])
        self._seed_unbound_module()
        module = self._run_and_load()
        self.assertEqual(module["project_root"], worktree)
        self.assertEqual(module["project_roots"], [worktree])

    def test_already_bound_module_untouched(self):
        src = os.path.join(self.tmp.name, "src-repo")
        os.makedirs(src)
        other = os.path.join(self.tmp.name, "manual-target")
        os.makedirs(other)
        registry.add_requirement("test-change", self.root, projects=[
            {"name": "test-module", "source": src}])
        sm = StateManager(self.root)
        state = sm.load()
        StateManager.add_module(state, self.key, "test-change", "test-module",
                                project_root=other)
        sm.save(state)
        module = self._run_and_load()
        # self-heal must not override a real (non-'.'") binding the user set
        self.assertEqual(module["project_root"], other)

    def test_no_registry_match_stays_dot(self):
        self._seed_unbound_module()
        module = self._run_and_load()
        self.assertEqual(module["project_root"], ".")


class TestCliSetStatus(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        spec_dir = os.path.join(self.root, "openspec/changes/test-change/specs/test-module")
        os.makedirs(spec_dir, exist_ok=True)
        with open(os.path.join(spec_dir, "spec.md"), "w") as f:
            f.write("# Test Spec\n")
        self.key = StateManager.module_key("test-change", "test-module")

    def tearDown(self):
        self.tmp.cleanup()

    def test_set_status_draft_to_ready(self):
        machine = StateMachine(self.root)
        machine.next()
        sm = StateManager(self.root)
        state = sm.load()
        self.assertEqual(state["modules"][self.key]["status"], "DRAFT")

        from cli import cmd_set_status
        import argparse
        args = argparse.Namespace(
            root=self.root, module=self.key, status="READY")
        cmd_set_status(args)

        state = sm.load()
        self.assertEqual(state["modules"][self.key]["status"], "READY")

    def _set_status_from(self, old, new):
        from cli import cmd_set_status
        import argparse
        machine = StateMachine(self.root)
        machine.next()
        sm = StateManager(self.root)
        state = sm.load()
        m = state["modules"][self.key]
        m["status"], m["maker_attempt"], m["review_fix_attempt"] = old, 3, 2
        sm.save(state)
        cmd_set_status(argparse.Namespace(
            root=self.root, module=self.key, status=new))
        return sm.load()["modules"][self.key]

    def test_set_status_out_of_blocked_restores_the_retry_budget(self):
        """A module blocked by exhausted MAKER_FIX keeps maker_attempt at the
        cap; unblocking it without a reset re-blocks on the first hard error
        with no fix attempt at all."""
        m = self._set_status_from("BLOCKED", "READY")
        self.assertEqual(m["status"], "READY")
        self.assertEqual((m["maker_attempt"], m["review_fix_attempt"]), (0, 0))

    def test_set_status_between_live_states_keeps_the_retry_budget(self):
        m = self._set_status_from("PARTIAL", "READY")
        self.assertEqual((m["maker_attempt"], m["review_fix_attempt"]), (3, 2))

    def test_set_status_out_of_blocked_clears_the_block_record(self):
        from cli import cmd_set_status
        import argparse
        machine = StateMachine(self.root)
        machine.next()
        sm = StateManager(self.root)
        state = sm.load()
        m = state["modules"][self.key]
        m["status"] = "BLOCKED"
        m["block_reason"] = "code review 仍有 0 critical/1 important"
        m["block_kind"] = "review_exhausted"
        m["block_fingerprint"] = {"/repo": "deadbeef"}
        sm.save(state)
        cmd_set_status(argparse.Namespace(
            root=self.root, module=self.key, status="PARTIAL"))
        m = sm.load()["modules"][self.key]
        for stale in ("block_reason", "block_kind", "block_fingerprint"):
            self.assertNotIn(stale, m)

    def test_set_status_invalid_status(self):
        from cli import cmd_set_status
        import argparse
        args = argparse.Namespace(
            root=self.root, module=self.key, status="BOGUS")
        with self.assertRaises(SystemExit):
            cmd_set_status(args)

    def test_set_project_root(self):
        machine = StateMachine(self.root)
        machine.next()
        sm = StateManager(self.root)
        self.assertEqual(sm.load()["modules"][self.key]["project_root"], ".")

        proj_dir = os.path.join(self.root, "work-dir")
        os.makedirs(proj_dir)
        from cli import cmd_set_project_root
        import argparse
        args = argparse.Namespace(root=self.root, module=self.key,
                                  paths=[proj_dir])
        cmd_set_project_root(args)

        loaded = sm.load()["modules"][self.key]
        self.assertEqual(loaded["project_root"], os.path.abspath(proj_dir))
        self.assertEqual(loaded["project_roots"], [os.path.abspath(proj_dir)])

    def test_set_project_root_multiple_paths(self):
        machine = StateMachine(self.root)
        machine.next()
        sm = StateManager(self.root)
        dir_a = os.path.join(self.root, "work-a")
        dir_b = os.path.join(self.root, "work-b")
        os.makedirs(dir_a)
        os.makedirs(dir_b)
        from cli import cmd_set_project_root
        import argparse
        args = argparse.Namespace(root=self.root, module=self.key,
                                  paths=[dir_a, dir_b])
        cmd_set_project_root(args)
        loaded = sm.load()["modules"][self.key]
        self.assertEqual(loaded["project_roots"],
                         [os.path.abspath(dir_a), os.path.abspath(dir_b)])
        # derived scalar keeps first for un-migrated readers
        self.assertEqual(loaded["project_root"], os.path.abspath(dir_a))

    def test_set_project_root_missing_dir(self):
        from cli import cmd_set_project_root
        import argparse
        args = argparse.Namespace(root=self.root, module=self.key,
                                  paths=[os.path.join(self.root, "ghost")])
        with self.assertRaises(SystemExit):
            cmd_set_project_root(args)

    def test_set_project_root_unknown_module(self):
        from cli import cmd_set_project_root
        import argparse
        args = argparse.Namespace(root=self.root, module="change/ghost",
                                  paths=[self.root])
        with self.assertRaises(SystemExit):
            cmd_set_project_root(args)


class TestSetProjectRootRecordsMapping(unittest.TestCase):
    """cmd_set_project_root auto-records module->project when path matches."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self._orig_registry = registry.REGISTRY_PATH
        registry.REGISTRY_PATH = os.path.join(self.root, "requirements.json")
        spec_dir = os.path.join(self.root,
                                "openspec/changes/test-change/specs/test-module")
        os.makedirs(spec_dir, exist_ok=True)
        with open(os.path.join(spec_dir, "spec.md"), "w") as f:
            f.write("# Test Spec\n")
        self.key = StateManager.module_key("test-change", "test-module")
        self.src = os.path.join(self.root, "src-kunhe-wms")
        os.makedirs(self.src)
        registry.add_requirement("test-change", self.root, projects=[
            {"name": "kunhe-wms", "source": self.src, "branch": "feature/x"}])
        StateMachine(self.root).next()

    def tearDown(self):
        registry.REGISTRY_PATH = self._orig_registry
        self.tmp.cleanup()

    def _bind(self, paths):
        from cli import cmd_set_project_root
        import argparse
        if isinstance(paths, str):
            paths = [paths]
        for p in paths:
            os.makedirs(p, exist_ok=True)
        args = argparse.Namespace(root=self.root, module=self.key, paths=paths)
        cmd_set_project_root(args)

    def _mapping(self):
        return registry.find_requirement("test-change").get(
            "module_to_project", {})

    def test_worktree_bind_records_mapping(self):
        wt = os.path.join(self.root, "kunhe-wms")
        self._bind(wt)
        self.assertEqual(self._mapping(), {"test-module": ["kunhe-wms"]})

    def test_source_bind_records_mapping(self):
        self._bind(self.src)
        self.assertEqual(self._mapping(), {"test-module": ["kunhe-wms"]})

    def test_unmatched_path_records_nothing(self):
        self._bind(os.path.join(self.root, "unrelated-dir"))
        self.assertEqual(self._mapping(), {})

    def test_multi_bind_records_both_projects(self):
        other_src = os.path.join(self.root, "src-other")
        os.makedirs(other_src)
        registry.add_project("test-change", "other-proj", other_src)
        self._bind([os.path.join(self.root, "kunhe-wms"), other_src])
        self.assertEqual(self._mapping(),
                         {"test-module": ["kunhe-wms", "other-proj"]})

    def test_rebind_appends_new_project(self):
        # Registry mapping is a persistent hint that accumulates; the
        # module's own project_roots stays whatever the last set-project-root
        # bound it to (see cmd_set_project_root). This lets the resolver
        # find every repo a module has ever lived in.
        self._bind(os.path.join(self.root, "kunhe-wms"))
        other_src = os.path.join(self.root, "src-other")
        os.makedirs(other_src)
        registry.add_project("test-change", "other-proj", other_src)
        self._bind(other_src)
        self.assertEqual(self._mapping(),
                         {"test-module": ["kunhe-wms", "other-proj"]})

    def test_set_status_clears_mid_progress(self):
        machine = StateMachine(self.root)
        machine.next()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["status"] = "READY"
        StateManager.set_current(state, self.key, "SCORE")
        sm.save(state)
        machine.next()

        from cli import cmd_set_status
        import argparse
        args = argparse.Namespace(
            root=self.root, module=self.key, status="DRAFT")
        cmd_set_status(args)

        state = sm.load()
        self.assertIsNone(state["current"]["module"])
        self.assertIsNone(state["current"]["action"])


class TestExecuteSyncedOutput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.abspath(self.tmp.name)
        sm = StateManager(self.root)
        state = sm.init_state()
        self.key = StateManager.module_key("test-change", "test-module")
        StateManager.add_module(state, self.key, "test-change",
                                "test-module", spec_hash="abc")
        state["modules"][self.key]["status"] = READY
        sm.save(state)

    def tearDown(self):
        self.tmp.cleanup()

    def test_diagnostics_go_to_stderr_not_stdout(self):
        """commit() stdout is the scheduler's JSON channel — a stray
        [OK]/[WARN] print there makes json.loads fail (bad_commit_output)."""
        import io
        from unittest import mock
        machine = StateMachine(self.root)
        state = machine.sm.load()
        module = state["modules"][self.key]
        fake = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("machine.subprocess.run", return_value=fake), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            machine._execute_synced(state, self.key, module)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("[OK] Final test run passed", err.getvalue())


class TestExecuteSyncedMultiRepo(unittest.TestCase):
    """Commit 4 D5: all repos green -> SYNCED; any repo red -> BLOCKED with
    per-repo sync_test_report. Also verifies the legacy single-repo channel
    now follows the same rule (previous behavior: warn-but-SYNCED)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.abspath(self.tmp.name)
        self.repo_a = os.path.join(self.root, "kunhe-wms")
        self.repo_b = os.path.join(self.root, "opc-sna")
        os.makedirs(self.repo_a)
        os.makedirs(self.repo_b)
        sm = StateManager(self.root)
        state = sm.init_state()
        self.key = StateManager.module_key("chg", "m")
        StateManager.add_module(state, self.key, "chg", "m",
                                project_roots=[self.repo_a, self.repo_b],
                                spec_hash="abc")
        state["modules"][self.key]["status"] = READY
        sm.save(state)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, rc_by_repo):
        from unittest import mock
        machine = StateMachine(self.root)
        state = machine.sm.load()
        module = state["modules"][self.key]

        def fake_run(cmd, cwd=None, **kwargs):
            rc = rc_by_repo.get(cwd, 0)
            return types.SimpleNamespace(returncode=rc,
                                         stdout=f"out:{cwd}",
                                         stderr=f"err:{cwd}" if rc else "")

        with mock.patch("machine.subprocess.run", side_effect=fake_run):
            machine._execute_synced(state, self.key, module)
        return module

    def _run_cmds(self, rc_by_repo=None):
        from unittest import mock
        machine = StateMachine(self.root)
        state = machine.sm.load()
        module = state["modules"][self.key]
        seen = []

        def fake_run(cmd, cwd=None, **kwargs):
            seen.append((cwd, " ".join(cmd)))
            return types.SimpleNamespace(
                returncode=(rc_by_repo or {}).get(cwd, 0), stdout="", stderr="")

        with mock.patch("machine.subprocess.run", side_effect=fake_run):
            machine._execute_synced(state, self.key, module)
        return seen, module

    def test_gate_runs_only_repos_owning_the_declared_files(self):
        # The cross-dock-dashboard case: an unrelated pre-existing red in a
        # sibling repo must not be able to hold this module out of SYNCED.
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["files_modified"] = [os.path.join(
            self.repo_a, "inventory/src/main/java/Foo.java")]
        sm.save(state)
        seen, module = self._run_cmds()
        self.assertEqual([cwd for cwd, _ in seen], [self.repo_a])
        self.assertEqual(seen[0][1], "mvn clean test -pl inventory -am")
        self.assertEqual(module["status"], "SYNCED")

    def test_a_fix_step_file_in_the_sibling_repo_enters_the_gate(self):
        """①的实际收益：修复步改了另一个仓，那份文件此前不进 -pl scope，
        于是它所在仓整个被跳过 —— 现在两个仓都按各自模块跑。"""
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["files_modified"] = [
            os.path.join(self.repo_a, "inventory/src/main/java/Foo.java"),
            os.path.join(self.repo_b, "order/src/main/java/Bar.java")]
        sm.save(state)
        seen, module = self._run_cmds()
        self.assertEqual(sorted(cwd for cwd, _ in seen),
                         sorted([self.repo_a, self.repo_b]))
        self.assertEqual({cmd for _, cmd in seen},
                         {"mvn clean test -pl inventory -am",
                          "mvn clean test -pl order -am"})
        self.assertEqual(module["status"], "SYNCED")

    def test_module_declaring_no_files_still_faces_full_gate(self):
        # Scoping must never become a way to skip the gate: with nothing
        # declared, every bound repo still runs its base command.
        seen, _ = self._run_cmds()
        self.assertEqual(sorted(cwd for cwd, _ in seen),
                         sorted([self.repo_a, self.repo_b]))
        self.assertEqual({cmd for _, cmd in seen}, {"mvn clean test"})

    def test_docs_only_declaration_skips_every_repo(self):
        # sku-management regression: declared files are plan/spec markdown
        # under openspec/ — no maven module ever runs, and the gate must not
        # die on 'mvn -pl openspec' (reactor error -> false BLOCKED).
        os.makedirs(os.path.join(self.repo_a, "openspec/changes/chg/plans"))
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["files_modified"] = [os.path.join(
            self.repo_a, "openspec/changes/chg/plans/p.md")]
        sm.save(state)
        seen, module = self._run_cmds()
        self.assertEqual(seen, [])
        self.assertEqual(module["status"], "SYNCED")

    def test_docs_only_repo_does_not_block_the_code_repo_run(self):
        os.makedirs(os.path.join(self.repo_a, "openspec/changes/chg"))
        os.makedirs(os.path.join(self.repo_b, "mod/src/main/java"))
        with open(os.path.join(self.repo_b, "mod/pom.xml"), "w"):
            pass
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["files_modified"] = [
            os.path.join(self.repo_a, "openspec/changes/chg/spec.md"),
            os.path.join(self.repo_b, "mod/src/main/java/Foo.java")]
        sm.save(state)
        seen, module = self._run_cmds()
        self.assertEqual([cwd for cwd, _ in seen], [self.repo_b])
        self.assertEqual(seen[0][1], "mvn clean test -pl mod -am")
        self.assertEqual(module["status"], "SYNCED")

    def _gate(self, stdout, declared, agents_cmd=None):
        """Single-repo gate run with a controlled mvn stdout."""
        from unittest import mock
        os.makedirs(os.path.join(self.repo_a, "mod/src"), exist_ok=True)
        with open(os.path.join(self.repo_a, "mod/pom.xml"), "w"):
            pass
        if agents_cmd:
            os.makedirs(os.path.join(self.repo_a, ".qoder"))
            with open(os.path.join(self.repo_a, ".qoder/AGENTS.md"), "w") as f:
                f.write(agents_cmd + "\n")
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["files_created"] = [
            os.path.join(self.repo_a, rel) for rel in declared]
        sm.save(state)
        machine = StateMachine(self.root)
        state = machine.sm.load()
        module = state["modules"][self.key]
        argvs = []

        def fake_run(cmd, cwd=None, **kwargs):
            argvs.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        with mock.patch("machine.subprocess.run", side_effect=fake_run):
            machine._execute_synced(state, self.key, module)
        return argvs, module

    _TEST_FILE = "mod/src/test/java/FooUnitTest.java"
    _MAIN_FILE = "mod/src/main/java/Foo.java"
    _EMPTY_RUN = "[INFO] No tests to run.\n[INFO] BUILD SUCCESS\n"

    def test_quoted_test_filter_reaches_maven_without_the_quotes(self):
        """The gate has no shell: str.split() hands maven the literal quotes,
        the pattern matches no class, and with failIfNoSpecifiedTests=false
        the build is green over zero tests."""
        argvs, _ = self._gate(
            "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0\n",
            [self._TEST_FILE],
            agents_cmd="mvn clean test -Dtest='*UnitTest,*ExceptionTest' "
                       "-Dsurefire.failIfNoSpecifiedTests=false")
        self.assertIn("-Dtest=*UnitTest,*ExceptionTest", argvs[0])

    def test_green_build_over_zero_tests_blocks_when_tests_were_declared(self):
        _, module = self._gate(self._EMPTY_RUN, [self._TEST_FILE])
        self.assertEqual(module["status"], "BLOCKED")
        entry = module["sync_test_report"][self.repo_a]
        self.assertTrue(entry["no_tests"])
        self.assertEqual(entry["rc"], 0)
        self.assertIn("ran 0 tests", module["block_reason"])
        self.assertEqual(module["block_kind"], "gate_no_tests")

    def test_zero_tests_is_fine_when_no_test_file_was_declared(self):
        # a main-only change in a module that has no tests at all must not
        # become a false BLOCKED
        _, module = self._gate(self._EMPTY_RUN, [self._MAIN_FILE])
        self.assertEqual(module["status"], "SYNCED")

    def test_reactor_with_one_empty_module_is_not_a_zero_test_run(self):
        # -am pulls in upstream modules; one of them printing "No tests to
        # run." says nothing about the module that owns the declared tests
        out = ("[INFO] No tests to run.\n"
               "[INFO] Tests run: 13, Failures: 0, Errors: 0, Skipped: 0\n"
               "[INFO] BUILD SUCCESS\n")
        _, module = self._gate(out, [self._TEST_FILE])
        self.assertEqual(module["status"], "SYNCED")

    def test_all_repos_green_reaches_synced(self):
        module = self._run({self.repo_a: 0, self.repo_b: 0})
        self.assertEqual(module["status"], "SYNCED")
        self.assertNotIn("sync_test_report", module)

    def test_one_repo_red_blocks_with_report(self):
        module = self._run({self.repo_a: 0, self.repo_b: 1})
        self.assertEqual(module["status"], "BLOCKED")
        report = module.get("sync_test_report", {})
        self.assertEqual(sorted(report), [self.repo_b])
        self.assertEqual(report[self.repo_b]["rc"], 1)
        self.assertIn("opc-sna", report[self.repo_b]["tail"])
        self.assertNotIn(self.repo_a, report)

    def test_both_repos_red_lists_both_in_report(self):
        module = self._run({self.repo_a: 1, self.repo_b: 2})
        self.assertEqual(module["status"], "BLOCKED")
        report = module.get("sync_test_report", {})
        self.assertEqual(sorted(report), sorted([self.repo_a, self.repo_b]))

    def test_single_repo_failure_now_blocks(self):
        # D5 tightens the legacy "warn but SYNCED" path.
        import shutil
        shutil.rmtree(self.repo_b)
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["project_roots"] = [self.repo_a]
        state["modules"][self.key]["project_root"] = self.repo_a
        sm.save(state)
        module = self._run({self.repo_a: 1})
        self.assertEqual(module["status"], "BLOCKED")
        self.assertIn(self.repo_a, module.get("sync_test_report", {}))

    def _run_gate(self, timeout=(), red=(), out=b"OUT-TAIL", err=b"ERR-TAIL"):
        """Run the gate with the given repos killed by the budget / exiting
        red; every other repo stays green. Returns the module dict."""
        import subprocess
        from unittest import mock
        machine = StateMachine(self.root)
        state = machine.sm.load()
        module = state["modules"][self.key]

        def fake_run(cmd, cwd=None, **kwargs):
            if cwd in timeout:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"],
                                                output=out, stderr=err)
            rc = 1 if cwd in red else 0
            return types.SimpleNamespace(returncode=rc, stdout=f"out:{cwd}",
                                         stderr=f"err:{cwd}" if rc else "")

        with mock.patch("machine.subprocess.run", side_effect=fake_run):
            machine._execute_synced(state, self.key, module)
        return module

    def test_gate_passes_the_configured_budget_to_mvn(self):
        """1800 is pinned on purpose. The 2026-09-28 gate was SIGKILLed at a
        hardcoded 600s having written zero surefire reports; the same command
        re-run on byte-identical code took 116s, so 1800 is headroom over a
        known-good run rather than a figure derived from the failure."""
        from unittest import mock
        machine = StateMachine(self.root)
        state = machine.sm.load()
        module = state["modules"][self.key]
        timeouts = []

        def fake_run(cmd, cwd=None, **kwargs):
            timeouts.append(kwargs["timeout"])
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch("machine.subprocess.run", side_effect=fake_run):
            machine._execute_synced(state, self.key, module)
        self.assertEqual(timeouts[0], 1800)
        self.assertEqual(timeouts, [1800] * len(timeouts))

    def test_gate_timeout_records_decoded_tail_and_budget(self):
        """TimeoutExpired.stdout/.stderr stay bytes even under text=True, and
        the old `except Exception` kept only str(e) — throwing away the mvn
        output that distinguishes a budget kill from a red suite. The GBK
        payload is the point of errors="replace": os.fsdecode's
        surrogateescape makes state.py's json.dump(ensure_ascii=False) raise
        UnicodeEncodeError, so a non-UTF8 line would corrupt the save."""
        module = self._run_gate(timeout={self.repo_b})
        entry = module["sync_test_report"][self.repo_b]
        self.assertTrue(entry["timed_out"])
        self.assertIsNone(entry["rc"])
        self.assertEqual(entry["timeout"], 1800)
        # str(e) is the tail's first line: it carries the exact argv (as a list
        # repr) and the budget, which the last 500 bytes of a killed mvn rarely do
        self.assertIn("mvn", entry["tail"])
        self.assertIn("timed out after 1800 seconds", entry["tail"])
        self.assertIn("OUT-TAIL", entry["tail"])
        self.assertIn("ERR-TAIL", entry["tail"])

        gbk = self._run_gate(timeout={self.repo_a}, out=b"ok-\xff\xfe-gbk")
        report = gbk["sync_test_report"]
        self.assertIn("ok-", report[self.repo_a]["tail"])
        json.dumps(report, ensure_ascii=False)

    def test_gate_timeout_reason_is_diagnosable(self):
        """「test failed」 sends a human hunting a red test that does not
        exist: a SIGKILLed mvn writes zero surefire reports."""
        module = self._run_gate(timeout={self.repo_a, self.repo_b})
        reason = module["block_reason"]
        self.assertIn("TIMED OUT", reason)
        self.assertIn("1800", reason)
        self.assertIn("2/2", reason)
        self.assertNotIn("test failed", reason)
        self.assertIn(self.repo_a, reason)
        self.assertEqual(module["block_kind"], "gate_timeout")

    def test_gate_timeout_reason_does_not_hide_a_real_red(self):
        """3-repo modules exist: 「TIMED OUT in 1/2」 must not silently drop
        the sibling that genuinely failed."""
        module = self._run_gate(timeout={self.repo_a}, red={self.repo_b})
        reason = module["block_reason"]
        self.assertIn("TIMED OUT", reason)
        self.assertIn("1/2", reason)
        self.assertIn("另有 1 repo 测试失败", reason)
        self.assertEqual(sorted(module["sync_test_report"]),
                         sorted([self.repo_a, self.repo_b]))

    def test_gate_red_reason_string_is_unchanged(self):
        """Characterization pin — green before and after the fix by design.
        Its job is to stop timeout wording leaking into the failure path."""
        module = self._run_gate(red={self.repo_b})
        self.assertEqual(module["block_reason"],
                         f"final mvn test failed in 1/2 repo(s): {self.repo_b}")
        self.assertEqual(module["block_kind"], "gate_failed")

    def test_gate_block_fingerprints_every_bound_repo(self):
        """Regate skips CHECKER and CODE_REVIEW, so it needs proof nothing
        moved since they ran — in the green repos too, not only the red one."""
        from unittest import mock
        with mock.patch("machine.worktree_fingerprint",
                        side_effect=lambda repo: "fp:" + repo):
            module = self._run_gate(red={self.repo_b})
        self.assertEqual(module["block_fingerprint"],
                         {self.repo_a: "fp:" + self.repo_a,
                          self.repo_b: "fp:" + self.repo_b})

    def test_gate_that_cannot_launch_is_tagged_gate_error(self):
        """A command that never started (mvn missing from the daemon PATH) is
        an environment fault; calibration must be able to tell it from a red
        test."""
        from unittest import mock
        machine = StateMachine(self.root)
        state = machine.sm.load()
        module = state["modules"][self.key]
        with mock.patch("machine.subprocess.run",
                        side_effect=FileNotFoundError("mvn")):
            machine._execute_synced(state, self.key, module)
        self.assertEqual(module["status"], "BLOCKED")
        self.assertEqual(module["block_kind"], "gate_error")


class TestRegate(unittest.TestCase):
    """A gate block means every agent step already passed. regate re-runs
    only that gate — sound exactly as long as nothing moved since."""

    def setUp(self):
        import subprocess
        self._real_run = subprocess.run
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.repo = os.path.join(self.root, "repo")
        os.makedirs(self.repo)
        with open(os.path.join(self.repo, "Foo.java"), "w") as f:
            f.write("class Foo {}\n")
        for args in (["init", "-q", "-b", "master"],
                     ["config", "user.email", "t@t.com"],
                     ["config", "user.name", "T"],
                     ["add", "."], ["commit", "-q", "-m", "init"]):
            subprocess.run(["git", *args], cwd=self.repo, check=True,
                           capture_output=True)
        spec_dir = os.path.join(self.root, "openspec/changes/chg/specs/m")
        os.makedirs(spec_dir)
        self.spec = os.path.join(spec_dir, "spec.md")
        with open(self.spec, "w") as f:
            f.write("# spec\n")
        sm = StateManager(self.root)
        state = sm.init_state()
        self.key = StateManager.module_key("chg", "m")
        StateManager.add_module(state, self.key, "chg", "m",
                                project_roots=[self.repo], spec_hash="stale")
        state["modules"][self.key]["status"] = READY
        sm.save(state)
        self.mvn_runs = 0

    def tearDown(self):
        self.tmp.cleanup()

    def _patched(self, rc):
        """Patch the gate's mvn to exit `rc`; git stays real, because the
        patch lands on the shared subprocess module the fingerprint uses."""
        def fake_run(cmd, cwd=None, **kwargs):
            if cmd[0] == "git":
                return self._real_run(cmd, cwd=cwd, **kwargs)
            self.mvn_runs += 1
            return types.SimpleNamespace(returncode=rc, stdout="", stderr="")
        return _mock.patch("machine.subprocess.run", side_effect=fake_run)

    def _block(self, kind_rc=1):
        machine = StateMachine(self.root)
        state = machine.sm.load()
        with self._patched(kind_rc):
            machine._execute_synced(state, self.key, state["modules"][self.key])
        machine.sm.save(state)
        self.assertEqual(self._module()["status"], "BLOCKED")
        self.mvn_runs = 0

    def _module(self):
        return StateManager(self.root).load()["modules"][self.key]

    def _regate(self, rc=0):
        with self._patched(rc):
            return StateMachine(self.root).regate(self.key)

    def test_green_rerun_syncs_without_any_agent_step(self):
        self._block()
        result = self._regate(rc=0)
        self.assertEqual(result["status"], "SYNCED")
        self.assertEqual(self.mvn_runs, 1)
        m = self._module()
        self.assertEqual(m["status"], "SYNCED")
        for stale in ("block_reason", "block_kind", "block_fingerprint",
                      "sync_test_report"):
            self.assertNotIn(stale, m)
        state = StateManager(self.root).load()
        self.assertTrue(any(t.get("phase") == "REGATE"
                            for t in state["trace"]))
        self.assertTrue(os.path.exists(os.path.join(self.root,
                                                    "LOOP_REPORT.md")))

    def test_red_rerun_stays_blocked_and_can_be_retried(self):
        self._block()
        result = self._regate(rc=1)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("final mvn test failed", result["block_reason"])
        self.assertEqual(self._module()["block_kind"], "gate_failed")
        # the re-block took a fresh fingerprint: a second attempt is allowed
        self.assertEqual(self._regate(rc=0)["status"], "SYNCED")

    def test_code_edited_after_the_block_is_refused_before_any_test_runs(self):
        self._block()
        with open(os.path.join(self.repo, "Foo.java"), "w") as f:
            f.write("class Foo { int patched; }\n")
        result = self._regate(rc=0)
        self.assertIn("改动", result["error"])
        self.assertEqual(self.mvn_runs, 0)
        self.assertEqual(self._module()["status"], "BLOCKED")

    def test_spec_edited_after_the_block_is_refused(self):
        self._block()
        with open(self.spec, "a") as f:
            f.write("more\n")
        result = self._regate(rc=0)
        self.assertIn("spec", result["error"])
        self.assertEqual(self.mvn_runs, 0)

    def test_quality_block_is_refused(self):
        self._block()
        sm = StateManager(self.root)
        state = sm.load()
        state["modules"][self.key]["block_kind"] = "checker_exhausted"
        sm.save(state)
        self.assertIn("spec", self._regate(rc=0)["error"])
        self.assertEqual(self.mvn_runs, 0)

    def test_unknown_module_is_an_error(self):
        result = StateMachine(self.root).regate("chg/nope")
        self.assertIn("chg/nope", result["error"])


class TestCommitMakerFixBuildResult(unittest.TestCase):
    def _commit(self, build_result):
        from machine import CHECKER
        m = StateMachine(".")
        return m._commit_maker_fix(
            {}, "k", {}, _maker_fix_json(build_result=build_result)), CHECKER

    def test_annotated_build_success_accepted(self):
        """Maker appending detail after the literal must not fail commit
        (regression: run died with 'Build failed: BUILD SUCCESS（…238/238）')."""
        r, checker = self._commit(
            "BUILD SUCCESS（mvn compile 通过；238/238 通过）")
        self.assertEqual(r, checker)

    def test_build_success_with_whitespace_accepted(self):
        r, checker = self._commit(" BUILD SUCCESS\n")
        self.assertEqual(r, checker)

    def test_build_failure_still_rejected(self):
        m = StateMachine(".")
        with self.assertRaises(ValueError) as ctx:
            m._commit_maker_fix(
                {}, "k", {}, _maker_fix_json(build_result="BUILD FAILURE"))
        self.assertIn("BUILD FAILURE", str(ctx.exception))


if __name__ == '__main__':
    unittest.main()