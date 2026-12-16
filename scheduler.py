"""Scheduler (Layer 2): poll requirements, track pending work, dispatch runs.

Pure Python, no LLM. Communicates with the loop engine core only through
files (.loop/state.json, spec.md) and CLI subprocesses — never imports core
routing modules; StateManager is imported solely for its atomic state writer.
"""

import datetime
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import requests  # noqa: E402 — used by notify_pending()

import agent_cli
import spec_consistency
from constants import (DATA_DIR, MAX_MAKER_ATTEMPTS, STATUS_TABLE, SCORE,
                       MAKER_STEP0, FINAL_TEST_TIMEOUT_SECONDS, MAX_GATE_REPOS,
                       GATE_BLOCK_KINDS)
from spec_utils import (compute_spec_hash, compute_spec_norm_hash,
                        compute_plan_hash, derive_plan_path, derive_spec_path,
                        discover_modules, coerce_roots,
                        missing_test_executables, module_repo_roots,
                        regate_refusal)
from state import StateManager  # its atomic save only — no routing logic
from wecom_server.wecom_api import md_bold, md_color

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REGISTRY_PATH = os.path.join(DATA_DIR, "requirements.json")
PENDING_PATH = os.path.join(DATA_DIR, "pending.json")
CONFIG_PATH = os.path.join(DATA_DIR, "schedule.json")
LOG_PATH = os.path.join(DATA_DIR, "schedule.log")

STATE_FILE = ".loop/state.json"
LOCK_FILE = ".loop/lock"
MANUAL_FILE = ".loop/manual.json"
RUNS_PATH = os.path.join(DATA_DIR, "runs.json")

SYNCED = "SYNCED"
PARTIAL = "PARTIAL"
READY = "READY"
NEEDS_REFINEMENT = "NEEDS_REFINEMENT"
BLOCKED = "BLOCKED"
DRAFT = "DRAFT"

SPEC_CHANGED = "SPEC_CHANGED"
READY_PENDING = "READY_PENDING"
GRAY_LIST = "GRAY_LIST"
PLAN_CHANGED = "PLAN_CHANGED"
RESUME = "RESUME"

_TRIGGER_FOR_STATUS = {s: v["trigger"] for s, v in STATUS_TABLE.items()
                       if v["trigger"]}
_TRIGGER_PRIORITY = tuple(s for s in STATUS_TABLE
                          if STATUS_TABLE[s]["trigger"])

_TRIGGER_LABELS = {v["trigger"]: v["label"]
                   for v in STATUS_TABLE.values() if v["trigger"]}
_TRIGGER_LABELS[GRAY_LIST] = "灰名单"  # non-status exception: draft adjudication
_TRIGGER_LABELS[PLAN_CHANGED] = "方案变更"  # non-status exception: plan rewrite
_TRIGGER_LABELS[RESUME] = "断点续跑"  # non-status exception: current checkpoint

DEFAULT_CONFIG = {"max_concurrency": 2, "last_run": None}

LOOP_AGENT_PROMPT = (
    "You are a loop engine agent. You will receive directives JSON. "
    "Read the spec/plan files it references, follow the instructions, "
    "and write your output to .loop/result.md in the specified output format. "
    "The directives may carry 'context.previous_result' — the previous step's "
    "output; use it as context for continuity. "
    ".loop/result.md, .loop/result-*.md and .loop/score-sample.json are "
    "output-only: never read them as input. They hold some past round's "
    "verdict, and echoing one instead of re-deriving from the current files "
    "turns a re-run into a false pass. "
    "Re-read the spec/plan files themselves every time. "
    "If a tool or CLI call fails, report the failure in your own output — "
    "never read loop_engine's source (machine.py, scheduler.py) to reconstruct "
    "the current phase or the expected verdict; that produces prose where a "
    "machine-readable contract is required. "
    "If 'context.environment' is present, it lists this requirement's runtime "
    "endpoints (UAT databases, Nacos namespace/data_ids, API gateways); secret "
    "values are given as *_env variable NAMES, not plaintext — resolve them from "
    "the environment. Use these endpoints to connect and verify against real data "
    "when the instructions call for it."
)

MAX_SAME_ACTION = 3
MAX_TOTAL_STEPS = 200
MAX_FAILURE_RETRIES = 1  # transient qodercli/commit failures get one retry
MAX_AUTO_RETRIES = 3  # crash-loop guard: dispatches without a clean exit
MAX_RUNS = 100  # runs.json history cap — oldest entries trimmed on write
MAX_FORMAT_REPAIRS = 2  # format errors resume the same LLM session to rewrite result.md
# Per-step caps are hung-call backstops, not task budgets.
STEP_TIMEOUT_SECONDS = 6 * 3600  # one agent-CLI step
QUICK_TIMEOUT_SECONDS = 30       # local next CLI calls (pure Python, <1s)
# commit 会跑最终门禁（_execute_synced）：每个绑定仓库一次 mvn，各自受
# FINAL_TEST_TIMEOUT_SECONDS 约束且串行执行。外层必须活得比内层最坏情况久 ——
# 只有内层超时会留下诊断。外层 kill 会孤儿化 mvn（run() 只收直接子进程）、
# 不落盘（sm.save 在门禁之后）、且 :1206 的重试会删掉 agent 结果归档。
# +300 覆盖 commit 自身开销（哈希刷新、报告、fsync）。
# ponytail: 95 分钟的外层兜底会占住 max_concurrency=2 的一半机队；这是刻意换
# 「诊断永远优先于 kill」的代价，别为了并发把它调小。
COMMIT_TIMEOUT_SECONDS = MAX_GATE_REPOS * FINAL_TEST_TIMEOUT_SECONDS + 300


# ---------- file helpers ----------

def _atomic_write_json(path, data):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception:
        os.unlink(tmp_path)
        raise


def _log(message):
    with open(LOG_PATH, "a") as f:
        f.write(f"{datetime.datetime.now().isoformat()} {message}\n")


def _engine_cmd(*args):
    return [sys.executable, os.path.join(BASE_DIR, "__main__.py")] + list(args)


# ---------- registry / pending ----------

def _read_registry():
    if not os.path.exists(REGISTRY_PATH):
        return []
    with open(REGISTRY_PATH) as f:
        data = json.load(f)
    return data.get("requirements", [])


def load_pending():
    if not os.path.exists(PENDING_PATH):
        return {"pending": []}
    with open(PENDING_PATH) as f:
        return json.load(f)


def _save_pending(data):
    _atomic_write_json(PENDING_PATH, data)


def _with_pending_lock(fn):
    """Run a pending.json read-modify-write under an exclusive file lock.

    poll, approve and dispatch can touch pending.json from different
    processes; atomic rename alone prevents torn files but not lost updates.
    """
    lock_path = PENDING_PATH + ".lock"
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fn()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _update_pending(name, mutate):
    """Locked read-modify-write of one pending entry; returns a copy."""
    def apply():
        data = load_pending()
        entry = _find_entry(data, name)
        if entry is None:
            return None
        mutate(entry)
        _atomic_write_json(PENDING_PATH, data)
        return dict(entry)
    try:
        return _with_pending_lock(apply)
    except (OSError, ValueError) as e:
        # Bookkeeping must never block a dispatch that is otherwise safe.
        _log(f"pending update skipped for {name}: {e}")
        return None


def _bump_attempt(entry):
    """Count one dispatch; suspend auto-exec after too many unclean runs.

    A clean run clears its pending entry, so this counter only accumulates
    when runs die before their finally block (kill -9/OOM) and poll keeps
    re-approving the entry. Gray-list stops are clean but keep the entry for
    resume, so they reset the counter instead of clearing approval.
    """
    entry["attempts"] = int(entry.get("attempts", 0)) + 1
    entry["last_attempt_at"] = datetime.datetime.now().isoformat()
    if entry["attempts"] > MAX_AUTO_RETRIES:
        entry["approved"] = False
        entry["suspended"] = True


def _reset_attempts(entry):
    entry["attempts"] = 0
    entry.pop("suspended", None)


def _find_entry(data, name):
    for e in data.get("pending", []):
        if e.get("requirement") == name:
            return e
    return None


# ---------- detection ----------

def _poll_requirement(root, name):
    """Detect pending work for one requirement. Never writes state.json."""
    state_path = os.path.join(root, STATE_FILE)
    if not os.path.exists(state_path):
        return None
    try:
        with open(state_path) as f:
            state = json.load(f)
    except (OSError, ValueError) as e:
        # One unreadable state.json must not abort the whole poll cycle.
        _log(f"poll: skip {name}: unreadable state ({e})")
        return None
    if state.get("current", {}).get("action") and is_locked(root):
        return None  # mid-progress — lock held, being executed, skip
    modules = state.get("modules", {})
    detected = []
    for key, module in modules.items():
        status = module.get("status")
        hash_changed = False
        plan_changed = False
        if status in (SYNCED, NEEDS_REFINEMENT):
            # NEEDS_REFINEMENT: spec 完善后重新进入评分循环；
            # 未变时保持报告状态，不能像 SYNCED 一样整体跳过
            spec_path = os.path.join(
                root, "openspec", "changes", module.get("change_id", ""),
                "specs", module.get("module_name", ""), "spec.md")
            current_hash = compute_spec_hash(spec_path)
            if current_hash and current_hash != module.get("spec_hash"):
                norm_hash = compute_spec_norm_hash(spec_path)
                old_norm = module.get("spec_norm_hash")
                if old_norm is not None and norm_hash and \
                        norm_hash == old_norm:
                    if status == SYNCED:
                        continue  # comment/format-only edit, machine skips
                else:
                    hash_changed = True
                    status = PARTIAL
            elif status == SYNCED:
                # spec unchanged — a rewritten plan still re-enters the
                # loop (machine.next() routes plan-hash mismatch to
                # MAKER_STEP1_RED); without this, approval after a plan
                # rewrite finds no pending entry and does nothing
                plan_path = derive_plan_path(
                    module.get("change_id", ""),
                    module.get("module_name", ""), root)
                current_plan = compute_plan_hash(plan_path)
                stored_plan = module.get("plan_hash")
                if stored_plan and current_plan and \
                        current_plan != stored_plan:
                    plan_changed = True
                    status = PARTIAL
                else:
                    continue  # unchanged synced module: nothing to do
        if status not in _TRIGGER_FOR_STATUS:
            continue
        detected.append({
            "key": key,
            "status": status,
            "spec_hash_changed": hash_changed,
            "plan_hash_changed": plan_changed,
            "cross_project": coerce_roots(
                module.get("project_roots", module.get("project_root"))
                ) != ["."],
        })
    for change_id, module_name, _spec_path in discover_modules(root):
        key = f"{change_id}/{module_name}"
        if key not in modules:
            detected.append({
                "key": key, "status": DRAFT,
                "spec_hash_changed": False, "cross_project": False,
            })
    if not detected:
        return None
    drafts = state.get("gray_drafts", [])
    if any(d.get("status") == "pending" for d in drafts):
        # gray-list drafts await human adjudication — this overrides the
        # READY_PENDING trigger so the notification guides adjudication
        trigger = GRAY_LIST
    elif state.get("current", {}).get("action"):
        # a mid-progress checkpoint exists (run died mid-action): the next
        # run resumes that exact step, not a fresh status-based cycle
        trigger = RESUME
    else:
        trigger = next(_TRIGGER_FOR_STATUS[s] for s in _TRIGGER_PRIORITY
                       if any(m["status"] == s for m in detected))
        if not any(m.get("spec_hash_changed") for m in detected) and \
                any(m.get("plan_hash_changed") for m in detected):
            trigger = PLAN_CHANGED
    return {
        "requirement": name,
        "root": root,
        "trigger": trigger,
        "modules": detected,
        "detected_at": datetime.datetime.now().isoformat(),
        "approved": False,
    }


def _merge_pending(fresh):
    """Merge fresh detections into pending.json under the pending lock.

    Carries approval, attempt counters and detected_at forward: the counters
    are what lets dispatch notice a crash loop, and an approved entry must
    survive a poll that observes its run mid-flight.
    """
    def apply():
        prev = load_pending()
        fresh_names = {e["requirement"] for e in fresh}
        carried = [e for e in prev.get("pending", [])
                   if e.get("approved")
                   and is_locked(e.get("root", ""))
                   and e["requirement"] not in fresh_names]
        newly_detected = []
        for entry in fresh:
            old = _find_entry(prev, entry["requirement"])
            if old:
                for field in ("attempts", "last_attempt_at", "suspended"):
                    if field in old:
                        entry[field] = old[field]
            if old and old.get("approved"):
                entry["approved"] = True
                entry["detected_at"] = old.get("detected_at",
                                               entry["detected_at"])
            elif not old:
                newly_detected.append(entry)
            elif old.get("trigger") != entry.get("trigger"):
                # trigger changed (e.g., GRAY_LIST → SPEC_CHANGED) — re-notify
                newly_detected.append(entry)
        _save_pending({"pending": fresh + carried})
        return newly_detected
    return _with_pending_lock(apply)


def poll():
    """Run one detection cycle and merge into pending.json."""
    for req in _read_registry():
        if req.get("status") == "CLOSED":
            # closed requirement: state frozen, nothing to poll or clean
            continue
        _cleanup_stale_manual(req.get("root", ""))
        # Do NOT clear state["current"] here even when the lock is free:
        # current is the resume checkpoint for a run that died mid-action
        # (commit_error / crash). The next run's machine.next() picks it up
        # via find_mid_progress and resumes the exact step instead of
        # restarting from CLASSIFY_CHANGE. Stale current cannot hide pending
        # work — _poll_requirement treats lock, not current, as the
        # "executing" signal.
    fresh = []
    for req in _read_registry():
        if req.get("status") == "CLOSED":
            continue
        entry = _poll_requirement(req.get("root"), req.get("name"))
        if entry:
            fresh.append(entry)
    newly_detected = _merge_pending(fresh)
    # Auto-archive stale gray drafts when a module goes through a new spec
    # change cycle: the old findings are from a previous spec version and
    # the new loop will regenerate them if still relevant.
    for entry in fresh:
        if not any(m.get("spec_hash_changed") for m in entry.get("modules", [])):
            continue
        root = entry.get("root", "")
        state_path = os.path.join(root, STATE_FILE)
        if not os.path.exists(state_path):
            continue
        # Archiving rewrites a run's resume checkpoint: never do it behind a
        # holder's back, and use the same atomic writer the loop uses.
        if is_locked(root) or not acquire_lock(root):
            continue
        try:
            try:
                with open(state_path) as f:
                    state = json.load(f)
            except (OSError, ValueError) as e:
                _log(f"poll: archive skipped for {entry['requirement']}: {e}")
                continue
            changed_keys = {m["key"] for m in entry["modules"]
                            if m.get("spec_hash_changed")}
            archived = False
            for d in state.get("gray_drafts", []):
                if d.get("status") == "pending" and d.get("module") in changed_keys:
                    d["status"] = "rejected"
                    d["_archived"] = True
                    archived = True
            if archived:
                _log(f"poll: archived stale gray drafts for spec change in {entry['requirement']}")
                StateManager(root).save(state)
        finally:
            release_lock(root)
    if newly_detected:
        notify_pending(newly_detected)
    return fresh


def _no_pending_message(name):
    """Friendly reason for a requirement that has no pending work."""
    req = next((r for r in _read_registry() if r.get("name") == name), None)
    if not req:
        return f"没有找到需求：{name}"
    try:
        with open(os.path.join(req["root"], STATE_FILE)) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return f"{name} 当前没有待执行工作（等待下次 poll 检测）"
    if is_locked(req["root"]):
        return f"{name} 正在执行中，无需重复批准"
    if all(m.get("status") == SYNCED
           for m in state.get("modules", {}).values()):
        return f"{name} 已执行完成（SYNCED），无需批准"
    return f"{name} 当前没有待执行工作（等待下次 poll 检测）"


def _has_pending_gray_drafts(root):
    """True if the project at *root* has any uncleared gray-list draft."""
    state_path = os.path.join(root, ".loop", "state.json")
    try:
        with open(state_path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return False
    return any(
        d.get("status") == "pending"
        for d in state.get("gray_drafts", [])
    )


def _entry_auto_exec(entry):
    """True when any detected module status is auto-executable."""
    return any(STATUS_TABLE.get(m.get("status"), {}).get("auto_exec")
               for m in entry.get("modules", []))


def approve(name=None, all_=False, approved_by=None):
    data = load_pending()
    entries = data.get("pending", [])
    if all_:
        count = 0
        for e in entries:
            if (_entry_auto_exec(e)
                    and not e.get("approved")
                    and not _has_pending_gray_drafts(e.get("root", ""))):
                e["approved"] = True
                e["attempts"] = 0
                e.pop("suspended", None)
                e.pop("last_attempt_at", None)
                if approved_by:
                    e["approved_by"] = approved_by
                count += 1
        _save_pending(data)
        return count
    if not name:
        raise ValueError("Specify a requirement name or --all")
    entry = _find_entry(data, name)
    if not entry:
        raise ValueError(_no_pending_message(name))
    if not _entry_auto_exec(entry):
        statuses = [m.get("status") for m in entry.get("modules", [])]
        labels = [STATUS_TABLE.get(s, {}).get("label", s) for s in statuses]
        tlabel = labels[0] if labels else entry.get("trigger", "UNKNOWN")
        raise ValueError(
            f"{name}（{tlabel}）为报告状态，需先完成 spec 相关工作，不支持自动执行")
    if entry.get("approved"):
        return 0
    if _has_pending_gray_drafts(entry.get("root", "")):
        raise ValueError(
            f"{name} 有灰名单草稿待裁决，请先处理后再批准执行")
    entry["approved"] = True
    entry["attempts"] = 0
    entry.pop("suspended", None)
    entry.pop("last_attempt_at", None)
    if approved_by:
        entry["approved_by"] = approved_by
    _save_pending(data)
    return 1


def pin_module(name, module_key):
    """Scope the next dispatched run to one module.

    Called after gray-list adjudication: the human answered a question about
    module X, so resuming must finish X rather than starting fresh specs.
    The pin dies with the entry (_clear_approval on run end)."""
    data = load_pending()
    entry = _find_entry(data, name)
    if not entry:
        return False
    entry["module"] = module_key
    _save_pending(data)
    return True


def _clear_approval(name):
    data = load_pending()
    before = len(data.get("pending", []))
    data["pending"] = [e for e in data.get("pending", [])
                       if e.get("requirement") != name]
    if len(data["pending"]) < before:
        _save_pending(data)


def _last_user():
    """Most recently active bot user (written by the long-connection servers).

    Returns {"user": id, "platform": "feishu"|"aibot", "chatid", "chattype"}.
    Legacy records without a platform are not deliverable anymore (the WeCom
    callback transport was removed); they are skipped by notify_text.
    """
    try:
        with open(os.path.join(DATA_DIR, "last_user.json")) as f:
            return json.load(f) or {}
    except (OSError, ValueError):
        return {}


def notify_text(message, user_id=None):
    """Push a plain text notification to the last active bot user.

    Recipient is the user who approved the run (or the most recently active
    bot user); delivery channel follows that user's platform. Returns True
    if sent. Silently skips when the platform is not configured or no
    recipient is known.
    """
    info = _last_user()
    if not user_id:
        user_id = info.get("user")
    platform = info.get("platform") or ""
    if not user_id:
        _log("notify: no recipient user, skipped")
        return False
    if platform == "feishu":
        config_path = os.path.join(DATA_DIR, "feishu.json")
        if not os.path.exists(config_path):
            return False
        with open(config_path) as f:
            config = json.load(f)
        if not config.get("app_id") or not config.get("app_secret"):
            return False
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            from feishu_server.feishu_api import send_text
            sent = send_text(user_id, message, config)
            _log(f"notify: sent to {user_id}" if sent
                 else f"notify: send failed for {user_id}")
            return sent
        except Exception as e:
            _log(f"notify: send failed: {e}")
            return False
    if platform == "aibot":
        config_path = os.path.join(DATA_DIR, "aibot.json")
        if not os.path.exists(config_path):
            return False
        try:
            with open(config_path) as f:
                config = json.load(f)
        except (OSError, ValueError):
            return False
        if not config.get("bot_id") or not config.get("secret"):
            return False
        chatid = info.get("chatid") or user_id
        port = int(config.get("port", 5099))
        conn = None
        try:
            import http.client
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request(
                "POST", "/notify",
                body=json.dumps({"chatid": chatid, "content": message},
                                ensure_ascii=False).encode(),
                headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            sent = 200 <= resp.status < 300
            _log(f"notify: sent to aibot:{chatid}" if sent
                 else f"notify: aibot send failed ({resp.status})")
            return sent
        except Exception as e:
            _log(f"notify: aibot send failed: {e}")
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
    _log(f"notify: unknown platform {platform!r}, skipped")
    return False


_GRAY_REF_RE = re.compile(
    r"([\w./-]+\.(?:java|md|xml|yml|yaml|properties|sql)"
    r"[:：](\d+)(?:-\d+)?)|([\w./-]+\.(?:java|md|xml|yml|yaml|"
    r"properties|sql)\s+L\d+)")

# WeCom text messages cap at 2048 bytes; keep the list skimmable.
_GRAY_EVIDENCE_MAX = 6
_GRAY_SUMMARY_MAX = 120
_BLOCK_ISSUE_MAX = 3
_BLOCK_ISSUE_TEXT_MAX = 160
_SCORE_DIM_MAX = 3
# 100, not the gray list's 120: it matches the SCORE directive's per-gap
# contract, so compliant output is never truncated and the cap only bites on
# over-long prose — and this rides inside the run-end message, which must stay
# under WeCom's 1800-byte split.
_SCORE_DIM_TEXT_MAX = 100


def _format_gray_draft(d, summary_max=_GRAY_SUMMARY_MAX, prefix=""):
    """One pending gray draft as skimmable text: type, location, summary.

    The raw summary is free-form checker prose (markdown links, backticks,
    embedded [type] prefixes, 700+ chars) — flatten it into three short
    lines so the adjudication message stays readable in a chat bubble.
    summary_max=None keeps the full text (used by the 查看灰名单 reply,
    where the full reasoning is needed to adjudicate).
    """
    summary = (d.get("summary") or "").strip()
    type_label = d.get("type_label")
    if not type_label:
        m = re.match(r"^\[([^\]]+)\]", summary)
        type_label = m.group(1) if m else "其他"
    m = _GRAY_REF_RE.search(summary)
    location = m.group(1) or m.group(3) if m else ""
    clean = summary
    if re.match(r"^\[[^\]]+\]", clean):
        clean = clean.split("]", 1)[1].lstrip()
    clean = re.sub(r"\[([^\]]*)\]\(([^)]*)\)", r"\1(\2)", clean)
    clean = clean.replace("`", "")
    clean = re.sub(r"\s+", " ", clean).strip()
    if summary_max and len(clean) > summary_max:
        clean = clean[:summary_max].rstrip() + "…"
    header = md_bold(f"草稿 {d['id']} [{type_label}]")
    lines = [f"{prefix}{header}"]
    if location:
        lines.append(f"  位置：{location}")
    lines.append(f"  说明：{clean}")
    return "\n".join(lines)


def _pending_gray_evidence(root):
    """Load pending gray-list drafts from state.json, return formatted lines."""
    state_path = os.path.join(root, ".loop", "state.json")
    try:
        with open(state_path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return []
    drafts = [d for d in state.get("gray_drafts", [])
              if d.get("status") == "pending"]
    lines = [_format_gray_draft(d) for d in drafts[:_GRAY_EVIDENCE_MAX]]
    rest = len(drafts) - len(lines)
    if rest > 0:
        lines.append(f"…另有 {rest} 条，回复「查看灰名单」看全部")
    return lines


def notify_pending(fresh_entries):
    """Push a chat notification for newly detected pending items."""
    if not fresh_entries:
        return
    lines = [md_bold("[调度] 检测到待处理项：")]
    advice = []
    for entry in fresh_entries:
        trigger = entry.get("trigger", "UNKNOWN")
        modules = entry.get("modules", [])
        names = ", ".join(m.get("key", "?") for m in modules)
        label = _TRIGGER_LABELS.get(trigger, trigger)
        lines.append(f"{md_bold(entry['requirement'])}（{label}）：{names}")
        if _entry_auto_exec(entry):
            if trigger == GRAY_LIST:
                evidence = _pending_gray_evidence(entry.get("root", ""))
                if evidence:
                    advice.append(f"「{entry['requirement']}」灰名单待裁决：")
                    advice.extend(evidence)
                    advice.append("回复「接受/拒绝 <编号>」裁决，如「全部接受」")
                else:
                    advice.append(
                        f"「{entry['requirement']}」有灰名单问题待裁决，"
                        f"请回复「查看灰名单」了解详情")
            else:
                advice.append(
                    f"回复「批准执行 {entry['requirement']}」即可开始执行")
        elif trigger == NEEDS_REFINEMENT:
            advice.append("请回复「完善spec」进一步完善 spec")
        elif trigger == BLOCKED:
            advice.append("请处理阻塞问题后回复「完善spec」")
        elif trigger == DRAFT:
            advice.append("请回复「完善spec」完成新模块 spec")
    lines.extend(advice)
    notify_text("\n".join(lines))


# ---------- schedule config ----------

def load_config():
    if not os.path.exists(CONFIG_PATH):
        return dict(DEFAULT_CONFIG)
    with open(CONFIG_PATH) as f:
        data = json.load(f)
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(data or {})
    return cfg


def save_config(cfg):
    _atomic_write_json(CONFIG_PATH, cfg)


def load_runs():
    """Read execution history (runs.json). Returns {"runs": [...]}."""
    if not os.path.exists(RUNS_PATH):
        return {"runs": []}
    with open(RUNS_PATH) as f:
        return json.load(f)


def _record_run(name, end, steps, started_at, finished_at):
    data = load_runs()
    data.setdefault("runs", []).append({
        "requirement": name,
        "end": end,
        "steps": steps,
        "started_at": datetime.datetime.fromtimestamp(started_at).isoformat(),
        "finished_at": datetime.datetime.fromtimestamp(finished_at).isoformat(),
        "duration_seconds": int(finished_at - started_at),
    })
    if len(data["runs"]) > MAX_RUNS:
        data["runs"] = data["runs"][-MAX_RUNS:]
    _atomic_write_json(RUNS_PATH, data)


def set_max_concurrency(n):
    if n < 1:
        raise ValueError("max concurrency must be >= 1")
    cfg = load_config()
    cfg["max_concurrency"] = int(n)
    save_config(cfg)
    return cfg


# ---------- per-requirement lock ----------

def _lock_path(root):
    return os.path.join(root, LOCK_FILE)


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


_held_locks = {}
_held_locks_guard = threading.Lock()


def acquire_lock(root):
    """Returns True if the exclusive flock on .loop/lock is acquired.

    The lock file is persistent and never unlinked: unlinking lets two
    processes lock different inodes and both win. flock is released by
    the kernel on process death, so dead-owner reclaim is automatic.
    """
    path = _lock_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    with _held_locks_guard:
        _held_locks[path] = fd
    try:
        os.lseek(fd, 0, 0)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
    except OSError:
        pass
    return True


def release_lock(root):
    path = _lock_path(root)
    with _held_locks_guard:
        fd = _held_locks.pop(path, None)
    if fd is None:
        return
    try:
        os.lseek(fd, 0, 0)
        os.ftruncate(fd, 0)
        os.write(fd, b"0")
    except OSError:
        pass
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    os.close(fd)


def is_locked(root):
    """True if the exclusive flock on .loop/lock is held by anyone.

    Probes the kernel lock directly — pid content and mtime are advisory
    only and can lie (recycled pid, stale age); the flock never can.
    """
    path = _lock_path(root)
    if not os.path.exists(path):
        return False
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def manual_begin(root):
    """Acquire the requirement lock for a manual (G-driven) loop.

    The flock is held by a detached holder process (`manual-hold`), so it
    survives the manual-begin CLI exiting; manual_end terminates it. This
    makes the manual lock real across processes — next/commit now refuse
    to run without a held lock.
    """
    holder = subprocess.Popen(
        _engine_cmd("manual-hold", "--root", root),
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    for _ in range(200):  # up to ~10s for the holder to acquire the lock
        if holder.poll() is not None:
            return False
        try:
            with open(_lock_path(root)) as f:
                if f.read().strip() == str(holder.pid):
                    break
        except OSError:
            pass
        time.sleep(0.05)
    else:
        holder.terminate()
        return False
    try:
        with open(os.path.join(root, MANUAL_FILE), "w") as f:
            json.dump({"pid": holder.pid, "started_at": time.time(),
                       "steps": 0}, f)
    except OSError:
        holder.terminate()
        return False
    return True


def manual_hold(root):
    """Detached lock holder: acquire the flock and keep it until the
    session file disappears (manual_end) or we are terminated.

    Grace period covers the window before manual_begin writes the session
    file; a crashed manual_begin leaves no lock behind.
    """
    if not acquire_lock(root):
        return False
    session_path = os.path.join(root, MANUAL_FILE)
    deadline = time.time() + 10
    idle_timeout = 3600  # ponytail: a crashed G leaves the flock forever
                         # (its holder pid stays alive, so poll cleanup
                         # can't tell); expire after an hour without commits
    try:
        while True:
            if time.time() >= deadline:
                try:
                    st = os.stat(session_path)
                except OSError:
                    break
                if time.time() - st.st_mtime > idle_timeout:
                    break
            time.sleep(5)
    finally:
        release_lock(root)
    return True


def manual_step(root):
    """Count one committed step of an active manual session (no-op otherwise)."""
    session_path = os.path.join(root, MANUAL_FILE)
    if not os.path.exists(session_path):
        return
    try:
        with open(session_path) as f:
            session = json.load(f)
        session["steps"] = int(session.get("steps", 0)) + 1
        with open(session_path, "w") as f:
            json.dump(session, f)
    except (ValueError, OSError):
        pass


def manual_end(root):
    """Release a manual-session lock and record the run in runs.json.

    Terminates the detached holder process; the kernel releases the flock
    on its death. Returns False (without touching the lock) when the lock
    was replaced by another process — e.g. a scheduler run after the
    manual session died.
    """
    session_path = os.path.join(root, MANUAL_FILE)
    if not os.path.exists(session_path):
        return False
    try:
        with open(session_path) as f:
            session = json.load(f)
        with open(_lock_path(root)) as f:
            lock_pid = int(f.read().strip() or "0")
    except (ValueError, OSError):
        return False
    if lock_pid != session.get("pid"):
        return False
    pid = int(session.get("pid", 0) or 0)
    if pid > 0:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass  # holder already dead; kernel released the flock
    for _ in range(50):  # wait for the flock to actually clear
        if not is_locked(root):
            break
        time.sleep(0.1)
    try:
        os.unlink(session_path)
    except OSError:
        return False
    _record_manual_run(root, session)
    return True


def _record_manual_run(root, session):
    started_at = float(session.get("started_at", time.time()))
    req = next((r for r in _read_registry() if r.get("root") == root), None)
    name = req.get("name") if req else os.path.basename(root.rstrip("/")) or root
    # loop completed when the machine has no module mid-progress
    end = "idle"
    try:
        with open(os.path.join(root, STATE_FILE)) as f:
            state = json.load(f)
        if state.get("current", {}).get("module"):
            end = "manual_stop"
    except (OSError, ValueError):
        pass
    _record_run(name, end, int(session.get("steps", 0)),
                started_at, time.time())


def _cleanup_stale_manual(root):
    """Auto-end manual sessions whose owner process died."""
    session_path = os.path.join(root, MANUAL_FILE)
    if not os.path.exists(session_path):
        return
    try:
        with open(session_path) as f:
            session = json.load(f)
    except (ValueError, OSError):
        return
    try:
        pid = int(session.get("pid", 0) or 0)
    except ValueError:
        return
    if _pid_alive(pid):
        return
    if manual_end(root):
        return
    # lock was replaced by a scheduler run — session file is stale
    try:
        os.unlink(session_path)
    except OSError:
        pass


_SCORE_DIM_LABELS = {
    "scenario_coverage": "场景覆盖",
    "field_completeness": "字段定义",
    "api_contract": "API 契约",
    "exception_coverage": "异常场景",
    "ambiguity_markers": "未决标记",
}


# 未达标/不达标 both contain 达标 — the lookbehind stops the pass-claim filter
# from eating a real gap.
# ponytail: heuristic with a known ceiling — a real gap that merely mentions
# 达标 without 未/不 in front of it gets dropped. Upgrade path is making the
# SCORE agent emit dimensions as {verdict, detail} so no parsing is needed.
_PASS_CLAIM_RE = re.compile(
    r"(?<![未不])达标|本维度\s*ok|^\s*(ok|strong|pass|good|fine|none)\s*$",
    re.I)


def _score_gaps(module):
    """[(dim label, gap text)] for the dimensions that actually have a gap.

    The SCORE contract says a strong dimension is exactly "ok", but agents also
    emit prose ending in 达标 — split on ；and drop the sentences that claim a
    pass, so the push carries only text that needs action.
    """
    out = []
    for k, v in (module.get("score_dimensions") or {}).items():
        if not isinstance(v, str):
            continue  # ambiguity_markers is an int count, not prose
        items = [s.strip() for s in re.split(r"[；;]", v)]
        items = [s for s in items if s and not _PASS_CLAIM_RE.search(s)]
        if items:
            out.append((_SCORE_DIM_LABELS.get(k, k), "；".join(items)))
    return out


def _score_gap_text(module, dim_max=_SCORE_DIM_MAX,
                    dim_text_max=_SCORE_DIM_TEXT_MAX):
    """SCORE shortfall as multi-line chat text: score, the cross-consistency
    gate, then one line per dimension that needs work.
    dim_max/dim_text_max=None keep everything (the 查看评分 reply)."""
    head = []
    score = module.get("last_score")
    if score is not None:
        head.append(f"SCORE 评分不足（{score}/100）")
    if module.get("score_cross") == "FAIL":
        cross = "跨模块一致性 FAIL（封顶 85）"
        detail = module.get("cross_consistency_detail")
        if detail:
            detail = re.sub(r"\s+", " ", str(detail)).strip()
            if dim_text_max and len(detail) > dim_text_max:
                detail = detail[:dim_text_max].rstrip() + "…"
            cross = f"{cross}：{detail}"
        head.append(cross)
    lines = ["，".join(head) or "SCORE 评分不足（<90）"]
    meta = []
    validation = module.get("score_validation") or {}
    samples = validation.get("sample_scores")
    if isinstance(samples, list) and samples:
        meta.append("本次双采样：" + " / ".join(
            "?" if s is None else str(s) for s in samples))
    counts = []
    if isinstance(module.get("score_gap_items"), list):
        counts.append(f"合并缺口 {len(module['score_gap_items'])} 条")
    if isinstance(module.get("cross_contradictions"), list):
        counts.append(
            f"跨章节矛盾 {len(module['cross_contradictions'])} 条")
    if counts:
        if meta:
            meta[-1] += "；" + "、".join(counts)
        else:
            meta.append("、".join(counts))
    lines.extend(meta)
    gaps = _score_gaps(module)
    for label, text in gaps[:dim_max]:
        text = re.sub(r"\s+", " ", text).strip()
        if dim_text_max and len(text) > dim_text_max:
            text = text[:dim_text_max].rstrip() + "…"
        lines.append(f"  - {label}：{text}")
    if dim_max is not None and len(gaps) > dim_max:
        lines.append(f"  …另有 {len(gaps) - dim_max} 个维度未达标")
    return "\n".join(lines)


def _read_state(root):
    try:
        with open(os.path.join(root, STATE_FILE)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _bound_repos(root):
    """Absolute repo paths bound to any module of the requirement at *root*."""
    modules = (_read_state(root) or {}).get("modules", {})
    return sorted({
        r if os.path.isabs(r) else os.path.normpath(os.path.join(root, r))
        for m in modules.values()
        for r in coerce_roots(m.get("project_roots", m.get("project_root")))})


def _blocked_module_lines(key, m):
    """One BLOCKED module as chat text: which, why, what's still open, and the
    only lever that re-drives it (「批准执行」 cannot — next() re-scans just
    SYNCED/NEEDS_REFINEMENT, so a blocked module needs a real spec edit)."""
    reason = m.get("block_reason") or "未记录原因（旧版本阻塞，详见 LOOP_REPORT/trace）"
    lines = [f"{md_bold('阻塞模块')}：{key}", f"  原因：{reason}"]
    issues = [(i.get("severity") or "?", i.get("text"))
              for i in (m.get("review_issues") or [])]
    if not issues:
        issues = [("hard_error", d.get("description"))
                  for d in (m.get("hard_errors") or [])]
    shown = 0
    for severity, raw in issues:
        if shown >= _BLOCK_ISSUE_MAX:
            break
        text = re.sub(r"\s+", " ", str(raw or "")).strip()
        if not text:
            continue
        if len(text) > _BLOCK_ISSUE_TEXT_MAX:
            text = text[:_BLOCK_ISSUE_TEXT_MAX].rstrip() + "…"
        lines.append(f"  - [{severity}] {text}")
        shown += 1
    if len(issues) > shown:
        lines.append(f"  …另有 {len(issues) - shown} 条")
    if m.get("block_kind") in GATE_BLOCK_KINDS:
        lines.append("  建议：各步骤均已通过，只卡在最终门禁。若是环境或偶发问题"
                     "（超时、命令找不到、测试过滤写错），排除后回复「重跑门禁」；"
                     "若是代码问题，调整 spec 后回复「完善spec」重新驱动")
    else:
        lines.append("  建议：人工修复代码或调整 spec；处理完成后回复「完善spec」重新驱动")
    return "\n".join(lines)


def _no_advance_reason(root, module=None):
    """Human-readable reason for a no_advance stop. `module` is the --module pin:
    a pinned run must not report other modules' status as if it had been asked
    about them. A pin matching nothing falls back to the whole requirement —
    an empty set would read as "所有模块已同步"."""
    state = _read_state(root)
    if state is None:
        return "状态机未推进"
    modules = state.get("modules", {})
    if module:
        picked = {k: v for k, v in modules.items()
                  if k == module or k.endswith(f"/{module}")}
        modules = picked or modules
    statuses = [m.get("status") for m in modules.values()]
    # BLOCKED first: it needs a human, and a sibling awaiting spec refinement
    # must not be able to mask it (that's how a blocked module went unreported)
    blocked = [(k, m) for k, m in modules.items() if m.get("status") == BLOCKED]
    if blocked:
        parts = ["存在阻塞模块，需要人工处理"]
        parts += [_blocked_module_lines(k, m) for k, m in blocked]
        refined = [s for s in statuses if s == NEEDS_REFINEMENT]
        if refined:
            parts.append(f"另有 {len(refined)} 个模块待完善 spec（SCORE 未达标）")
        return "\n".join(parts)
    for key, m in modules.items():
        if m.get("hard_errors") and m.get("maker_attempt", 0) >= MAX_MAKER_ATTEMPTS:
            return (f"Checker 硬性偏差未解决且 MAKER_FIX 已用尽 "
                    f"（{MAX_MAKER_ATTEMPTS}/{MAX_MAKER_ATTEMPTS}），"
                    f"需人工处理：修改代码对齐 spec，或调整 spec 后重新登记")
    if NEEDS_REFINEMENT in statuses:
        refined = [(k, m) for k, m in modules.items()
                   if m.get("status") == NEEDS_REFINEMENT]
        if len(refined) == 1:
            key, m = refined[0]
            return f"需要完善 spec：{key}\n{_score_gap_text(m)}"
        lines = [f"需要完善 spec（{len(refined)} 个模块）"]
        for key, m in refined:
            score = m.get("last_score")
            gaps = _score_gaps(m)
            top = re.sub(r"\s+", " ", gaps[0][1])[:60] if gaps else ""
            lines.append(f"  - {key} {score if score is not None else '?'}/100"
                         + (f"：{top}" if top else ""))
        lines.append("  回复「查看评分 <模块名>」看某个模块的全部明细")
        return "\n".join(lines)
    if DRAFT in statuses:
        return "存在未完成 spec 的新模块"
    if statuses and all(s == SYNCED for s in statuses):
        return "所有模块已同步"
    return "状态机未推进（无下一步可执行）"


def _end_message(name, end, steps, elapsed_min, failure_detail, root,
                 module=None, only_action=None):
    """User-facing run-end notification: outcome + what to do next."""
    base = f"[调度] {md_bold(name)} "
    if end == "score_done":
        state = _read_state(root) or {}
        m = state.get("modules", {}).get(module or "", {})
        score = m.get("last_score")
        short = (module or "?").rsplit("/", 1)[-1]
        ok = m.get("status") == READY
        tail = (f"回复「批准执行 {name}」开始实现" if ok
                else "完善 spec 后再说「评分」重评")
        msg = (f"{base}{md_color('SCORE 完成', 'info')}："
               f"{md_bold(short)} {score}/100"
               f"（{'可执行' if ok else '待完善'}）。{tail}")
        if ok or m.get("last_score") is None:
            return msg
        return msg + "\n" + _score_gap_text(m)
    if end == "precheck_failed":
        retry = ("再说「评分」重试" if only_action
                 else f"回复「批准执行 {name}」重试")
        return (f"{base}{md_color('评分预检未通过', 'warning')}："
                f"发现口径一致性问题，未调用模型。\n"
                f"{failure_detail or '发现未说明的口径冲突'}\n"
                f"修改 spec.md 后{retry}（确认误报可用 --skip-precheck 跳过）")
    if end == "unexpected_action":
        return (f"{base}{md_color('评分未执行', 'warning')}："
                f"{failure_detail or end}，共 {steps} 步，"
                f"耗时 {elapsed_min} 分钟")
    if end == "idle":
        return (f"{base}{md_color('执行完成（成功）', 'info')}：所有模块已同步 SYNCED，"
                f"共 {steps} 步，耗时 {elapsed_min} 分钟")
    if end == "gray_list":
        return (f"{base}{md_color('执行暂停', 'comment')}：Checker 发现待人工裁决的问题（灰名单）。"
                f"回复「查看灰名单」了解详情")
    if end == "no_advance":
        reason = _no_advance_reason(root, module)
        if reason == "所有模块已同步":
            next_hint = "无需进一步操作"
        elif reason.startswith("存在阻塞模块"):
            next_hint = ""  # 明细末行已给「完善spec」建议，别重复
        else:
            next_hint = f"处理完成后回复「批准执行 {name}」继续"
        head = f"{base}{md_color('执行暂停', 'comment')}："
        if "\n" in reason:
            return (f"{head}{reason}\n共 {steps} 步，耗时 {elapsed_min} 分钟。"
                    f"{next_hint}")
        return (f"{head}{reason}，共 {steps} 步，耗时 {elapsed_min} 分钟。"
                f"{next_hint}")
    if end in ("qodercli_failed", "commit_error", "preflight_failed",
               "bad_next_output", "bad_commit_output"):
        detail = failure_detail or end
        label = "评分" if only_action else "执行"
        retry = (f"再说「{label}」重试" if only_action
                 else f"回复「批准执行 {name}」重试")
        return (f"{base}{md_color(f'{label}失败', 'warning')}：{detail}，"
                f"共 {steps} 步，耗时 {elapsed_min} 分钟。修复后{retry}")
    if end == "repeat_limit":
        return (f"{base}{md_color('执行停止', 'comment')}：同一步骤重复多次未推进，需人工检查，"
                f"共 {steps} 步，耗时 {elapsed_min} 分钟")
    if end == "max_steps":
        return (f"{base}{md_color('执行停止', 'comment')}：达到最大步数上限，需人工检查，"
                f"共 {steps} 步，耗时 {elapsed_min} 分钟")
    return f"{base}{md_color(f'执行结束（{end}）', 'comment')}，共 {steps} 步，耗时 {elapsed_min} 分钟"


def running_count(registry_entries=None):
    if registry_entries is None:
        registry_entries = _read_registry()
    return sum(1 for r in registry_entries if is_locked(r.get("root", "")))


# ---------- execution ----------

_REPAIR_PROMPT = (
    "Your previous output could not be parsed. Rewrite .loop/result.md with "
    "ONLY the required JSON object — no markdown, no code fences, no "
    "commentary. Do NOT re-run tests, do NOT recompile, do NOT modify any "
    "other files. Parse error: {detail}"
)


def _repair_result(root, sid, detail, action=None):
    """Resume the same LLM session to rewrite result.md in valid format.

    No tests/compilation rerun: the step's work is already done, only the
    output envelope was malformed. Returns False when the repair call fails.

    `action` is the step being repaired, so the rewrite runs on that step's
    configured model — a resume with no --model keeps whatever the previous
    turn used, which is otherwise invisible to whoever set the file up.
    """
    try:
        (sys_prompt, user_text), secrets = agent_cli.redact_secrets(
            _REPAIR_PROMPT.format(detail=detail),
            "Rewrite .loop/result.md with the required JSON object")
        cmd = agent_cli.build_cmd(root, sid, sys_prompt, user_text, action)
        q = subprocess.run(
            cmd, cwd=root, env={**os.environ, **secrets},
            capture_output=True, text=True, timeout=STEP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _log("repair: qodercli timed out")
        return False
    if q.returncode != 0:
        _log(f"repair: qodercli exited {q.returncode}: "
             f"{(q.stderr or '').strip()}")
        return False
    return True


_SCORABLE_STATUSES = (PARTIAL, READY, NEEDS_REFINEMENT)


def resolve_score_module(state, module):
    """Pick the module a score-only run targets: (key, None) or (None, error).

    Pure — no state writes. Shared by the CLI preflight and the chat action
    so a rejected target is explained in the reply instead of the forked
    CLI failing silently into schedule.log.
    """
    modules = state.get("modules", {})
    if module:
        if module not in modules:
            matches = [k for k in modules
                       if k.rsplit("/", 1)[-1] == module]
            if len(matches) != 1:
                return None, (f"找不到模块 {module}；可用："
                              + (", ".join(sorted(modules)) or "无"))
            module = matches[0]
    else:
        candidates = [k for k, m in modules.items()
                      if m.get("status") in _SCORABLE_STATUSES]
        if not candidates:
            return None, ("没有可评分的模块"
                          "（需处于 PARTIAL / READY / NEEDS_REFINEMENT）")
        if len(candidates) > 1:
            return None, ("有多个可评分模块，请指定一个："
                          + ", ".join(sorted(candidates)))
        module = candidates[0]
    status = modules[module].get("status")
    if status not in _SCORABLE_STATUSES:
        hint = {
            DRAFT: "尚未登记执行，先走 spec_result 登记",
            BLOCKED: "先修改 spec 再登记",
            SYNCED: "已同步，无需评分",
        }.get(status, "")
        return None, f"模块 {module} 当前状态 {status}，不能评分（{hint}）"
    cur = state.get("current") or {}
    # MAKER_STEP0 is where a passing SCORE parks the checkpoint (the next
    # action), and a score-only run never touches code — re-scoring there
    # must not read as overwriting real progress.
    if cur.get("module") == module and cur.get("action") not in (
            None, SCORE, MAKER_STEP0, "CLASSIFY_CHANGE"):
        return None, (f"模块 {module} 停在上一步 {cur['action']}，"
                      f"请先用 run 续跑，避免覆盖进度")
    return module, None


def score_cache_entry(root, state, module_key):
    """Cached score for the exact bytes on disk, or None.

    Keyed by last_score_hash (written at SCORE commit) vs the spec's current
    md5: identical bytes get the identical verdict with no second LLM call —
    which is also the only way to make "same spec, two scores" impossible.
    """
    module = (state.get("modules") or {}).get(module_key) or {}
    recorded = module.get("last_score_hash")
    if not recorded or module.get("last_score") is None:
        return None
    spec_path = derive_spec_path(module.get("change_id", ""),
                                 module.get("module_name", ""), root)
    if compute_spec_hash(spec_path) != recorded:
        return None
    return {"score": module.get("last_score"),
            "cross": module.get("score_cross"),
            "hash": recorded[:8],
            "module": module_key.rsplit("/", 1)[-1]}


def score_cached_text(name, hit):
    cross = "，cross FAIL" if hit.get("cross") == "FAIL" else ""
    return (f"{name} / {hit['module']} 的 spec 未变化（hash {hit['hash']}），"
            f"沿用上次评分 {hit['score']}/100{cross}。"
            "需要重打请回复「强制评分」")


def record_score_calibration(name, root, module_key, outcome):
    """Append one implementation outcome so score bands can later be
    calibrated against real rework (maker/review attempts)."""
    module = ((_read_state(root) or {}).get("modules") or {}).get(
        module_key) or {}
    entry = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "requirement": name,
        "module": module_key,
        "outcome": outcome,
        # stays on the module after it leaves BLOCKED; only a block owns it
        "block_kind": module.get("block_kind") if outcome == "blocked" else None,
        "score": module.get("last_score"),
        "cross": module.get("score_cross"),
        "spec_hash": module.get("spec_hash"),
        "maker_attempt": module.get("maker_attempt"),
        "review_fix_attempt": module.get("review_fix_attempt"),
    }
    try:
        with open(os.path.join(DATA_DIR, "score_calibration.jsonl"), "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        _log(f"calibration write failed for {name} {module_key}")


def resolve_regate_module(state, module, root):
    """Pick the module a gate re-run targets: (key, None) or (None, error).

    Pure — no state writes. Shared by the CLI and the chat action, so a
    rejected target is explained in the reply instead of the forked CLI
    failing silently into schedule.log.
    """
    modules = (state or {}).get("modules", {})
    if module:
        if module not in modules:
            matches = [k for k in modules
                       if k.rsplit("/", 1)[-1] == module]
            if len(matches) != 1:
                return None, (f"找不到模块 {module}；可用："
                              + (", ".join(sorted(modules)) or "无"))
            module = matches[0]
    else:
        candidates = [k for k, m in modules.items()
                      if m.get("status") == BLOCKED
                      and m.get("block_kind") in GATE_BLOCK_KINDS]
        if not candidates:
            return None, "没有被最终门禁阻塞的模块，无需重跑门禁"
        if len(candidates) > 1:
            return None, ("有多个被最终门禁阻塞的模块，请指定一个："
                          + ", ".join(sorted(candidates)))
        module = candidates[0]
    refusal = regate_refusal(root, modules[module])
    if refusal:
        return None, f"模块 {module} 不能重跑门禁：{refusal}"
    return module, None


def _run_gate(root, key, repos):
    """One engine gate run for a module, under the caller's lock:
    (run-history end, error or None)."""
    missing = missing_test_executables(repos)
    if missing:
        return "regate_error", (
            f"最终门禁要用的 {', '.join(missing)} 在当前运行环境的 PATH 里"
            f"找不到，未重跑。守护进程不读 shell profile：把它所在目录"
            f"加进 launchd plist 的 PATH 并重新加载")
    try:
        c = subprocess.run(_engine_cmd("gate", "--root", root, key),
                           capture_output=True, text=True,
                           timeout=COMMIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return "regate_error", "gate 命令超时"
    try:
        result = json.loads(c.stdout or "")
    except json.JSONDecodeError:
        # a crashed engine must not read as "gate ran, nothing to say"
        tail = ((c.stderr or c.stdout or "").strip() or "no output"
                ).splitlines()[-1][:300]
        return "regate_error", f"gate 子进程崩溃 (exit {c.returncode}): {tail}"
    if result.get("error"):
        return "regate_error", result["error"]
    return ("regate_synced" if result.get("status") == "SYNCED"
            else "regate_blocked"), None


def regate_requirement(name, module=None):
    """Re-run only the final gate of one gate-blocked module. No agent step:
    a green gate takes the module straight to SYNCED."""
    req = next((r for r in _read_registry() if r.get("name") == name), None)
    if not req:
        return {"error": f"Requirement not registered: {name}"}
    root = req["root"]
    state = _read_state(root)
    key, error = resolve_regate_module(state, module, root)
    if error:
        return {"error": error}
    if not acquire_lock(root):
        return {"error": f"Requirement already running (lock held): {root}"}
    start = time.time()
    end, error, user_id = "regate_error", None, None
    try:
        try:
            entry = _find_entry(load_pending(), name)
            user_id = entry.get("approved_by") if entry else None
        except (OSError, ValueError):
            pass
        notify_text(f"[调度] 开始重跑门禁 {md_bold(name)} · {key}", user_id)
        _log(f"regate {name}: start {key}")
        end, error = _run_gate(
            root, key, module_repo_roots(root, state["modules"][key]))
        _log(f"regate {name}: {end}" + (f" ({error})" if error else ""))
        if end == "regate_synced":
            record_score_calibration(name, root, key, "synced")
        if error:
            return {"requirement": name, "module": key, "error": error}
        return {"requirement": name, "module": key,
                "end": end.removeprefix("regate_")}
    finally:
        release_lock(root)
        finished_at = time.time()
        _record_run(name, end, 0, start, finished_at)
        base = f"[调度] {md_bold(name)} "
        if end == "regate_synced":
            message = (f"{base}{md_color('重跑门禁通过', 'info')}：模块 {key} "
                       f"已同步 SYNCED，耗时 {int((finished_at - start) // 60)} 分钟")
        elif end == "regate_blocked":
            m = (_read_state(root) or {}).get("modules", {}).get(key, {})
            message = (f"{base}{md_color('重跑门禁未通过', 'warning')}\n"
                       + _blocked_module_lines(key, m))
        else:
            message = (f"{base}{md_color('重跑门禁失败', 'warning')}："
                       f"{error or '未知错误'}。模块 {key} 仍为阻塞")
        notify_text(message, user_id)


def remove_module(name, module):
    """Remove one module from a requirement: archive spec, drop state entry.

    Returns {"module": key, "backup": path} or {"error": ...}.
    """
    req = next((r for r in _read_registry() if r.get("name") == name), None)
    if not req:
        return {"error": f"Requirement not registered: {name}"}
    root = req["root"]
    if is_locked(root):
        return {"error": f"需求「{name}」正在执行中，请等结束后再删除模块"}
    sm = StateManager(root)
    state = sm.load()
    modules = state.get("modules", {})
    if module in modules:
        key = module
    else:
        matches = [k for k in modules if k.rsplit("/", 1)[-1] == module]
        if len(matches) == 1:
            key = matches[0]
        elif len(matches) > 1:
            return {"error": (f"模块名 {module} 对应多个模块"
                              f"（{'、'.join(sorted(matches))}），请用完整 key")}
        else:
            return {"error": (f"找不到模块 {module}（可用："
                              + (", ".join(sorted(modules)) or "无") + "）")}
    m = modules[key]
    spec_path = derive_spec_path(m.get("change_id", ""),
                                 m.get("module_name", ""), root)
    backup_path = None
    if os.path.exists(spec_path):
        backup_dir = os.path.join(root, ".loop", "backup")
        os.makedirs(backup_dir, exist_ok=True)
        backup_path = os.path.join(
            backup_dir,
            f"spec-{m.get('module_name', key)}-{int(time.time())}.md")
        shutil.move(spec_path, backup_path)
    StateManager.remove_module(state, key)
    sm.save(state)
    _log(f"module-remove {name} {key} backup={backup_path or 'none'}")
    return {"module": key, "backup": backup_path,
            "was_synced": bool(m.get("ever_synced"))}


def _prepare_only_action(root, module, action, force=False):
    """Pin one module to `action` for a single-step run (score-only).

    Validation lives in resolve_score_module; this adds the same-hash cache
    check and the checkpoint write. Returns {"module": key}, {"module": key,
    "cached": entry} or {"error": ...}.
    """
    sm = StateManager(root)
    state = sm.load()
    module, err = resolve_score_module(state, module)
    if err:
        return {"error": err}
    if not force:
        hit = score_cache_entry(root, state, module)
        if hit:
            return {"module": module, "cached": hit}
    StateManager.set_current(state, module, action)
    sm.save(state)
    return {"module": module}


def run_requirement(name, module=None, only_action=None, force=False,
                    skip_precheck=False):
    """Execute one requirement (or a single module) to completion:
    next → qodercli → commit.

    only_action pins the run to a single action (e.g. SCORE) and stops right
    after its commit — no approval, no MAKER chain. force re-scores even when
    the spec bytes are unchanged. SCORE runs a deterministic consistency
    precheck first unless skip_precheck is set.
    """
    req = next((r for r in _read_registry() if r.get("name") == name), None)
    if not req:
        return {"error": f"Requirement not registered: {name}"}
    root = req["root"]
    if _has_pending_gray_drafts(root):
        # Same gate approve() and dispatch() apply. machine.next() cannot use
        # _gray_resume while drafts are pending, so an ungated run falls back
        # to the status entry and replays the whole chain from SCORE.
        _log(f"run {name}: blocked by pending gray drafts")
        return {"error": (
            f"{name} 有灰名单草稿待裁决，未执行。先跑 "
            f"loop_engine resolve-draft --root <root> <id> accept|reject"
            f"（或在聊天里回复裁决）再执行")}
    if not acquire_lock(root):
        return {"error": f"Requirement already running (lock held): {root}"}
    if only_action:
        prep = _prepare_only_action(root, module, only_action, force=force)
        if "error" in prep:
            release_lock(root)
            return prep
        if prep.get("cached"):
            release_lock(root)
            return {"requirement": name, "steps": 0, "end": "score_cached",
                    "message": score_cached_text(name, prep["cached"]),
                    "cached": prep["cached"]}
        module = prep["module"]
    user_id = None
    try:
        try:
            entry = _find_entry(load_pending(), name)
            user_id = entry.get("approved_by") if entry else None
        except (OSError, ValueError):
            pass
        start = time.time()
        verb = "评分" if only_action else "执行"
        notify_text(f"[调度] 开始{verb} {md_bold(name)} ({root})", user_id)
        _log(f"run {name}: start ({root})")
    except BaseException:
        # The run loop's finally is not reached when setup itself fails.
        release_lock(root)
        raise
    try:
        steps = 0
        same_action = 0
        last_action = None
        retries = 0
        failure_detail = None
        prev_result = None  # previous step's result.md content, fed to next step
        end = "max_steps"
        precheck_findings = []
        missing = [] if only_action else missing_test_executables(
            _bound_repos(root))
        if missing:
            failure_detail = (
                f"最终门禁要用的 {', '.join(missing)} 在当前运行环境的 PATH 里"
                f"找不到，未开始执行。守护进程不读 shell profile：把它所在目录"
                f"加进 launchd plist 的 PATH 并重新加载")
            _log(f"run {name}: preflight failed, missing {missing}")
            end = "preflight_failed"
            return {"requirement": name, "steps": 0, "end": end,
                    "error": failure_detail}
        while steps < MAX_TOTAL_STEPS:
            failure_detail = None  # don't leak a retried step's error into a later failure notice
            precheck_findings = []
            step_start = time.monotonic()
            try:
                r = subprocess.run(
                    _engine_cmd("next", "--root", root,
                                *(["--module", module] if module else [])),
                    capture_output=True, text=True,
                    timeout=QUICK_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                _log(f"run {name}: next timed out")
                end = "qodercli_failed"
                failure_detail = "next 命令超时"
                break
            try:
                directives = json.loads(r.stdout or "{}")
            except json.JSONDecodeError:
                _log(f"run {name}: invalid next output")
                end = "bad_next_output"
                break
            action = directives.get("action")
            if action == "IDLE":
                end = "idle"
                break
            if only_action and action != only_action:
                _log(f"run {name}: next action {action} != {only_action}, "
                     f"stopping")
                end = "unexpected_action"
                failure_detail = f"当前下一步是 {action}，不是 {only_action}"
                break
            if action == last_action:
                same_action += 1
                if same_action >= MAX_SAME_ACTION:
                    _log(f"run {name}: action {action} repeated "
                         f"{same_action} times, stopping")
                    end = "repeat_limit"
                    break
            else:
                same_action = 1
                last_action = action
            _log(f"run {name}: step {steps + 1} action={action} "
                 f"module={directives.get('module', '-')}")
            if action == SCORE and not skip_precheck:
                spec_path = (directives.get("directives") or {}).get("spec_path")
                if spec_path and os.path.isfile(spec_path):
                    precheck_findings = spec_consistency.check(spec_path)
                if precheck_findings:
                    failure_detail = spec_consistency.format_findings(
                        precheck_findings)
                    _log(f"run {name}: SCORE precheck failed with "
                         f"{len(precheck_findings)} finding(s): "
                         f"{json.dumps(precheck_findings, ensure_ascii=False)}")
                    end = "precheck_failed"
                    break
            payload = directives
            if prev_result is not None:
                payload = dict(directives)
                inner = dict(payload.get("directives", {}))
                inner = {**inner, "context": {
                    **inner.get("context", {}),
                    "previous_result": prev_result}}
                payload["directives"] = inner
            # session id stable per (root, module_key): non-SCORE steps share
            # a session so exploration carries across MAKER → CHECKER. A
            # non-SCORE retry gets an attempt-scoped id so the failed attempt's
            # context cannot bias the replay. SCORE always uses a fresh
            # session: it must judge the spec independently, and a reused
            # session anchors on its prior scores (first sample kept
            # returning 100).
            module_key = directives.get("module") or "global"
            if action == SCORE:
                sid = str(uuid.uuid4())
            elif retries > 0:
                sid = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                     f"{root}:{module_key}:retry{retries}"))
            else:
                sid = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                     f"{root}:{module_key}"))
            result_path = os.path.join(root, ".loop", "result.md")
            archive_path = os.path.join(root, ".loop", f"result-{action}.md")
            try:
                # A failed spawn can leave a valid-looking result for an empty retry.
                for stale in (result_path, archive_path):
                    if os.path.exists(stale):
                        os.unlink(stale)
                (sys_prompt, user_text), secrets = agent_cli.redact_secrets(
                    LOOP_AGENT_PROMPT, json.dumps(payload))
                cmd = agent_cli.build_cmd(root, sid, sys_prompt, user_text,
                                          action)
                # cwd=root: the codegraph MCP child inherits this process's OS
                # cwd (not the CLI's --cwd), so leaving it unset makes the MCP
                # server boot in the daemon's loop_engine dir and index the
                # wrong repo. Pin the OS cwd to the target project root.
                q = subprocess.run(
                    cmd, cwd=root, env={**os.environ, **secrets},
                    capture_output=True, text=True,
                    timeout=STEP_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                # subprocess.run already killed the hung child; the step
                # replays idempotently through the same retry path
                _log(f"run {name}: qodercli timed out after "
                     f"{STEP_TIMEOUT_SECONDS // 3600}h")
                failure_detail = f"步骤超时（>{STEP_TIMEOUT_SECONDS // 3600} 小时）"
                if retries < MAX_FAILURE_RETRIES:
                    retries += 1
                    _log(f"run {name}: retrying step (retry {retries})")
                    continue
                end = "qodercli_failed"
                break
            if q.returncode != 0:
                _log(f"run {name}: qodercli exited {q.returncode}")
                failure_detail = (q.stderr or "").strip() or f"exit {q.returncode}"
                if retries < MAX_FAILURE_RETRIES:
                    retries += 1
                    _log(f"run {name}: retrying step (retry {retries})")
                    continue  # state unchanged — same step replays idempotently
                end = "qodercli_failed"
                break
            # The agent's own words are the only explanation left once it exits
            # 0 but its output is rejected. Log tail only, never failure_detail:
            # the repair turn resumes the same session, and re-reading its own
            # prose anchors the model on repeating it instead of re-deriving.
            agent_tail = " | ".join(
                (q.stdout or "").strip().splitlines()[-3:])[:400]
            # format errors are repaired in place (resume the same LLM
            # session to rewrite result.md) before falling back to a full
            # step replay; semantic errors skip straight to the retry path
            format_repairs = 0
            bad_commit_output = False
            while True:
                # Commit clears the file, including on a successful repair.
                result_text = ""
                if os.path.exists(result_path):
                    with open(result_path) as f:
                        result_text = f.read()
                    try:
                        with open(archive_path, "w") as f:
                            f.write(result_text)
                    except OSError:
                        pass
                try:
                    c = subprocess.run(_engine_cmd("commit", "--root", root),
                                       capture_output=True, text=True,
                                       timeout=COMMIT_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    _log(f"run {name}: commit timed out")
                    commit = {"error": "commit 超时"}
                    break
                # a crashed commit (torn code state, ImportError, etc.)
                # exits non-zero with empty stdout; treating that as an
                # empty dict would read as "committed, no next action"
                # and silently strand the module mid-step
                _out = (c.stdout or "").strip()
                _err = (c.stderr or "").strip()
                if c.returncode != 0 or not _out:
                    tail = ((_err or _out or "no output")
                            .splitlines()[-1])[:300]
                    _log(f"run {name}: commit crashed "
                         f"(exit {c.returncode}): {tail}")
                    commit = {"error": f"commit 子进程崩溃 "
                              f"(exit {c.returncode}): {tail}"}
                    break
                try:
                    commit = json.loads(c.stdout)
                except json.JSONDecodeError:
                    _log(f"run {name}: invalid commit output")
                    end = "bad_commit_output"
                    bad_commit_output = True
                    break
                if "error" not in commit:
                    break
                _log(f"run {name}: commit error: {commit['error']}")
                failure_detail = commit["error"]
                if not failure_detail.startswith("Output format error: "):
                    break
                if format_repairs >= MAX_FORMAT_REPAIRS:
                    _log(f"run {name}: format repair exhausted "
                         f"({format_repairs})")
                    break
                format_repairs += 1
                _log(f"run {name}: repairing result.md (repair "
                     f"{format_repairs})")
                if not _repair_result(root, sid, failure_detail, action):
                    break
            if bad_commit_output:
                break
            if "error" in commit:
                _log(f"run {name}: commit error: {commit['error']}"
                     + (f" [agent output: {agent_tail}]" if agent_tail else ""))
                failure_detail = commit["error"]
                if retries < MAX_FAILURE_RETRIES:
                    retries += 1
                    _log(f"run {name}: retrying step (retry {retries})")
                    continue
                end = "commit_error"
                break
            if action == SCORE and commit.get("score_sample") == 1:
                retries = 0
                same_action = 0
                _log(f"run {name}: SCORE sample 1 validated and staged; "
                     f"collecting sample 2 in a fresh session")
                continue
            steps += 1
            retries = 0  # per-step retry counter, sid formula depends on it
            # before the progress notify: a red final test run still returns
            # next_action=_SYNCED_, so status is the only trustworthy signal
            if commit.get("status") == BLOCKED:
                mkey = commit.get("module") or module_key
                m = (_read_state(root) or {}).get("modules", {}).get(mkey, {})
                _log(f"run {name}: module {mkey} BLOCKED, notifying")
                record_score_calibration(name, root, mkey, "blocked")
                notify_text(
                    f"[调度] {md_bold(name)} 第 {steps} 步 {action} 后进入阻塞\n"
                    + _blocked_module_lines(mkey, m), user_id)
                end = "no_advance"
                break
            if commit.get("next_action") == "_SYNCED_":
                record_score_calibration(
                    name, root, commit.get("module") or module_key, "synced")
            if only_action:
                # score < threshold commits with next_action=None; that is a
                # finished score, not a stalled run
                end = "score_done" if only_action == SCORE else "done"
                break
            if not commit.get("next_action"):
                _log(f"run {name}: no state advance, stopping")
                end = "no_advance"
                break
            step_min = max(1, int((time.monotonic() - step_start) // 60))
            notify_text(f"[调度] {md_bold(name)} 第 {steps} 步 {action} 完成"
                        f"（{step_min} 分钟 · 模块 {module_key.rsplit('/', 1)[-1]}）→ "
                        f"{commit['next_action'].strip('_')}", user_id)
            if commit.get("next_action") == "_GRAY_LIST_":
                _log(f"run {name}: gray-listed, stopping for human review")
                end = "gray_list"
                break
            prev_result = result_text
        _log(f"run {name}: finished ({end}) after {steps} step(s)")
        result = {"requirement": name, "steps": steps, "end": end}
        if end == "precheck_failed":
            result["findings"] = precheck_findings
            result["error"] = failure_detail
        return result
    finally:
        if end == "gray_list":
            _update_pending(name, _reset_attempts)
        release_lock(root)
        if end != "gray_list" and not only_action:
            # a score-only run must not consume an approval granted earlier
            # for full execution
            _clear_approval(name)
        finished_at = time.time()
        elapsed_min = int((finished_at - start) // 60)
        _record_run(name, end, steps, start, finished_at)
        notify_text(
            _end_message(name, end, steps, elapsed_min, failure_detail, root,
                         module, only_action),
            user_id)


def dispatch(entries, max_concurrency=2):
    """Fork 'run' subprocesses for approved auto-executable entries."""
    forked = []
    running = running_count()
    for entry in entries:
        if not entry.get("approved") or not _entry_auto_exec(entry):
            continue
        root = entry.get("root")
        if running >= max_concurrency:
            _log(f"dispatch: skip {entry['requirement']} — "
                 f"concurrency limit {max_concurrency}")
            continue
        if is_locked(root):
            _log(f"dispatch: skip {entry['requirement']} — lock held")
            continue
        if _has_pending_gray_drafts(root):
            _log(f"dispatch: skip {entry['requirement']} — pending gray drafts")
            continue
        state = _update_pending(entry["requirement"], _bump_attempt)
        if state is not None and state.get("suspended"):
            _log(f"dispatch: {entry['requirement']} suspended after "
                 f"{MAX_AUTO_RETRIES} unclean runs")
            notify_text(
                f"[调度] {md_bold(entry['requirement'])} 连续 "
                f"{MAX_AUTO_RETRIES} 次未正常结束，已暂停自动执行。"
                f"修复后回复「批准执行 {entry['requirement']}」重试",
                entry.get("approved_by"))
            continue
        pin = entry.get("module")
        with open(LOG_PATH, "a") as logf:
            proc = subprocess.Popen(
                _engine_cmd("run", entry["requirement"],
                            *(["--module", pin] if pin else [])),
                stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
        _log(f"dispatch: forked run for {entry['requirement']}"
             f"{f' (module {pin})' if pin else ''} (pid {proc.pid})")
        forked.append(entry["requirement"])
        running += 1
    return forked
