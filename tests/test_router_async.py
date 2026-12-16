"""Tests for router async dispatch (all messages go through LLM)."""
import datetime
import json
import os
import sys
import threading
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from wecom_server.router import dispatch


@pytest.fixture(autouse=True)
def _isolate_recent_activity():
    """_recent_activity is a module global; clear it between tests so one
    test's touched requirement can't steer another's keyword-less reply."""
    from wecom_server import router
    router._recent_activity.clear()
    yield
    router._recent_activity.clear()


def test_dispatch_always_returns_callable():
    """All messages return callable (async LLM path)."""
    assert callable(dispatch("查状态", [], "/tmp"))
    assert callable(dispatch("批准", [], "/tmp"))
    assert callable(dispatch("随便说点什么", [], "/tmp"))
    assert callable(dispatch("", [], "/tmp"))


def test_system_prompt_has_prd_bootstrap_rules():
    """G prompt must reference skill files for PRD registration + bootstrap."""
    from wecom_server import router

    assert "requirement-register" in router._LLM_SYSTEM_PROMPT
    assert "spec-session" in router._LLM_SYSTEM_PROMPT
    assert "troubleshoot/SKILL.md" in router._LLM_SYSTEM_PROMPT, \
        "G must route runtime troubleshooting to the troubleshoot skill"
    assert "ACCESS_DENIED is per database" in router._LLM_SYSTEM_PROMPT, \
        "G must not generalize a per-database denial to the whole instance"
    assert "dgate_find_table.py" in router._LLM_SYSTEM_PROMPT, \
        "G must locate tables via the grant-scoped helper"
    assert "manual-loop" not in router._LLM_SYSTEM_PROMPT, \
        "manual-loop skill deprecated, prompt should not reference it"
    assert "__JSON_ACTION__" in router._LLM_SYSTEM_PROMPT
    assert "spec_result" in router._LLM_SYSTEM_PROMPT
    assert "MUST append __JSON_ACTION__" in router._LLM_SYSTEM_PROMPT, \
        "G must be required to emit spec_result in the SAME reply after editing spec.md"
    assert "spec_result MANDATORY" in router._LLM_SYSTEM_PROMPT, \
        "Actions list must mark spec_result as mandatory exception after spec edits"
    assert "未生效" in router._LLM_SYSTEM_PROMPT and \
        "modules[key].spec_hash" in router._LLM_SYSTEM_PROMPT, \
        "G must verify hash evidence before claiming a registration is 未生效"
    assert "set-project-root" in router._LLM_SYSTEM_PROMPT and \
        "project_roots" in router._LLM_SYSTEM_PROMPT, \
        "G must guide module-repo binding for unbound modules"
    assert "Change boundary" in router._LLM_SYSTEM_PROMPT, \
        "G must know all code changes go through spec-session, no bugfix exception"
    assert "grill-me" in router._LLM_SYSTEM_PROMPT, \
        "G must drive the spec-session + grill-me flow itself, not bounce back"
    assert "one --print turn" in router._LLM_SYSTEM_PROMPT, \
        "G must know each message is one-shot; never launch background agents"
    assert "Bash|Edit|Write" in router._audit_settings(), \
        "G sessions must audit-trail every Edit/Write"


def test_system_prompt_binds_status_claims_to_live_facts():
    """G answered a 提交推送代码 request from a 4-month resumed session: it
    called a module SYNCED at 13:34 'READY, 未实现' and advised against pushing
    verified code, while the injected block was already correct. gray_list /
    score_view already prove the fix shape — the backend owns the fact, the
    model may not narrate it from memory."""
    from wecom_server import router

    p = router._LLM_SYSTEM_PROMPT
    assert "Status authority rule" in p
    assert "never from earlier turns" in p, \
        "G must be told a resumed session's status memories are superseded"
    assert "THIS turn" in p, \
        "G must read live state in the current turn before asserting status"
    assert "提交推送代码" in p, \
        "the concrete failure (volunteering stale review gaps) must be named"
    assert "View requests (灰名单/评分详情) still MUST use their own action" in p, \
        "the new rule must not license reading state.json for view requests"


def test_audit_settings_include_mr_guard_when_present(tmp_path):
    """WeCom --settings must carry the MR target-branch guard next to the
    audit hook: whether --settings merges or replaces user settings must not
    decide if `git push -o merge_request.create` can still default to master."""
    from wecom_server import router
    guard = tmp_path / "mr-target-branch.sh"
    guard.write_text("#!/bin/bash\nexit 0\n")
    orig = router._MR_GUARD_HOOK
    try:
        router._MR_GUARD_HOOK = str(guard)
        payload = router._audit_settings()
        assert "Bash|Edit|Write" in payload
        assert "mr-target-branch.sh" in payload
        # The CLI ignores a group-level "if" (all hooks run on every Bash),
        # and a per-hook glob anchored at the command start misses
        # 'cd … && glab mr create'. The script's own regex is the gate.
        assert '"if"' not in payload
        assert "mcp__gitlab__create_merge_request" in payload and \
            "mcp__gitlab__update_merge_request" in payload
        # 延迟加载的 MCP 工具实际以 mcp_call 元工具调用，matcher 必须覆盖它，
        # 否则真实被调用的工具名（mcp_call）不匹配任何注册项（MR!669 事故）。
        assert "mcp_call" in payload
    finally:
        router._MR_GUARD_HOOK = orig


def test_audit_settings_without_mr_guard(tmp_path):
    """Missing guard file degrades to audit-only, never breaks the payload."""
    from wecom_server import router
    orig = router._MR_GUARD_HOOK
    try:
        router._MR_GUARD_HOOK = str(tmp_path / "missing.sh")
        payload = router._audit_settings()
        assert "Bash|Edit|Write" in payload
        assert "mr-target-branch.sh" not in payload
        assert "mcp__gitlab__create_merge_request" not in payload
    finally:
        router._MR_GUARD_HOOK = orig


_CLOSED_ENTRY = {"name": "req", "root": "/tmp/x",
                 "status": "CLOSED", "closed_at": "2026-10-15"}


def test_closed_requirement_uses_main_spec_session(tmp_path, monkeypatch):
    """A CLOSED requirement no longer gets the canned reply: it enters a
    separate main-spec session with a closed-context card, not the stale
    worktree/loop session."""
    from wecom_server import router
    root = tmp_path / "req"
    root.mkdir()
    spec = tmp_path / "openspec" / "specs" / "req"
    spec.mkdir(parents=True)
    (spec / "spec.md").write_text("# main spec")
    entry = dict(_CLOSED_ENTRY, root=str(root),
                 projects=[{"name": "svc", "source": str(tmp_path)}])
    routed = {}
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        routed.__setitem__("req", req) or
                        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    fake_run, state = _fake_llm_sequence(["【req】主 spec 说明"])
    monkeypatch.setattr(router.subprocess, "run", fake_run)

    fn = dispatch("req 现在什么状态", [entry], "/tmp", "u1")
    reply = fn()

    assert routed["req"] == "closed:req"
    prompt = state["inputs"][0]
    specs_dir = tmp_path / "openspec" / "specs"
    assert "已合入主库" in prompt and str(specs_dir) in prompt
    assert "本需求的相关背景文件路径" not in prompt
    assert "【req · 已结项】" in reply
    assert "主 spec 说明" in reply


def test_closed_requirement_without_main_spec_falls_back(tmp_path, monkeypatch):
    from wecom_server import router
    root = tmp_path / "req"
    root.mkdir()
    entry = dict(_CLOSED_ENTRY, root=str(root))
    routed = {}
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        routed.__setitem__("req", req) or
                        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    fake_run, state = _fake_llm_sequence(["【req】基于 worktree 回答"])
    monkeypatch.setattr(router.subprocess, "run", fake_run)

    fn = dispatch("req 现在什么状态", [entry], "/tmp", "u1")
    fn()

    assert routed["req"] == "req"
    assert "主 spec 未找到" in state["inputs"][0]


def test_closed_requirement_fallback_not_hijacked(monkeypatch):
    """A nameless message that falls back to a CLOSED requirement via the
    recent session still reaches G (post-close ops such as committing the
    main specs); the action gate keeps approve/spec_result frozen."""
    from wecom_server import router
    monkeypatch.setattr(router, "_recent_requirement", lambda uid: "req")
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply("好的，正在提交推送主 spec"))
    fn = dispatch("提交推送spec文件", [_CLOSED_ENTRY], "/tmp", "u1")
    reply = fn()
    assert "如确需恢复" not in reply
    assert "提交推送" in reply


def test_closed_requirement_named_cleanup_reaches_llm(monkeypatch):
    """Named worktree-cleanup intent on a CLOSED requirement reaches G; the
    command's own gates and the action gates still enforce the freeze."""
    from wecom_server import router
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply("worktree 清理完成：src（本地分支保留）"))
    fn = dispatch("清理 req 的 worktree", [_CLOSED_ENTRY], "/tmp", "u1")
    assert fn.requirement == "req"
    reply = fn()
    assert "清理完成" in reply


def test_closed_requirement_blocks_mutating_actions():
    """Bedrock freeze: approve/run_spec/spec_result/adjudicate on a CLOSED
    requirement are rejected in _dispatch_json_action no matter how the
    message was routed (det match, recent fallback, classifier)."""
    from wecom_server import router
    registry = [_CLOSED_ENTRY]
    for payload in (
        {"action": "approve", "requirement": "req"},
        {"action": "run_spec", "requirement": "req", "module": "c/m"},
        {"action": "spec_result", "requirement": "req", "module": "c/m"},
        {"action": "adjudicate", "requirement": "req", "target": "1",
         "decision": "accept"},
    ):
        reply = router._dispatch_json_action(payload, registry, "/tmp", "u1")
        assert "已结项" in reply and "拦截" in reply, payload["action"]


def test_closed_requirement_allows_readonly_actions():
    """Read-only actions stay available post-close."""
    from wecom_server import router
    registry = [_CLOSED_ENTRY]
    reply = router._dispatch_json_action(
        {"action": "history", "requirement": "req"}, registry, "/tmp", "u1")
    assert "已结项" not in reply


def test_state_snapshot_lists_closed_requirements(tmp_path):
    """CLOSED requirements appear in the shared snapshot with their main-spec
    location; reading them must not require a state.json read."""
    from wecom_server import router
    reg = [dict(_CLOSED_ENTRY, root=str(tmp_path))]
    snap = router._system_state_snapshot(reg)
    assert "已结项" in snap
    assert "2026-10-15" in snap
    assert "openspec/specs" in snap


def _fake_llm_reply(stdout):
    def fake_run(cmd, **kwargs):
        if any("qodercli" in part for part in cmd):
            return types.SimpleNamespace(stdout=stdout, returncode=0)
        return types.SimpleNamespace(stdout="", stderr="", returncode=1)
    return fake_run


def _fake_llm_sequence(replies):
    """fake_run returning replies in call order; records prompts."""
    state = {"inputs": [], "calls": 0}

    def fake_run(cmd, **kwargs):
        if any("qodercli" in part for part in cmd):
            state["inputs"].append(kwargs.get("input", ""))
            idx = state["calls"]
            state["calls"] += 1
            return types.SimpleNamespace(
                stdout=replies[min(idx, len(replies) - 1)], returncode=0)
        return types.SimpleNamespace(stdout="", stderr="", returncode=1)
    return fake_run, state


def _seed_spec_snapshot(snap_dir, session_id, module, ts=None):
    snap_dir.mkdir(parents=True, exist_ok=True)
    if ts is None:
        ts = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
    path = snap_dir / f"{ts}-{session_id}-{module}.md"
    path.write_text("# pre-edit")
    return str(path)


def test_workspace_snapshot_injects_roots(monkeypatch, tmp_path):
    """workspace.json tells the bot where source repos and worktrees live."""
    from wecom_server import router
    path = tmp_path / "workspace.json"
    path.write_text(json.dumps({
        "repo_roots": ["~/IdeaProjects", "~/fluxProjects"],
        "worktree_root": "~/loop-work"}))
    monkeypatch.setattr(router, "_WORKSPACE_PATH", str(path))

    snap = router._workspace_snapshot()
    assert os.path.expanduser("~/IdeaProjects") in snap
    assert os.path.expanduser("~/fluxProjects") in snap
    assert os.path.expanduser("~/loop-work") + "/<需求名>" in snap
    assert "只读" in snap
    assert "跨多个仓库" in snap
    assert "无需再" in snap and "确认" in snap
    assert "列出候选" in snap
    assert "codegraph sync" in snap and "不执行 sync" in snap


def test_workspace_snapshot_absent_is_empty(monkeypatch, tmp_path):
    """No config file means no prompt section (unchanged behavior)."""
    from wecom_server import router
    monkeypatch.setattr(router, "_WORKSPACE_PATH", str(tmp_path / "none.json"))
    assert router._workspace_snapshot() == ""


def test_dispatch_prompt_includes_workspace_roots(monkeypatch, tmp_path):
    """The workspace section reaches the actual LLM prompt."""
    from wecom_server import router
    path = tmp_path / "workspace.json"
    path.write_text(json.dumps({"repo_roots": ["~/IdeaProjects"],
                                "worktree_root": "~/loop-work"}))
    monkeypatch.setattr(router, "_WORKSPACE_PATH", str(path))
    monkeypatch.setattr(router, "_detect_requirement", lambda msg, reg: None)
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("sid", True))
    fake, state = _fake_llm_sequence(["【通用】好的"])
    monkeypatch.setattr(router.subprocess, "run", fake)

    fn = dispatch("帮我整理一下上海自动化的整体逻辑设计", [], "/tmp", "u1")
    fn()
    assert os.path.expanduser("~/IdeaProjects") in state["inputs"][0]


def test_recent_requirement_returns_most_recent(monkeypatch):
    """Most recently touched requirement wins for a user."""
    from wecom_server import router
    t = [1000.0]
    monkeypatch.setattr(router.time, "time", lambda: t[0])
    router._recent_activity.clear()
    router._touch_recent("u1", "reqA")
    t[0] = 1001.0
    router._touch_recent("u1", "reqB")
    t[0] = 1002.0
    assert router._recent_requirement("u1") == "reqB"


def test_global_turn_wins_over_older_requirement(monkeypatch):
    """A global turn overwrites older requirement affinity so the next
    keywordless reply continues the global conversation."""
    from wecom_server import router
    t = [1000.0]
    monkeypatch.setattr(router.time, "time", lambda: t[0])
    router._recent_activity.clear()
    router._touch_recent("u1", "reqA")
    t[0] = 1001.0
    router._touch_recent("u1", None)
    t[0] = 1002.0
    assert router._recent_requirement("u1") == router._FOCUS_GLOBAL


def test_recent_requirement_expires(monkeypatch):
    """Stale activity (older than _RECENT_WINDOW) is ignored."""
    from wecom_server import router
    t = [1000.0]
    monkeypatch.setattr(router.time, "time", lambda: t[0])
    router._recent_activity.clear()
    router._touch_recent("u1", "reqA")
    t[0] = 1000.0 + router._RECENT_WINDOW + 1
    assert router._recent_requirement("u1") is None


def test_recent_affinity_persists_across_restart(tmp_path):
    """Daemon restart reloads affinity from recent.json instead of losing it."""
    from wecom_server import router
    path = tmp_path / "recent.json"
    router.configure_recent(str(path))
    try:
        router._touch_recent("alice", "reqA", "aibot:g:wr1")
        router._recent_activity.clear()
        router.configure_recent(str(path))
        assert router._recent_requirement("alice", "aibot:g:wr1") == "reqA"
        assert (path.stat().st_mode & 0o777) == 0o600
    finally:
        router.configure_recent("")


def test_quote_text_does_not_steer_routing():
    """A quoted bot reply may name a requirement; only the current user text
    decides which requirement (if any) the message belongs to."""
    from wecom_server import router
    message = ("[引用消息]\n【req】已结项（2026-10-15）\n\n"
               "[当前消息]\n展开Step1的细节")
    fn = dispatch(message, [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1",
                  detect_text="展开Step1的细节")
    assert fn.requirement is None


def test_quoted_approval_does_not_authorize_action():
    """An approval phrase inside a quote is context, not user intent."""
    from wecom_server import router
    out = router._process_llm_reply(
        '__JSON_ACTION__ {"action":"approve","requirement":"req"}',
        "[引用消息]\n批准执行 req\n\n[当前消息]\n解释一下",
        "req", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1",
        approve_text="解释一下")
    assert "无法自动批准" in out


def test_recent_requirement_scoped_per_user(monkeypatch):
    """u1's recent activity does not leak to u2."""
    from wecom_server import router
    monkeypatch.setattr(router.time, "time", lambda: 1000.0)
    router._recent_activity.clear()
    router._touch_recent("u1", "reqA")
    assert router._recent_requirement("u2") is None


def test_adjudicate_rejected_without_user_decision_intent():
    """G read draft 26, was asked for advice, and emitted
    'adjudicate accept 26' anyway — the backend accepted it and restarted the
    round. A question must never authorize a state mutation."""
    from wecom_server import router
    out = router._process_llm_reply(
        '__JSON_ACTION__ {"action":"adjudicate","requirement":"req",'
        '"decision":"accept","target":"26"}',
        "草稿26怎么处理比较好", "req", [], "/tmp", "u1",
        approve_text="草稿26怎么处理比较好")
    assert "无法自动裁决" in out
    assert "接受" in out and "拒绝" in out


def test_adjudicate_intent_predicate():
    from wecom_server import router
    assert router._user_intends_adjudicate("接受 26")
    assert router._user_intends_adjudicate("拒绝 2 3")
    assert router._user_intends_adjudicate("全部接受")
    assert router._user_intends_adjudicate("接受全部")
    assert not router._user_intends_adjudicate("草稿26怎么处理")
    assert not router._user_intends_adjudicate("建议接受吗？")
    assert not router._user_intends_adjudicate("不要接受 26")
    assert not router._user_intends_adjudicate("")


def test_system_prompt_guards_adjudication_intent():
    """The prompt must say adjudicate needs an explicit user decision and must
    state the accept/reject → MAKER_FIX/ALIGN_DOCS mapping (G inverted it)."""
    from wecom_server import router
    p = router._LLM_SYSTEM_PROMPT
    assert "Adjudication rule" in p
    assert "怎么处理" in p
    assert "MAKER_FIX" in p and "ALIGN_DOCS" in p


def test_system_state_snapshot_lists_partial_modules(tmp_path):
    """PARTIAL modules carry their status; SYNCED ones are named as SYNCED
    (never listed among the unsynced)."""
    from wecom_server import router
    import json
    root = tmp_path / "proj"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "modules": {
            "c/a": {"status": "PARTIAL"},
            "c/b": {"status": "SYNCED"},
        }
    }))
    snap = router._system_state_snapshot([{"name": "reqA", "root": str(root)}])
    assert "reqA" in snap
    assert "c/a:PARTIAL" in snap
    assert "已 SYNCED b" in snap
    assert "c/b:" not in snap


def test_system_state_snapshot_names_the_synced_modules_too(tmp_path):
    """A SYNCED module used to be expressed by ABSENCE from the unsynced list,
    leaving room for a long resumed session to answer from stale memory (G
    called a module SYNCED at 13:34 'READY, 未实现' and advised against pushing
    verified code). Naming it makes the injected fact contradict that memory."""
    from wecom_server import router
    import json
    root = tmp_path / "proj"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "modules": {
            "c/pc-receipt-control": {"status": "SYNCED"},
            "c/rf-unbox-v2": {"status": "PARTIAL"},
        }
    }))
    snap = router._system_state_snapshot([{"name": "reqA", "root": str(root)}])
    assert "已 SYNCED pc-receipt-control" in snap
    assert "c/rf-unbox-v2:PARTIAL" in snap


def _snapshot_root(tmp_path):
    import json
    root = tmp_path / "proj"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps(
        {"modules": {"c/a": {"status": "PARTIAL"}}}))
    return str(root)


def test_system_state_snapshot_reports_a_held_lock_as_running(tmp_path):
    from wecom_server import router
    import scheduler
    root = _snapshot_root(tmp_path)
    assert scheduler.acquire_lock(root)
    try:
        snap = router._system_state_snapshot([{"name": "reqA", "root": root}])
    finally:
        scheduler.release_lock(root)
    assert "有任务在执行" in snap


def test_system_state_snapshot_does_not_trust_a_leftover_lock_file(tmp_path):
    """G read a stale .loop/lock as 'run in progress' and refused a run. The
    file outlives every run; only the kernel lock says whether one is live."""
    from wecom_server import router
    import os
    root = _snapshot_root(tmp_path)
    with open(os.path.join(root, ".loop", "lock"), "w") as f:
        f.write("12345")
    snap = router._system_state_snapshot([{"name": "reqA", "root": root}])
    assert "无任务在执行" in snap
    assert "有任务在执行" not in snap
    assert ".loop/lock" in snap, "G must be told the file itself proves nothing"


def test_system_state_snapshot_never_calls_unsynced_modules_synced(tmp_path):
    """Only PARTIAL used to count as unsynced, so a BLOCKED or READY module
    was reported to G as '全部已 SYNCED'."""
    from wecom_server import router
    import json
    root = tmp_path / "proj"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "modules": {
            "c/a": {"status": "BLOCKED"},
            "c/b": {"status": "READY"},
            "c/c": {"status": "SYNCED"},
        }
    }))
    snap = router._system_state_snapshot([{"name": "reqA", "root": str(root)}])
    assert "c/a:BLOCKED" in snap
    assert "c/b:READY" in snap
    assert "已 SYNCED c" in snap
    assert "已 SYNCED a" not in snap
    assert "已 SYNCED b" not in snap


def test_system_state_snapshot_lists_all_synced_unclosed(tmp_path):
    """A fully SYNCED but unclosed requirement is still listed as 未结项,
    so the snapshot never looks like only the closed ones exist."""
    from wecom_server import router
    import json
    root = tmp_path / "proj"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "modules": {
            "c/a": {"status": "SYNCED"},
            "c/b": {"status": "SYNCED"},
        }
    }))
    snap = router._system_state_snapshot([{"name": "reqA", "root": str(root)}])
    assert "reqA" in snap
    assert "未结项" in snap
    assert "全部 2 个模块已 SYNCED" in snap
    assert "c/a" not in snap


def test_system_state_snapshot_includes_pending(tmp_path, monkeypatch):
    """Pending entries carry requirement, trigger, approval state, modules."""
    from wecom_server import router
    import json
    import scheduler
    monkeypatch.setattr(scheduler, "PENDING_PATH", str(tmp_path / "pending.json"))
    (tmp_path / "pending.json").write_text(json.dumps({
        "pending": [{
            "requirement": "reqA",
            "trigger": "SPEC_CHANGED",
            "approved": False,
            "modules": [{"key": "c/a"}],
        }]
    }))
    snap = router._system_state_snapshot([])
    assert "待办 reqA" in snap
    assert "待批准" in snap
    assert "SPEC_CHANGED" in snap
    assert "c/a" in snap


def test_system_state_snapshot_all_synced(tmp_path, monkeypatch):
    """No pending work yields an explicit 'nothing pending' statement."""
    from wecom_server import router
    import scheduler
    monkeypatch.setattr(scheduler, "PENDING_PATH", str(tmp_path / "missing.json"))
    snap = router._system_state_snapshot([])
    assert "无待办变更" in snap
    assert "git" in snap, "must steer G away from git-history answers"


def test_dispatch_prompt_injects_state_snapshot(monkeypatch):
    """Every LLM dispatch prompt carries the shared system-state snapshot."""
    from wecom_server import router
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router, "_system_state_snapshot",
                        lambda registry: "\n\n【当前系统状态】FAKE-STATE")
    fake, state = _fake_llm_sequence(["普通回复"])
    monkeypatch.setattr(router.subprocess, "run", fake)
    fn = dispatch("查看 req 状态", [{"name": "req", "root": "/tmp/x"}],
                  "/tmp", "u1")
    reply = fn()
    assert "FAKE-STATE" in state["inputs"][0]


@pytest.mark.parametrize("backend", ["qodercli", "pi"])
def test_chat_uses_backend_skills_without_rewriting_user_text(backend, monkeypatch, tmp_path):
    import agent_cli
    from wecom_server import router

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOOP_ENGINE_AGENT_CLI", backend)
    binary = str(tmp_path / backend)
    monkeypatch.setattr(agent_cli, f"_{backend}_binary", lambda: binary)
    monkeypatch.setattr(agent_cli, f"_{backend}_model", lambda step=None: "")
    monkeypatch.setattr(router, "_get_session_id", lambda *args: ("fixture-sid", True))
    monkeypatch.setattr(router, "_system_state_snapshot", lambda registry: "FAKE-STATE")
    monkeypatch.setattr(router, "_SPEC_SNAP_DIR", str(tmp_path / "snaps"))
    inputs = []

    def fake_run(cmd, **kwargs):
        assert cmd[0] == binary
        inputs.append(kwargs["input"])
        return types.SimpleNamespace(stdout="普通回复", stderr="", returncode=0)

    monkeypatch.setattr(router.subprocess, "run", fake_run)
    message = "查看 req __SKILLS_DIR__ __MESSAGE__"
    dispatch(message, [{"name": "req", "root": str(tmp_path)}], str(tmp_path), "u1")()
    prompt = inputs[0]
    skills = agent_cli.skills_dir()
    assert f"{skills}/requirement-register/SKILL.md" in prompt
    assert prompt.count(f"{skills}/spec-session/SKILL.md") == 2
    assert f"User: {message}\n" in prompt
    assert prompt.count("__SKILLS_DIR__") == 1
    assert "FAKE-STATE" in prompt
    assert "~/.qoder/skills" not in prompt


@pytest.mark.parametrize("backend", ["qodercli", "pi"])
def test_installed_skills_resolve_siblings_without_production_registry(backend, monkeypatch, tmp_path):
    import agent_cli
    import cli
    from pathlib import Path

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOOP_ENGINE_AGENT_CLI", backend)
    monkeypatch.setattr(cli, "DATA_DIR", str(tmp_path / "data"))
    cli.cmd_self_install(types.SimpleNamespace())
    skills = Path(agent_cli.skills_dir())
    registration = skills / "requirement-register" / "SKILL.md"
    link = "../spec-session/SKILL.md"
    assert link in registration.read_text()
    spec_session = (registration.parent / link).resolve()
    assert spec_session.is_relative_to(tmp_path)
    content = spec_session.read_text()
    assert "loop_engine requirement-list" in content
    assert "~/.qoder/loop_engine/requirements.json" not in content
    assert "~/.qoder/skills" not in registration.read_text()
    assert "set-project-root" in registration.read_text(), \
        "registration skill must cover module-repo binding"


def test_unregistered_edits_uses_registered_hash(monkeypatch, tmp_path):
    """A recent snapshot alone must not re-fire the correction loop: the
    authoritative check is state.spec_hash vs the file on disk, so a module
    registered minutes ago is not reported again."""
    from wecom_server import router
    import spec_utils

    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    snap_dir = tmp_path / "snaps"
    for name in ("m1", "m2", "m3"):
        _seed_spec_snapshot(snap_dir, sid, name)
    monkeypatch.setattr(router, "_SPEC_SNAP_DIR", str(snap_dir))

    root = tmp_path / "req"
    modules = {}

    def add(name, text, registered):
        p = root / "openspec" / "changes" / "c" / "specs" / name / "spec.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        modules[f"c/{name}"] = {
            "change_id": "c", "module_name": name, "status": "PARTIAL",
            "spec_hash": (spec_utils.compute_spec_hash(str(p)) if registered
                          else "stale-hash")}

    add("m1", "m1 spec", registered=True)   # 已登记：不该再触发纠正
    add("m2", "m2 spec", registered=False)  # 编辑后未登记
    # m3 在快照里但 state 中不存在：新模块，未登记
    registry = [{"name": "req", "root": str(root)}]
    (root / ".loop").mkdir(parents=True, exist_ok=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "version": 1, "root_dir": str(root),
        "current": {"module": None, "action": None, "attempt": 0},
        "modules": modules, "gray_drafts": [], "trace": [],
        "audit_trail": []}))

    assert router._unregistered_edits(sid, "无动作", registry) == {"m2", "m3"}
    # 本轮回复里声明的登记即使 hash 尚未重读也不算缺失
    assert router._unregistered_edits(
        sid, '__JSON_ACTION__ {"action":"spec_result","requirement":"req",'
             '"module":"m1"}', registry) == {"m2", "m3"}
    assert router._unregistered_edits(
        sid, '__JSON_ACTION__ {"action":"spec_result","requirement":"req",'
             '"module":"m2"}', registry) == {"m3"}


def test_keywordless_reply_routes_to_recent_requirement(monkeypatch):
    """A short grill-me answer with no keyword routes to the recently
    active requirement session; the LLM classifier is never invoked."""
    from wecom_server import router

    routed = {}
    monkeypatch.setattr(router, "_detect_requirement",
                        lambda msg, reg: None)
    monkeypatch.setattr(router, "_recent_requirement",
                        lambda uid: "reqA")
    monkeypatch.setattr(router, "_classify_requirement",
                        lambda msg, reg: routed.__setitem__("classified", True) or "x")
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        routed.__setitem__("req", req) or ("sid", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply("【reqA】grill-me: 改动1 要加哪几列？"))

    fn = dispatch("加三列：planNo、confirmStatus",
                  [{"name": "reqA", "root": "/tmp/x"}], "/tmp", "u1")
    fn()
    assert routed.get("req") == "reqA"
    assert "classified" not in routed


def test_global_intent_message_stays_global(monkeypatch):
    """'看一下需求状态' is a cross-requirement question: it must NOT fall
    back to the recent requirement session (or the LLM classifier), so the
    reply prefix is 【通用】 instead of the last-touched requirement."""
    from wecom_server import router

    routed = {}
    monkeypatch.setattr(router, "_detect_requirement",
                        lambda msg, reg: None)
    monkeypatch.setattr(router, "_recent_requirement",
                        lambda uid: routed.__setitem__("recent", True) or "reqA")
    monkeypatch.setattr(router, "_classify_requirement",
                        lambda msg, reg: routed.__setitem__("classified", True) or "reqA")
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        routed.__setitem__("req", req) or ("sid", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply("【通用】当前所有需求均已同步。"))

    fn = dispatch("看一下需求状态",
                  [{"name": "reqA", "root": "/tmp/x"}], "/tmp", "u1")
    fn()
    assert routed.get("req") == "global"
    assert "recent" not in routed
    assert "classified" not in routed


def test_keywordless_reply_after_global_turn_stays_global(monkeypatch):
    """Answering the bot's global clarifying question must not resume an
    unrelated requirement session touched earlier in the same conversation."""
    from wecom_server import router

    routed = {}
    monkeypatch.setattr(router, "_detect_requirement",
                        lambda msg, reg: None)
    monkeypatch.setattr(router, "_recent_requirement",
                        lambda uid, key=None: router._FOCUS_GLOBAL)
    monkeypatch.setattr(router, "_classify_requirement",
                        lambda msg, reg: routed.__setitem__("classified", True) or "reqA")
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global", key=None:
                        routed.__setitem__("req", req) or ("sid", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply("【通用】请给出原始代码库路径。"))

    fn = dispatch("当前没有对应的需求，需要去原始代码库根据代码整理",
                  [{"name": "reqA", "root": "/tmp/x"}], "/tmp", "u1")
    fn()
    assert routed.get("req") == "global"
    assert "classified" not in routed


def test_global_intent_regex_does_not_catch_short_answers(monkeypatch):
    """Short grill-me answers and bare status questions (no requirement
    name) must keep routing to the recent requirement session."""
    from wecom_server import router

    for msg in ("可以", "改吧", "继续", "确认", "现在什么状态", "状态怎么样",
                "随便聊聊", "好"):
        assert not router._GLOBAL_INTENT_RE.search(msg), f"{msg!r} 不应是全局意图"
    for msg in ("看一下需求状态", "所有需求状态", "总览一下", "全部需求汇总",
                "各需求进度", "整体情况", "所有模块状态"):
        assert router._GLOBAL_INTENT_RE.search(msg), f"{msg!r} 应为全局意图"


def test_approve_prefix_executes(monkeypatch):
    """JSON approve action triggers real scheduler.approve + dispatch."""
    from wecom_server import router
    import scheduler

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"approve","requirement":"req"}\n好的，开始执行'))
    calls = {}
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None:
                        calls.__setitem__("approve", name) or 1)
    monkeypatch.setattr(scheduler, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(scheduler, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(scheduler, "dispatch",
                        lambda entries, max_concurrency=2:
                        calls.__setitem__("entries", entries) or ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    reply = fn()

    assert "已批准并开始执行" in reply
    assert calls["approve"] == "req"
    assert calls["entries"][0]["requirement"] == "req"


def test_approve_action_with_change_id_resolves_to_requirement(
        monkeypatch, tmp_path):
    """G sometimes emits the change id as the requirement
    (outbound-optimization-v1). The action must resolve it to the registered
    name instead of answering 没有找到需求 (real 2026-10-28 飞书 case)."""
    from wecom_server import router
    import scheduler

    root, _ = _make_spec_root(tmp_path)  # state has change id "chg1"
    calls = {}
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None:
                        calls.__setitem__("approve", name) or 1)
    monkeypatch.setattr(scheduler, "load_pending",
                        lambda: {"pending": [{
                            "requirement": "req", "trigger": "SPEC_CHANGED",
                            "modules": [{"key": "chg1/m1",
                                         "status": "PARTIAL"}]}]})
    monkeypatch.setattr(scheduler, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(scheduler, "dispatch",
                        lambda entries, max_concurrency=2:
                        calls.__setitem__("entries", entries) or ["req"])

    reply = router._process_llm_reply(
        '__JSON_ACTION__ {"action":"approve","requirement":"chg1"}\n已收到批准',
        "批准执行", "req", [{"name": "req", "root": root}], "/tmp", "u1")

    assert "没有找到需求" not in reply
    assert calls["approve"] == "req"
    assert calls["entries"][0]["requirement"] == "req"


def test_normalize_action_requirement_prefix_and_unknown(tmp_path):
    from wecom_server import router

    reg = [{"name": "outbound-optimization", "root": str(tmp_path)}]
    out = router._normalize_action_requirement(
        {"requirement": "outbound-optimization-v1"}, reg)
    assert out["requirement"] == "outbound-optimization"
    out = router._normalize_action_requirement({"requirement": "ghost"}, reg)
    assert out["requirement"] == "ghost"


def test_approve_unknown_requirement(monkeypatch):
    from wecom_server import router

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"approve","requirement":"ghost"}'))

    fn = dispatch("批准 ghost", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    reply = fn()

    assert "没有找到需求" in reply


def test_approve_prefix_passes_user_id(monkeypatch):
    """Approval records who initiated it so scheduler notifies that user."""
    from wecom_server import router
    import scheduler

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"approve","requirement":"req"}'))
    calls = {}
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None:
                        calls.__setitem__("approved_by", approved_by) or 1)
    monkeypatch.setattr(scheduler, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(scheduler, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(scheduler, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": "/tmp/x"}],
                  "/tmp", "u1")
    reply = fn()

    assert "已批准并开始执行" in reply
    assert calls["approved_by"] == "u1"


def test_approve_rejected_fast_via_status_table(monkeypatch, tmp_path):
    """DRAFT-only requirement: approve rejected via STATUS_TABLE
    before scheduler.approve is ever reached."""
    import json
    from wecom_server import router
    import scheduler

    root = tmp_path / "req"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "modules": {"c/m": {"status": "DRAFT"}},
        "current": None,
    }))
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"approve","requirement":"req"}'))
    called = []
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None:
                        called.append(name) or 1)

    fn = dispatch("批准执行 req", [{"name": "req", "root": str(root)}],
                  "/tmp", "u1")
    reply = fn()

    assert "无法批准" in reply
    assert "DRAFT" not in reply
    assert not called


def test_approve_allows_ready_via_status_table(monkeypatch, tmp_path):
    """READY module passes the STATUS_TABLE prefix check and reaches
    scheduler.approve."""
    import json
    from wecom_server import router
    import scheduler

    root = tmp_path / "req"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "modules": {"c/m": {"status": "READY"}},
        "current": None,
    }))
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"approve","requirement":"req"}'))
    called = []
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None:
                        called.append(name) or 1)
    monkeypatch.setattr(scheduler, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(scheduler, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(scheduler, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": str(root)}],
                  "/tmp", "u1")
    reply = fn()

    assert called == ["req"]
    assert "已批准并开始执行" in reply


def test_run_spec_missing_params():
    from wecom_server import router
    r = router._dispatch_json_action(
        {"action": "run_spec", "requirement": "req"},
        [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    assert "缺少参数" in r


def test_run_spec_refuses_non_executable_module(monkeypatch, tmp_path):
    """Option A gate: a DRAFT target is refused; nothing is forked."""
    import json
    from wecom_server import router
    import scheduler

    root = tmp_path / "req"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "modules": {"c/m": {"status": "DRAFT"}}, "current": None}))
    monkeypatch.setattr(scheduler, "is_locked", lambda r: False)
    monkeypatch.setattr(scheduler, "_has_pending_gray_drafts", lambda r: False)
    popened = []
    monkeypatch.setattr(router.subprocess, "Popen",
                        lambda *a, **k: popened.append(a))

    r = router._dispatch_json_action(
        {"action": "run_spec", "requirement": "req", "module": "c/m"},
        [{"name": "req", "root": str(root)}], "/tmp", "u1")

    assert "不可单独执行" in r
    assert popened == []


def test_run_spec_forks_scoped_run(monkeypatch, tmp_path):
    """READY target + unlocked + no gray drafts -> fork run --module."""
    import json
    from wecom_server import router
    import scheduler

    root = tmp_path / "req"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "modules": {"c/m": {"status": "READY"}}, "current": None}))
    monkeypatch.setattr(scheduler, "is_locked", lambda r: False)
    monkeypatch.setattr(scheduler, "_has_pending_gray_drafts", lambda r: False)
    calls = []

    def fake_popen(cmd, **k):
        calls.append(cmd)
        return types.SimpleNamespace(pid=4242)

    monkeypatch.setattr(router.subprocess, "Popen", fake_popen)

    r = router._dispatch_json_action(
        {"action": "run_spec", "requirement": "req", "module": "c/m"},
        [{"name": "req", "root": str(root)}], "/tmp", "u1")

    assert "已开始单独执行" in r
    assert "--module" in calls[0] and "c/m" in calls[0]


def test_approve_allows_pending_spec_changed_via_status_table(monkeypatch, tmp_path):
    """NEEDS_REFINEMENT state.json + poll 已检测到 SPEC_CHANGED 条目：
    快速拦截放行，达到 scheduler.approve。"""
    import json
    from wecom_server import router
    import scheduler

    root = tmp_path / "req"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(json.dumps({
        "modules": {"c/m": {"status": "NEEDS_REFINEMENT"}},
        "current": None,
    }))
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"approve","requirement":"req"}'))
    called = []
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None:
                        called.append(name) or 1)
    monkeypatch.setattr(scheduler, "load_pending", lambda: {"pending": [
        {"requirement": "req", "trigger": "SPEC_CHANGED",
         "modules": [{"status": "PARTIAL"}]}]})
    monkeypatch.setattr(scheduler, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(scheduler, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": str(root)}],
                  "/tmp", "u1")
    reply = fn()

    assert called == ["req"]
    assert "已批准并开始执行" in reply


def test_approve_report_only_returns_error(monkeypatch):
    from wecom_server import router
    import scheduler

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"approve","requirement":"req"}'))
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None: (_ for _ in ()).throw(
                            ValueError("report-only")))

    fn = dispatch("批准 req", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    reply = fn()

    assert "无法批准" in reply


def _fake_runs():
    return {"runs": [
        {"requirement": "req", "end": "idle", "steps": 3,
         "duration_seconds": 10, "finished_at": "2026-08-10T12:00:00.000000"},
        {"requirement": "other", "end": "commit_error", "steps": 2,
         "duration_seconds": 5, "finished_at": "2026-08-10T13:00:00.000000"},
    ]}


def test_history_prefix_lists_runs(monkeypatch):
    from wecom_server import router
    import scheduler

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"history","requirement":"req"}\n最近记录如下'))
    monkeypatch.setattr(scheduler, "load_runs", _fake_runs)

    fn = dispatch("查一下 req 的执行历史", [], "/tmp", "u1")
    reply = fn()

    assert "req" in reply and "idle" in reply
    assert "commit_error" not in reply  # other's runs filtered out


def test_history_prefix_all(monkeypatch):
    from wecom_server import router
    import scheduler

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"history","requirement":"ALL"}\n总体情况'))
    monkeypatch.setattr(scheduler, "load_runs", _fake_runs)

    fn = dispatch("最近执行情况怎么样", [], "/tmp", "u1")
    reply = fn()

    assert "req" in reply and "other" in reply
    assert "最近 2 次执行" in reply


def test_history_empty(monkeypatch):
    from wecom_server import router
    import scheduler

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"history","requirement":"ALL"}'))
    monkeypatch.setattr(scheduler, "load_runs", lambda: {"runs": []})

    fn = dispatch("最近执行情况", [], "/tmp", "u1")
    reply = fn()

    assert "暂无执行历史" in reply


def test_normal_reply_untouched(monkeypatch):
    from wecom_server import router

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply("两个需求的当前状态如下…"))

    fn = dispatch("查状态", [], "/tmp", "u1")
    reply = fn()

    assert reply.startswith("两个需求")


def _make_spec_root(tmp_path, git=True):
    """Build a requirement root: one module in state.json + a spec.md.
    With git=True (default) the spec is committed so backup can fetch HEAD."""
    import subprocess
    from state import StateManager
    import spec_utils
    root = str(tmp_path)
    spec_dir = os.path.join(root, "openspec", "changes", "chg1", "specs", "m1")
    os.makedirs(spec_dir, exist_ok=True)
    spec_path = os.path.join(spec_dir, "spec.md")
    with open(spec_path, "w") as f:
        f.write("# v1")
    sm = StateManager(root)
    sm.init_state()
    st = sm.load()
    sm.add_module(st, "chg1/m1", "chg1", "m1",
                  spec_hash=spec_utils.compute_spec_hash(spec_path))
    sm.save(st)
    if git:
        # -c core.excludesfile=/dev/null: the user's global gitignore
        # excludes openspec/, which would otherwise untrack the spec
        subprocess.run(["git", "init", "-q", root], check=True)
        subprocess.run(["git", "-C", root, "-c", "core.excludesfile=/dev/null",
                        "add", "-A"], check=True)
        subprocess.run(["git", "-C", root, "-c", "core.excludesfile=/dev/null",
                        "-c", "user.email=t@t",
                        "-c", "user.name=t", "commit", "-qm", "v1"],
                       check=True)
    return root, spec_path


def test_spec_result_registers_change(monkeypatch, tmp_path):
    """spec_result action verifies + backs up + updates hash/status to PARTIAL."""
    import subprocess as sp
    from wecom_server import router
    from state import StateManager
    import spec_utils

    root, spec_path = _make_spec_root(tmp_path)
    old_hash = StateManager(root).load()["modules"]["chg1/m1"]["spec_hash"]
    with open(spec_path, "w") as f:
        f.write("# v2 changed")

    real_run = sp.run

    def fake_run(cmd, **kwargs):
        if any("qodercli" in part for part in cmd):
            return types.SimpleNamespace(
                stdout='__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m1"}\n已修改', returncode=0)
        return real_run(cmd, **kwargs)  # git show must run for real

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run", fake_run)
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("修改一下 chg1/m1 的 spec", [{"name": "req", "root": root}],
                  "/tmp", "u1")
    reply = fn()

    assert "已登记" in reply and "批准执行" in reply
    st = StateManager(root).load()
    mod = st["modules"]["chg1/m1"]
    assert mod["status"] == "PARTIAL"
    assert mod["spec_hash"] == spec_utils.compute_spec_hash(spec_path)
    # P1: chat-side registration must write the same fields as the scan path
    assert mod["prev_spec_hash"] == old_hash
    assert mod["files_created"] == [] and mod["files_modified"] == []
    assert st["current"]["module"] == "chg1/m1"
    assert st["current"]["action"] == "SCORE"  # never synced → full re-score
    backups = os.listdir(os.path.join(root, ".loop", "backup"))
    assert len(backups) == 1
    with open(os.path.join(root, ".loop", "backup", backups[0])) as f:
        assert f.read() == "# v1"  # HEAD version, not the edited one


def test_spec_result_routes_ever_synced_module_to_classify(monkeypatch, tmp_path):
    """A module that has shipped code enters CLASSIFY_CHANGE (light/heavy),
    not a full re-score, and keeps the old hash as its delta baseline."""
    from wecom_server import router
    from state import StateManager
    import constants
    import registry as reg_mod

    root, spec_path = _make_spec_root(tmp_path)
    sm = StateManager(root)
    st = sm.load()
    st["modules"]["chg1/m1"]["ever_synced"] = True
    sm.save(st)
    old_hash = st["modules"]["chg1/m1"]["spec_hash"]
    with open(spec_path, "w") as f:
        f.write("# v2 changed")

    monkeypatch.setattr(router, "_audit_line", lambda text: None)
    monkeypatch.setattr(reg_mod, "list_requirements",
                        lambda: [{"name": "req", "root": root}])
    reply = ('__JSON_ACTION__ {"action":"spec_result","requirement":"req",'
             '"module":"chg1/m1"}\n已完成')
    out = router._process_llm_reply(reply, "改 spec", None, [],
                                    str(tmp_path), "u1")

    assert "已登记" in out
    st = StateManager(root).load()
    assert st["current"]["action"] == constants.CLASSIFY_CHANGE
    assert st["modules"]["chg1/m1"]["prev_spec_hash"] == old_hash


def test_spec_result_backup_fallback_without_git(monkeypatch, tmp_path):
    """No git HEAD → still registers with a snapshot backup."""
    from wecom_server import router
    from state import StateManager

    root, spec_path = _make_spec_root(tmp_path, git=False)
    with open(spec_path, "w") as f:
        f.write("# v2 changed")

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m1"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("改 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "已登记" in reply
    assert StateManager(root).load()["modules"]["chg1/m1"]["status"] == "PARTIAL"
    assert len(os.listdir(os.path.join(root, ".loop", "backup"))) == 1


def test_spec_result_sees_same_turn_registration(monkeypatch, tmp_path):
    """G registers a brand-new requirement via `requirement-add` during the
    turn; the registry snapshot taken at message receipt predates it. The
    action must resolve against a fresh registry, not answer 没有找到需求."""
    from wecom_server import router
    from state import StateManager
    import registry as reg_mod

    root, spec_path = _make_spec_root(tmp_path)
    with open(spec_path, "w") as f:
        f.write("# v2 changed")
    monkeypatch.setattr(router, "_audit_line", lambda text: None)
    monkeypatch.setattr(reg_mod, "list_requirements",
                        lambda: [{"name": "req", "root": root}])

    reply = ('__JSON_ACTION__ {"action":"spec_result","requirement":"req",'
             '"module":"chg1/m1"}\n已完成')
    out = router._process_llm_reply(reply, "根据prd生成spec", None, [],
                                    str(tmp_path), "u1")

    assert "没有找到需求" not in out
    assert "已登记" in out
    st = StateManager(root).load()
    assert st["modules"]["chg1/m1"]["status"] == "PARTIAL"


def test_reply_prefix_normalizes_change_id_and_keeps_alias(tmp_path):
    """G sometimes labels replies with the change id / branch suffix
    (outbound-optimization-v1) instead of the registered requirement name.
    Normalize known change ids and <name>-* labels; leave aliases alone."""
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)  # state has change id "chg1"
    reg = [{"name": "req", "root": root}]

    out = router._process_llm_reply("【chg1】已完成", "m", "req", reg,
                                    "/tmp", "u1")
    assert out.startswith("【req】") and "已完成" in out

    out = router._process_llm_reply("【req-v2】已完成", "m", "req", reg,
                                    "/tmp", "u1")
    assert out.startswith("【req】")

    out = router._process_llm_reply("【战略备货】已完成", "m", "req", reg,
                                    "/tmp", "u1")
    assert out.startswith("【战略备货】")


def test_spec_result_unknown_requirement(monkeypatch, tmp_path):
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)
    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"ghost","module":"chg1/m1"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("改 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "没有找到需求" in reply


def test_spec_result_unchanged_spec(monkeypatch, tmp_path):
    """Same hash on a module still needing work → no registration; the
    generic message asks for a spec edit first."""
    from wecom_server import router
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    st = StateManager(root).load()
    st["modules"]["chg1/m1"]["status"] = "NEEDS_REFINEMENT"
    StateManager(root).save(st)
    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m1"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("改 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "没有变化" in reply


def test_spec_result_synced_module_reports_registered(monkeypatch, tmp_path):
    """Same hash on a SYNCED module → already registered and closed; no
    re-registration, no misleading '请先修改 spec.md'."""
    from wecom_server import router
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    st = StateManager(root).load()
    st["modules"]["chg1/m1"]["status"] = "SYNCED"
    StateManager(root).save(st)
    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m1"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("改 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "已登记且已同步" in reply and "无需补登记" in reply
    assert "没有变化" not in reply and "请先修改" not in reply
    assert StateManager(root).load()["modules"]["chg1/m1"]["status"] == "SYNCED"


def test_spec_result_duplicate_registration_returns_registered(monkeypatch, tmp_path):
    """PARTIAL module with matching hash = already registered; a repeat
    spec_result says '已登记' instead of a misleading '没有变化' error."""
    from wecom_server import router
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    st = StateManager(root).load()
    st["modules"]["chg1/m1"]["status"] = "PARTIAL"
    StateManager(root).save(st)
    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m1"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("改 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "已登记" in reply
    assert "没有变化" not in reply


def test_spec_result_missing_spec_file(monkeypatch, tmp_path):
    from wecom_server import router

    root, spec_path = _make_spec_root(tmp_path)
    os.remove(spec_path)  # module registered but spec file gone
    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m1"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("改 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "找不到 spec" in reply


def test_spec_result_unknown_module_name(monkeypatch, tmp_path):
    """No matching module → helpful error, no registration."""
    from wecom_server import router
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"onlyname"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("改 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "找不到模块" in reply
    assert StateManager(root).load()["modules"]["chg1/m1"]["status"] != "PARTIAL"


def test_spec_result_registers_new_module(monkeypatch, tmp_path):
    """New module (absent from state.json) with full key + spec file registers."""
    from wecom_server import router
    from state import StateManager
    import spec_utils

    root, _ = _make_spec_root(tmp_path)
    new_dir = os.path.join(root, "openspec", "changes", "chg1", "specs", "m2")
    os.makedirs(new_dir, exist_ok=True)
    new_spec = os.path.join(new_dir, "spec.md")
    with open(new_spec, "w") as f:
        f.write("# m2 complete spec")

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m2"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("新增 m2 的 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "已登记" in reply and "chg1/m2" in reply
    st = StateManager(root).load()
    mod = st["modules"]["chg1/m2"]
    assert mod["status"] == "PARTIAL"
    assert mod["spec_hash"] == spec_utils.compute_spec_hash(new_spec)
    # existing module untouched
    assert st["modules"]["chg1/m1"]["spec_hash"] is not None


def test_spec_result_new_module_no_spec_file(monkeypatch, tmp_path):
    """New module key without a spec file → still rejected, nothing registered."""
    from wecom_server import router
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m2"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("新增 m2 的 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "不在状态机" in reply
    assert "chg1/m2" not in StateManager(root).load()["modules"]


def test_spec_result_rejects_path_traversal(tmp_path):
    """'..' segments in a new-module key must be rejected, not resolved
    outside the requirement root (no read/copy/registration)."""
    from wecom_server import router
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    # a spec file OUTSIDE the requirement root that must never be touched
    outside = os.path.join(tmp_path, "outside", "specs", "victim", "spec.md")
    os.makedirs(os.path.dirname(outside), exist_ok=True)
    with open(outside, "w") as f:
        f.write("# victim spec outside root")

    reply = router._execute_spec_result(
        "req", "chg1/../../../../outside/specs/victim", [{"name": "req", "root": root}],
        "/tmp")

    assert "非法模块 key" in reply
    st = StateManager(root).load()
    assert "chg1/../../../../outside/specs/victim" not in st["modules"]
    # nothing escaped into the requirement's backup dir
    backup_dir = os.path.join(root, ".loop", "backup")
    if os.path.exists(backup_dir):
        assert all("victim" not in n for n in os.listdir(backup_dir))


def test_spec_result_rejects_slash_in_module_name(tmp_path):
    """Extra '/' inside a new-module key must be rejected (single segment)."""
    from wecom_server import router
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    reply = router._execute_spec_result(
        "req", "chg1/m2/extra", [{"name": "req", "root": root}], "/tmp")

    assert "非法模块 key" in reply
    assert "chg1/m2/extra" not in StateManager(root).load()["modules"]


def test_spec_result_promotes_draft_module(monkeypatch, tmp_path):
    """DRAFT module (auto-discovered, never gated) with unchanged hash is
    promoted to PARTIAL by spec_result — the confirmation gate."""
    from wecom_server import router
    from state import StateManager
    import spec_utils

    root, spec_path = _make_spec_root(tmp_path)
    sm = StateManager(root)
    st = sm.load()
    st["modules"]["chg1/m1"]["status"] = "DRAFT"
    sm.save(st)

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m1"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("确认 chg1/m1 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "已登记" in reply
    st = StateManager(root).load()
    assert st["modules"]["chg1/m1"]["status"] == "PARTIAL"
    assert st["modules"]["chg1/m1"]["spec_hash"] == \
        spec_utils.compute_spec_hash(spec_path)


def _seed_gray_drafts(root, drafts):
    from state import StateManager
    sm = StateManager(root)
    st = sm.load()
    st["gray_drafts"] = drafts
    sm.save(st)


def _gray_test(monkeypatch, tmp_path, llm_reply, registry_root,
               user_text="接受 1"):
    """`user_text` is the human's own message: adjudicate now requires an
    explicit 接受/拒绝 decision there (12-07 draft-26 incident), so these
    backend-behavior tests carry the decision the user would have typed."""
    from wecom_server import router
    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply(llm_reply))
    return dispatch(user_text, [{"name": "req", "root": registry_root}],
                    "/tmp", "u1")


def test_gray_list_view_lists_pending_drafts(monkeypatch, tmp_path):
    """gray_list action lists only pending drafts + adjudication instructions."""
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 1, "module": "chg1/m1", "summary": "warn A",
         "status": "pending"},
        {"id": 2, "module": "chg1/m1", "summary": "warn B",
         "status": "pending"},
        {"id": 3, "module": "chg1/m1", "summary": "warn C",
         "status": "accepted"},
    ])

    fn = _gray_test(monkeypatch, tmp_path, '__JSON_ACTION__ {"action":"gray_list","requirement":"ALL"}', root)
    reply = fn()

    assert "草稿 1" in reply and "warn A" in reply
    assert "草稿 2" in reply and "warn B" in reply
    assert "warn C" not in reply
    assert "接受 1" in reply and "拒绝 2" in reply
    assert StateManager(root).load()["gray_drafts"][0]["status"] == "pending"


def test_gray_list_view_empty(monkeypatch, tmp_path):
    """No pending drafts → clear message."""
    root, _ = _make_spec_root(tmp_path)

    fn = _gray_test(monkeypatch, tmp_path, '__JSON_ACTION__ {"action":"gray_list","requirement":"ALL"}', root)
    reply = fn()

    assert "没有待裁决" in reply


# Five dimensions, each longer than the 100-char push cap and each ending in a
# unique marker: the full tier must show every marker (no cap, no ellipsis).
_SCORE_DIMS = {
    k: f"spec.md:{i} 缺口" + "补" * 120 + f"<END{i}>"
    for i, k in enumerate(
        ["scenario_coverage", "field_completeness", "api_contract",
         "exception_coverage", "extra_dim"], start=1)
}


def _seed_score(root, key, score=82, cross="FAIL",
                status="NEEDS_REFINEMENT", dims=None, detail=None):
    from state import StateManager
    sm = StateManager(root)
    st = sm.load()
    m = st["modules"][key]
    m["status"] = status
    m["last_score"] = score
    m["score_cross"] = cross
    m["score_dimensions"] = _SCORE_DIMS if dims is None else dims
    if detail is not None:
        m["cross_consistency_detail"] = detail
    sm.save(st)


def _score_test(monkeypatch, tmp_path, payload, registry_root):
    from wecom_server import router
    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply(f"__JSON_ACTION__ {payload}"))
    return dispatch("查看评分", [{"name": "req", "root": registry_root}],
                    "/tmp", "u1")


def test_score_view_returns_full_detail(monkeypatch, tmp_path):
    """The push is a summary; 查看评分 is the tier that loses nothing."""
    root, _ = _make_spec_root(tmp_path)
    _seed_score(root, "chg1/m1")

    reply = _score_test(monkeypatch, tmp_path,
                        '{"action":"score_view","requirement":"ALL"}', root)()

    for i in range(1, 6):
        assert f"<END{i}>" in reply
    assert "…" not in reply
    assert "另有" not in reply
    assert "chg1/m1" in reply
    assert "完善spec" in reply


def test_score_view_shows_samples_counts_and_history_progress(
        monkeypatch, tmp_path):
    from state import StateManager
    root, _ = _make_spec_root(tmp_path)
    _seed_score(root, "chg1/m1", score=85, cross="FAIL", detail="A 与 B 矛盾")
    sm = StateManager(root)
    st = sm.load()
    m = st["modules"]["chg1/m1"]
    m["score_validation"] = {"validated": True, "samples": 2,
                             "sample_scores": [100, 85]}
    m["score_gap_items"] = []
    m["cross_contradictions"] = [{"detail": "A 与 B 矛盾"},
                                 {"detail": "C 与 D 矛盾"}]
    m["score_history"] = [
        {"ts": "t1", "hash": "aaaa1111", "score": 89, "cross": "PASS",
         "dims": {}},
        {"ts": "t2", "hash": "bbbb2222", "score": 85, "cross": "FAIL",
         "gap_count": 1, "contradiction_count": 2,
         "sample_scores": [100, 85]},
    ]
    sm.save(st)

    reply = _score_test(monkeypatch, tmp_path,
                        '{"action":"score_view","requirement":"ALL"}', root)()

    assert "本次双采样：100 / 85；合并缺口 0 条、跨章节矛盾 2 条" in reply
    assert "89(aaaa1111)" in reply
    assert "85(bbbb2222，缺1/矛2，采100/85)" in reply


def test_score_view_resolves_bare_module_name(monkeypatch, tmp_path):
    """Users type the module name, not the change_id/module key."""
    root, _ = _make_spec_root(tmp_path)
    _seed_score(root, "chg1/m1")

    reply = _score_test(monkeypatch, tmp_path,
                        '{"action":"score_view","requirement":"req",'
                        '"module":"m1"}', root)()

    assert "chg1/m1" in reply and "<END1>" in reply


def test_score_view_no_record(monkeypatch, tmp_path):
    """A module never scored must report cleanly, not raise."""
    root, _ = _make_spec_root(tmp_path)

    reply = _score_test(monkeypatch, tmp_path,
                        '{"action":"score_view","requirement":"ALL",'
                        '"module":"nope"}', root)()

    assert "没有找到评分记录" in reply


def test_score_view_needs_refinement_first(monkeypatch, tmp_path):
    """The module needing a spec edit is the one the user came to look at."""
    from state import StateManager
    import spec_utils
    root, spec_path = _make_spec_root(tmp_path)
    sm = StateManager(root)
    st = sm.load()
    sm.add_module(st, "chg1/m2", "chg1", "m2",
                  spec_hash=spec_utils.compute_spec_hash(spec_path))
    sm.save(st)
    _seed_score(root, "chg1/m2", score=95, cross="PASS", status="SYNCED")
    _seed_score(root, "chg1/m1", score=82)

    reply = _score_test(monkeypatch, tmp_path,
                        '{"action":"score_view","requirement":"ALL"}', root)()

    assert "82/100" in reply and "95/100" in reply
    assert reply.index("82/100") < reply.index("95/100")


def test_adjudicate_accept_marks_draft(monkeypatch, tmp_path):
    """adjudicate accept marks the draft and reports remaining."""
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 1, "module": "chg1/m1", "summary": "warn A",
         "status": "pending"},
        {"id": 2, "module": "chg1/m1", "summary": "warn B",
         "status": "pending"},
    ])

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"req","target":"1","decision":"accept"}\n已接受', root)
    reply = fn()

    st = StateManager(root).load()
    assert st["gray_drafts"][0]["status"] == "accepted"
    assert st["gray_drafts"][1]["status"] == "pending"
    assert "已接受草稿 1" in reply
    assert "还有 1 条待裁决" in reply


def test_adjudicate_accepts_chinese_decision_synonym(monkeypatch, tmp_path):
    """LLM emitting decision='接受' must resolve the draft, not error.

    Regression: '接受28 29' failed with '无法识别的草稿编号：28' because
    the decision was never canonicalized to {accept,reject}.
    """
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 28, "module": "chg1/m1", "summary": "warn A", "status": "pending"},
        {"id": 99, "module": "chg1/m1", "summary": "warn B", "status": "pending"},
    ])

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"req","target":"28","decision":"接受"}', root)
    reply = fn()

    st = StateManager(root).load()
    statuses = {d["id"]: d["status"] for d in st["gray_drafts"]}
    assert statuses[28] == "accepted"
    assert "已接受草稿 28" in reply


def test_adjudicate_space_separated_ids(monkeypatch, tmp_path):
    """target='28 29' with a single decision adjudicates both drafts."""
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 28, "module": "chg1/m1", "summary": "warn A", "status": "pending"},
        {"id": 29, "module": "chg1/m1", "summary": "warn B", "status": "pending"},
        {"id": 30, "module": "chg1/m1", "summary": "warn C", "status": "pending"},
    ])

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"req","target":"28 29","decision":"接受"}', root)
    reply = fn()

    st = StateManager(root).load()
    statuses = {d["id"]: d["status"] for d in st["gray_drafts"]}
    assert statuses == {28: "accepted", 29: "accepted", 30: "pending"}


def test_adjudicate_unknown_decision_blames_decision_not_number(monkeypatch, tmp_path):
    """A non-decision value must report the decision as the problem, and
    must NOT tell the user the (valid) draft number is unrecognized."""
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 28, "module": "chg1/m1", "summary": "warn A", "status": "pending"},
    ])

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"req","target":"28","decision":"maybe"}', root)
    reply = fn()

    assert "无法识别的草稿编号：28" not in reply
    assert "裁决指令" in reply
    assert StateManager(root).load()["gray_drafts"][0]["status"] == "pending"


def test_adjudicate_all_done_auto_dispatches(monkeypatch, tmp_path):
    """Last draft adjudicated → auto-approves and dispatches."""
    import scheduler as sched_mod
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 1, "module": "chg1/m1", "summary": "warn A",
         "status": "pending"},
    ])

    approve_called = False
    dispatch_called = False
    def _fake_approve(name, **kw):
        nonlocal approve_called
        approve_called = True
        return 1
    def _fake_dispatch(pending, **kw):
        nonlocal dispatch_called
        dispatch_called = True
        return {"req": None}
    monkeypatch.setattr(sched_mod, "approve", _fake_approve)
    monkeypatch.setattr(sched_mod, "dispatch", _fake_dispatch)

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"req","target":"all","decision":"reject"}\n已拒绝', root)
    reply = fn()

    st = StateManager(root).load()
    assert st["gray_drafts"][0]["status"] == "rejected"
    assert "已拒绝草稿 1" in reply
    assert "全部裁决完毕" in reply
    assert "继续执行 req" in reply
    assert approve_called
    assert dispatch_called


def test_adjudicate_unknown_id(monkeypatch, tmp_path):
    """Unknown draft id → helpful error, state untouched."""
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 1, "module": "chg1/m1", "summary": "warn A",
         "status": "pending"},
    ])

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"req","target":"99","decision":"accept"}', root)
    reply = fn()

    assert "找不到草稿 99" in reply
    assert StateManager(root).load()["gray_drafts"][0]["status"] == "pending"


def test_adjudicate_mixed_decisions(monkeypatch, tmp_path):
    """adjudicate mixed applies per-draft decisions in one message."""
    import scheduler as sched_mod
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 1, "module": "chg1/m1", "summary": "warn A",
         "status": "pending"},
        {"id": 2, "module": "chg1/m1", "summary": "warn B",
         "status": "pending"},
        {"id": 3, "module": "chg1/m1", "summary": "warn C",
         "status": "pending"},
    ])

    approve_called = False
    dispatch_called = False
    def _fake_approve(name, **kw):
        nonlocal approve_called
        approve_called = True
        return 1
    def _fake_dispatch(pending, **kw):
        nonlocal dispatch_called
        dispatch_called = True
        return {"req": None}
    monkeypatch.setattr(sched_mod, "approve", _fake_approve)
    monkeypatch.setattr(sched_mod, "dispatch", _fake_dispatch)

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"req","target":"mixed","decision":"1=accept, 2=reject,3=reject"}\n'
                    "已处理", root)
    reply = fn()

    st = StateManager(root).load()
    statuses = {d["id"]: d["status"] for d in st["gray_drafts"]}
    assert statuses == {1: "accepted", 2: "rejected", 3: "rejected"}
    assert "已接受草稿 1" in reply
    assert "已拒绝草稿 2" in reply
    assert "已拒绝草稿 3" in reply
    assert "全部裁决完毕" in reply
    assert approve_called
    assert dispatch_called


def test_adjudicate_mixed_last_remaining_reports(monkeypatch, tmp_path):
    """Mixed adjudication leaving drafts pending reports the remainder."""
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 1, "module": "chg1/m1", "summary": "warn A",
         "status": "pending"},
        {"id": 2, "module": "chg1/m1", "summary": "warn B",
         "status": "pending"},
        {"id": 3, "module": "chg1/m1", "summary": "warn C",
         "status": "pending"},
    ])

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"req","target":"mixed","decision":"1=accept,2=reject"}', root)
    reply = fn()

    st = StateManager(root).load()
    statuses = {d["id"]: d["status"] for d in st["gray_drafts"]}
    assert statuses == {1: "accepted", 2: "rejected", 3: "pending"}
    assert "还有 1 条待裁决" in reply


def test_adjudicate_mixed_bad_format(monkeypatch, tmp_path):
    """Malformed mixed spec → helpful error, state untouched."""
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    _seed_gray_drafts(root, [
        {"id": 1, "module": "chg1/m1", "summary": "warn A",
         "status": "pending"},
    ])

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"req","target":"mixed","decision":"1=maybe"}', root)
    reply = fn()

    assert "混合裁决格式" in reply
    assert StateManager(root).load()["gray_drafts"][0]["status"] == "pending"


def test_adjudicate_all_requires_single_decision(monkeypatch, tmp_path):
    """Cross-requirement ALL adjudication rejects mixed mode."""
    root, _ = _make_spec_root(tmp_path)

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"ALL","target":"mixed","decision":"1=accept,2=reject"}', root)
    reply = fn()

    assert "单一决策" in reply



def test_adjudicate_unknown_requirement(monkeypatch, tmp_path):
    """Unknown requirement → helpful error."""
    root, _ = _make_spec_root(tmp_path)

    fn = _gray_test(monkeypatch, tmp_path,
                    '__JSON_ACTION__ {"action":"adjudicate","requirement":"ghost","target":"1","decision":"accept"}', root)
    reply = fn()

    assert "没有找到需求" in reply


def test_spec_result_autocompletes_module_name(monkeypatch, tmp_path):
    """Bare module name resolves to the unique change_id/module_name."""
    from wecom_server import router
    from state import StateManager

    root, spec_path = _make_spec_root(tmp_path)
    with open(spec_path, "w") as f:
        f.write("# v2 changed")

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"m1"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("改 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "已登记" in reply and "chg1/m1" in reply
    st = StateManager(root).load()
    assert st["modules"]["chg1/m1"]["status"] == "PARTIAL"


def test_spec_result_ambiguous_module_name(monkeypatch, tmp_path):
    """Module name matching multiple keys → asks for full key."""
    from wecom_server import router
    from state import StateManager
    import spec_utils

    root, spec_path = _make_spec_root(tmp_path)
    spec2_dir = os.path.join(root, "openspec", "changes", "chg2", "specs", "m1")
    os.makedirs(spec2_dir, exist_ok=True)
    spec2_path = os.path.join(spec2_dir, "spec.md")
    with open(spec2_path, "w") as f:
        f.write("# v1")
    sm = StateManager(root)
    st = sm.load()
    sm.add_module(st, "chg2/m1", "chg2", "m1",
                  spec_hash=spec_utils.compute_spec_hash(spec2_path))
    sm.save(st)
    with open(spec_path, "w") as f:
        f.write("# v2 changed")

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"m1"}'))
    monkeypatch.setattr(router, "_audit_line", lambda text: None)

    fn = dispatch("改 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert "对应多个模块" in reply
    assert StateManager(root).load()["modules"]["chg1/m1"]["status"] != "PARTIAL"





def test_get_session_id_split_per_requirement(monkeypatch, tmp_path):
    """Same user talking about different requirements gets different
    sessions; same (user, requirement) pair stays stable."""
    from wecom_server import router

    monkeypatch.setattr(router, "_SESSION_DIR", str(tmp_path))

    sid_a1, new1 = router._get_session_id("u1", "reqA")
    sid_b1, new2 = router._get_session_id("u1", "reqB")
    sid_a2, new3 = router._get_session_id("u1", "reqA")
    sid_global1, new4 = router._get_session_id("u1")
    sid_global2, new5 = router._get_session_id("u1", "global")

    assert sid_a1 != sid_b1 != sid_global1
    assert new1 and new2 and new4
    assert sid_a2 == sid_a1 and not new3
    assert sid_global2 == sid_global1 and not new5


def test_detect_requirement_matches_name_and_module(tmp_path):
    """Messages mentioning requirement name or module name resolve to the
    owning requirement; unrelated messages fall back to None (global)."""
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)
    registry = [{"name": "req", "root": root}]

    assert router._detect_requirement("改一下 req 的 spec", registry) == "req"
    assert router._detect_requirement("改一下 m1 的 spec", registry) == "req"
    assert router._detect_requirement("改一下 chg1/m1", registry) == "req"
    assert router._detect_requirement("随便聊聊", registry) is None


def test_detect_requirement_index_cached(monkeypatch, tmp_path):
    """Module index is read from state.json once; repeat messages hit the
    (mtime, size) cache instead of re-reading."""
    from wecom_server import router
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    router._module_index_cache.clear()
    registry = [{"name": "req", "root": root}]

    calls = []
    orig_load = StateManager.load
    monkeypatch.setattr(StateManager, "load",
                        lambda self: calls.append(1) or orig_load(self))

    for _ in range(3):
        assert router._detect_requirement("改一下 m1 的 spec", registry) == "req"
    assert len(calls) == 1


def test_detect_requirement_index_reloads_on_state_change(tmp_path):
    """Registering a new module in state.json (mtime bump) invalidates the
    cache; the new module is routed on the next message."""
    import time
    from wecom_server import router
    from state import StateManager

    root, _ = _make_spec_root(tmp_path)
    router._module_index_cache.clear()
    registry = [{"name": "req", "root": root}]

    assert router._detect_requirement("改一下 m1 的 spec", registry) == "req"

    sm = StateManager(root)
    st = sm.load()
    sm.add_module(st, "chg1/m2", "chg1", "m2", spec_hash="h")
    sm.save(st)
    state_path = os.path.join(root, ".loop", "state.json")
    os.utime(state_path, ns=(time.time_ns() + 10**9,) * 2)

    assert router._detect_requirement("改一下 m2 的 spec", registry) == "req"


def test_llm_lock_serializes_same_requirement(monkeypatch, tmp_path):
    """Two LLM calls resolving to the same requirement never overlap, even
    when not queued by the server (e.g. classify fallback)."""
    import threading
    import time
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)
    router._module_index_cache.clear()
    router._llm_locks.clear()
    registry = [{"name": "req", "root": root}]
    order = []
    gate = threading.Event()

    def fake_run(cmd, **kwargs):
        order.append("enter")
        gate.wait(timeout=2)
        order.append("exit")
        return types.SimpleNamespace(stdout="好的", returncode=0)

    monkeypatch.setattr(router.subprocess, "run", fake_run)
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))

    def worker():
        router._llm_dispatch("改一下 m1 的 spec", registry, "/tmp", "u1")

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    time.sleep(0.2)
    t2.start()
    time.sleep(0.2)
    assert order == ["enter"]  # second call blocked on the requirement lock

    gate.set()
    t1.join(timeout=2)
    t2.join(timeout=2)
    assert order == ["enter", "exit", "enter", "exit"]


def test_llm_dispatch_tags_reply_with_requirement(monkeypatch, tmp_path):
    """LLM chat replies get a 【requirement】 header and use the
    requirement-scoped session when the message identifies one."""
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)
    used = {}
    monkeypatch.setattr(
        router, "_get_session_id",
        lambda uid, req="global": used.__setitem__("req", req) or ("sid", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply("好的，我来看一下"))

    fn = dispatch("改一下 m1 的 spec", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert used["req"] == "req"
    assert reply == "【req】\n好的，我来看一下"


def test_llm_dispatch_global_session_no_tag_when_unknown(monkeypatch, tmp_path):
    """Messages with no identifiable requirement use the global session
    and get no 【...】 header."""
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)
    used = {}
    monkeypatch.setattr(
        router, "_get_session_id",
        lambda uid, req="global": used.__setitem__("req", req) or ("sid", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply("有什么可以帮你"))

    fn = dispatch("随便聊聊", [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert used["req"] == "global"
    assert reply == "有什么可以帮你"



def test_classify_requirement_semantic_match(monkeypatch, tmp_path):
    """Messages with no exact name still route via semantic classification."""
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)
    monkeypatch.setattr(
        router.subprocess, "run",
        _fake_llm_reply("我判断这条消息在聊 req"))

    name = router._classify_requirement(
        "把那个时间范围校验的报错改成中文提示",
        [{"name": "req", "root": root}])

    assert name == "req"


def test_classify_requirement_none_when_no_match(monkeypatch, tmp_path):
    """Classifier saying 无 falls back to global."""
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)
    monkeypatch.setattr(router.subprocess, "run", _fake_llm_reply("无"))

    name = router._classify_requirement("你好", [{"name": "req", "root": root}])

    assert name is None


def test_llm_dispatch_semantic_classify_routes_session(monkeypatch, tmp_path):
    """Exact match miss + semantic hit → requirement session + tagged reply."""
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)

    def fake_run(cmd, **kwargs):
        if any("qodercli" in part for part in cmd):
            if "只做需求归属分类" in kwargs.get("input", ""):
                return types.SimpleNamespace(stdout="req", returncode=0)
            return types.SimpleNamespace(stdout="好的，我来看一下", returncode=0)
        return types.SimpleNamespace(stdout="", stderr="", returncode=1)

    used = {}
    monkeypatch.setattr(
        router, "_get_session_id",
        lambda uid, req="global": used.__setitem__("req", req) or ("sid", True))
    monkeypatch.setattr(router.subprocess, "run", fake_run)

    fn = dispatch("把那个时间范围校验的报错改成中文提示",
                  [{"name": "req", "root": root}], "/tmp", "u1")
    reply = fn()

    assert used["req"] == "req"
    assert reply == "【req】\n好的，我来看一下"


def test_dispatch_json_approve(monkeypatch):
    """__JSON_ACTION__ approve dispatches like the old prefix."""
    from wecom_server import router
    import scheduler

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(
        router.subprocess, "run",
        _fake_llm_reply('好的\n__JSON_ACTION__ {"action":"approve","requirement":"req"}'))
    calls = {}
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None:
                        calls.__setitem__("approve", name) or 1)
    monkeypatch.setattr(scheduler, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(scheduler, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(scheduler, "dispatch",
                        lambda entries, max_concurrency=2:
                        calls.__setitem__("entries", entries) or ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    reply = fn()

    assert "已批准并开始执行" in reply
    assert calls["approve"] == "req"
    assert calls["entries"][0]["requirement"] == "req"


def test_dispatch_json_missing_params(monkeypatch):
    """JSON action with missing required fields returns 缺少参数."""
    from wecom_server import router

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(
        router.subprocess, "run",
        _fake_llm_reply('__JSON_ACTION__ {"action":"approve"}'))

    fn = dispatch("批准", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    reply = fn()

    assert reply == "缺少参数：requirement"


def test_dispatch_json_unknown_action(monkeypatch):
    from wecom_server import router

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(
        router.subprocess, "run",
        _fake_llm_reply('__JSON_ACTION__ {"action":"fly"}'))

    fn = dispatch("随便", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    reply = fn()

    assert reply == "未知 action：fly"


def test_dispatch_json_keeps_assistant_body(monkeypatch):
    """JSON action 动作结果与 G 正文拼接返回：spec_result 的变更披露不再被吞。"""
    from wecom_server import router

    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply(
                            "【req】刚修正一处 spec 笔误：SKU → SKU销售单位。\n\n"
                            '__JSON_ACTION__ {"action":"spec_result",'
                            '"requirement":"req","module":"c/m"}'))
    monkeypatch.setattr(router, "_dispatch_json_action",
                        lambda payload, registry, data_dir, user_id:
                        "spec 变更已登记：req/c/m")

    fn = dispatch("查看 req 需求情况", [{"name": "req", "root": "/tmp/x"}],
                  "/tmp", "u1")
    reply = fn()

    assert "刚修正一处 spec 笔误" in reply
    assert "spec 变更已登记：req/c/m" in reply
    assert "__JSON_ACTION__" not in reply


def test_dispatch_json_without_body_returns_result_only(monkeypatch):
    """无正文的纯动作回复保持原行为：只返回动作结果。"""
    from wecom_server import router

    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply(
                            '__JSON_ACTION__ {"action":"history"}'))
    monkeypatch.setattr(router, "_dispatch_json_action",
                        lambda payload, registry, data_dir, user_id:
                        "最近 0 次执行")

    fn = dispatch("查 req 历史", [{"name": "req", "root": "/tmp/x"}],
                  "/tmp", "u1")
    reply = fn()

    assert reply == "最近 0 次执行"


def test_dispatch_json_multiple_blocks_all_executed(monkeypatch):
    """G emits one spec_result block per edited module → every block
    executes, the body is preserved, and no __JSON_ACTION__ residue stays."""
    from wecom_server import router

    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global":
                        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(
        router.subprocess, "run",
        _fake_llm_reply(
            "【req】branch_stock_amount 类型已写入 3 处 spec。\n\n"
            '__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"c/a"}\n'
            '__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"c/b"}\n'
            '__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"c/c"}'))
    calls = []
    monkeypatch.setattr(router, "_execute_spec_result",
                        lambda name, module, registry, data_dir:
                        calls.append(module) or f"spec 变更已登记：{module}")

    fn = dispatch("战略备货 确认改类型", [{"name": "req", "root": "/tmp/x"}],
                  "/tmp", "u1")
    reply = fn()

    assert calls == ["c/a", "c/b", "c/c"], "every JSON action block must run"
    assert "branch_stock_amount 类型已写入" in reply
    assert "spec 变更已登记：c/a" in reply
    assert "spec 变更已登记：c/b" in reply
    assert "spec 变更已登记：c/c" in reply
    assert "__JSON_ACTION__" not in reply


def test_dispatch_json_prefix_priority(monkeypatch):
    """JSON action block wins even when a legacy prefix is present."""
    from wecom_server import router
    import scheduler

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(
        router.subprocess, "run",
        _fake_llm_reply('__JSON_ACTION__ {"action":"history","requirement":"ghost"}\n'
                        '__JSON_ACTION__ {"action":"approve","requirement":"req"}'))
    calls = {}
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None:
                        calls.__setitem__("approve", name) or 1)
    monkeypatch.setattr(scheduler, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(scheduler, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(scheduler, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    reply = fn()

    assert calls["approve"] == "req"
    assert "已批准并开始执行" in reply


def test_dispatch_json_unknown_requirement_error(monkeypatch):
    """JSON action for an unknown requirement returns a helpful error."""
    from wecom_server import router

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(
        router.subprocess, "run",
        _fake_llm_reply('__JSON_ACTION__ {"action":"approve","requirement":"ghost"}'))

    fn = dispatch("批准 ghost", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    reply = fn()

    assert "没有找到需求" in reply


def test_dispatch_json_approve_executes(monkeypatch):
    """JSON approve action triggers real scheduler.approve + dispatch."""
    from wecom_server import router
    import scheduler

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run",
                        _fake_llm_reply('__JSON_ACTION__ {"action":"approve","requirement":"req"}\n好的，开始执行'))
    calls = {}
    monkeypatch.setattr(scheduler, "approve",
                        lambda name, approved_by=None:
                        calls.__setitem__("approve", name) or 1)
    monkeypatch.setattr(scheduler, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(scheduler, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(scheduler, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": "/tmp/x"}], "/tmp", "u1")
    reply = fn()

    assert "已批准并开始执行" in reply
    assert calls["approve"] == "req"


def test_dispatch_json_spec_result(monkeypatch, tmp_path):
    """JSON spec_result action registers a spec change (hash update)."""
    from wecom_server import router

    root, _ = _make_spec_root(tmp_path)
    registry = [{"name": "req", "root": root}]

    monkeypatch.setattr(router, "_get_session_id", lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(
        router.subprocess, "run",
        _fake_llm_reply('__JSON_ACTION__ {"action":"spec_result","requirement":"req","module":"chg1/m1"}'))

    fn = dispatch("已修改 spec", registry, "/tmp", "u1")
    reply = fn()

    assert "spec" in reply or "已登记" in reply or "PARTIAL" in reply

    from state import StateManager
    st = StateManager(root).load()
    assert st["modules"]["chg1/m1"]["status"] == "PARTIAL"


def test_correction_loop_registers_spec_after_edit(monkeypatch, tmp_path):
    """G edited spec.md (snapshot exists) but replied approve without
    registration → the server re-drives the session; G appends spec_result;
    registration runs AND the original approve is carried back, so the
    user's approval takes effect in the same dispatch."""
    import scheduler as sched_mod
    from wecom_server import router
    from state import StateManager

    root, spec_path = _make_spec_root(tmp_path)
    with open(spec_path, "w") as f:
        f.write("# v2 changed")
    snap_dir = tmp_path / "snaps"
    _seed_spec_snapshot(snap_dir, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "m1")
    monkeypatch.setattr(router, "_SPEC_SNAP_DIR", str(snap_dir))

    fake_run, state = _fake_llm_sequence([
        '__JSON_ACTION__ {"action":"approve","requirement":"req"}',
        '__JSON_ACTION__ {"action":"spec_result","requirement":"req",'
        '"module":"chg1/m1"}',
    ])
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run", fake_run)
    monkeypatch.setattr(router, "_audit_line", lambda text: None)
    approved = []
    monkeypatch.setattr(sched_mod, "approve",
                        lambda name, approved_by=None:
                        approved.append(name) or 1)
    monkeypatch.setattr(sched_mod, "poll", lambda: None)
    monkeypatch.setattr(sched_mod, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(sched_mod, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": root}],
                  "/tmp", "u1")
    reply = fn()

    assert state["calls"] == 2
    assert "spec_result" in state["inputs"][1]
    assert "已登记" in reply
    assert StateManager(root).load()["modules"]["chg1/m1"]["status"] == "PARTIAL"
    assert approved == ["req"], "approve declared before correction must still run"
    assert "已批准并开始执行" in reply


def test_correction_loop_skipped_without_spec_edit(monkeypatch, tmp_path):
    """No spec snapshot for this session → approve executes on the first
    reply, exactly one LLM turn."""
    import scheduler as sched_mod
    from wecom_server import router

    snap_dir = tmp_path / "snaps"  # never created
    monkeypatch.setattr(router, "_SPEC_SNAP_DIR", str(snap_dir))
    fake_run, state = _fake_llm_sequence([
        '__JSON_ACTION__ {"action":"approve","requirement":"req"}',
    ])
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run", fake_run)
    approved = []
    monkeypatch.setattr(sched_mod, "approve",
                        lambda name, approved_by=None:
                        approved.append(name) or 1)
    monkeypatch.setattr(sched_mod, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(sched_mod, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(sched_mod, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": "/tmp/x"}],
                  "/tmp", "u1")
    reply = fn()

    assert state["calls"] == 1
    assert approved == ["req"]
    assert "已批准并开始执行" in reply


def test_correction_loop_exhausts_then_dispatch(monkeypatch, tmp_path):
    """G ignores two corrections and keeps replying approve → the last
    approve goes through the normal path (no infinite loop)."""
    import scheduler as sched_mod
    from wecom_server import router

    snap_dir = tmp_path / "snaps"
    _seed_spec_snapshot(snap_dir, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "m1")
    monkeypatch.setattr(router, "_SPEC_SNAP_DIR", str(snap_dir))
    fake_run, state = _fake_llm_sequence([
        '__JSON_ACTION__ {"action":"approve","requirement":"req"}',
        '__JSON_ACTION__ {"action":"approve","requirement":"req"}',
        '__JSON_ACTION__ {"action":"approve","requirement":"req"}',
    ])
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run", fake_run)
    approved = []
    monkeypatch.setattr(sched_mod, "approve",
                        lambda name, approved_by=None:
                        approved.append(name) or 1)
    monkeypatch.setattr(sched_mod, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(sched_mod, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(sched_mod, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": "/tmp/x"}],
                  "/tmp", "u1")
    reply = fn()

    assert state["calls"] == 3
    assert approved == ["req"]
    assert "已批准并开始执行" in reply


def test_correction_loop_ignores_stale_snapshots(monkeypatch, tmp_path):
    """Snapshots outside the edit window (e.g. a previous grill-me round)
    do not trigger the correction loop."""
    import scheduler as sched_mod
    from wecom_server import router

    snap_dir = tmp_path / "snaps"
    _seed_spec_snapshot(snap_dir, "sid", "m1", ts="20260819T181858")
    monkeypatch.setattr(router, "_SPEC_SNAP_DIR", str(snap_dir))
    fake_run, state = _fake_llm_sequence([
        '__JSON_ACTION__ {"action":"approve","requirement":"req"}',
    ])
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run", fake_run)
    approved = []
    monkeypatch.setattr(sched_mod, "approve",
                        lambda name, approved_by=None:
                        approved.append(name) or 1)
    monkeypatch.setattr(sched_mod, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(sched_mod, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(sched_mod, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": "/tmp/x"}],
                  "/tmp", "u1")
    reply = fn()

    assert state["calls"] == 1
    assert approved == ["req"]
    assert "已批准并开始执行" in reply


def test_correction_loop_other_sessions_snapshots_ignored(monkeypatch,
                                                         tmp_path):
    """Snapshots from a different session never trigger correction."""
    import scheduler as sched_mod
    from wecom_server import router

    snap_dir = tmp_path / "snaps"
    _seed_spec_snapshot(snap_dir, "ffffffff-eeee-dddd-cccc-bbbbbbbbbbbb", "m1")
    monkeypatch.setattr(router, "_SPEC_SNAP_DIR", str(snap_dir))
    fake_run, state = _fake_llm_sequence([
        '__JSON_ACTION__ {"action":"approve","requirement":"req"}',
    ])
    monkeypatch.setattr(router, "_get_session_id",
                        lambda uid, req="global": ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", True))
    monkeypatch.setattr(router.subprocess, "run", fake_run)
    approved = []
    monkeypatch.setattr(sched_mod, "approve",
                        lambda name, approved_by=None:
                        approved.append(name) or 1)
    monkeypatch.setattr(sched_mod, "load_pending",
                        lambda: {"pending": [{"requirement": "req"}]})
    monkeypatch.setattr(sched_mod, "load_config",
                        lambda: {"max_concurrency": 2})
    monkeypatch.setattr(sched_mod, "dispatch",
                        lambda entries, max_concurrency=2: ["req"])

    fn = dispatch("批准执行 req", [{"name": "req", "root": "/tmp/x"}],
                  "/tmp", "u1")
    reply = fn()

    assert state["calls"] == 1
    assert approved == ["req"]
    assert "已批准并开始执行" in reply


def test_pin_resumed_module_single_module():
    """Drafts all belonging to one module pin the resume run to it."""
    from wecom_server.router import _pin_resumed_module
    pinned = []
    sched = types.SimpleNamespace(
        pin_module=lambda name, key: pinned.append((name, key)))
    drafts = [{"id": 1, "module": "c/m-a"}, {"id": 2, "module": "c/m-a"}]

    assert _pin_resumed_module(sched, "req", drafts, {1, 2}) == "c/m-a"
    assert pinned == [("req", "c/m-a")]


def test_pin_resumed_module_spans_modules():
    """Cross-module adjudication leaves the run requirement-wide (no pin):
    machine.next() resumes each parked module first via _gray_resume."""
    from wecom_server.router import _pin_resumed_module
    pinned = []
    sched = types.SimpleNamespace(
        pin_module=lambda name, key: pinned.append((name, key)))
    drafts = [{"id": 1, "module": "c/m-a"}, {"id": 2, "module": "c/m-b"}]

    assert _pin_resumed_module(sched, "req", drafts, {1, 2}) is None
    assert pinned == []


def _patch_global_dispatch_env(monkeypatch, tmp_path):
    from wecom_server import router
    monkeypatch.setattr(router, "_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(router, "_system_state_snapshot", lambda registry: "")
    monkeypatch.setattr(router, "_workspace_snapshot", lambda: "")
    monkeypatch.setattr(router, "_chat_audit_settings",
                        lambda readonly=False: None)
    router._recent_activity.clear()


def test_global_turns_of_different_users_do_not_serialize(monkeypatch, tmp_path):
    """The LLM lock is per session: alice's slow global turn must not make
    bob's global turn wait (the old focus-keyed lock turned every user's
    global question into one global queue)."""
    from wecom_server import router
    _patch_global_dispatch_env(monkeypatch, tmp_path)

    entered, release = threading.Event(), threading.Event()

    def fake_turn(session_id, is_new, prompt, settings=None):
        if "SLOW" in prompt:
            entered.set()
            assert release.wait(10), "release never fired"
        return "【通用】ok"

    monkeypatch.setattr(router, "_run_llm_turn", fake_turn)
    data_dir = str(tmp_path)

    slow = threading.Thread(
        target=router.dispatch("总览 SLOW", [], data_dir, "alice"))
    slow.start()
    assert entered.wait(5), "slow turn never started"

    fast = threading.Thread(
        target=router.dispatch("总览 FAST", [], data_dir, "bob"))
    fast.start()
    fast.join(5)
    try:
        assert not fast.is_alive(), "bob's global turn waited for alice's"
    finally:
        release.set()
        slow.join(10)
        fast.join(10)


def test_same_session_turns_still_serialize(monkeypatch, tmp_path):
    """One session must never run two turns at once: same user, same focus."""
    from wecom_server import router
    _patch_global_dispatch_env(monkeypatch, tmp_path)

    entered, release = threading.Event(), threading.Event()
    started = []

    def fake_turn(session_id, is_new, prompt, settings=None):
        tag = "SLOW" if "SLOW" in prompt else "FAST"
        started.append(tag)
        if tag == "SLOW":
            entered.set()
            release.wait(10)
        return "【通用】ok"

    monkeypatch.setattr(router, "_run_llm_turn", fake_turn)
    data_dir = str(tmp_path)

    slow = threading.Thread(
        target=router.dispatch("总览 SLOW", [], data_dir, "alice"))
    slow.start()
    assert entered.wait(5), "slow turn never started"

    fast = threading.Thread(
        target=router.dispatch("总览 FAST", [], data_dir, "alice"))
    fast.start()
    fast.join(1)
    try:
        assert fast.is_alive() and started == ["SLOW"], \
            "same session must serialize its turns"
    finally:
        release.set()
        slow.join(10)
        fast.join(10)
