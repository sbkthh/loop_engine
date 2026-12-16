"""Tests for scheduler.py — poll/detect, pending, approve, lock, run, dispatch."""

import fcntl
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import subprocess

import agent_cli
import scheduler


def _hold_flock(root):
    """Take the real kernel lock on .loop/lock, as a foreign process would."""
    lock = os.path.join(root, ".loop", "lock")
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with open(lock, "w") as f:
        f.write(str(os.getpid()))
    return fd


def _make_state(root, modules, current=None, drafts=None):
    os.makedirs(os.path.join(root, ".loop"), exist_ok=True)
    state = {
        "version": 1,
        "root_dir": root,
        "current": current or {"module": None, "action": None, "attempt": 0},
        "modules": modules,
        "gray_drafts": drafts if drafts is not None else [],
        "trace": [],
        "audit_trail": [],
    }
    with open(os.path.join(root, ".loop", "state.json"), "w") as f:
        json.dump(state, f)


def _make_spec(root, change_id, module_name, content="spec content"):
    p = os.path.join(root, "openspec", "changes", change_id, "specs",
                     module_name, "spec.md")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(content)
    return hashlib.md5(content.encode()).hexdigest()


def _module(change_id, name, status, spec_hash=None, spec_norm_hash=None):
    return {
        "change_id": change_id,
        "module_name": name,
        "project_root": ".",
        "status": status,
        "spec_hash": spec_hash,
        "spec_norm_hash": spec_norm_hash,
        "plan_hash": None,
        "maker_attempt": 0,
        "review_fix_attempt": 0,
        "files_created": [],
        "files_modified": [],
        "plan_path": None,
        "last_synced": None,
    }


def _blocked(change_id="c", name="m",
             reason="code review 仍有 1 critical/0 important，2 轮修复未清零",
             issues=None):
    """A BLOCKED module as machine._block leaves it on disk."""
    m = _module(change_id, name, "BLOCKED")
    m["block_reason"] = reason
    if issues is not None:
        m["review_issues"] = issues
    else:
        m["review_issues"] = [
            {"severity": "critical",
             "text": "导出文件名取 authUser.getNickname()，spec 要求 req.getPmId()"},
        ]
    return m


# Frozen snapshot of the live ai-recommendation-engine payload (score 84,
# cross FAIL). Kept verbatim rather than shortened because the shape is what
# breaks: scenario_coverage opens with a 「整体达标」 pass clause before the real
# gaps, exception_coverage is 100% pass-restatement, ambiguity_markers is an int.
# Rendered as-is the run-end message is 1984 UTF-8 bytes -> 2 WeCom segments.
_REAL_DIMS = {
    "scenario_coverage": (
        "36 个 Scenario、10 个 Requirement，整体达标；仍缺两个边界场景："
        "spec.md:248 的 `POST /stock-strategy/ai-calculate` 未定义"
        "「`aiStatus` 已为 CALCULATING 时重复触发」的服务端行为"
        "（现仅由 spec.md:252 前端页锁约束）与「taskId 不存在」的错误响应"
        "（实现已抛 BusinessException，spec 未覆盖）"),
    "field_completeness": (
        "「建议未税销售价」来源双轨未收敛：spec.md:69 由 CC "
        "`companySalePriceQry` 计算，spec.md:73 的 BI 字段清单又列出"
        "「SKU建议未税销售价」，未定义素材表最终落哪一列、两者冲突时的优先级；"
        "spec.md:76/:428 的 70 列仅以 docs/战略备货-素材表.csv 外部引用承载，"
        "spec 内无列级字段表可核对"),
    "api_contract": (
        "Step 3 导入校验规则集合与列计数口径不完整：spec.md:479 声明"
        "「the following 4 validation rules」，但 spec.md:485/:492 依赖本 spec "
        "从未定义的「必填字段校验 / 价格 / 数量 / 物料组一致性」类别；"
        "spec.md:438「5 editable fields」、spec.md:445「5 starred columns」与 "
        "spec.md:449「4 editable fields」三处计数不一致且未说明「备货SKU\\*」"
        "是否计入；`GET /stock-strategy/{taskId}/status`（spec.md:262）"
        "未枚举响应字段（FAILED 分支要展示的 `aiFailureReason` 无字段定义）"),
    "exception_coverage": (
        "异常/降级类场景约 11/36（BI 取数失败 spec.md:35、库存报表不可用 :87、"
        "直销销售价查询失败 :94、提交业务错误 :233、回调失败 :342/:366、"
        "素材表与明细无数据 :430/:440、导入重复键 :490、整体拒绝 :496、"
        "清单部分/全部异常 :533/:553）≈ 31%，达标"),
    "ambiguity_markers": 0,
}

_REAL_REQ = "strategic-stockup-system-upgrade"
_REAL_KEY = f"{_REAL_REQ}/ai-recommendation-engine"


def _refined(change_id="c", name="m", score=82, cross="FAIL",
             dims=None, detail=None):
    """A NEEDS_REFINEMENT module carrying a real SCORE payload."""
    m = _module(change_id, name, "NEEDS_REFINEMENT")
    m["last_score"] = score
    m["score_cross"] = cross
    m["score_dimensions"] = _REAL_DIMS if dims is None else dims
    m["cross_consistency_detail"] = detail
    return m


class TestStatusTableSemantics(unittest.TestCase):
    def test_auto_exec_matches_old_trigger_semantics(self):
        """STATUS_TABLE auto_exec preserves old AUTO_EXECUTABLE coverage:
        only PARTIAL/READY (SPEC_CHANGED/READY_PENDING) are executable."""
        from constants import STATUS_TABLE

        auto = {s for s, v in STATUS_TABLE.items() if v["auto_exec"]}
        self.assertEqual(auto, {scheduler.PARTIAL, scheduler.READY})
        self.assertEqual(STATUS_TABLE[scheduler.PARTIAL]["trigger"],
                         scheduler.SPEC_CHANGED)
        self.assertEqual(STATUS_TABLE[scheduler.READY]["trigger"],
                         scheduler.READY_PENDING)


class SchedulerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._paths = {
            "REGISTRY_PATH": scheduler.REGISTRY_PATH,
            "PENDING_PATH": scheduler.PENDING_PATH,
            "CONFIG_PATH": scheduler.CONFIG_PATH,
            "LOG_PATH": scheduler.LOG_PATH,
            "RUNS_PATH": scheduler.RUNS_PATH,
        }
        scheduler.REGISTRY_PATH = os.path.join(self.tmp.name, "requirements.json")
        scheduler.PENDING_PATH = os.path.join(self.tmp.name, "pending.json")
        scheduler.CONFIG_PATH = os.path.join(self.tmp.name, "schedule.json")
        scheduler.LOG_PATH = os.path.join(self.tmp.name, "schedule.log")
        scheduler.RUNS_PATH = os.path.join(self.tmp.name, "runs.json")
        # poll()/run_requirement() would otherwise send real WeCom pushes
        self._notify_pending_orig = scheduler.notify_pending
        scheduler.notify_pending = mock.MagicMock()
        self._notify_text_orig = scheduler.notify_text
        scheduler.notify_text = mock.MagicMock()
        # the run preflight asks the host for mvn; tests must not depend on it
        self._preflight = mock.patch.object(
            scheduler, "missing_test_executables", return_value=[])
        self._preflight.start()
        # argv comes from the backend profile; a shell-exported
        # LOOP_ENGINE_AGENT_CLI would silently retarget every spawn assertion
        self._backend = mock.patch.dict(os.environ,
                                        {"LOOP_ENGINE_AGENT_CLI": "qodercli"})
        self._backend.start()

    def tearDown(self):
        self._backend.stop()
        self._preflight.stop()
        scheduler.notify_text = self._notify_text_orig
        scheduler.notify_pending = self._notify_pending_orig
        for attr, value in self._paths.items():
            setattr(scheduler, attr, value)
        self.tmp.cleanup()

    def register(self, name, root):
        data = {"requirements": []}
        if os.path.exists(scheduler.REGISTRY_PATH):
            with open(scheduler.REGISTRY_PATH) as f:
                data = json.load(f)
        data["requirements"].append({"name": name, "root": root,
                                     "registered_at": "t"})
        with open(scheduler.REGISTRY_PATH, "w") as f:
            json.dump(data, f)
        return root

    def _fake_run(self, next_actions, commit_next="MAKER_STEP0",
                  commit_error=None, qodercli_failures=0, commit_failures=0):
        q_left = [qodercli_failures]
        c_left = [commit_failures]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_actions.pop(0) if next_actions else "IDLE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action,
                                           "module": "c/m"}), stderr="", returncode=0)
                if sub == "commit":
                    if commit_error:
                        return types.SimpleNamespace(
                            stdout=json.dumps({"error": commit_error}),
                            stderr="", returncode=0)
                    if c_left[0] > 0:
                        c_left[0] -= 1
                        return types.SimpleNamespace(
                            stdout=json.dumps({"error": "transient"}),
                            stderr="", returncode=0)
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE",
                                           "next_action": commit_next}),
                        stderr="", returncode=0)
            if q_left[0] > 0 and any("qodercli" in part for part in cmd):
                q_left[0] -= 1
                return types.SimpleNamespace(stdout="", stderr="boom", returncode=1)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)
        return fake_run

    def _register_pending(self, name):
        root = self.register(name, os.path.join(self.tmp.name, name))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        scheduler.poll()
        scheduler.approve(name)
        return root


class TestPoll(SchedulerBase):
    def _state_with_gray_drafts(self, root, drafts):
        state_path = os.path.join(root, ".loop", "state.json")
        with open(state_path) as f:
            state = json.load(f)
        state["gray_drafts"] = drafts
        with open(state_path, "w") as f:
            json.dump(state, f)

    def test_poll_skips_unreadable_state_without_aborting(self):
        bad = self.register("bad", os.path.join(self.tmp.name, "bad"))
        os.makedirs(os.path.join(bad, ".loop"), exist_ok=True)
        bad_state = os.path.join(bad, ".loop", "state.json")
        with open(bad_state, "w") as f:
            f.write("{not json")
        good = self.register("good", os.path.join(self.tmp.name, "good"))
        _make_state(good, {"c/m": _module("c", "m", "READY")})

        entries = scheduler.poll()

        self.assertEqual([e["requirement"] for e in entries], ["good"])
        self.assertEqual(open(bad_state).read(), "{not json")

    def test_poll_archives_stale_drafts_atomically(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "SYNCED", spec_hash=h)},
                    drafts=[{"id": 1, "module": "c/m", "status": "pending"}])
        _make_spec(root, "c", "m", content="changed spec")

        scheduler.poll()

        state_path = os.path.join(root, ".loop", "state.json")
        state = json.load(open(state_path))
        self.assertEqual(state["gray_drafts"][0]["status"], "rejected")
        self.assertTrue(state["gray_drafts"][0]["_archived"])
        # StateManager.save leaves the previous snapshot as .bak
        self.assertTrue(os.path.exists(state_path + ".bak"))

    def test_poll_does_not_archive_state_while_locked(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "SYNCED", spec_hash=h)},
                    drafts=[{"id": 1, "module": "c/m", "status": "pending"}])
        _make_spec(root, "c", "m", content="changed spec")
        fd = _hold_flock(root)
        try:
            entries = scheduler.poll()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        self.assertEqual(len(entries), 1)
        state_path = os.path.join(root, ".loop", "state.json")
        state = json.load(open(state_path))
        self.assertEqual(state["gray_drafts"][0]["status"], "pending")
        self.assertFalse(os.path.exists(state_path + ".bak"))

    def test_poll_preserves_dispatch_attempts(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        scheduler.poll()
        data = scheduler.load_pending()
        scheduler._find_entry(data, "req")["attempts"] = 2
        scheduler._save_pending(data)

        scheduler.poll()

        entry = scheduler._find_entry(scheduler.load_pending(), "req")
        self.assertEqual(entry["attempts"], 2)

    def test_poll_gray_list_trigger_when_drafts_pending(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        self._state_with_gray_drafts(root, [
            {"id": 1, "module": "c/m", "summary": "warn",
             "status": "pending"}])

        entries = scheduler.poll()

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["trigger"], "GRAY_LIST")

    def test_poll_ready_trigger_after_drafts_resolved(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        self._state_with_gray_drafts(root, [
            {"id": 1, "module": "c/m", "summary": "warn",
             "status": "accepted"}])

        entries = scheduler.poll()

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["trigger"], "READY_PENDING")

    def test_poll_synced_hash_changed(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "SYNCED", spec_hash=h)})
        _make_spec(root, "c", "m", content="changed spec")

        entries = scheduler.poll()
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["requirement"], "req")
        self.assertEqual(e["trigger"], "SPEC_CHANGED")
        self.assertEqual(e["modules"][0]["status"], "PARTIAL")
        self.assertTrue(e["modules"][0]["spec_hash_changed"])
        self.assertFalse(e["approved"])

    def test_poll_skips_closed_requirement(self):
        """CLOSED registry entry: even a hash-changed SYNCED module is not
        polled — a closed requirement's state is frozen after closure."""
        root = self.register("closed-req", os.path.join(self.tmp.name, "req"))
        data = json.load(open(scheduler.REGISTRY_PATH))
        data["requirements"][0]["status"] = "CLOSED"
        with open(scheduler.REGISTRY_PATH, "w") as f:
            json.dump(data, f)
        h = _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "SYNCED", spec_hash=h)})
        _make_spec(root, "c", "m", content="changed spec")

        self.assertEqual(scheduler.poll(), [])

    def test_poll_skips_cosmetic_spec_change(self):
        """Comment/format-only spec edit: no SPEC_CHANGED trigger."""
        from spec_utils import compute_spec_norm_hash
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        spec_path = os.path.join(root, "openspec/changes/c/specs/m/spec.md")
        norm = compute_spec_norm_hash(spec_path)
        _make_state(root, {"c/m": _module("c", "m", "SYNCED", spec_hash=h,
                                          spec_norm_hash=norm)})
        with open(spec_path, "a") as f:
            f.write("\n<!-- review note -->\n")

        self.assertEqual(scheduler.poll(), [])

    def test_poll_plan_changed_creates_pending_entry(self):
        """A SYNCED module whose plan was rewritten (spec unchanged) must be
        detected as pending work — otherwise approval after a plan rewrite
        finds no entry and does nothing."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        m = _module("c", "m", "SYNCED", spec_hash=h)
        m["plan_hash"] = "stale"
        _make_state(root, {"c/m": m})
        plan_path = os.path.join(root, "plans/c/m-plan.md")
        os.makedirs(os.path.dirname(plan_path), exist_ok=True)
        with open(plan_path, "w") as f:
            f.write("rewritten plan")

        entries = scheduler.poll()

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["trigger"], "PLAN_CHANGED")
        mods = entries[0]["modules"]
        self.assertEqual(mods[0]["status"], "PARTIAL")
        self.assertTrue(mods[0]["plan_hash_changed"])
        self.assertFalse(mods[0]["spec_hash_changed"])
        self.assertEqual(scheduler.approve("req"), 1)

    def test_poll_synced_matching_plan_not_detected(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        plan_path = os.path.join(root, "plans/c/m-plan.md")
        os.makedirs(os.path.dirname(plan_path), exist_ok=True)
        with open(plan_path, "w") as f:
            f.write("same plan")
        m = _module("c", "m", "SYNCED", spec_hash=h)
        m["plan_hash"] = scheduler.compute_plan_hash(plan_path)
        _make_state(root, {"c/m": m})

        self.assertEqual(scheduler.poll(), [])

    def test_poll_ready(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")})

        entries = scheduler.poll()
        self.assertEqual(entries[0]["trigger"], "READY_PENDING")

    def test_poll_needs_refinement_report_only(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "NEEDS_REFINEMENT",
                                          spec_hash=h)})

        entries = scheduler.poll()
        self.assertEqual(entries[0]["trigger"], "NEEDS_REFINEMENT")
        self.assertFalse(scheduler._entry_auto_exec(entries[0]))

    def test_poll_needs_refinement_hash_changed(self):
        """NEEDS_REFINEMENT 模块 spec 完善后 → SPEC_CHANGED，可批准执行。"""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "NEEDS_REFINEMENT",
                                          spec_hash=h)})
        _make_spec(root, "c", "m", content="refined spec")

        entries = scheduler.poll()
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["trigger"], "SPEC_CHANGED")
        self.assertEqual(e["modules"][0]["status"], "PARTIAL")
        self.assertTrue(e["modules"][0]["spec_hash_changed"])
        self.assertTrue(scheduler._entry_auto_exec(e))
        self.assertEqual(scheduler.approve("req"), 1)

    def test_poll_blocked_report_only(self):
        """A BLOCKED module (checker hard errors exhausted) is report-only:
        poll notifies, approve refuses — no re-approval into the loop."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "BLOCKED")})

        entries = scheduler.poll()
        self.assertEqual(entries[0]["trigger"], "BLOCKED")
        self.assertFalse(scheduler._entry_auto_exec(entries[0]))
        with self.assertRaises(ValueError) as ctx:
            scheduler.approve("req")
        self.assertIn("报告状态", str(ctx.exception))

    def test_poll_skips_mid_progress(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")},
                    current={"module": "c/m", "action": "SCORE", "attempt": 0})
        fd = _hold_flock(root)
        try:
            self.assertEqual(scheduler.poll(), [])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_poll_detects_stale_current_without_lock(self):
        """A stale current.action with no lock must not hide pending work."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")},
                    current={"module": "c/m", "action": "SCORE", "attempt": 0})

        entries = scheduler.poll()
        self.assertEqual(entries[0]["trigger"], "RESUME")

    def test_poll_preserves_current_as_resume_checkpoint(self):
        """A dead run's mid-progress current must survive poll — it is the
        resume checkpoint; clearing it restarts the module from
        CLASSIFY_CHANGE (regression: run died in MAKER_FIX commit_error,
        poll wiped current, retry re-ran the whole module)."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "PARTIAL")},
                    current={"module": "c/m", "action": "MAKER_FIX",
                             "attempt": 0})

        entries = scheduler.poll()
        self.assertEqual(entries[0]["trigger"], "RESUME")
        with open(os.path.join(root, ".loop", "state.json")) as f:
            state = json.load(f)
        self.assertEqual(state["current"]["action"], "MAKER_FIX")

    def test_poll_detects_new_draft_module(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {})
        _make_spec(root, "c", "brand-new-module")

        entries = scheduler.poll()
        self.assertEqual(entries[0]["trigger"], "DRAFT")
        self.assertEqual(entries[0]["modules"][0]["key"],
                         "c/brand-new-module")

    def test_poll_no_pending_when_synced_unchanged(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "SYNCED", spec_hash=h)})

        self.assertEqual(scheduler.poll(), [])

    def test_poll_skips_uninitialized_requirement(self):
        self.register("req", os.path.join(self.tmp.name, "req"))
        self.assertEqual(scheduler.poll(), [])

    def test_poll_preserves_approval_and_detected_at(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "SYNCED", spec_hash=h)})
        _make_spec(root, "c", "m", content="changed")

        scheduler.poll()
        scheduler.approve("req")
        first = scheduler.load_pending()["pending"][0]
        entries = scheduler.poll()
        self.assertTrue(entries[0]["approved"])
        self.assertEqual(entries[0]["detected_at"], first["detected_at"])

    def test_poll_carries_approved_entry_while_locked(self):
        """Mid-execution polls must not drop the approved entry — a
        gray_list pause stays resumable only if the entry survives the run."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        scheduler.poll()
        scheduler.approve("req")
        # run in progress: lock held + current.action set → _poll_requirement
        # returns None, but the approved entry must be carried over
        _make_state(root, {"c/m": _module("c", "m", "READY")},
                    current={"module": "c/m", "action": "CHECKER", "attempt": 0})
        fd = _hold_flock(root)

        self.assertEqual(scheduler.poll(), [])
        entries = scheduler.load_pending()["pending"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["requirement"], "req")
        self.assertTrue(entries[0]["approved"])

        # run finished (unlocked): re-detected, approval preserved
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        entries = scheduler.poll()
        self.assertTrue(entries[0]["approved"])

    def test_poll_drops_unapproved_entry_while_locked(self):
        """Carry-over applies only to approved entries — an unapproved
        entry must not be revived by a mid-execution poll."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        scheduler.poll()
        _make_state(root, {"c/m": _module("c", "m", "READY")},
                    current={"module": "c/m", "action": "CHECKER", "attempt": 0})
        fd = _hold_flock(root)
        try:
            self.assertEqual(scheduler.poll(), [])
            self.assertEqual(scheduler.load_pending()["pending"], [])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)



class TestApprove(SchedulerBase):
    def test_approve_auto_executable(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        scheduler.poll()

        self.assertEqual(scheduler.approve("req"), 1)
        entry = scheduler.load_pending()["pending"][0]
        self.assertTrue(entry["approved"])
        self.assertEqual(scheduler.approve("req"), 0)

    def test_approve_report_only_raises(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        h = _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "NEEDS_REFINEMENT",
                                          spec_hash=h)})
        scheduler.poll()

        with self.assertRaises(ValueError):
            scheduler.approve("req")

    def test_approve_unknown_raises(self):
        with self.assertRaises(ValueError):
            scheduler.approve("ghost")

    def test_approve_all_only_auto(self):
        r1 = self.register("req-a", os.path.join(self.tmp.name, "req-a"))
        _make_spec(r1, "c", "m")
        _make_state(r1, {"c/m": _module("c", "m", "READY")})
        r2 = self.register("req-b", os.path.join(self.tmp.name, "req-b"))
        h2 = _make_spec(r2, "c", "m")
        _make_state(r2, {"c/m": _module("c", "m", "NEEDS_REFINEMENT",
                                        spec_hash=h2)})
        scheduler.poll()

        self.assertEqual(scheduler.approve(all_=True), 1)
        pending = scheduler.load_pending()["pending"]
        by_name = {e["requirement"]: e for e in pending}
        self.assertTrue(by_name["req-a"]["approved"])
        self.assertFalse(by_name["req-b"]["approved"])

    def test_approve_blocked_by_pending_gray_drafts(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")},
                    drafts=[{"id": 1, "module": "c/m", "status": "pending",
                             "summary": "s", "type_label": "SOFT_WARNING"}])
        scheduler.poll()

        with self.assertRaises(ValueError) as ctx:
            scheduler.approve("req")
        self.assertIn("灰名单", str(ctx.exception))
        entry = scheduler.load_pending()["pending"][0]
        self.assertFalse(entry["approved"])

    def test_approve_all_skips_pending_gray_drafts(self):
        r1 = self.register("req-a", os.path.join(self.tmp.name, "req-a"))
        _make_spec(r1, "c", "m")
        _make_state(r1, {"c/m": _module("c", "m", "READY")})
        r2 = self.register("req-b", os.path.join(self.tmp.name, "req-b"))
        _make_spec(r2, "c", "m")
        _make_state(r2, {"c/m": _module("c", "m", "READY")},
                    drafts=[{"id": 1, "module": "c/m", "status": "pending",
                             "summary": "s", "type_label": "SOFT_WARNING"}])
        scheduler.poll()

        self.assertEqual(scheduler.approve(all_=True), 1)
        by_name = {e["requirement"]: e
                   for e in scheduler.load_pending()["pending"]}
        self.assertTrue(by_name["req-a"]["approved"])
        self.assertFalse(by_name["req-b"]["approved"])

    def test_approve_no_pending_synced_friendly(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "SYNCED")})

        with self.assertRaises(ValueError) as ctx:
            scheduler.approve("req")
        self.assertIn("已执行完成", str(ctx.exception))

    def test_approve_no_pending_mid_progress_friendly(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "READY")},
                    current={"module": "c/m", "action": "MAKER_STEP0",
                             "attempt": 0})
        fd = _hold_flock(root)
        try:
            with self.assertRaises(ValueError) as ctx:
                scheduler.approve("req")
            self.assertIn("正在执行中", str(ctx.exception))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_approve_stale_current_reports_waiting(self):
        """Stale current.action without lock → not 'executing', just no work."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "PARTIAL")},
                    current={"module": "c/m", "action": "SCORE", "attempt": 0})

        with self.assertRaises(ValueError) as ctx:
            scheduler.approve("req")
        self.assertIn("等待下次 poll", str(ctx.exception))

    def test_approve_records_approved_by(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        scheduler.poll()

        self.assertEqual(scheduler.approve("req", approved_by="LiChuan"), 1)
        entry = scheduler.load_pending()["pending"][0]
        self.assertEqual(entry["approved_by"], "LiChuan")


class TestLock(SchedulerBase):
    def test_acquire_release(self):
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        self.assertTrue(scheduler.acquire_lock(root))
        self.assertTrue(scheduler.is_locked(root))
        scheduler.release_lock(root)
        self.assertFalse(scheduler.is_locked(root))

    def test_probing_a_held_lock_does_not_leak_a_descriptor(self):
        """The daemon probes on every chat turn; a leaked fd per probe of a
        running requirement exhausts the process limit mid-run."""
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        self.assertTrue(scheduler.acquire_lock(root))
        try:
            before = len(os.listdir("/dev/fd"))
            for _ in range(20):
                self.assertTrue(scheduler.is_locked(root))
            self.assertEqual(len(os.listdir("/dev/fd")), before)
        finally:
            scheduler.release_lock(root)

    def test_acquire_live_lock_fails(self):
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        fd = _hold_flock(root)
        try:
            self.assertFalse(scheduler.acquire_lock(root))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_acquire_reclaims_stale_live_lock(self):
        """Content alone never blocks acquire — only a held flock does.
        A stale content lock (live pid, no flock, e.g. from a crashed run
        before flock was added) is immediately reclaimable."""
        root = os.path.join(self.tmp.name, "req")
        lock = os.path.join(root, ".loop", "lock")
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        with open(lock, "w") as f:
            f.write(str(os.getpid()))
        self.assertTrue(scheduler.acquire_lock(root))
        self.assertTrue(scheduler.is_locked(root))

    def test_acquire_reclaims_stale_lock(self):
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(os.path.join(root, ".loop"), exist_ok=True)
        with open(os.path.join(root, ".loop", "lock"), "w") as f:
            f.write("99999999")
        self.assertTrue(scheduler.acquire_lock(root))
        self.assertTrue(scheduler.is_locked(root))

    def test_reclaim_race_exactly_one_winner(self):
        """Two racers hitting the same stale lock must never both win —
        flock arbitration means exactly one gets the exclusive lock."""
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(os.path.join(root, ".loop"), exist_ok=True)
        lock = os.path.join(root, ".loop", "lock")
        with open(lock, "w") as f:
            f.write("99999999")  # dead pid → stale, both racers will reclaim
        barrier = threading.Barrier(2)
        results = []

        def grab():
            barrier.wait()
            results.append(scheduler.acquire_lock(root))

        t1 = threading.Thread(target=grab)
        t2 = threading.Thread(target=grab)
        t1.start()
        t2.start()
        t1.join(5)
        t2.join(5)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(sorted(results), [False, True])

    def test_release_only_own_lock(self):
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(os.path.join(root, ".loop"), exist_ok=True)
        with open(os.path.join(root, ".loop", "lock"), "w") as f:
            f.write("99999999")
        scheduler.release_lock(root)
        self.assertTrue(os.path.exists(os.path.join(root, ".loop", "lock")))

    def test_manual_begin_locks(self):
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        self.assertTrue(scheduler.manual_begin(root))
        self.assertTrue(scheduler.is_locked(root))
        self.assertTrue(os.path.exists(os.path.join(root, scheduler.MANUAL_FILE)))
        self.assertTrue(scheduler.manual_end(root))

    def test_manual_begin_fails_when_scheduler_runs(self):
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        scheduler.acquire_lock(root)
        self.assertFalse(scheduler.manual_begin(root))

    def test_manual_end_releases_own_lock(self):
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        scheduler.manual_begin(root)
        self.assertTrue(scheduler.manual_end(root))
        self.assertFalse(scheduler.is_locked(root))
        self.assertFalse(os.path.exists(os.path.join(root, scheduler.MANUAL_FILE)))

    def test_manual_end_refuses_replaced_lock(self):
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        scheduler.manual_begin(root)
        # manual session died and a scheduler run took over the lock
        import subprocess as sp
        proc = sp.Popen(["sleep", "60"])
        try:
            with open(os.path.join(root, ".loop", "lock"), "w") as f:
                f.write(str(proc.pid))
            self.assertFalse(scheduler.manual_end(root))
            self.assertTrue(scheduler.is_locked(root))
        finally:
            proc.kill()

    def test_manual_begin_blocks_scheduler_run(self):
        root = self._register_pending("req")
        self.assertTrue(scheduler.manual_begin(root))
        result = scheduler.run_requirement("req")
        self.assertIn("error", result)
        self.assertIn("lock held", result["error"])

    def test_manual_run_records_history(self):
        root = self._register_pending("req")
        scheduler.manual_begin(root)
        scheduler.manual_step(root)
        scheduler.manual_step(root)
        self.assertTrue(scheduler.manual_end(root))

        runs = scheduler.load_runs()["runs"]
        self.assertEqual(len(runs), 1)
        r = runs[0]
        self.assertEqual(r["requirement"], "req")
        self.assertEqual(r["end"], "idle")
        self.assertEqual(r["steps"], 2)

    def test_manual_end_records_manual_stop_when_mid_progress(self):
        root = self._register_pending("req")
        with open(os.path.join(root, ".loop", "state.json")) as f:
            state = json.load(f)
        state["current"] = {"module": "c/m", "action": "MAKER_STEP0",
                            "attempt": 0}
        with open(os.path.join(root, ".loop", "state.json"), "w") as f:
            json.dump(state, f)
        scheduler.manual_begin(root)
        self.assertTrue(scheduler.manual_end(root))

        runs = scheduler.load_runs()["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["end"], "manual_stop")

    def test_manual_step_noop_without_session(self):
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        scheduler.manual_step(root)  # must not raise
        self.assertEqual(scheduler.load_runs()["runs"], [])

    def test_poll_auto_ends_dead_manual_session(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "SYNCED")})
        # manual session died: dead owner pid, no flock held
        with open(os.path.join(root, ".loop", "lock"), "w") as f:
            f.write("999999999")
        with open(os.path.join(root, scheduler.MANUAL_FILE), "w") as f:
            json.dump({"pid": 999999999, "started_at": time.time(),
                       "steps": 4}, f)

        scheduler.poll()

        self.assertFalse(scheduler.is_locked(root))
        self.assertFalse(
            os.path.exists(os.path.join(root, scheduler.MANUAL_FILE)))
        runs = scheduler.load_runs()["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["requirement"], "req")
        self.assertEqual(runs[0]["steps"], 4)

    def test_poll_removes_stale_manual_but_keeps_replaced_lock(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "SYNCED")})
        fd = _hold_flock(root)
        try:
            with open(os.path.join(root, scheduler.MANUAL_FILE), "w") as f:
                json.dump({"pid": 999999999, "started_at": time.time(),
                           "steps": 2}, f)

            scheduler.poll()

            self.assertTrue(scheduler.is_locked(root))
            self.assertFalse(
                os.path.exists(os.path.join(root, scheduler.MANUAL_FILE)))
            self.assertEqual(scheduler.load_runs()["runs"], [])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_poll_keeps_live_manual_session(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "SYNCED")})
        scheduler.manual_begin(root)

        scheduler.poll()

        self.assertTrue(
            os.path.exists(os.path.join(root, scheduler.MANUAL_FILE)))
        self.assertEqual(scheduler.load_runs()["runs"], [])
        self.assertTrue(scheduler.manual_end(root))

    def test_manual_holder_expires_after_idle(self):
        """A crashed G leaves the holder (and its live pid) behind; the
        holder must self-expire after an hour without commits so the
        requirement is not blocked forever."""
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        self.assertTrue(scheduler.manual_begin(root))
        self.assertTrue(scheduler.is_locked(root))
        old = time.time() - 7200
        os.utime(os.path.join(root, scheduler.MANUAL_FILE), (old, old))
        # holder ticks every 5s and ignores the session file for the
        # first 10s (grace), so the expiry lands at ~10-15s
        deadline_t = time.time() + 20
        while time.time() < deadline_t and scheduler.is_locked(root):
            time.sleep(0.2)
        self.assertFalse(scheduler.is_locked(root))

    def test_next_commit_require_lock(self):
        """next/commit refuse without a held lock (scheduler run or
        manual-begin); G must not drive the loop unaccounted."""
        import cli
        root = os.path.join(self.tmp.name, "req")
        os.makedirs(root, exist_ok=True)
        with mock.patch.object(cli, "StateMachine"):
            cli.StateMachine.return_value.next.return_value = {"ok": True}
            cli.StateMachine.return_value.commit.return_value = {"ok": True}
            cli.StateMachine.return_value.regate.return_value = {"ok": True}
            args = types.SimpleNamespace(root=root, module="c/m")

            # no lock → refused
            with self.assertRaises(SystemExit):
                cli.cmd_next(args)
            with self.assertRaises(SystemExit):
                cli.cmd_commit(args)
            with self.assertRaises(SystemExit):
                cli.cmd_gate(args)
            cli.StateMachine.assert_not_called()

            # manual-begin (real holder process) → allowed
            self.assertTrue(scheduler.manual_begin(root))
            try:
                cli.cmd_next(args)
                cli.cmd_commit(args)
                cli.cmd_gate(args)
            finally:
                self.assertTrue(scheduler.manual_end(root))
            self.assertEqual(cli.StateMachine.call_count, 3)
            cli.StateMachine.return_value.regate.assert_called_once_with("c/m")


class TestRun(SchedulerBase):
    def test_run_to_idle(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "idle")
        self.assertEqual(result["steps"], 2)
        self.assertFalse(scheduler.is_locked(root))
        self.assertEqual(scheduler.load_pending()["pending"], [])
        with open(scheduler.LOG_PATH) as f:
            log = f.read()
        self.assertIn("run req: start", log)
        self.assertIn("finished (idle)", log)

    def test_gray_list_run_resets_attempts(self):
        """Gray-list stops are clean runs that intentionally keep the pending
        entry for resume, so they must not accumulate the crash-loop counter."""
        root = self._register_pending("req")
        data = scheduler.load_pending()
        entry = scheduler._find_entry(data, "req")
        entry["attempts"] = scheduler.MAX_AUTO_RETRIES
        entry["last_attempt_at"] = "t"
        scheduler._save_pending(data)
        fake = self._fake_run(next_actions=["CHECKER"],
                              commit_next="_GRAY_LIST_")

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake), \
                mock.patch.object(scheduler, "notify_text"):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "gray_list")
        stored = scheduler._find_entry(scheduler.load_pending(), "req")
        self.assertIsNotNone(stored)
        self.assertTrue(stored["approved"])
        self.assertEqual(stored["attempts"], 0)
        self.assertNotIn("suspended", stored)

    def test_run_refuses_to_start_when_the_gate_executable_is_missing(self):
        """The final gate runs in this process's environment, not a login
        shell: a daemon without mvn on PATH must fail before the first agent
        step, not BLOCK after the whole chain has been paid for."""
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE"])
        with mock.patch.object(scheduler, "missing_test_executables",
                               return_value=["mvn"]) as probe, \
                mock.patch.object(scheduler.subprocess, "run",
                                  side_effect=fake) as spawned:
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "preflight_failed")
        self.assertEqual(result["steps"], 0)
        self.assertIn("mvn", result["error"])
        spawned.assert_not_called()
        self.assertEqual(probe.call_args[0][0], [root])
        self.assertFalse(scheduler.is_locked(root))
        last = scheduler.notify_text.call_args[0][0]
        self.assertIn("执行失败", last)
        self.assertIn("mvn", last)

    def test_score_only_run_skips_the_gate_preflight(self):
        # scoring never reaches the gate; a missing mvn must not stop it
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE"])
        with mock.patch.object(scheduler, "missing_test_executables",
                               return_value=["mvn"]) as probe, \
                mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement(
                "req", module="c/m", only_action=scheduler.SCORE)
        probe.assert_not_called()
        self.assertNotEqual(result.get("end"), "preflight_failed")

    def test_run_threads_module_into_next(self):
        """run_requirement(name, module=...) forwards --module to every
        'next' call; omitted when module is None."""
        root = self._register_pending("req")

        seen = []

        def make_fake(actions):
            def fake_run(cmd, **kwargs):
                if any("__main__.py" in part for part in cmd):
                    idx = next(i for i, p in enumerate(cmd)
                               if "__main__.py" in p)
                    if cmd[idx + 1] == "next":
                        seen.append(cmd[idx + 2:])
                        action = actions.pop(0) if actions else "IDLE"
                        return types.SimpleNamespace(
                            stdout=json.dumps({"action": action,
                                               "module": "c/m"}),
                            stderr="", returncode=0)
                    if cmd[idx + 1] == "commit":
                        return types.SimpleNamespace(
                            stdout=json.dumps({"action": "SCORE",
                                               "next_action": "_DONE_"}),
                            stderr="", returncode=0)
                return types.SimpleNamespace(stdout="", stderr="",
                                             returncode=0)
            return fake_run

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=make_fake(["SCORE"])):
            scheduler.run_requirement("req", module="c/m")
        self.assertTrue(
            any("--module" in a and a[a.index("--module") + 1] == "c/m"
                for a in seen),
            f"expected --module c/m in next argv, got {seen}")
        seen.clear()

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=make_fake(["SCORE"])):
            scheduler.run_requirement("req")
        self.assertTrue(seen, "next was not called")
        self.assertNotIn("--module", seen[0])

    def test_run_archives_step_result(self):
        root = self._register_pending("req")
        next_actions = ["SCORE", "IDLE"]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_actions.pop(0) if next_actions else "IDLE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action, "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE",
                                           "next_action": "MAKER_STEP0"}),
                        stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write("SCORE: 95/100\nCROSS_CONSISTENCY: PASS")
                return types.SimpleNamespace(stdout="", stderr="", returncode=0)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=fake_run):
            scheduler.run_requirement("req")

        archive = os.path.join(root, ".loop", "result-SCORE.md")
        self.assertTrue(os.path.exists(archive))
        with open(archive) as f:
            self.assertEqual(f.read(), "SCORE: 95/100\nCROSS_CONSISTENCY: PASS")

    def test_run_commit_error_stops(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"],
                              commit_error="No result file")
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "commit_error")
        self.assertEqual(result["steps"], 0)
        self.assertFalse(scheduler.is_locked(root))

    def test_run_no_advance_stops(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"], commit_next=None)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "no_advance")
        self.assertEqual(result["steps"], 1)
        self.assertFalse(scheduler.is_locked(root))

    def test_run_crashed_commit_is_error_not_no_advance(self):
        """Empty stdout + non-zero exit (torn code state, ImportError)
        must surface as commit_error — not 'committed, no next action'."""
        root = self._register_pending("req")

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE",
                                           "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout="",
                        stderr=("Traceback (most recent call last):\n"
                                'ImportError: cannot import name '
                                "'audit_plan_existing_evidence'"),
                        returncode=1)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "commit_error")
        with open(scheduler.LOG_PATH) as f:
            log = f.read()
        self.assertIn("commit crashed", log)
        self.assertIn("ImportError", log)
        self.assertNotIn("no state advance", log)
        self.assertFalse(scheduler.is_locked(root))

    def test_run_same_action_cap(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE"] * 10, commit_next="SCORE")
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "repeat_limit")
        self.assertEqual(result["steps"], 2)
        self.assertFalse(scheduler.is_locked(root))

    def test_run_not_registered(self):
        result = scheduler.run_requirement("ghost")
        self.assertIn("error", result)

    def test_run_stale_failure_detail_not_leaked(self):
        """A retried step's error must not surface in a later step's
        failure notice (real run: stale 'No tests passed' shown for a
        bad_commit_output ending two steps later)."""
        root = self._register_pending("req")
        next_actions = ["SCORE", "SCORE", "CHECKER"]
        commit_results = [
            {"error": "No tests passed"},                       # retried, recovers
            {"action": "SCORE", "next_action": "MAKER_STEP0"},  # success
        ]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_actions.pop(0) if next_actions else "IDLE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action, "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    if commit_results:
                        out = json.dumps(commit_results.pop(0))
                        return types.SimpleNamespace(
                            stdout=out, stderr="", returncode=0)
                    return types.SimpleNamespace(
                        stdout="not json", stderr="", returncode=0)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "bad_commit_output")
        finals = [str(c) for c in scheduler.notify_text.call_args_list
                  if "执行失败" in str(c)]
        self.assertTrue(finals, "expected a failure notification")
        self.assertNotIn("No tests passed", finals[-1])
        self.assertIn("bad_commit_output", finals[-1])

    def test_run_notifies_per_committed_step(self):
        """Each successfully committed step pushes a WeCom progress notice
        (step number, action, duration, current module, next action)."""
        self._register_pending("req")
        next_actions = ["SCORE", "MAKER_STEP0"]
        commit_results = [
            {"action": "SCORE", "next_action": "MAKER_STEP0"},
            {"action": "MAKER_STEP0", "next_action": "_SYNCED_"},
        ]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_actions.pop(0) if next_actions else "IDLE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action, "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit" and commit_results:
                    return types.SimpleNamespace(
                        stdout=json.dumps(commit_results.pop(0)),
                        stderr="", returncode=0)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "idle")
        step_notes = [str(c) for c in scheduler.notify_text.call_args_list
                      if "第 1 步" in str(c) or "第 2 步" in str(c)]
        self.assertEqual(len(step_notes), 2)
        self.assertIn("SCORE 完成", step_notes[0])
        self.assertIn("MAKER_STEP0", step_notes[0])
        self.assertIn("MAKER_STEP0 完成", step_notes[1])
        self.assertIn("SYNCED", step_notes[1])
        self.assertIn("模块 m", step_notes[0])
        self.assertIn("模块 m", step_notes[1])

    def _fake_commit_run(self, root, commit_payload, state_modules,
                         action="CHECKER"):
        """next always offers `action`; commit rewrites state.json the way
        machine.commit() does, then returns `commit_payload`."""
        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(
                    next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action, "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    _make_state(root, state_modules)
                    return types.SimpleNamespace(
                        stdout=json.dumps(commit_payload),
                        stderr="", returncode=0)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)
        return fake_run

    def test_run_notifies_step_blocked(self):
        root = self._register_pending("req")
        fake = self._fake_commit_run(
            root,
            {"action": "CHECKER", "module": "c/m",
             "next_action": None, "status": "BLOCKED"},
            {"c/m": _blocked()})
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake), \
             mock.patch.object(scheduler, "notify_text") as mock_notify:
            result = scheduler.run_requirement("req")
        messages = [c.args[0] for c in mock_notify.call_args_list]
        blocked = [m for m in messages if "进入阻塞" in m]
        self.assertEqual(len(blocked), 1)
        self.assertIn("第 1 步 CHECKER", blocked[0])
        self.assertIn("c/m", blocked[0])
        self.assertIn("code review 仍有 1 critical", blocked[0])
        self.assertIn("导出文件名", blocked[0])
        self.assertIn("完善spec", blocked[0])
        self.assertEqual(result["end"], "no_advance")

    def test_run_blocked_notice_suppresses_false_synced(self):
        """A red final test run blocks the module, but commit() discards that
        return and still reports next_action=_SYNCED_ — the run must not push
        a fake 「→ SYNCED」 step notice nor a fake 「执行完成（成功）」."""
        root = self._register_pending("req")
        fake = self._fake_commit_run(
            root,
            {"action": "CHECKER", "module": "c/m",
             "next_action": "_SYNCED_", "status": "BLOCKED"},
            {"c/m": _blocked(reason="final mvn test failed in 1/1 repo(s): .")})
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake), \
             mock.patch.object(scheduler, "notify_text") as mock_notify:
            result = scheduler.run_requirement("req")
        messages = [c.args[0] for c in mock_notify.call_args_list]
        self.assertFalse(any("→ SYNCED" in m for m in messages))
        self.assertFalse(any("执行完成（成功）" in m for m in messages))
        self.assertTrue(any("进入阻塞" in m for m in messages))
        self.assertEqual(result["end"], "no_advance")

    def test_run_no_blocked_notice_on_needs_refinement(self):
        """next_action is also None when SCORE falls below threshold; that is
        NEEDS_REFINEMENT, not a block, and must keep the score-gap wording."""
        root = self._register_pending("req")
        refined = _module("c", "m", "NEEDS_REFINEMENT")
        refined["last_score"] = 82
        fake = self._fake_commit_run(
            root,
            {"action": "SCORE", "module": "c/m",
             "next_action": None, "status": "NEEDS_REFINEMENT"},
            {"c/m": refined}, action="SCORE")
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake), \
             mock.patch.object(scheduler, "notify_text") as mock_notify:
            result = scheduler.run_requirement("req")
        messages = [c.args[0] for c in mock_notify.call_args_list]
        self.assertFalse(any("进入阻塞" in m for m in messages))
        self.assertEqual(result["end"], "no_advance")
        self.assertTrue(any("SCORE 评分不足" in m for m in messages))

    def test_run_passes_previous_result_to_next_step(self):
        root = self._register_pending("req")
        next_actions = ["SCORE", "MAKER_STEP0"]
        captured = []
        result_body = ("---MAKER_OUTPUT---\nSTATUS: SUCCESS\n"
                       "FILES_CREATED:\n  - A.java\n---END_MAKER_OUTPUT---")

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_actions.pop(0) if next_actions else "IDLE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action, "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE",
                                           "next_action": "MAKER_STEP0"}),
                        stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                captured.append(json.loads(cmd[-1]))
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write(result_body)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run):
            scheduler.run_requirement("req")

        self.assertEqual(len(captured), 2)
        self.assertIsNone(
            captured[0].get("directives", {}).get("context", {})
            .get("previous_result"))
        self.assertEqual(
            captured[1]["directives"]["context"]["previous_result"], result_body)

    def test_run_score_uses_fresh_session_other_steps_share_module_session(self):
        """SCORE samples independently (fresh uuid) so it cannot anchor on a
        prior score; the other steps still share the module session."""
        root = self._register_pending("req")
        captured = []
        next_actions = ["SCORE", "MAKER_STEP0", "CHECKER", "IDLE"]
        commits = [
            {"action": "SCORE", "next_action": "MAKER_STEP0"},
            {"action": "MAKER_STEP0", "next_action": "CHECKER"},
            {"action": "CHECKER", "next_action": "_SYNCED_"},
        ]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_actions.pop(0) if next_actions else "IDLE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action, "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout=json.dumps(commits.pop(0)),
                        stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                captured.append(cmd)
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write("ok")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run):
            scheduler.run_requirement("req")

        self.assertEqual(len(captured), 3)
        sids = []
        for cmd in captured:
            i = (cmd.index("--session-id") if "--session-id" in cmd
                 else cmd.index("--resume"))
            sids.append(cmd[i + 1])
        module_sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{root}:c/m"))
        self.assertNotEqual(sids[0], module_sid)
        self.assertEqual(uuid.UUID(sids[0]).version, 4)
        self.assertEqual(sids[1], module_sid)
        self.assertEqual(sids[2], module_sid)

    def test_run_cmd_uses_mcp_whitelist(self):
        """OPT-1: D-side spawn restricts MCP to minimal_mcp.json so
        playwright/postgres/redis/etc. don't inflate every cold start."""
        cmd = self._run_capture_first_qodercli_cmd("")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertIn("--mcp-config", cmd)
        self.assertEqual(cmd[cmd.index("--mcp-config") + 1],
                         agent_cli._MCP_CONFIG)

    def test_run_cmd_persists_session(self):
        """OPT-3: --no-session-persistence is gone so cross-step --resume
        can pick up the prior step's context."""
        cmd = self._run_capture_first_qodercli_cmd("")
        self.assertNotIn("--no-session-persistence", cmd)

    def test_run_later_steps_resume_module_session(self):
        """When the module session file already exists (a prior non-SCORE
        step persisted it), the next non-SCORE step uses --resume."""
        root = self._register_pending("req")
        captured = []
        next_actions = ["MAKER_STEP0", "CHECKER", "IDLE"]
        commits = [
            {"action": "MAKER_STEP0", "next_action": "CHECKER"},
            {"action": "CHECKER", "next_action": "_SYNCED_"},
        ]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_actions.pop(0) if next_actions else "IDLE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action, "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout=json.dumps(commits.pop(0)),
                        stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                captured.append(cmd)
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write("ok")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        results = iter([False, True])  # first spawn creates, second resumes

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(agent_cli, "_session_file_exists",
                                  side_effect=lambda *a: next(results)):
            scheduler.run_requirement("req")

        self.assertEqual(len(captured), 2)
        self.assertIn("--session-id", captured[0])
        self.assertIn("--resume", captured[1])
        s1 = captured[0][captured[0].index("--session-id") + 1]
        s2 = captured[1][captured[1].index("--resume") + 1]
        self.assertEqual(s1, s2)  # same module → same sid across steps

    def test_repair_uses_resume_when_session_persisted(self):
        """OPT-2/OPT-3: _repair_result now really resumes the failed step's
        session (previously --no-session-persistence defeated it)."""
        with mock.patch.object(agent_cli, "_session_file_exists",
                               return_value=True), \
                mock.patch.object(agent_cli, "_qodercli_model",
                                  return_value="gmodel"), \
                mock.patch.object(scheduler.subprocess, "run",
                                  return_value=types.SimpleNamespace(
                                      stdout="", stderr="",
                                      returncode=0)) as m:
            ok = scheduler._repair_result("/tmp/x", "sid-abc", "some error")
        self.assertTrue(ok)
        cmd = m.call_args.args[0]
        self.assertIn("--resume", cmd)
        self.assertNotIn("--session-id", cmd)
        self.assertIn("--strict-mcp-config", cmd)
        self.assertNotIn("--no-session-persistence", cmd)

    def test_repair_inherits_the_step_it_fixes(self):
        """The rewrite resumes that step's own session, so it must ask for that
        step's model: a repair left on the ambient default would move the
        conversation to another model mid-module, invisibly."""
        steps = []
        real_build = agent_cli.build_cmd

        def spy(root, sid, system_prompt, user_text, action=None):
            steps.append(action)
            return real_build(root, sid, system_prompt, user_text, action)

        with mock.patch.object(agent_cli, "build_cmd", spy), \
                mock.patch.object(agent_cli, "_qodercli_model",
                                  return_value="gmodel"), \
                mock.patch.object(scheduler.subprocess, "run",
                                  return_value=types.SimpleNamespace(
                                      stdout="", stderr="", returncode=0)):
            scheduler._repair_result("/tmp/x", "sid", "detail", "CHECKER")
            scheduler._repair_result("/tmp/x", "sid", "detail")
        self.assertEqual(steps, ["CHECKER", None])

    def test_step_spawn_passes_its_action_to_the_builder(self):
        """The per-step model table has exactly one loop consumer: whatever the
        scheduler hands build_cmd. If that argument goes unpopulated the whole
        file is decoration."""
        root = self._register_pending("req")
        actions = []
        next_actions = ["SCORE", "IDLE"]

        def spy(root_, sid, system_prompt, user_text, action=None):
            actions.append(action)
            return ["/bin/true"]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(
                    next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": next_actions.pop(0),
                                           "module": "c/m"}),
                        stderr="", returncode=0)
                return types.SimpleNamespace(
                    stdout=json.dumps({"action": "SCORE",
                                       "next_action": "MAKER_STEP0"}),
                    stderr="", returncode=0)
            with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                f.write("ok")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(agent_cli, "build_cmd", spy), \
                mock.patch.object(scheduler.subprocess, "run",
                                  side_effect=fake_run):
            scheduler.run_requirement("req")
        self.assertEqual(actions, ["SCORE"])

    def test_step_spawn_clears_previous_result_and_current_archive_only(self):
        root = self._register_pending("req")
        archive = os.path.join(root, ".loop", "result-SCORE.md")
        result_path = os.path.join(root, ".loop", "result.md")
        other = os.path.join(root, ".loop", "result-CHECKER.md")
        for path in (archive, result_path, other):
            with open(path, "w") as f:
                f.write('{"score": 72}')
        seen = []
        next_actions = ["SCORE", "IDLE"]

        def spy(root_, sid, system_prompt, user_text, action=None):
            seen.append(tuple(os.path.exists(p) for p in (result_path, archive, other)))
            return ["/bin/true"]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(
                    next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": next_actions.pop(0),
                                           "module": "c/m"}),
                        stderr="", returncode=0)
                return types.SimpleNamespace(
                    stdout=json.dumps({"action": "SCORE",
                                       "next_action": "MAKER_STEP0"}),
                    stderr="", returncode=0)
            with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                f.write("ok")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(agent_cli, "build_cmd", spy), \
                mock.patch.object(scheduler.subprocess, "run",
                                  side_effect=fake_run):
            scheduler.run_requirement("req")
        self.assertEqual(seen, [(False, False, True)])
        with open(other) as f:
            self.assertEqual(f.read(), '{"score": 72}')

    def test_empty_retry_cannot_commit_output_left_by_failed_spawn(self):
        root = self._register_pending("req")
        result_path = os.path.join(root, ".loop", "result.md")
        next_actions = ["SCORE", "SCORE", "IDLE"]
        sids = []
        submitted = []

        def fake_run(cmd, **kwargs):
            if any("qodercli" in part for part in cmd):
                sids.append(cmd[cmd.index("--session-id") + 1])
                if len(sids) == 1:
                    with open(result_path, "w") as f:
                        f.write('{"score": 95, "cross_consistency": "PASS"}')
                    return types.SimpleNamespace(stdout="", stderr="failed after write", returncode=1)
                return types.SimpleNamespace(stdout="", stderr="", returncode=0)
            sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
            if sub == "next":
                payload = {"action": next_actions.pop(0), "module": "c/m"}
            else:
                text = ""
                if os.path.exists(result_path):
                    with open(result_path) as f:
                        text = f.read()
                submitted.append(text)
                payload = ({"action": "SCORE", "next_action": "MAKER_STEP0"}
                           if text else {"error": "Result file is empty or missing"})
            return types.SimpleNamespace(stdout=json.dumps(payload), stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(agent_cli, "_qodercli_model", return_value=""):
            result = scheduler.run_requirement("req")
        self.assertEqual(submitted, [""])
        self.assertEqual(result["end"], "commit_error")
        self.assertEqual(result["steps"], 0)
        self.assertEqual(len(sids), 2)
        self.assertNotEqual(sids[0], sids[1])

    def test_commit_error_log_carries_the_agent_output_tail(self):
        """The agent exits 0 with prose instead of a contract, and the commit
        error alone tells a human nothing. Its own words are the only evidence
        left, so the log must carry a bounded tail of them."""
        root = self._register_pending("req")
        next_actions = ["SCORE", "SCORE", "IDLE"]
        agent_words = ("checked machine.py to work out the phase\n"
                       "SCORE is 72, all good")

        def fake_run(cmd, **kwargs):
            if any("qodercli" in part for part in cmd):
                return types.SimpleNamespace(stdout=agent_words, stderr="",
                                             returncode=0)
            sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
            payload = ({"action": next_actions.pop(0), "module": "c/m"}
                       if sub == "next" else {"error": "missing field(s): score"})
            return types.SimpleNamespace(stdout=json.dumps(payload),
                                         stderr="", returncode=0)

        logs = []
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(agent_cli, "_qodercli_model", return_value=""), \
                mock.patch.object(scheduler, "_log", side_effect=logs.append):
            result = scheduler.run_requirement("req")
        self.assertEqual(result["end"], "commit_error")
        self.assertTrue(any("SCORE is 72" in m for m in logs), logs)

    def test_repair_prompt_does_not_echo_the_agent_output(self):
        """The repair turn resumes the same session. Feeding the model its own
        prose back anchors it on repeating it (the session-anchoring defect),
        so the stdout tail belongs in the log only, never in failure_detail."""
        root = self._register_pending("req")
        next_actions = ["SCORE", "SCORE", "IDLE"]
        details = []

        def fake_run(cmd, **kwargs):
            if any("qodercli" in part for part in cmd):
                return types.SimpleNamespace(
                    stdout="SCORE is 72, all good", stderr="", returncode=0)
            sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
            payload = ({"action": next_actions.pop(0), "module": "c/m"}
                       if sub == "next"
                       else {"error": "Output format error: No SCORE block"})
            return types.SimpleNamespace(stdout=json.dumps(payload),
                                         stderr="", returncode=0)

        def fake_repair(root_, sid, detail, action=None):
            details.append(detail)
            return False

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(agent_cli, "_qodercli_model", return_value=""), \
                mock.patch.object(scheduler, "_repair_result",
                                  side_effect=fake_repair):
            result = scheduler.run_requirement("req")
        self.assertEqual(result["end"], "commit_error")
        self.assertTrue(details)
        for detail in details:
            self.assertIn("No SCORE block", detail)
            self.assertNotIn("SCORE is 72", detail)

    def test_agent_prompt_declares_result_files_output_only(self):
        """Every step shares one prompt, so the ban on reading past verdicts
        belongs there rather than being repeated per action."""
        self.assertIn("result-*.md", scheduler.LOOP_AGENT_PROMPT)
        self.assertIn("score-sample.json", scheduler.LOOP_AGENT_PROMPT)
        self.assertIn("never read them as", scheduler.LOOP_AGENT_PROMPT)

    def test_agent_prompt_forbids_reconstructing_engine_state(self):
        """Observed failure mode: a CLI error sent the agent into loop_engine's
        own source, where it re-derived the phase, scored correctly, and
        answered in prose — dropping the output contract entirely."""
        self.assertIn("machine.py", scheduler.LOOP_AGENT_PROMPT)
        self.assertIn("report", scheduler.LOOP_AGENT_PROMPT.lower())

    def test_run_refuses_while_gray_drafts_are_pending(self):
        """next() cannot reach _gray_resume until the drafts are adjudicated,
        so an ungated run silently replays the chain from SCORE (measured: a
        full 31-minute run). Refuse loudly, and spawn nothing."""
        root = self._register_pending("req")
        state_path = os.path.join(root, ".loop", "state.json")
        with open(state_path) as f:
            state = json.load(f)
        state["gray_drafts"] = [{"id": 1, "module": "c/m", "summary": "warn",
                                 "status": "pending"}]
        with open(state_path, "w") as f:
            json.dump(state, f)

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=AssertionError("spawned")):
            result = scheduler.run_requirement("req")
        self.assertIn("灰名单草稿待裁决", result["error"])

    def _run_capture_first_qodercli_cmd(self, model_value):
        root = self._register_pending("req")
        captured = []
        next_actions = ["SCORE", "IDLE"]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_actions.pop(0)
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action, "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE",
                                           "next_action": "MAKER_STEP0"}),
                        stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                captured.append(cmd)
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write("ok")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=fake_run), \
                mock.patch.object(agent_cli, "_qodercli_model",
                                  return_value=model_value):
            scheduler.run_requirement("req")
        return captured[0]

    def test_run_qodercli_cmd_carries_configured_model(self):
        """Loop-agent qodercli subprocesses use the configured model (same
        settings the WeCom G path reads), not the qodercli default."""
        cmd = self._run_capture_first_qodercli_cmd("gmodel")
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "gmodel")

    def test_run_qodercli_cmd_omits_model_when_unset(self):
        """No configured model → no --model flag → qodercli default."""
        cmd = self._run_capture_first_qodercli_cmd("")
        self.assertNotIn("--model", cmd)

    def test_run_qodercli_spawns_under_root(self):
        """Every qodercli subprocess must run with OS cwd = the requirement
        root. The codegraph MCP child inherits the process cwd (not qodercli's
        --cwd), so an unset/loop_engine cwd makes it index the wrong repo.
        Engine next/commit calls are excluded — they take an explicit --root
        and read state via root-anchored paths, so their cwd is irrelevant."""
        root = self._register_pending("req")
        captured = []
        next_actions = ["SCORE", "IDLE"]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_actions.pop(0) if next_actions else "IDLE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action, "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE",
                                           "next_action": "MAKER_STEP0"}),
                        stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                captured.append(kwargs.get("cwd"))
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write("ok")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=fake_run):
            scheduler.run_requirement("req")

        self.assertTrue(captured, "no qodercli spawn captured")
        self.assertTrue(all(c == root for c in captured),
                        f"qodercli cwd must equal root; got {captured}")

    def test_run_retry_gets_new_session_id(self):
        """A retried SCORE step gets a fresh session ID, keeping the replay
        clean of the failed attempt's context and of prior module sessions."""
        root = self._register_pending("req")
        captured = []
        fail = [1]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE", "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE",
                                           "next_action": "MAKER_STEP0"}),
                        stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                captured.append(cmd)
                if fail[0] > 0:
                    fail[0] -= 1
                    return types.SimpleNamespace(stdout="", stderr="boom",
                                                 returncode=1)
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write("ok")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run):
            scheduler.run_requirement("req")

        self.assertEqual(len(captured), 2)
        sids = [cmd[cmd.index("--session-id") + 1] for cmd in captured]
        self.assertNotEqual(sids[0], sids[1])
        module_sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{root}:c/m"))
        for sid in sids:
            self.assertNotEqual(sid, module_sid)
            self.assertEqual(uuid.UUID(sid).version, 4)

    def test_run_non_score_retry_gets_attempt_scoped_session_id(self):
        """MAKER retry uses an attempt-scoped id, replaying clean of the
        failed attempt while still distinct from the module session."""
        root = self._register_pending("req")
        captured = []
        fail = [1]

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "MAKER_STEP0",
                                           "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "MAKER_STEP0",
                                           "next_action": "CHECKER"}),
                        stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                captured.append(cmd)
                if fail[0] > 0:
                    fail[0] -= 1
                    return types.SimpleNamespace(stdout="", stderr="boom",
                                                 returncode=1)
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write("ok")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run):
            scheduler.run_requirement("req")

        self.assertEqual(len(captured), 2)
        sids = [cmd[cmd.index("--session-id") + 1] for cmd in captured]
        self.assertEqual(sids[0], str(uuid.uuid5(uuid.NAMESPACE_URL,
                                                 f"{root}:c/m")))
        self.assertEqual(sids[1], str(uuid.uuid5(uuid.NAMESPACE_URL,
                                                 f"{root}:c/m:retry1")))

    def test_run_retries_qodercli_failure_once(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"],
                              qodercli_failures=1)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "idle")
        self.assertEqual(result["steps"], 1)
        self.assertFalse(scheduler.is_locked(root))

    def test_run_retries_commit_error_once(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"],
                              commit_failures=1)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "idle")
        self.assertEqual(result["steps"], 1)

    def test_run_qodercli_failure_after_retry(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"],
                              qodercli_failures=2)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "qodercli_failed")
        self.assertEqual(result["steps"], 0)

    def test_run_commit_error_after_retry(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"],
                              commit_failures=2)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "commit_error")
        self.assertEqual(result["steps"], 0)

    def test_run_qodercli_timeout_retries_then_fails(self):
        """A hung LLM call (TimeoutExpired) is killed and treated like an
        exit-code failure: one retry, then a clean stop with the lock
        released — never a crashed run or a leaked lock."""
        root = self._register_pending("req")
        calls = {"n": 0}

        def fake_run(cmd, **kwargs):
            if any("qodercli" in part for part in cmd):
                calls["n"] += 1
                raise scheduler.subprocess.TimeoutExpired(cmd, 1)
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE", "module": "c/m"}),
                        stderr="", returncode=0)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run):
            result = scheduler.run_requirement("req")

        self.assertEqual(calls["n"], 2)  # initial + one retry
        self.assertEqual(result["end"], "qodercli_failed")
        self.assertFalse(scheduler.is_locked(root))

    def test_run_commit_timeout_retries_then_commit_error(self):
        root = self._register_pending("req")
        calls = {"n": 0}

        def fake_run(cmd, **kwargs):
            if any("qodercli" in part for part in cmd):
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write("ok")
                return types.SimpleNamespace(stdout="", stderr="",
                                             returncode=0)
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE", "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    calls["n"] += 1
                    raise scheduler.subprocess.TimeoutExpired(cmd, 1)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run):
            result = scheduler.run_requirement("req")

        self.assertEqual(calls["n"], 2)
        self.assertEqual(result["end"], "commit_error")
        self.assertFalse(scheduler.is_locked(root))

    def test_run_repairs_format_error_in_place(self):
        from parser import parse
        root = self._register_pending("req")
        result_path = os.path.join(root, ".loop", "result.md")
        archive = os.path.join(root, ".loop", "result-SCORE.md")
        broken = '{"cross_consistency": "PASS"}'
        fixed = '{"score": 95, "cross_consistency": "PASS"}'
        next_actions = ["SCORE", "SCORE"]
        sids = []
        payloads = []
        submitted = []
        repaired = {"sids": [], "details": []}

        def fake_run(cmd, **kwargs):
            if any("qodercli" in part for part in cmd):
                sids.append(cmd[cmd.index("--session-id") + 1])
                payloads.append(json.loads(cmd[-1]))
                with open(result_path, "w") as f:
                    f.write(broken)
                return types.SimpleNamespace(stdout="", stderr="", returncode=0)
            sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
            if sub == "next":
                action = next_actions.pop(0) if next_actions else "IDLE"
                return types.SimpleNamespace(
                    stdout=json.dumps({"action": action, "module": "c/m"}),
                    stderr="", returncode=0)
            with open(result_path) as f:
                text = f.read()
            submitted.append(text)
            try:
                parse(text, "SCORE")
            except ValueError as e:
                return types.SimpleNamespace(stdout=json.dumps({"error": str(e)}),
                                             stderr="", returncode=0)
            with open(result_path, "w") as f:
                f.write("")
            return types.SimpleNamespace(
                stdout=json.dumps({"action": "SCORE", "next_action": "MAKER_STEP0"}),
                stderr="", returncode=0)

        def fake_repair(root_, sid, detail, action=None):
            repaired["sids"].append(sid)
            repaired["details"].append(detail)
            with open(result_path) as f:
                self.assertEqual(f.read(), broken)
            with open(result_path, "w") as f:
                f.write(fixed)
            return True

        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(scheduler, "_repair_result", side_effect=fake_repair), \
                mock.patch.object(agent_cli, "_qodercli_model", return_value=""):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "idle")
        self.assertEqual(result["steps"], 2)
        self.assertEqual(repaired["sids"], sids)
        self.assertIn("Output format error: missing field(s): score", repaired["details"][0])
        self.assertEqual(submitted, [broken, fixed, broken, fixed])
        self.assertEqual(payloads[1]["directives"]["context"]["previous_result"], fixed)
        with open(archive) as f:
            self.assertEqual(f.read(), fixed)
        with open(result_path) as f:
            self.assertEqual(f.read(), "")

    def test_run_format_repair_exhausted_falls_back_to_retry(self):
        """Repair budget exhausted (2 per attempt) → full step replay with a
        fresh session id, then commit_error when the second attempt also fails."""
        from parser import parse
        root = self._register_pending("req")
        sids = []
        repair_calls = {"n": 0}

        def fake_run(cmd, **kwargs):
            if any("qodercli" in part for part in cmd):
                sids.append(cmd[cmd.index("--session-id") + 1])
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write('{"cross_consistency": "PASS"}')
                return types.SimpleNamespace(stdout="", stderr="",
                                             returncode=0)
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE", "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    with open(os.path.join(root, ".loop", "result.md")) as f:
                        text = f.read()
                    try:
                        parse(text, "SCORE")
                    except ValueError as e:
                        return types.SimpleNamespace(
                            stdout=json.dumps({"error": str(e)}),
                            stderr="", returncode=0)
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE",
                                           "next_action": "MAKER_STEP0"}),
                        stderr="", returncode=0)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        def fake_repair(root_, sid, detail, action=None):
            repair_calls["n"] += 1
            with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                f.write('{"cross_consistency": "PASS"}')  # still broken
            return True

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=fake_run), \
             mock.patch.object(scheduler, "_repair_result",
                               side_effect=fake_repair):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "commit_error")
        self.assertEqual(len(sids), 2)  # initial + replayed attempt
        self.assertNotEqual(sids[0], sids[1])
        self.assertEqual(repair_calls["n"], 4)  # 2 per attempt

    def test_run_semantic_commit_error_skips_repair(self):
        """Errors without the 'Output format error: ' prefix are semantic —
        they go straight to the existing retry path."""
        from parser import parse
        root = self._register_pending("req")
        calls = {"repair": 0}

        def fake_run(cmd, **kwargs):
            if any("qodercli" in part for part in cmd):
                with open(os.path.join(root, ".loop", "result.md"), "w") as f:
                    f.write("not json, not legacy text")
                return types.SimpleNamespace(stdout="", stderr="",
                                             returncode=0)
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd if "__main__.py" in p)) + 1]
                if sub == "next":
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE", "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    with open(os.path.join(root, ".loop", "result.md")) as f:
                        text = f.read()
                    parsed = parse(text, "SCORE")
                    if not parsed or parsed.get("score") is None:
                        # machine-level semantic error, no format prefix
                        return types.SimpleNamespace(
                            stdout=json.dumps(
                                {"error": "SCORE field missing from result"}),
                            stderr="", returncode=0)
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": "SCORE",
                                           "next_action": "MAKER_STEP0"}),
                        stderr="", returncode=0)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        def fake_repair(root_, sid, detail, action=None):
            calls["repair"] += 1
            return True

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=fake_run), \
             mock.patch.object(scheduler, "_repair_result",
                               side_effect=fake_repair):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "commit_error")
        self.assertEqual(calls["repair"], 0)

    def test_run_records_history(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            scheduler.run_requirement("req")

        runs = scheduler.load_runs()["runs"]
        self.assertEqual(len(runs), 1)
        r = runs[0]
        self.assertEqual(r["requirement"], "req")
        self.assertEqual(r["end"], "idle")
        self.assertEqual(r["steps"], 2)
        self.assertGreaterEqual(r["duration_seconds"], 0)
        self.assertIn("started_at", r)
        self.assertIn("finished_at", r)

    def test_run_history_appends(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            scheduler.run_requirement("req")
            scheduler.run_requirement("req")
        self.assertEqual(len(scheduler.load_runs()["runs"]), 2)

    def test_run_locked_requirement_fails(self):
        root = self._register_pending("req")
        fd = _hold_flock(root)
        try:
            result = scheduler.run_requirement("req")
            self.assertIn("error", result)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_run_setup_failure_releases_lock(self):
        """An exception before the run loop (e.g. notify) must not leak the
        flock: the run process would otherwise block the requirement until
        it exits, and the next dispatch would see a phantom running lock."""
        root = self._register_pending("req")
        scheduler.notify_text.side_effect = RuntimeError("notify boom")
        try:
            with self.assertRaises(RuntimeError):
                scheduler.run_requirement("req")
        finally:
            scheduler.notify_text.side_effect = None
        self.assertFalse(scheduler.is_locked(root))


class TestDispatch(SchedulerBase):
    def _pending_entry(self, name, trigger, approved=True, status="READY"):
        return {
            "requirement": name,
            "root": os.path.join(self.tmp.name, name),
            "trigger": trigger,
            "modules": [{"key": "c/m", "status": status}],
            "detected_at": "t",
            "approved": approved,
        }

    def _persist(self, entry):
        scheduler._save_pending({"pending": [entry]})

    def test_dispatch_counts_attempts(self):
        entry = self._pending_entry("req-a", "READY_PENDING")
        self._persist(entry)
        with mock.patch.object(scheduler.subprocess, "Popen",
                               return_value=types.SimpleNamespace(pid=1)):
            forked = scheduler.dispatch([entry], max_concurrency=2)

        self.assertEqual(forked, ["req-a"])
        stored = scheduler._find_entry(scheduler.load_pending(), "req-a")
        self.assertEqual(stored["attempts"], 1)
        self.assertIn("last_attempt_at", stored)

    def test_dispatch_suspends_after_unclean_runs(self):
        entry = self._pending_entry("req-a", "READY_PENDING")
        entry["attempts"] = scheduler.MAX_AUTO_RETRIES
        self._persist(entry)
        with mock.patch.object(scheduler.subprocess, "Popen",
                               return_value=types.SimpleNamespace(pid=1)) as p:
            forked = scheduler.dispatch([entry], max_concurrency=2)

        self.assertEqual(forked, [])
        self.assertEqual(p.call_count, 0)
        stored = scheduler._find_entry(scheduler.load_pending(), "req-a")
        self.assertFalse(stored["approved"])
        self.assertTrue(stored["suspended"])
        scheduler.notify_text.assert_called()

    def test_approve_resets_attempts_and_suspension(self):
        entry = self._pending_entry("req-a", "READY_PENDING", approved=False)
        entry.update(attempts=scheduler.MAX_AUTO_RETRIES, suspended=True,
                     last_attempt_at="t")
        self._persist(entry)

        self.assertEqual(scheduler.approve("req-a"), 1)

        stored = scheduler._find_entry(scheduler.load_pending(), "req-a")
        self.assertTrue(stored["approved"])
        self.assertEqual(stored["attempts"], 0)
        self.assertNotIn("suspended", stored)

    def test_dispatch_respects_concurrency(self):
        entries = [self._pending_entry("req-a", "READY_PENDING"),
                   self._pending_entry("req-b", "READY_PENDING")]
        with mock.patch.object(scheduler.subprocess, "Popen",
                               return_value=types.SimpleNamespace(pid=1)) as p:
            forked = scheduler.dispatch(entries, max_concurrency=1)

        self.assertEqual(forked, ["req-a"])
        self.assertEqual(p.call_count, 1)
        cmd = p.call_args[0][0]
        self.assertEqual(cmd[-2:], ["run", "req-a"])

    def test_dispatch_pins_module_when_stamped(self):
        """entry['module'] (stamped after gray-list adjudication) narrows the
        forked run to that module, so the answered spec finishes instead of
        drifting into other specs' flows."""
        entry = dict(self._pending_entry("req-a", "READY_PENDING"),
                     module="c/m")
        with mock.patch.object(scheduler.subprocess, "Popen",
                               return_value=types.SimpleNamespace(pid=1)) as p:
            scheduler.dispatch([entry], max_concurrency=2)

        self.assertEqual(p.call_args[0][0][-4:],
                         ["run", "req-a", "--module", "c/m"])

    def test_dispatch_forks_all_up_to_limit(self):
        entries = [self._pending_entry("req-a", "READY_PENDING"),
                   self._pending_entry("req-b", "READY_PENDING")]
        with mock.patch.object(scheduler.subprocess, "Popen",
                               return_value=types.SimpleNamespace(pid=2)):
            forked = scheduler.dispatch(entries, max_concurrency=2)

        self.assertEqual(sorted(forked), ["req-a", "req-b"])

    def test_dispatch_skips_unapproved_and_report_only(self):
        entries = [
            self._pending_entry("req-a", "READY_PENDING", approved=False),
            self._pending_entry("req-b", "NEEDS_REFINEMENT",
                                status="NEEDS_REFINEMENT"),
        ]
        with mock.patch.object(scheduler.subprocess, "Popen",
                               return_value=types.SimpleNamespace(pid=3)):
            forked = scheduler.dispatch(entries, max_concurrency=2)

        self.assertEqual(forked, [])

    def test_dispatch_skips_locked(self):
        root = os.path.join(self.tmp.name, "req-a")
        fd = _hold_flock(root)
        try:
            entries = [self._pending_entry("req-a", "READY_PENDING")]
            with mock.patch.object(scheduler.subprocess, "Popen",
                                   return_value=types.SimpleNamespace(pid=4)):
                forked = scheduler.dispatch(entries, max_concurrency=2)

            self.assertEqual(forked, [])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_dispatch_skips_pending_gray_drafts(self):
        """Approved entry with pending gray-list drafts is skipped by dispatch
        instead of auto-forking every poll cycle."""
        root = os.path.join(self.tmp.name, "req-a")
        os.makedirs(os.path.join(root, ".loop"), exist_ok=True)
        _make_state(root, {"c/m": _module("c", "m", "READY")},
                     drafts=[{"id": 1, "module": "c/m", "status": "pending"}])
        entries = [self._pending_entry("req-a", "GRAY_LIST")]
        with mock.patch.object(scheduler.subprocess, "Popen",
                               return_value=types.SimpleNamespace(pid=4)):
            forked = scheduler.dispatch(entries, max_concurrency=2)

        self.assertEqual(forked, [])


class TestConfig(SchedulerBase):
    def test_default_config(self):
        cfg = scheduler.load_config()
        self.assertEqual(cfg["max_concurrency"], 2)
        self.assertNotIn("interval_minutes", cfg)

    def test_set_max_concurrency_round_trip(self):
        scheduler.set_max_concurrency(3)
        self.assertEqual(scheduler.load_config()["max_concurrency"], 3)
        with self.assertRaises(ValueError):
            scheduler.set_max_concurrency(0)


class TestNotify(SchedulerBase):
    def test_notify_pending_advice_per_trigger(self):
        with mock.patch.object(scheduler, "notify_pending",
                               self._notify_pending_orig), \
             mock.patch.object(scheduler, "notify_text") as nt:
            scheduler.notify_pending([
                {"requirement": "req-a", "trigger": "SPEC_CHANGED",
                 "modules": [{"key": "c/m", "status": "PARTIAL"}]},
                {"requirement": "req-b", "trigger": "NEEDS_REFINEMENT",
                 "modules": [{"key": "c/m", "status": "NEEDS_REFINEMENT"}]},
            ])
        text = nt.call_args.args[0]
        self.assertTrue(text.startswith("**[调度] 检测到待处理项：**"))
        self.assertIn("**req-a**（Spec变更）：c/m", text)
        self.assertIn("**req-b**（待完善）：c/m", text)
        self.assertIn("回复「批准执行 req-a」即可开始执行", text)
        self.assertIn("请回复「完善spec」进一步完善 spec", text)
        self.assertNotIn("终端执行", text)
        self.assertNotIn("微信回复", text)

    def test_notify_pending_gray_list_guides_adjudication(self):
        with mock.patch.object(scheduler, "notify_pending",
                               self._notify_pending_orig), \
             mock.patch.object(scheduler, "notify_text") as nt:
            scheduler.notify_pending([
                {"requirement": "req-a", "trigger": "GRAY_LIST",
                 "modules": [{"key": "c/m", "status": "READY"}]},
            ])
        text = nt.call_args.args[0]
        self.assertIn("灰名单问题待裁决", text)
        self.assertIn("「查看灰名单」", text)
        self.assertNotIn("批准执行", text)
        self.assertNotIn("即可开始执行", text)

    def test_notify_pending_gray_list_includes_evidence(self):
        root = os.path.join(self.tmp.name, "req-gray")
        os.makedirs(os.path.join(root, ".loop"), exist_ok=True)
        state = {
            "version": 1, "root_dir": root,
            "modules": {"c/m": _module("c", "m", "READY")},
            "gray_drafts": [
                {"id": 1, "module": "c/m", "type_label": "字段类型",
                 "summary": "spec 定义字段类型为 Decimal，代码实现为 String",
                 "status": "pending"},
                {"id": 2, "module": "c/m", "type_label": "方法签名",
                 "summary": "spec 要求参数为 (Long, String)，代码实现为 (String, Long)",
                 "status": "pending"},
            ],
        }
        with open(os.path.join(root, ".loop", "state.json"), "w") as f:
            json.dump(state, f)
        with mock.patch.object(scheduler, "notify_pending",
                               self._notify_pending_orig), \
             mock.patch.object(scheduler, "notify_text") as nt:
            scheduler.notify_pending([
                {"requirement": "req-gray", "trigger": "GRAY_LIST",
                 "root": root,
                 "modules": [{"key": "c/m", "status": "READY"}]},
            ])
        text = nt.call_args.args[0]
        self.assertIn("灰名单待裁决", text)
        self.assertIn("字段类型", text)
        self.assertIn("Decimal，代码实现为 String", text)
        self.assertIn("方法签名", text)
        self.assertIn("(Long, String)，代码实现为 (String, Long)", text)
        self.assertIn("回复「接受/拒绝 <编号>」", text)
        self.assertNotIn("「查看灰名单」", text)

    def test_notify_text_skips_without_config(self):
        scheduler.notify_text = self._notify_text_orig
        with mock.patch.object(scheduler, "DATA_DIR", self.tmp.name):
            self.assertFalse(scheduler.notify_text("hello"))

    def test_notify_text_skips_without_recipient(self):
        scheduler.notify_text = self._notify_text_orig
        with mock.patch.object(scheduler, "DATA_DIR", self.tmp.name):
            self.assertFalse(scheduler.notify_text("hello"))

    def test_notify_text_skips_legacy_wecom_record(self):
        """Records written before platform support have no platform field;
        the WeCom callback transport is gone, so they are not deliverable."""
        scheduler.notify_text = self._notify_text_orig
        with open(os.path.join(self.tmp.name, "last_user.json"), "w") as f:
            json.dump({"user": "LiChuan"}, f)
        with mock.patch.object(scheduler, "DATA_DIR", self.tmp.name), \
             mock.patch("feishu_server.feishu_api.send_text") as mock_send:
            self.assertFalse(scheduler.notify_text("hello"))
        mock_send.assert_not_called()

    def test_notify_text_explicit_user_overrides_last_user(self):
        scheduler.notify_text = self._notify_text_orig
        feishu = os.path.join(self.tmp.name, "feishu.json")
        with open(feishu, "w") as f:
            json.dump({"app_id": "cli_a", "app_secret": "s"}, f)
        with open(os.path.join(self.tmp.name, "last_user.json"), "w") as f:
            json.dump({"user": "SomeoneElse", "platform": "feishu"}, f)
        with mock.patch.object(scheduler, "DATA_DIR", self.tmp.name), \
             mock.patch("feishu_server.feishu_api.send_text",
                        return_value=True) as mock_send:
            self.assertTrue(scheduler.notify_text("hello", user_id="LiChuan"))
        self.assertEqual(mock_send.call_args[0][0], "LiChuan")

    def test_notify_text_routes_to_feishu_by_platform(self):
        scheduler.notify_text = self._notify_text_orig
        feishu = os.path.join(self.tmp.name, "feishu.json")
        with open(feishu, "w") as f:
            json.dump({"app_id": "cli_a", "app_secret": "s"}, f)
        with open(os.path.join(self.tmp.name, "last_user.json"), "w") as f:
            json.dump({"user": "ou_abc", "platform": "feishu"}, f)
        with mock.patch.object(scheduler, "DATA_DIR", self.tmp.name), \
             mock.patch("feishu_server.feishu_api.send_text",
                        return_value=True) as mock_send:
            self.assertTrue(scheduler.notify_text("hello"))
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], "ou_abc")

    def test_notify_text_feishu_without_config_fails(self):
        scheduler.notify_text = self._notify_text_orig
        with open(os.path.join(self.tmp.name, "last_user.json"), "w") as f:
            json.dump({"user": "ou_abc", "platform": "feishu"}, f)
        with mock.patch.object(scheduler, "DATA_DIR", self.tmp.name), \
             mock.patch("feishu_server.feishu_api.send_text") as mock_send:
            self.assertFalse(scheduler.notify_text("hello"))
        mock_send.assert_not_called()

    def test_format_gray_draft_extracts_location_flattens_markdown(self):
        text = scheduler._format_gray_draft({
            "id": 4,
            "summary": "StockStrategyMaterialServiceImpl.java:373-392 "
                       "appends '[点击下载](errorExcelUrl)' to the message; "
                       "never emits '[点击查看](detailPageUrl)'",
        })
        self.assertIn("**草稿 4 [其他]**", text)
        self.assertIn("位置：StockStrategyMaterialServiceImpl.java:373-392",
                      text)
        self.assertIn("点击下载(errorExcelUrl)", text)
        self.assertNotIn("](", text)

    def test_format_gray_draft_uses_embedded_type_and_truncates(self):
        text = scheduler._format_gray_draft({
            "id": 9,
            "summary": "[类型不一致] " + "长描述" * 300,
        })
        self.assertIn("**草稿 9 [类型不一致]**", text)
        self.assertIn("…", text)
        self.assertNotIn("] 长描述", text)  # embedded [type] prefix stripped
        self.assertLess(len(text), 200)
        full = scheduler._format_gray_draft(
            {"id": 9, "summary": "[类型不一致] " + "长描述" * 300},
            summary_max=None)
        self.assertNotIn("…", full)
        self.assertGreater(len(full), 900)

    def test_pending_gray_evidence_caps_list_and_counts_rest(self):
        root = os.path.join(self.tmp.name, "req-cap")
        os.makedirs(os.path.join(root, ".loop"), exist_ok=True)
        drafts = [
            {"id": i, "type_label": "测试覆盖",
             "summary": f"Foo.java:{i} 描述 {i}", "status": "pending"}
            for i in range(1, scheduler._GRAY_EVIDENCE_MAX + 3)
        ]
        state = {"version": 1, "root_dir": root,
                 "modules": {}, "gray_drafts": drafts}
        with open(os.path.join(root, ".loop", "state.json"), "w") as f:
            json.dump(state, f)
        lines = scheduler._pending_gray_evidence(root)
        self.assertEqual(len(lines), scheduler._GRAY_EVIDENCE_MAX + 1)
        self.assertTrue(any("另有 2 条" in ln for ln in lines))

    def test_run_sends_start_and_finish(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake), \
             mock.patch.object(scheduler, "notify_text") as mock_notify:
            scheduler.run_requirement("req")
        messages = [c.args[0] for c in mock_notify.call_args_list]
        self.assertTrue(any(
            m.startswith("[调度] 开始执行") and "**req**" in m
            for m in messages))
        self.assertTrue(any("执行完成（成功）" in m for m in messages))
        self.assertTrue(any('<font color="info">执行完成（成功）</font>' in m
                            for m in messages))

    def test_end_message_gray_list_guides_adjudication(self):
        msg = scheduler._end_message(
            "req", "gray_list", 5, 11, None,
            os.path.join(self.tmp.name, "req"))
        self.assertIn("执行暂停", msg)
        self.assertIn("灰名单", msg)
        self.assertIn("查看灰名单", msg)
        self.assertIn('<font color="comment">执行暂停</font>', msg)
        self.assertNotIn("批准执行 req", msg)
        self.assertNotIn("gray_list", msg)

    def test_score_gap_text_splits_dims_into_lines(self):
        """One wall joined by ；is unreadable — and ；is also the separator
        inside each dimension's own prose, so boundaries collide."""
        out = scheduler._score_gap_text(_refined())
        self.assertIn("\n", out)
        self.assertIn("  - 场景覆盖：", out)
        self.assertIn("  - 字段定义：", out)
        self.assertIn("  - API 契约：", out)
        self.assertNotIn("异常场景", out)  # pure 达标 dimension dropped
        self.assertNotIn("未决标记", out)  # int count, not prose
        self.assertTrue(out.startswith("SCORE 评分不足（82/100）"))

    def test_score_gap_text_shows_dual_samples_and_issue_counts(self):
        m = _refined(score=85, cross="FAIL", detail="A 与 B 矛盾")
        m["score_validation"] = {"validated": True, "dropped": 0,
                                 "hard_floor": False, "samples": 2,
                                 "sample_scores": [100, 85]}
        m["score_gap_items"] = [{"dimension": "api_contract", "line": 44,
                                 "claim": "缺失败响应"}]
        m["cross_contradictions"] = [{"detail": "A 与 B 矛盾"},
                                     {"detail": "C 与 D 矛盾"}]
        out = scheduler._score_gap_text(m)
        self.assertTrue(out.startswith("SCORE 评分不足（85/100）"))
        self.assertIn(
            "本次双采样：100 / 85；合并缺口 1 条、跨章节矛盾 2 条", out)

    def test_score_gap_text_old_module_without_counts_keeps_previous_shape(self):
        out = scheduler._score_gap_text(_refined())
        self.assertNotIn("本次双采样", out)
        self.assertNotIn("合并缺口", out)

    def test_score_gap_text_drops_pass_claim_sentences(self):
        out = scheduler._score_gap_text(_refined())
        self.assertNotIn("整体达标", out)
        self.assertNotIn("36 个 Scenario", out)
        self.assertIn("spec.md:248", out)
        self.assertIn("companySalePriceQry", out)

    def test_score_gap_text_keeps_negative_claim(self):
        """未达标/不达标 both contain 达标 — the pass filter must not eat them."""
        m = _refined(dims={"scenario_coverage":
                           "spec.md:12 覆盖率未达标；spec.md:20 异常场景不达标"})
        out = scheduler._score_gap_text(m)
        self.assertIn("未达标", out)
        self.assertIn("不达标", out)

    def test_score_gap_text_caps_dims_and_length(self):
        dims = {f"d{i}": "缺" + "口" * 300 for i in range(5)}
        out = scheduler._score_gap_text(_refined(dims=dims))
        self.assertEqual(out.count("  - "), 3)
        self.assertIn("另有 2 个维度未达标", out)
        for line in out.splitlines():
            if line.startswith("  - "):
                body = line.split("：", 1)[1]
                self.assertLessEqual(len(body), 101)
                self.assertTrue(body.endswith("…"))

    def test_score_gap_text_full_tier_keeps_everything(self):
        """查看评分 passes dim_max=None: no cap, and no TypeError on len>None."""
        dims = {f"d{i}": "缺口" + "x" * 300 for i in range(5)}
        out = scheduler._score_gap_text(_refined(dims=dims),
                                        dim_max=None, dim_text_max=None)
        self.assertEqual(out.count("  - "), 5)
        self.assertNotIn("另有", out)
        self.assertNotIn("…", out)

    def test_score_gap_text_shows_cross_fail_detail(self):
        m = _refined(detail="spec.md:342 的分支判定依赖 callbackType，"
                            "但 :338 请求体表未定义该字段")
        out = scheduler._score_gap_text(m)
        self.assertIn("跨模块一致性 FAIL（封顶 85）：spec.md:342", out)

    def test_score_gap_text_cross_fail_without_detail(self):
        """Today's live state: FAIL with no detail field recorded at all."""
        out = scheduler._score_gap_text(_refined())
        self.assertIn("跨模块一致性 FAIL（封顶 85）", out)
        self.assertNotIn("封顶 85）：", out)

    def test_end_message_refined_fits_one_wecom_segment(self):
        """Headline regression: the live payload renders a 1984-byte message,
        which WeCom splits into 2 segments mid-sentence."""
        from wecom_server.wecom_api import split_segments
        root = self.register(_REAL_REQ,
                             os.path.join(self.tmp.name, "stockup"))
        _make_state(root, {_REAL_KEY: _refined(
            change_id=_REAL_REQ, name="ai-recommendation-engine", score=84,
            detail="spec.md:342 的分支判定依赖 callbackType，"
                   "但 :338 请求体表未定义该字段")})
        msg = scheduler._end_message(
            _REAL_REQ, "no_advance", 13, 70, None, root)
        self.assertLess(len(msg.encode()), 1800)
        self.assertEqual(len(split_segments(msg)), 1)
        self.assertIn("ai-recommendation-engine", msg)

    def test_no_advance_reason_multi_refined_collapses(self):
        """Two modules needing spec work must not double the payload."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {
            "c/alpha": _refined(name="alpha", score=82),
            "c/beta": _refined(name="beta", score=78, cross="PASS"),
        })
        reason = scheduler._no_advance_reason(root)
        self.assertIn("需要完善 spec（2 个模块）", reason)
        self.assertIn("c/alpha 82/100", reason)
        self.assertIn("c/beta 78/100", reason)
        self.assertIn("查看评分", reason)
        self.assertIn("spec.md:248", reason)  # first gap survives the 60-char cut
        self.assertNotIn("BusinessException", reason)  # beyond the cut
        self.assertNotIn("companySalePriceQry", reason)  # a later dim, not shown
        self.assertEqual(reason.count("\n"), 3)

    def test_end_message_no_advance_reports_reason(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "NEEDS_REFINEMENT")})
        msg = scheduler._end_message(
            "req", "no_advance", 2, 5, None, root)
        self.assertIn("SCORE 评分不足", msg)
        self.assertIn("完善 spec", msg)
        self.assertNotIn("no_advance", msg)

    def test_end_message_no_advance_includes_score_gaps(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        m = _module("c", "m", "NEEDS_REFINEMENT")
        m["last_score"] = 88
        m["score_cross"] = "PASS"
        m["score_dimensions"] = {
            "scenario_coverage": "只 3 个场景，缺支付失败场景",
            "api_contract": "ok",
            "ambiguity_markers": 2,
        }
        _make_state(root, {"c/m": m})
        msg = scheduler._end_message(
            "req", "no_advance", 2, 5, None, root)
        self.assertIn("88/100", msg)
        self.assertIn("场景覆盖", msg)
        self.assertIn("缺支付失败场景", msg)
        self.assertNotIn("api_contract", msg)

    def test_end_message_no_advance_scoped_to_pinned_module(self):
        """--module 钉选时，暂停原因只看被钉的模块，不搭别的模块的车。"""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        pinned = _module("c", "carton", "NEEDS_REFINEMENT")
        pinned["last_score"] = 85
        other = _module("c", "evm-exempt-weighing", "NEEDS_REFINEMENT")
        other["last_score"] = 82
        _make_state(root, {"c/carton": pinned,
                           "c/evm-exempt-weighing": other})
        msg = scheduler._end_message(
            "req", "no_advance", 1, 3, None, root, "c/carton")
        self.assertIn("c/carton", msg)
        self.assertIn("85/100", msg)
        self.assertNotIn("evm-exempt-weighing", msg)
        self.assertNotIn("82", msg)

    def test_no_advance_reason_accepts_bare_module_name(self):
        reason = self._reason_with_two_modules(module="carton")
        self.assertIn("c/carton", reason)
        self.assertNotIn("evm-exempt-weighing", reason)

    def test_no_advance_reason_unknown_pin_falls_back_to_full_scan(self):
        """钉住的 key 匹配不到时不能退化成空集——空集会被读成「所有模块已同步」。"""
        reason = self._reason_with_two_modules(module="c/not-there")
        self.assertIn("evm-exempt-weighing", reason)
        self.assertNotIn("所有模块已同步", reason)

    def _reason_with_two_modules(self, module):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        pinned = _module("c", "carton", "NEEDS_REFINEMENT")
        pinned["last_score"] = 85
        other = _module("c", "evm-exempt-weighing", "NEEDS_REFINEMENT")
        other["last_score"] = 82
        _make_state(root, {"c/carton": pinned,
                           "c/evm-exempt-weighing": other})
        return scheduler._no_advance_reason(root, module)

    def test_blocked_module_lines_full_shape(self):
        out = scheduler._blocked_module_lines("c/m", _blocked())
        self.assertIn("c/m", out)
        self.assertIn("code review 仍有 1 critical", out)
        self.assertIn("[critical]", out)
        self.assertIn("导出文件名", out)
        self.assertIn("完善spec", out)

    def test_gate_block_offers_the_gate_rerun(self):
        # every agent step passed; sending the user to rewrite the spec for
        # a missing mvn or a flaky test points at the wrong lever
        m = dict(_blocked(), block_kind="gate_timeout")
        out = scheduler._blocked_module_lines("c/m", m)
        self.assertIn("重跑门禁", out.splitlines()[-1])
        quality = dict(_blocked(), block_kind="checker_exhausted")
        self.assertNotIn("重跑门禁",
                         scheduler._blocked_module_lines("c/m", quality))

    def test_blocked_module_lines_caps_issues_and_length(self):
        m = _module("c", "m", "BLOCKED")
        m["block_reason"] = "hard errors persist after 3 MAKER_FIX attempts"
        m["hard_errors"] = [{"severity": "HARD_ERROR", "description": "x" * 300}
                            for _ in range(5)]
        out = scheduler._blocked_module_lines("c/m", m)
        bullets = [ln for ln in out.splitlines() if ln.strip().startswith("- [")]
        self.assertEqual(len(bullets), 3)
        self.assertIn("另有 2 条", out)
        for ln in bullets:
            body = ln.split("] ", 1)[1]
            self.assertLessEqual(len(body), 161)
            self.assertTrue(body.endswith("…"))

    def test_blocked_module_lines_missing_reason_fallback(self):
        """Modules blocked before block_reason existed must not raise."""
        out = scheduler._blocked_module_lines(
            "c/m", _module("c", "m", "BLOCKED"))
        self.assertIn("未记录原因", out)
        self.assertIn("c/m", out)
        self.assertIn("完善spec", out)

    def test_no_advance_reason_blocked_outranks_needs_refinement(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        refined = _module("c", "ai-recommendation-engine", "NEEDS_REFINEMENT")
        refined["last_score"] = 82
        _make_state(root, {"c/sku-management": _blocked(name="sku-management"),
                           "c/ai-recommendation-engine": refined})
        reason = scheduler._no_advance_reason(root)
        self.assertTrue(reason.startswith("存在阻塞模块"))
        self.assertIn("c/sku-management", reason)
        self.assertIn("code review 仍有 1 critical", reason)
        self.assertIn("导出文件名", reason)
        self.assertIn("另有 1 个模块待完善 spec", reason)
        self.assertNotIn("ai-recommendation-engine", reason)
        self.assertNotIn("SCORE 评分不足", reason)

    def test_no_advance_reason_blocked_scoped_to_pin(self):
        """A --module pin must not surface another module's block detail."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        refined = _module("c", "carton", "NEEDS_REFINEMENT")
        refined["last_score"] = 85
        _make_state(root, {
            "c/sku-management": _blocked(name="sku-management",
                                         reason="code review 未清零"),
            "c/carton": refined})
        pinned = scheduler._no_advance_reason(root, "carton")
        self.assertNotIn("sku-management", pinned)
        self.assertNotIn("存在阻塞模块", pinned)
        self.assertIn("85/100", pinned)
        other = scheduler._no_advance_reason(root, "sku-management")
        self.assertIn("存在阻塞模块", other)
        self.assertIn("code review 未清零", other)
        self.assertNotIn("carton", other)

    def test_end_message_blocked_hint_is_spec_not_approve(self):
        """「批准执行」 cannot re-drive BLOCKED (next() only re-scans
        SYNCED/NEEDS_REFINEMENT) — the only lever is a real spec edit."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _blocked(
            reason="final mvn test failed in 1/1 repo(s): .")})
        msg = scheduler._end_message("req", "no_advance", 13, 70, None, root)
        self.assertIn("执行暂停", msg)
        self.assertIn("完善spec", msg)
        self.assertNotIn("批准执行", msg)
        self.assertNotIn("{name}", msg)

    def test_end_message_needs_refinement_hint_interpolates_name(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        m = _module("c", "m", "NEEDS_REFINEMENT")
        m["last_score"] = 88
        _make_state(root, {"c/m": m})
        msg = scheduler._end_message("req", "no_advance", 2, 5, None, root)
        self.assertIn("批准执行 req", msg)
        self.assertNotIn("{name}", msg)

    def test_run_notifies_approved_user(self):
        root = self._register_pending("req")
        pend = scheduler.load_pending()
        pend["pending"][0]["approved_by"] = "LiChuan"
        scheduler._save_pending(pend)
        fake = self._fake_run(next_actions=["SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake), \
             mock.patch.object(scheduler, "notify_text") as mock_notify:
            scheduler.run_requirement("req")
        users = {c.args[1] for c in mock_notify.call_args_list
                 if len(c.args) > 1}
        self.assertIn("LiChuan", users)

    def test_failure_notify_includes_detail(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"],
                              commit_failures=2)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake), \
             mock.patch.object(scheduler, "notify_text") as mock_notify:
            scheduler.run_requirement("req")
        messages = [c.args[0] for c in mock_notify.call_args_list]
        done = [m for m in messages if "执行失败" in m]
        self.assertEqual(len(done), 1)
        self.assertIn("transient", done[0])  # commit error detail
        self.assertIn("重试", done[0])

    def test_idle_notify_keeps_success_wording(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake), \
             mock.patch.object(scheduler, "notify_text") as mock_notify:
            scheduler.run_requirement("req")
        messages = [c.args[0] for c in mock_notify.call_args_list]
        done = [m for m in messages if "执行完成（成功）" in m]
        self.assertEqual(len(done), 1)
        self.assertIn("SYNCED", done[0])


class TestModuleRemove(SchedulerBase):
    def test_remove_archives_spec_and_drops_state(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")},
                    current={"module": "c/m", "action": "SCORE", "attempt": 0})

        result = scheduler.remove_module("req", "m")

        self.assertEqual(result["module"], "c/m")
        self.assertTrue(os.path.exists(result["backup"]))
        state = json.load(open(os.path.join(root, ".loop", "state.json")))
        self.assertNotIn("c/m", state["modules"])
        self.assertIsNone(state["current"]["module"])
        spec = os.path.join(root, "openspec", "changes", "c", "specs",
                            "m", "spec.md")
        self.assertFalse(os.path.exists(spec))

    def test_remove_keeps_other_modules(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m1")
        _make_spec(root, "c", "m2")
        _make_state(root, {"c/m1": _module("c", "m1", "READY"),
                           "c/m2": _module("c", "m2", "PARTIAL")})

        scheduler.remove_module("req", "m1")

        state = json.load(open(os.path.join(root, ".loop", "state.json")))
        self.assertNotIn("c/m1", state["modules"])
        self.assertIn("c/m2", state["modules"])

    def test_remove_rejects_ambiguous_bare_name(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c1", "m")
        _make_spec(root, "c2", "m")
        _make_state(root, {"c1/m": _module("c1", "m", "READY"),
                           "c2/m": _module("c2", "m", "READY")})

        result = scheduler.remove_module("req", "m")

        self.assertIn("error", result)
        self.assertIn("多个模块", result["error"])

    def test_remove_rejects_when_locked(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "READY")})
        fd = _hold_flock(root)
        try:
            result = scheduler.remove_module("req", "m")
            self.assertIn("error", result)
            self.assertIn("执行中", result["error"])
        finally:
            os.close(fd)

    def test_remove_missing_module(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": _module("c", "m", "READY")})

        result = scheduler.remove_module("req", "ghost")

        self.assertIn("error", result)
        self.assertIn("找不到模块", result["error"])


class TestScoreOnly(SchedulerBase):
    """`loop_engine score`: one SCORE step, no approval, no MAKER chain."""

    def test_score_stops_after_one_step(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE", "SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req", only_action="SCORE")

        self.assertEqual(result["end"], "score_done")
        self.assertEqual(result["steps"], 1)
        self.assertFalse(scheduler.is_locked(root))

    def test_score_keeps_existing_approval(self):
        """A score-only run must not consume an approval granted earlier
        for full execution."""
        self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            scheduler.run_requirement("req", only_action="SCORE")

        pending = scheduler.load_pending()["pending"]
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0]["approved"])

    def test_score_refuses_non_scorable_status(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "SYNCED")})

        result = scheduler.run_requirement("req", only_action="SCORE")

        self.assertIn("error", result)
        self.assertFalse(scheduler.is_locked(root))

    def test_score_requires_module_when_ambiguous(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m1")
        _make_spec(root, "c", "m2")
        _make_state(root, {"c/m1": _module("c", "m1", "READY"),
                           "c/m2": _module("c", "m2", "PARTIAL")})

        result = scheduler.run_requirement("req", only_action="SCORE")

        self.assertIn("error", result)
        self.assertIn("请指定", result["error"])

    def test_score_accepts_bare_module_name(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req", module="m",
                                               only_action="SCORE")
        self.assertEqual(result["end"], "score_done")

    def test_score_refuses_to_override_code_progress(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        _make_state(root, {"c/m": _module("c", "m", "PARTIAL")},
                    current={"module": "c/m", "action": "MAKER_STEP1_RED",
                             "attempt": 0})

        result = scheduler.run_requirement("req", only_action="SCORE")

        self.assertIn("error", result)
        self.assertIn("MAKER_STEP1_RED", result["error"])

    def test_score_allowed_after_passing_score_parks_at_maker_step0(self):
        """A passing SCORE leaves the checkpoint at MAKER_STEP0 (the next
        action) though a score-only run wrote no code — it must not be read
        as paused code work, or a spec-refinement loop can never re-score."""
        state = {"modules": {"c/m": _module("c", "m", "READY")},
                 "current": {"module": "c/m", "action": "MAKER_STEP0",
                             "attempt": 0}}

        self.assertEqual(scheduler.resolve_score_module(state, "c/m"),
                         ("c/m", None))

    def test_resolve_score_module_is_pure_and_reports_ambiguity(self):
        state = {"modules": {"c/m1": _module("c", "m1", "READY"),
                             "c/m2": _module("c", "m2", "PARTIAL")},
                 "current": {"module": None, "action": None, "attempt": 0}}
        snapshot = json.dumps(state, sort_keys=True)

        key, err = scheduler.resolve_score_module(state, None)
        self.assertIsNone(key)
        self.assertIn("请指定", err)
        self.assertEqual(json.dumps(state, sort_keys=True), snapshot,
                         "resolve must not mutate state")

        self.assertEqual(scheduler.resolve_score_module(state, "m1"),
                         ("c/m1", None))

    def test_score_reuses_recorded_score_for_identical_bytes(self):
        """Same spec bytes must not hit the LLM twice (that is the only way
        "同一份 spec 两次不同分" becomes impossible)."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        spec_hash = _make_spec(root, "c", "m")
        module = _module("c", "m", "READY", spec_hash=spec_hash)
        module.update({"last_score": 92, "score_cross": "PASS",
                       "last_score_hash": spec_hash})
        _make_state(root, {"c/m": module})

        with mock.patch.object(scheduler.subprocess, "run") as run:
            result = scheduler.run_requirement(
                "req", module="m", only_action="SCORE")

        run.assert_not_called()
        self.assertEqual(result["end"], "score_cached")
        self.assertIn("沿用上次评分 92/100", result["message"])
        self.assertFalse(scheduler.is_locked(root))

    def test_score_force_ignores_cache(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        spec_hash = _make_spec(root, "c", "m")
        module = _module("c", "m", "READY", spec_hash=spec_hash)
        module.update({"last_score": 92, "score_cross": "PASS",
                       "last_score_hash": spec_hash})
        _make_state(root, {"c/m": module})

        fake = self._fake_run(next_actions=["SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement(
                "req", module="m", only_action="SCORE", force=True)

        self.assertEqual(result["end"], "score_done")
        self.assertEqual(result["steps"], 1)

    def test_score_cache_miss_when_spec_edited(self):
        """A registered hash is not proof the bytes still match — compare
        against the file on disk, else an unregistered edit scores stale."""
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_spec(root, "c", "m")
        stale = "0" * 32
        module = _module("c", "m", "READY", spec_hash=stale)
        module.update({"last_score": 92, "score_cross": "PASS",
                       "last_score_hash": stale})
        _make_state(root, {"c/m": module})

        fake = self._fake_run(next_actions=["SCORE"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement(
                "req", module="m", only_action="SCORE")

        self.assertEqual(result["end"], "score_done")

    def test_calibration_line_written_on_sync(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["SCORE"], commit_next="_SYNCED_")
        data_dir = os.path.join(self.tmp.name, "data")
        os.makedirs(data_dir)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake), \
                mock.patch.object(scheduler, "DATA_DIR", data_dir):
            scheduler.run_requirement("req")

        path = os.path.join(data_dir, "score_calibration.jsonl")
        self.assertTrue(os.path.exists(path))
        entry = json.loads(open(path).read().splitlines()[-1])
        self.assertEqual(entry["outcome"], "synced")
        self.assertEqual(entry["module"], "c/m")
        self.assertEqual(entry["requirement"], "req")

    def _calibrate(self, outcome, module_extra):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        _make_state(root, {"c/m": dict(_module("c", "m", "BLOCKED"),
                                       **module_extra)})
        data_dir = os.path.join(self.tmp.name, "data")
        os.makedirs(data_dir)
        with mock.patch.object(scheduler, "DATA_DIR", data_dir):
            scheduler.record_score_calibration("req", root, "c/m", outcome)
        with open(os.path.join(data_dir, "score_calibration.jsonl")) as f:
            return json.loads(f.read().splitlines()[-1])

    def test_blocked_calibration_line_carries_the_block_kind(self):
        """An environment block and an exhausted-retries block both used to
        read 'blocked'; only the latter says anything about the score."""
        entry = self._calibrate("blocked", {"block_kind": "gate_timeout"})
        self.assertEqual(entry["block_kind"], "gate_timeout")

    def test_synced_calibration_line_ignores_a_stale_block_kind(self):
        # block_kind outlives the BLOCKED status it described
        entry = self._calibrate("synced", {"block_kind": "gate_timeout"})
        self.assertIsNone(entry["block_kind"])

    def test_score_stops_when_next_action_is_not_score(self):
        root = self._register_pending("req")
        fake = self._fake_run(next_actions=["CHECKER"])
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req", only_action="SCORE")

        self.assertEqual(result["end"], "unexpected_action")
        self.assertEqual(result["steps"], 0)
        self.assertFalse(scheduler.is_locked(root))


class TestScorePrecheck(SchedulerBase):
    """Deterministic spec consistency precheck gates SCORE before any model."""

    conflict_spec = (
        "### Requirement: 时序\n"
        "采集判定已在扫描跟踪号前完成。\n"
        "采集判定应在扫描跟踪号后执行。\n"
    )

    def _spec_path(self, root):
        return os.path.join(
            root, "openspec", "changes", "c", "specs", "m", "spec.md")

    def _fake_score_run(self, spec_path, commit=None):
        calls = {"agent": 0}

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                idx = next(i for i, part in enumerate(cmd)
                           if "__main__.py" in part)
                sub = cmd[idx + 1]
                if sub == "next":
                    payload = {
                        "action": "SCORE",
                        "module": "c/m",
                        "directives": {"spec_path": spec_path,
                                       "context": {}},
                    }
                    return types.SimpleNamespace(
                        stdout=json.dumps(payload), stderr="", returncode=0)
                if sub == "commit":
                    out = commit or {"action": "SCORE", "next_action": None}
                    return types.SimpleNamespace(
                        stdout=json.dumps(out), stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                calls["agent"] += 1
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)
        return fake_run, calls

    def test_score_only_precheck_blocks_before_agent_and_preserves_state(self):
        root = self._register_pending("req")
        spec_path = self._spec_path(root)
        with open(spec_path, "w") as f:
            f.write(self.conflict_spec)
        fake, calls = self._fake_score_run(spec_path)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement(
                "req", module="c/m", only_action="SCORE")

        self.assertEqual(result["end"], "precheck_failed")
        self.assertEqual(result["steps"], 0)
        self.assertEqual(result["findings"][0]["kind"], "timing_conflict")
        self.assertIn("timing_conflict", result["error"])
        self.assertEqual(calls["agent"], 0)
        state = json.load(open(os.path.join(root, ".loop", "state.json")))
        module = state["modules"]["c/m"]
        self.assertEqual(module["status"], "READY")
        self.assertNotIn("last_score", module)
        self.assertNotIn("score_history", module)
        notice = scheduler.notify_text.call_args[0][0]
        self.assertIn("预检未通过", notice)
        self.assertIn("spec.md:", notice)
        self.assertIn("timing_conflict", notice)
        self.assertFalse(scheduler.is_locked(root))

    def test_skip_precheck_lets_score_run(self):
        root = self._register_pending("req")
        spec_path = self._spec_path(root)
        with open(spec_path, "w") as f:
            f.write(self.conflict_spec)
        fake, calls = self._fake_score_run(spec_path)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement(
                "req", module="c/m", only_action="SCORE", skip_precheck=True)

        self.assertEqual(result["end"], "score_done")
        self.assertEqual(result["steps"], 1)
        self.assertEqual(calls["agent"], 1)

    def test_full_run_precheck_stops_score_step(self):
        root = self._register_pending("req")
        spec_path = self._spec_path(root)
        with open(spec_path, "w") as f:
            f.write(self.conflict_spec)
        fake, calls = self._fake_score_run(spec_path)
        with mock.patch.object(scheduler.subprocess, "run", side_effect=fake):
            result = scheduler.run_requirement("req")

        self.assertEqual(result["end"], "precheck_failed")
        self.assertEqual(result["steps"], 0)
        self.assertEqual(calls["agent"], 0)
        notice = scheduler.notify_text.call_args[0][0]
        self.assertIn("预检未通过", notice)

    def test_cli_score_and_run_accept_skip_precheck(self):
        import cli
        for argv in (["loop_engine", "score", "req", "--skip-precheck"],
                     ["loop_engine", "run", "req", "--skip-precheck"]):
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(scheduler, "run_requirement",
                                      return_value={"end": "done"}) as run, \
                    mock.patch("builtins.print"):
                cli.main()
            self.assertTrue(run.call_args.kwargs.get("skip_precheck"))


class TestRegate(SchedulerBase):
    """「重跑门禁」: a gate block is lifted by re-running the gate alone. The
    soundness rule lives in spec_utils.regate_refusal (tested there against a
    real git repo); here it is stubbed to pin what the scheduler does with it."""

    def setUp(self):
        super().setUp()
        self.root = self.register("req", os.path.join(self.tmp.name, "req"))
        self._refusal = mock.patch.object(
            scheduler, "regate_refusal", return_value=None)
        self.refusal = self._refusal.start()
        self._calibration = mock.patch.object(
            scheduler, "record_score_calibration")
        self.calibration = self._calibration.start()

    def tearDown(self):
        self._calibration.stop()
        self._refusal.stop()
        super().tearDown()

    def _blocked(self, name="m", kind="gate_failed"):
        m = _module("c", name, "BLOCKED")
        m.update(block_kind=kind, block_reason="final mvn test failed",
                 project_roots=["repo"])
        return m

    def _state(self, modules):
        _make_state(self.root, modules)

    def _engine(self, stdout, returncode=0):
        return mock.patch.object(
            scheduler.subprocess, "run",
            return_value=types.SimpleNamespace(
                stdout=stdout, stderr="", returncode=returncode))

    def _resolve(self, module=None):
        return scheduler.resolve_regate_module(
            scheduler._read_state(self.root), module, self.root)

    def test_resolves_the_only_gate_blocked_module(self):
        self._state({"c/m": self._blocked(),
                     "c/q": self._blocked("q", "checker_exhausted"),
                     "c/r": _module("c", "r", "READY")})
        self.assertEqual(self._resolve(), ("c/m", None))
        self.assertEqual(self._resolve("m"), ("c/m", None))

    def test_asks_which_when_several_are_gate_blocked(self):
        self._state({"c/m": self._blocked(), "c/n": self._blocked("n")})
        key, error = self._resolve()
        self.assertIsNone(key)
        self.assertIn("c/m", error)
        self.assertIn("c/n", error)

    def test_says_so_when_nothing_is_gate_blocked(self):
        self._state({"c/q": self._blocked("q", "checker_exhausted")})
        key, error = self._resolve()
        self.assertIsNone(key)
        self.assertIn("没有", error)

    def test_passes_the_refusal_on(self):
        self._state({"c/m": self._blocked()})
        self.refusal.return_value = "阻塞后代码有改动"
        key, error = self._resolve("c/m")
        self.assertIsNone(key)
        self.assertIn("阻塞后代码有改动", error)
        self.assertIn("c/m", error)

    def test_green_gate_syncs_and_reports(self):
        self._state({"c/m": self._blocked()})
        out = json.dumps({"action": "REGATE", "module": "c/m",
                          "status": "SYNCED"})
        with self._engine(out) as spawned:
            result = scheduler.regate_requirement("req")
        self.assertEqual(result["end"], "synced")
        self.assertEqual(scheduler.load_runs()["runs"][-1]["end"],
                         "regate_synced")
        argv = spawned.call_args[0][0]
        self.assertEqual(argv[-4:], ["gate", "--root", self.root, "c/m"])
        self.assertEqual(spawned.call_args[1]["timeout"],
                         scheduler.COMMIT_TIMEOUT_SECONDS)
        self.assertFalse(scheduler.is_locked(self.root))
        self.calibration.assert_called_once_with(
            "req", self.root, "c/m", "synced")
        self.assertIn("SYNCED", scheduler.notify_text.call_args[0][0])

    def test_red_gate_reports_the_new_block(self):
        self._state({"c/m": self._blocked()})
        out = json.dumps({"action": "REGATE", "module": "c/m",
                          "status": "BLOCKED"})
        with self._engine(out):
            result = scheduler.regate_requirement("req", module="m")
        self.assertEqual(result["end"], "blocked")
        self.calibration.assert_not_called()  # the first block already counted
        last = scheduler.notify_text.call_args[0][0]
        self.assertIn("final mvn test failed", last)
        self.assertIn("重跑门禁", last)
        self.assertFalse(scheduler.is_locked(self.root))

    def test_refused_target_never_spawns_or_locks(self):
        self._state({"c/m": self._blocked()})
        self.refusal.return_value = "阻塞后 spec 已修改"
        with self._engine("{}") as spawned:
            result = scheduler.regate_requirement("req")
        self.assertIn("阻塞后 spec 已修改", result["error"])
        spawned.assert_not_called()
        scheduler.notify_text.assert_not_called()

    def test_missing_test_executable_stops_before_the_gate(self):
        self._state({"c/m": self._blocked()})
        with mock.patch.object(scheduler, "missing_test_executables",
                               return_value=["mvn"]) as probe, \
                self._engine("{}") as spawned:
            result = scheduler.regate_requirement("req")
        self.assertIn("mvn", result["error"])
        self.assertEqual(probe.call_args[0][0],
                         [os.path.join(self.root, "repo")])
        spawned.assert_not_called()
        # a chat-triggered regate is a detached fork: the notice is the
        # only place this reaches the user
        self.assertIn("mvn", scheduler.notify_text.call_args[0][0])

    def test_running_requirement_is_not_regated(self):
        self._state({"c/m": self._blocked()})
        fd = _hold_flock(self.root)
        try:
            with self._engine("{}") as spawned:
                result = scheduler.regate_requirement("req")
        finally:
            os.close(fd)
        self.assertIn("error", result)
        spawned.assert_not_called()

    def test_crashed_engine_is_an_error_not_a_pass(self):
        self._state({"c/m": self._blocked()})
        with self._engine("", returncode=1):
            result = scheduler.regate_requirement("req")
        self.assertIn("error", result)
        self.calibration.assert_not_called()
        self.assertFalse(scheduler.is_locked(self.root))
        self.assertIn("失败", scheduler.notify_text.call_args[0][0])

    def test_hung_gate_is_reported_and_unlocks(self):
        self._state({"c/m": self._blocked()})
        with mock.patch.object(
                scheduler.subprocess, "run",
                side_effect=subprocess.TimeoutExpired("gate", 1)):
            result = scheduler.regate_requirement("req")
        self.assertIn("超时", result["error"])
        self.assertFalse(scheduler.is_locked(self.root))
        self.assertIn("失败", scheduler.notify_text.call_args[0][0])

    def test_engine_refusal_is_surfaced(self):
        # the engine re-checks under the lock; its answer wins
        self._state({"c/m": self._blocked()})
        with self._engine(json.dumps({"error": "阻塞后代码有改动"})):
            result = scheduler.regate_requirement("req")
        self.assertIn("阻塞后代码有改动", result["error"])

    def test_unregistered_requirement(self):
        self.assertIn("error", scheduler.regate_requirement("nope"))


class TestScoreDoubleSampling(SchedulerBase):
    """SCORE always runs two independent fresh-session samples; the engine
    stages sample 1 and only the merged sample-2 commit advances state."""

    def _run(self, commit_payloads, next_actions=None, only_action="SCORE"):
        root = self._register_pending("req")
        next_q = list(next_actions or [])
        commits = list(commit_payloads)
        agent_cmds = []
        next_calls = []

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd
                                         if "__main__.py" in p)) + 1]
                if sub == "next":
                    next_calls.append(1)
                    action = next_q.pop(0) if next_q else "SCORE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action,
                                           "module": "c/m"}),
                        stderr="", returncode=0)
                if sub == "commit":
                    payload = commits.pop(0)
                    return types.SimpleNamespace(
                        stdout=json.dumps(payload), stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                agent_cmds.append(cmd)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=fake_run):
            if only_action:
                result = scheduler.run_requirement(
                    "req", only_action=only_action)
            else:
                result = scheduler.run_requirement("req")
        return root, result, agent_cmds, next_calls

    @staticmethod
    def _sid(cmd):
        for flag in ("--session-id", "--resume"):
            if flag in cmd:
                return cmd[cmd.index(flag) + 1]
        return None

    def _staged(self):
        return {"action": "SCORE", "module": "c/m",
                "result": "sample_staged", "next_action": "SCORE",
                "status": "READY", "score_sample": 1}

    def _pass(self):
        return {"action": "SCORE", "module": "c/m",
                "next_action": "MAKER_STEP0", "status": "READY"}

    def test_first_pass_triggers_second_sample_in_fresh_session(self):
        root, result, cmds, next_calls = self._run(
            [self._staged(), self._pass()],
            next_actions=["SCORE", "SCORE"])
        self.assertEqual(result["end"], "score_done")
        self.assertEqual(result["steps"], 1)
        self.assertEqual(len(cmds), 2)
        self.assertEqual(len(next_calls), 2)
        first, second = self._sid(cmds[0]), self._sid(cmds[1])
        self.assertNotEqual(first, second)
        module_sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{root}:c/m"))
        self.assertNotEqual(first, module_sid)
        self.assertFalse(scheduler.is_locked(root))

    def test_second_sample_failure_stops_before_maker(self):
        _, result, cmds, next_calls = self._run(
            [self._staged(),
             {"action": "SCORE", "module": "c/m",
              "next_action": None, "status": "NEEDS_REFINEMENT"}],
            next_actions=["SCORE", "SCORE", "MAKER_STEP0"],
            only_action=None)
        self.assertEqual(len(cmds), 2)
        self.assertEqual(len(next_calls), 2)
        self.assertEqual(result["end"], "no_advance")

    def test_second_sample_does_not_see_first_sample_output(self):
        root = self._register_pending("req")
        next_q = ["SCORE", "SCORE"]
        commits = [self._staged(), self._pass()]
        result_path = os.path.join(root, ".loop", "result.md")
        payloads = []

        def fake_run(cmd, **kwargs):
            if any("__main__.py" in part for part in cmd):
                sub = cmd[cmd.index(next(p for p in cmd
                                         if "__main__.py" in p)) + 1]
                if sub == "next":
                    action = next_q.pop(0) if next_q else "IDLE"
                    return types.SimpleNamespace(
                        stdout=json.dumps({"action": action,
                                           "module": "c/m",
                                           "directives": {"context": {}}}),
                        stderr="", returncode=0)
                if sub == "commit":
                    return types.SimpleNamespace(
                        stdout=json.dumps(commits.pop(0)),
                        stderr="", returncode=0)
            if any("qodercli" in part for part in cmd):
                payloads.append(json.loads(cmd[-1]))
                with open(result_path, "w") as f:
                    f.write(f"sample-{len(payloads)}")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with mock.patch.object(scheduler.subprocess, "run",
                               side_effect=fake_run):
            scheduler.run_requirement("req", only_action="SCORE")

        self.assertEqual(len(payloads), 2)
        self.assertNotIn(
            "previous_result", payloads[1]["directives"].get("context", {}))

    def test_first_failure_still_runs_second_sample(self):
        _, result, cmds, next_calls = self._run(
            [self._staged(),
             {"action": "SCORE", "module": "c/m",
              "next_action": None, "status": "NEEDS_REFINEMENT"}],
            next_actions=["SCORE", "SCORE"])
        self.assertEqual(result["end"], "score_done")
        self.assertEqual(len(cmds), 2)
        self.assertEqual(len(next_calls), 2)
        self.assertNotEqual(self._sid(cmds[0]), self._sid(cmds[1]))

    def test_score_done_failure_includes_gap_details(self):
        root = self.register("req", os.path.join(self.tmp.name, "req"))
        m = _refined(score=85, cross="PASS")
        m["score_validation"] = {"samples": 2, "sample_scores": [100, 85]}
        m["score_gap_items"] = [{"dimension": "scenario_coverage",
                                 "line": 248, "claim": "缺异常场景"}]
        m["cross_contradictions"] = []
        _make_state(root, {"c/m": m})
        msg = scheduler._end_message(
            "req", "score_done", 1, 2, None, root, "c/m", "SCORE")
        self.assertIn("SCORE 完成", msg)
        self.assertIn("场景覆盖", msg)
        self.assertIn("spec.md:248", msg)
        self.assertIn("本次双采样：100 / 85", msg)


class TestTimeoutBudgets(unittest.TestCase):
    """COMMIT_TIMEOUT_SECONDS wraps the whole commit subprocess; inside it the
    final gate runs one mvn per bound repo serially, each bounded by
    FINAL_TEST_TIMEOUT_SECONDS. Only the inner timeout leaves a diagnosis — an
    outer kill orphans mvn (subprocess.run reaps just the direct child),
    writes no state (sm.save sits after the gate) and the retry deletes the
    agent's archived result-<ACTION>.md."""

    def test_commit_backstop_outlives_the_worst_gate(self):
        from constants import FINAL_TEST_TIMEOUT_SECONDS, MAX_GATE_REPOS
        self.assertGreater(scheduler.COMMIT_TIMEOUT_SECONDS,
                           MAX_GATE_REPOS * FINAL_TEST_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
