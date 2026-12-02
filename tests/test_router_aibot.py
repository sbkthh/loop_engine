"""Router widening for aibot: conversation-scoped sessions + group read-only."""
import types

import pytest


@pytest.fixture(autouse=True)
def _clean_recent(monkeypatch):
    from wecom_server import router
    monkeypatch.setattr(router, "_recent_activity", {})
    yield


def test_session_key_isolates_conversations(tmp_path, monkeypatch):
    from wecom_server import router
    monkeypatch.setattr(router, "_SESSION_DIR", str(tmp_path))

    a, a_new = router._get_session_id("alice", "req", "aibot:g:wr1")
    b, b_new = router._get_session_id("alice", "req", "aibot:g:wr2")
    assert a_new and b_new and a != b
    assert (tmp_path / "aibot_g_wr1__req.txt").exists()
    assert (tmp_path / "aibot_g_wr2__req.txt").exists()


def test_session_key_default_keeps_legacy_filename(tmp_path, monkeypatch):
    from wecom_server import router
    monkeypatch.setattr(router, "_SESSION_DIR", str(tmp_path))

    sid, is_new = router._get_session_id("alice", "global")
    assert is_new
    assert (tmp_path / "alice__global.txt").read_text() == sid


def test_recent_requirement_isolated_by_session_key():
    from wecom_server import router
    router._touch_recent("alice", "reqA", "aibot:g:wr1")

    assert router._recent_requirement("alice", "aibot:g:wr1") == "reqA"
    assert router._recent_requirement("alice", "aibot:g:wr2") is None
    assert router._recent_requirement("alice") is None


def test_group_readonly_blocks_approve(monkeypatch):
    from wecom_server import router
    called = []
    monkeypatch.setattr(router, "_execute_approve",
                        lambda *a, **k: called.append(a) or "approved")

    reply = router._dispatch_json_action(
        {"action": "approve", "requirement": "req"}, [], "/tmp", "u1",
        router._GROUP_READONLY_ACTIONS)

    assert "群聊只读" in reply
    assert called == []


def test_group_readonly_allows_history(monkeypatch):
    from wecom_server import router
    monkeypatch.setattr(router, "_execute_history",
                        lambda *a, **k: "hist ok")

    reply = router._dispatch_json_action(
        {"action": "history", "requirement": "ALL"}, [], "/tmp", "u1",
        router._GROUP_READONLY_ACTIONS)

    assert reply == "hist ok"


def test_default_allowlist_is_unrestricted(monkeypatch):
    from wecom_server import router
    called = []
    monkeypatch.setattr(router, "_approve_prefix_block", lambda *a: None)
    monkeypatch.setattr(router, "_execute_approve",
                        lambda *a, **k: called.append(a) or "approved")

    reply = router._dispatch_json_action(
        {"action": "approve", "requirement": "req"}, [], "/tmp", "u1")

    assert reply == "approved"
    assert called


def test_readonly_turn_adds_note_and_skips_correction(
        tmp_path, monkeypatch):
    from wecom_server import router
    prompts = []
    processed = {}

    monkeypatch.setattr(router, "_SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(router, "_detect_requirement", lambda m, r: "req")
    monkeypatch.setattr(router, "_system_state_snapshot", lambda r: "")
    monkeypatch.setattr(router, "_chat_audit_settings",
                        lambda readonly=False: processed.__setitem__(
                            "readonly", readonly))
    monkeypatch.setattr(router, "_run_llm_turn",
                        lambda sid, new, prompt, settings:
                        prompts.append(prompt) or "ok")
    monkeypatch.setattr(router, "_unregistered_edits",
                        lambda sid, reply: {"mod"})
    monkeypatch.setattr(router, "_process_llm_reply",
                        lambda *a, **k: processed.setdefault("reply", a))

    router._llm_dispatch("hi", [{"name": "req", "root": "/tmp"}], "/tmp",
                         "u1", "aibot:g:wr1",
                         router._GROUP_READONLY_ACTIONS)

    assert router._READONLY_NOTE in prompts[0]
    assert processed["readonly"] is True
    assert len(prompts) == 1, "correction loop must be skipped in readonly"
    assert processed["reply"][5] == "u1"
    assert processed["reply"][6] is router._GROUP_READONLY_ACTIONS


def test_readonly_audit_settings_include_guard():
    from wecom_server import router
    payload = router._audit_settings(readonly=True)
    assert "readonly_guard.sh" in payload
    assert "readonly_guard.sh" not in router._audit_settings(readonly=False)


def test_group_readonly_blocks_score(monkeypatch):
    from wecom_server import router
    called = []
    monkeypatch.setattr(router, "_execute_score",
                        lambda *a, **k: called.append(a) or "scored")

    reply = router._dispatch_json_action(
        {"action": "score", "requirement": "req"}, [], "/tmp", "u1",
        router._GROUP_READONLY_ACTIONS)

    assert "群聊只读" in reply
    assert called == []


def test_closed_requirement_blocks_score(monkeypatch):
    from wecom_server import router
    called = []
    monkeypatch.setattr(router, "_execute_score",
                        lambda *a, **k: called.append(a) or "scored")
    registry = [{"name": "req", "root": "/tmp/req", "status": "CLOSED",
                 "closed_at": "2026-01-01"}]

    reply = router._dispatch_json_action(
        {"action": "score", "requirement": "req"}, registry, "/tmp", "u1")

    assert "已结项" in reply
    assert called == []


def test_score_dispatches_to_executor(monkeypatch):
    from wecom_server import router
    called = []
    monkeypatch.setattr(router, "_execute_score",
                        lambda *a, **k: called.append(a) or "scored")

    reply = router._dispatch_json_action(
        {"action": "score", "requirement": "req", "module": "c/m"},
        [], "/tmp", "u1")

    assert reply == "scored"
    assert called


def _score_fixture(tmp_path, statuses):
    import json as _json
    root = tmp_path / "req"
    (root / ".loop").mkdir(parents=True)
    (root / ".loop" / "state.json").write_text(_json.dumps({
        "version": 1, "root_dir": str(root),
        "current": {"module": None, "action": None, "attempt": 0},
        "modules": {f"c/{name}": {"change_id": "c", "module_name": name,
                                  "status": status}
                    for name, status in statuses.items()},
        "gray_drafts": [], "trace": [], "audit_trail": []}))
    return [{"name": "req", "root": str(root)}]


def test_group_readonly_blocks_regate(monkeypatch):
    from wecom_server import router
    called = []
    monkeypatch.setattr(router, "_execute_regate",
                        lambda *a, **k: called.append(a) or "regated")

    reply = router._dispatch_json_action(
        {"action": "regate", "requirement": "req"}, [], "/tmp", "u1",
        router._GROUP_READONLY_ACTIONS)

    assert "群聊只读" in reply
    assert called == []


def test_closed_requirement_blocks_regate(monkeypatch):
    from wecom_server import router
    called = []
    monkeypatch.setattr(router, "_execute_regate",
                        lambda *a, **k: called.append(a) or "regated")
    registry = [{"name": "req", "root": "/tmp/req", "status": "CLOSED",
                 "closed_at": "2026-01-01"}]

    reply = router._dispatch_json_action(
        {"action": "regate", "requirement": "req"}, registry, "/tmp", "u1")

    assert "已结项" in reply
    assert called == []


def test_regate_dispatches_to_executor(monkeypatch):
    from wecom_server import router
    called = []
    monkeypatch.setattr(router, "_execute_regate",
                        lambda *a, **k: called.append(a) or "regated")

    reply = router._dispatch_json_action(
        {"action": "regate", "requirement": "req", "module": "m"},
        [], "/tmp", "u1")

    assert reply == "regated"
    assert called[0][:2] == ("req", "m")
    assert "缺少参数" in router._dispatch_json_action(
        {"action": "regate"}, [], "/tmp", "u1")


def _no_fork(*a, **k):
    raise AssertionError("must not fork")


def test_regate_action_explains_a_refusal_instead_of_forking(
        tmp_path, monkeypatch):
    """The forked CLI's refusal only reaches schedule.log; the reason (code
    changed since the block, not a gate block, ...) must come back in chat."""
    from wecom_server import router
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "BLOCKED"})
    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)
    monkeypatch.setattr(scheduler, "resolve_regate_module",
                        lambda state, module, root: (None, "阻塞后代码有改动"))
    monkeypatch.setattr(router.subprocess, "Popen", _no_fork)

    reply = router._execute_regate("req", "m1", registry, str(tmp_path))

    assert "无法重跑门禁" in reply
    assert "阻塞后代码有改动" in reply


def test_regate_action_waits_for_a_running_requirement(tmp_path, monkeypatch):
    from wecom_server import router
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "BLOCKED"})
    monkeypatch.setattr(scheduler, "is_locked", lambda root: True)
    monkeypatch.setattr(router.subprocess, "Popen", _no_fork)

    assert "正在执行中" in router._execute_regate(
        "req", None, registry, str(tmp_path))


def test_regate_action_forks_the_resolved_module(tmp_path, monkeypatch):
    from wecom_server import router
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "BLOCKED"})
    seen = {}
    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)
    monkeypatch.setattr(scheduler, "LOG_PATH", str(tmp_path / "schedule.log"))

    def resolve(state, module, root):
        seen["resolve"] = (sorted(state["modules"]), module, root)
        return "c/m1", None

    monkeypatch.setattr(scheduler, "resolve_regate_module", resolve)
    monkeypatch.setattr(
        router.subprocess, "Popen",
        lambda cmd, **k: seen.update(cmd=cmd) or types.SimpleNamespace(pid=1))

    reply = router._execute_regate("req", "m1", registry, str(tmp_path))

    assert seen["resolve"] == (["c/m1"], "m1", registry[0]["root"])
    assert seen["cmd"][-4:] == ["regate", "req", "--module", "c/m1"]
    assert "已开始重跑门禁" in reply
    assert "m1" in reply


def test_regate_is_documented_for_g_and_frozen_in_group_chats():
    from wecom_server import router
    assert "regate" in router._CLOSED_BLOCKED_ACTIONS
    assert "regate" not in router._GROUP_READONLY_ACTIONS
    assert "regate" in router._READONLY_NOTE


def test_score_action_reports_ambiguous_module_instead_of_silent_fork(
        tmp_path, monkeypatch):
    """Multiple scorable modules and no --module: the reply must carry the
    rejection. The forked CLI's error only reached schedule.log, leaving the
    user waiting forever for a score that never started."""
    from wecom_server import router
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "READY", "m2": "PARTIAL"})
    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)
    monkeypatch.setattr(scheduler, "_has_pending_gray_drafts",
                        lambda root: False)
    monkeypatch.setattr(scheduler, "_engine_cmd",
                        lambda *a: (_ for _ in ()).throw(
                            AssertionError("must not fork")))
    monkeypatch.setattr(router.subprocess, "Popen",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("must not fork")))

    reply = router._execute_score("req", None, registry, str(tmp_path))

    assert "无法评分" in reply
    assert "m1" in reply and "m2" in reply


def test_score_action_returns_cached_verdict_without_forking(
        tmp_path, monkeypatch):
    """Unchanged spec bytes → reply with the recorded score; no second LLM
    call, so the same bytes can never produce two different numbers."""
    from wecom_server import router
    import hashlib
    import json as _json
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "READY"})
    root = registry[0]["root"]
    spec = (tmp_path / "req" / "openspec" / "changes" / "c" / "specs"
            / "m1" / "spec.md")
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text("spec body")
    spec_hash = hashlib.md5(b"spec body").hexdigest()
    state_path = tmp_path / "req" / ".loop" / "state.json"
    state = _json.loads(state_path.read_text())
    state["modules"]["c/m1"].update({
        "last_score": 92, "score_cross": "PASS", "last_score_hash": spec_hash})
    state_path.write_text(_json.dumps(state))

    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)
    monkeypatch.setattr(scheduler, "_has_pending_gray_drafts",
                        lambda root: False)
    monkeypatch.setattr(router.subprocess, "Popen",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("must not fork")))

    reply = router._execute_score("req", "m1", registry, str(tmp_path))

    assert "沿用上次评分 92/100" in reply
    assert "强制评分" in reply


def test_score_action_force_forks_even_when_cached(tmp_path, monkeypatch):
    from wecom_server import router
    import hashlib
    import json as _json
    import types
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "READY"})
    spec = (tmp_path / "req" / "openspec" / "changes" / "c" / "specs"
            / "m1" / "spec.md")
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text("spec body")
    spec_hash = hashlib.md5(b"spec body").hexdigest()
    state_path = tmp_path / "req" / ".loop" / "state.json"
    state = _json.loads(state_path.read_text())
    state["modules"]["c/m1"].update({
        "last_score": 92, "score_cross": "PASS", "last_score_hash": spec_hash})
    state_path.write_text(_json.dumps(state))

    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)
    monkeypatch.setattr(scheduler, "_has_pending_gray_drafts",
                        lambda root: False)
    monkeypatch.setattr(scheduler, "LOG_PATH", str(tmp_path / "schedule.log"))
    spawned = []

    def fake_engine_cmd(*args):
        return ["loop_engine", *args]

    def fake_popen(cmd, **kwargs):
        spawned.append(list(cmd))
        return types.SimpleNamespace(pid=43)

    monkeypatch.setattr(scheduler, "_engine_cmd", fake_engine_cmd)
    monkeypatch.setattr(router.subprocess, "Popen", fake_popen)

    reply = router._execute_score("req", "m1", registry, str(tmp_path),
                                  force=True)

    assert "已开始评分" in reply
    assert spawned and "--force" in spawned[0]


def test_score_action_resolves_single_module_and_forks(tmp_path, monkeypatch):
    from wecom_server import router
    import types
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "READY", "m2": "SYNCED"})
    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)
    monkeypatch.setattr(scheduler, "_has_pending_gray_drafts",
                        lambda root: False)
    monkeypatch.setattr(scheduler, "LOG_PATH", str(tmp_path / "schedule.log"))
    forked = []

    def fake_engine_cmd(*args):
        forked.append(args)
        return ["loop_engine", *args]

    monkeypatch.setattr(scheduler, "_engine_cmd", fake_engine_cmd)
    monkeypatch.setattr(router.subprocess, "Popen",
                        lambda *a, **k: types.SimpleNamespace(pid=42))

    reply = router._execute_score("req", None, registry, str(tmp_path))

    assert "已开始评分" in reply and "m1" in reply
    assert forked and forked[0][-2:] == ("--module", "c/m1")


def test_module_remove_dispatches_and_reports(tmp_path, monkeypatch):
    from wecom_server import router
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "READY"})
    root = registry[0]["root"]
    spec = (tmp_path / "req" / "openspec" / "changes" / "c" / "specs"
            / "m1" / "spec.md")
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text("spec body")

    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)
    monkeypatch.setattr(scheduler, "_read_registry", lambda: registry)

    reply = router._dispatch_json_action(
        {"action": "module_remove", "requirement": "req", "module": "m1"},
        registry, str(tmp_path), "u1")

    assert "已删除模块" in reply
    assert "m1" in reply
    assert not spec.exists()


def test_spec_result_resolves_bare_name_for_a_new_module(tmp_path, monkeypatch):
    """Splitting a spec creates a module that is not in state yet. The chat
    prompt tells G a bare module name is fine, so registration must resolve
    it from the spec directory instead of demanding a full change/module key."""
    import json
    from wecom_server import router
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "READY"})
    root = tmp_path / "req"
    spec = root / "openspec/changes/c/specs/new-module/spec.md"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text("# new module\n")
    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)
    monkeypatch.setattr(scheduler, "poll", lambda: None)
    monkeypatch.setattr(scheduler, "_read_registry", lambda: registry)
    monkeypatch.setattr(router, "_audit_line", lambda *a: None)

    reply = router._execute_spec_result("req", "new-module", registry, str(tmp_path))

    assert "spec 变更已登记：c/new-module" in reply
    state = json.loads((root / ".loop/state.json").read_text())
    assert state["modules"]["c/new-module"]["status"] == "PARTIAL"


def test_spec_result_refuses_an_ambiguous_new_module_bare_name(tmp_path, monkeypatch):
    import json
    from wecom_server import router
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "READY"})
    root = tmp_path / "req"
    for change in ("c1", "c2"):
        spec = root / f"openspec/changes/{change}/specs/shared/spec.md"
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text("# shared\n")
    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)

    reply = router._execute_spec_result("req", "shared", registry, str(tmp_path))

    assert "多个" in reply
    assert "c1/shared" in reply and "c2/shared" in reply
    state = json.loads((root / ".loop/state.json").read_text())
    assert "c1/shared" not in state["modules"]
    assert "c2/shared" not in state["modules"]


def test_module_remove_blocked_in_group(tmp_path, monkeypatch):
    from wecom_server import router

    reply = router._dispatch_json_action(
        {"action": "module_remove", "requirement": "req", "module": "m1"},
        [], str(tmp_path), "u1", router._GROUP_READONLY_ACTIONS)

    assert "群聊只读" in reply


def test_module_remove_rejected_without_user_delete_intent(tmp_path, monkeypatch):
    """G cannot delete a module on its own — the user must explicitly say
    '删除模块' in their message, same safety pattern as approve."""
    from wecom_server import router

    reply = router._process_llm_reply(
        '__JSON_ACTION__ {"action":"module_remove","requirement":"req","module":"m1"}',
        "看看这个模块的状态", "req", [], str(tmp_path), "u1",
        approve_text="看看这个模块的状态")

    assert "无法自动删除" in reply
    assert "删除模块" in reply


def test_module_remove_allowed_with_explicit_intent(tmp_path, monkeypatch):
    from wecom_server import router
    import scheduler

    registry = _score_fixture(tmp_path, {"m1": "READY"})
    spec = (tmp_path / "req" / "openspec" / "changes" / "c" / "specs"
            / "m1" / "spec.md")
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text("spec body")
    monkeypatch.setattr(scheduler, "is_locked", lambda root: False)
    monkeypatch.setattr(scheduler, "_read_registry", lambda: registry)

    reply = router._process_llm_reply(
        '__JSON_ACTION__ {"action":"module_remove","requirement":"req","module":"m1"}',
        "删除模块 m1", "req", registry, str(tmp_path), "u1",
        approve_text="删除模块 m1")

    assert "已删除模块" in reply
