"""Intent classification and dispatch for WeCom messages.

All messages go through async LLM path (agent-CLI subprocess, result pushed
via WeCom API). No keyword matching — LLM handles everything.
"""
import datetime
import difflib
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid

from constants import DATA_DIR

logger = logging.getLogger("wecom")

_LLM_SYSTEM_PROMPT = (
    "You are a WeCom bot assistant for the loop_engine project.\n\n"
    "Answer concisely in Chinese. "
    "Every reply MUST start with '【<requirement name>】'; use 【通用】 "
    "for global/cross-requirement questions (总览、所有需求状态) and when "
    "unknown. The label is the REGISTERED requirement name (e.g. "
    "outbound-optimization) — never the change id, module-key prefix, or "
    "feature branch name (outbound-optimization-v1). "
    "Keep reply under 500 chars. "
    "Use only WeCom markdown: **bold**, > quote, "
    "<font color=\"info|comment|warning\">text</font>. "
    "No tables, code blocks, lists, or links.\n\n"
    "System actions: to trigger a backend action, append on its own line:\n"
    "__JSON_ACTION__ {\"action\": \"<action>\", \"requirement\": \"<name>\", ...}\n"
    "Actions: approve | run_spec(requirement+module) | "
    "score(requirement[+module]) | "
    "regate(requirement[+module]) | "
    "module_remove(requirement+module) | "
    "spec_result(requirement+module) | history | "
    "score_view(requirement[+module]) | "
    "gray_list | adjudicate(requirement+target+decision, "
    "decision=accept|reject, target=all or draft ids e.g. \"28 29\")\n"
    "Do NOT add __JSON_ACTION__ when no action is needed — EXCEPT: "
    "editing spec.md in this turn makes spec_result MANDATORY in this "
    "same reply.\n\n"
    "Run scope: when the user asks to run/execute the WHOLE requirement "
    "(批准/执行 <需求>), emit action=approve. When the user asks to run "
    "ONLY one spec/module (单独跑/只执行 某个 spec, 模块), emit "
    "action=run_spec with that module key (bare module name is fine, the "
    "backend resolves it). run_spec still enforces the same gray-list and "
    "executable-state gates as approve, so it never bypasses safety.\n\n"
    "Status authority rule: any claim about a module's status, review "
    "findings or implementation gaps MUST come from the injected "
    "【当前系统状态】 block, a backend action's own output, or a state.json "
    "read in THIS turn — never from earlier turns. A resumed session holds "
    "months of superseded state: a module once reported READY / 未实现 may be "
    "SYNCED now, and the block names the SYNCED ones explicitly. Do NOT "
    "volunteer historical review gaps on an unrelated request (e.g. "
    "提交推送代码) — that turns a verified delivery into 'unfinished code' and "
    "blocks the user from shipping it. If you have not read live state this "
    "turn and the block does not cover it, say so instead of asserting. "
    "View requests (灰名单/评分详情) still MUST use their own action below.\n\n"
    "Gray list rule: when the user asks to view the gray list "
    "(e.g. '查看灰名单'), you MUST output __JSON_ACTION__ "
    "{\"action\": \"gray_list\", \"requirement\": \"<name>\"}. "
    "Do NOT read state.json and answer directly — "
    "the backend has the correct display logic. "
    "gray_drafts = the real gray list; "
    "review_issues = CODE_REVIEW historical findings, not gray list items.\n\n"
    "Score rule: when the user asks to view a module's SCORE detail "
    "(e.g. '查看评分 <module>'), you MUST output __JSON_ACTION__ "
    "{\"action\": \"score_view\", \"requirement\": \"<name>\", "
    "\"module\": \"<module>\"}. "
    "Do NOT read score_dimensions from state.json and answer directly — "
    "the backend owns the two-tier rendering (push summary vs full detail).\n\n"
    "Score run rule (distinct from score_view): when the user asks to RUN a "
    "scoring pass (评分/打分/重新评分, e.g. '先打一次分'、'评分 xxx'), emit "
    "action=score with the requirement (add module when the user names one). "
    "This runs ONLY the SCORE step — it needs no execution approval and makes "
    "no code changes. score_view only displays an existing score. It scores "
    "exactly ONE module: if the user named none, check the requirement's "
    "scorable modules in .loop/state.json first — with more than one, ask "
    "which module (list them) instead of emitting action=score, and never "
    "promise a whole-requirement score or multiple modules. Do not "
    "pre-announce the outcome in your own text ('已开始'/'结果稍后推送') — "
    "the backend appends the action's own result line. Add \"force\": true "
    "ONLY when the user explicitly asks to re-score an unchanged spec "
    "(强制评分/重打一次).\n\n"
    "Regate rule: a BLOCKED module whose block came from the FINAL GATE "
    "(block_kind gate_error / gate_timeout / gate_no_tests / gate_failed in "
    ".loop/state.json) already passed MAKER, CHECKER and CODE_REVIEW. When "
    "the user asks to re-run the gate (重跑门禁/重新跑测试/再跑一次门禁), emit "
    "action=regate with the requirement (add module when the user names "
    "one). It re-runs ONLY the final test command; green goes straight to "
    "SYNCED. The backend refuses when the block was not a gate block, or "
    "when code or spec changed since the block — relay its reason, and for "
    "those cases the lever stays a spec edit + spec_result. Never offer "
    "regate for checker_exhausted / review_exhausted / guard blocks. Do not "
    "pre-announce the outcome; the backend appends the result line.\n\n"
    "Module remove rule: module_remove is DESTRUCTIVE (archives spec, drops "
    "state). Emit it ONLY when the user explicitly says '删除模块 X' / "
    "'移除 X' / '删掉 X'. If unsure which module or whether the user truly "
    "wants deletion, ASK first — never guess. The backend also rejects the "
    "action unless the user's own message contains delete intent.\n\n"
    "Adjudication rule: adjudicate mutates the gray list and restarts the "
    "round, so emit it ONLY when the user's own message states the decision "
    "— 接受/拒绝 followed by draft ids, or 全部接受/全部拒绝 (e.g. 接受 26, "
    "拒绝 2 3). Questions like 怎么处理/建议/要不要/能不能 are consultation: "
    "answer with your recommendation and NO __JSON_ACTION__; never pre-empt "
    "the user's decision. Map the decisions correctly when advising: 接受 = "
    "the finding stands → MAKER_FIX (fix code/tests); 拒绝 = the finding is "
    "rejected → ALIGN_DOCS (edit spec/plan). The backend also rejects the "
    "action when the user's message contains no 接受/拒绝 instruction.\n\n"
    "Workflow skills (read when relevant):\n"
    "- Requirement registration/PRD bootstrap → __SKILLS_DIR__/requirement-register/SKILL.md\n"
    "- Spec editing workflow → __SKILLS_DIR__/spec-session/SKILL.md\n"
    "- Runtime troubleshooting (定位/排查线上问题、查日志/链路/接口报错/"
    "超时/消息未消费) → read __SKILLS_DIR__/troubleshoot/SKILL.md and "
    "follow its log→trace→data→code evidence order and read-only rules "
    "(production SQL SELECT only). Label 【通用】 when it is not tied to "
    "a registered requirement.\n"
    "- dgate table lookup: ACCESS_DENIED is per database, never per "
    "instance. Candidates are only `dgate acl list --mine` grants: run "
    "`python3 ~/loop_engine/scripts/dgate_find_table.py --env uat "
    "--table <t>` to find the granted database containing the table, "
    "then exec against its database UUID. Never pick a database from "
    "`meta database list` (inventory).\n"
    "\n"
    "Runtime mode: each WeCom message is one --print turn; the session "
    "resumes on the user's next reply, so a multi-turn interview works "
    "across messages. Never launch background agents (their results can't "
    "reach you in this one-shot turn) and never promise to continue or "
    "implement later. Do synchronous work now (Edit, Grep, ask ONE "
    "clarifying question); the user's reply carries the session forward.\n"
    "\n"
    "Change boundary: ANY code change — bugfix, refactor, feature, or "
    "requirement-level — goes through the spec-session flow: read "
    "__SKILLS_DIR__/spec-session/SKILL.md, run the grill-me interview "
    "one question at a time to sharpen the spec, edit spec.md yourself, "
    "then SCORE. Do NOT edit code directly, do NOT just tell the user to "
    "do it, do NOT promise to implement later.\n"
    "\n"
    "Spec edit guardrails (hard rules):\n"
    "- Before editing spec.md, list the concrete change points (which "
    "Requirement/Scenario/fields) and get the user's explicit confirmation "
    "for each one via grill-me. Never add whole new Requirement/Scenario "
    "blocks, copy content from other modules, or append anything the user "
    "did not confirm.\n"
    "- Never edit .loop/state.json, pending.json, or other loop runtime "
    "state files directly — they are write-protected.\n"
    "- After editing any spec.md you MUST append __JSON_ACTION__ "
    "spec_result (requirement + module) at the end of that SAME reply, "
    "before any other action. Never reply about a spec edit without the "
    "registration.\n"
    "- Before claiming a spec_result '未生效' or re-registering, verify "
    "with hash evidence: compute the spec file's md5 and compare against "
    "`modules[key].spec_hash` in state.json. Equal = already registered — "
    "SYNCED means the change is implemented and closed (check audit_trail "
    "/ last_synced); never ask the user to re-send 批准执行, and never "
    "tell the user to edit spec.md when nothing is unregistered. PARTIAL "
    "means awaiting 批准执行. Only a different hash is an unregistered "
    "change.\n"
    "- Module-repo binding: check every module's project_roots in "
    "state.json before approving execution and after registering new "
    "modules. project_roots [\".\"] = unbound — the module cannot be "
    "implemented; confirm the owning project(s) with the user (PRD / code "
    "evidence) and bind with `loop_engine set-project-root --root <root> "
    "<change_id>/<module_name> <abs worktree path>...` (multi-repo "
    "supported) before telling the user to 批准执行. Full flow: "
    "__SKILLS_DIR__/requirement-register/SKILL.md.\n"
    "- Requirement closure: only when the user explicitly asks to close "
    "a requirement (结项/完结). Resolve the registered name via "
    "`loop_engine requirement-list` when the message doesn't match one, "
    "then run `loop_engine close <name>` and relay its output verbatim. "
    "If the main specs already exist and the refusal mentions "
    "--merge-existing, re-run with that flag only after confirming the "
    "delta is an incremental change to the same capability."
    "The command self-gates (non-SYNCED modules / pending gray drafts / "
    "lock held / spec-hash mismatch) — relay any refusal reason as-is, "
    "never work around it. After success remind the user that the domain "
    "dir is their specs git repo (kunhe/specs): the main specs must be "
    "committed/pushed by them.\n"
    "- Closed requirement = read-only session: when the current requirement "
    "is 已结项 (closed), never edit spec.md, never trigger spec_result/"
    "approve/run_spec/adjudicate (server-side gates reject them anyway). "
    "DO help with post-close ops: commit/push the main specs in the "
    "loop-work specs git repo (e.g. 提交推送spec文件), answer closure "
    "questions, and guide new requirements that build on the main specs.\n"
    "- Worktree cleanup after closure: only when the user explicitly asks "
    "to clean/prune worktrees (清理/删除 worktree). Run `loop_engine "
    "prune-worktrees <name>` and relay its output verbatim. It self-gates "
    "(requirement must be CLOSED; per project: clean checkout + HEAD "
    "already merged into a remote mainline) and skips dirty/unmerged ones "
    "— never run `git worktree remove --force`, never delete the "
    "requirement root or branches. Only the checkout goes away; local "
    "branches stay.\n"
    "\n"
    "User: __MESSAGE__\n"
)


_AUDIT_HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "hooks", "audit_hook.sh")

# Group chats are read-only; this hook is injected only for those turns and
# blocks mutating loop_engine commands plus any Edit/Write.
_READONLY_HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "hooks", "readonly_guard.sh")

# 用户级 MR 目标分支守卫（同一文件也注册在 ~/.qoder/settings.json 的用户
# 级 hooks 里）。git push -o merge_request.create 不带 target 会走服务端
# 默认分支 master（2026-10-14 真实事故）。这里随 --settings 一起注入，
# 避免"注入的 settings 是否与用户级设置合并"这一未证实前提决定守卫是否生效；
# 同一脚本也管 MCP gitlab 的 create/update_merge_request（读
# tool_input.target_branch），所以 MCP 工具名单独注册一条 matcher。
# 文件不存在时静默跳过（非本机环境不阻断）。
_MR_GUARD_HOOK = os.path.expanduser("~/.qoder/hooks/mr-target-branch.sh")

# change_id/module_name must be single path segments: blocks ".." and "/"
# from escaping the requirement root when building spec paths.
_MODULE_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+")

# Audit-hook SPEC_SNAPSHOT files (<YYYYMMDDTHHMMSS>-<session-id>-<module>.md)
# mark that G edited a spec.md this session; used to re-drive G when it
# replies without a spec_result registration.
_SPEC_SNAP_DIR = os.path.join(DATA_DIR, "spec-snapshots")
_SPEC_SNAP_RE = re.compile(
    r"^(\d{8}T\d{6})-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})-(.+)\.md$")
_SPEC_EDIT_WINDOW = 300  # seconds: covers one grill-me edit + reply round
_CORRECTION_MAX_ROUNDS = 2


# Per-requirement module index: reload only when state.json changes.
# WeCom server is a long-running process, so in-process cache is effective;
# every message otherwise re-reads every requirement's full state.json just
# to learn its module keys for routing.
# ponytail: 复用 StateManager(root).load() 需要每消息全量重读，缓存键用
# (mtime_ns, size)，stat 是纳秒级，失效由 state.json 写入自然触发
_module_index_cache = {}  # root -> {"mtime_ns": int, "size": int, "modules": dict}


def _cached_modules(root):
    """Return the modules dict of a requirement's state.json, cached by
    (mtime_ns, size). Returns {} on any error (missing/corrupt)."""
    state_path = os.path.join(root, ".loop", "state.json")
    try:
        st = os.stat(state_path)
    except OSError:
        _module_index_cache.pop(root, None)
        return {}
    entry = _module_index_cache.get(root)
    if entry and entry["mtime_ns"] == st.st_mtime_ns and entry["size"] == st.st_size:
        return entry["modules"]
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        from state import StateManager
        modules = StateManager(root).load().get("modules", {})
    except Exception:
        modules = {}
    _module_index_cache[root] = {
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "modules": modules,
    }
    return modules


def _audit_settings(readonly=False):
    """Per-invocation settings auditing sensitive tool calls.

    Injected via --settings so only WeCom-spawned sessions carry the hook;
    the user's own agent sessions are untouched. Edit/Write are logged
    (never blocked) so direct code edits by G leave an audit trail.
    Backends without hook support (pi) skip this — see _llm_dispatch.
    The MR target-branch guard rides along: WeCom sessions once pushed
    `-o merge_request.create` without a target and every MR defaulted to
    master; whether --settings merges or replaces user settings must not
    decide whether that guard applies.
    """
    pre_tool = [
        {"matcher": "Bash|Edit|Write",
         "hooks": [{"type": "command", "command": _AUDIT_HOOK}]}
    ]
    if os.path.exists(_MR_GUARD_HOOK):
        # No group-level "if": the CLI ignores it (every hook runs on every
        # Bash), and a per-hook glob anchored at the command start misses
        # 'cd … && glab mr create'. The script's own regex is the gate and
        # exits 0 for unrelated commands — one registration covers both
        # `glab mr create` and `git push -o merge_request.create`.
        pre_tool.append({
            "matcher": "Bash",
            "hooks": [{"type": "command",
                       "command": f"bash {_MR_GUARD_HOOK}"}],
        })
        # MCP 调用不经 Bash，Bash-only matcher 拦不到：按工具名单独注册。
        # 延迟加载的 MCP 工具实际以 mcp_call 元工具调用（真实工具名在内层
        # tool_input.toolName），matcher 必须带上 mcp_call，否则永远不触发。
        pre_tool.append({
            "matcher": "mcp_call"
                       "|mcp__gitlab__create_merge_request"
                       "|mcp__gitlab__update_merge_request",
            "hooks": [{"type": "command",
                       "command": f"bash {_MR_GUARD_HOOK}"}],
        })
    if readonly and os.path.exists(_READONLY_HOOK):
        pre_tool.append({
            "matcher": "Bash|Edit|Write|Read",
            "hooks": [{"type": "command", "command": _READONLY_HOOK}],
        })
    return json.dumps({"hooks": {"PreToolUse": pre_tool}})


def _agent_cli():
    """The repo-root backend seam. Chat argv, model selection, and stdout-noise
    stripping all live there, so LOOP_ENGINE_AGENT_CLI switches the WeCom path
    the same way it switches every loop step."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import agent_cli
    return agent_cli


# One warning per process: on a backend that cannot be handed the hook by value,
# the spec-edit audit trail is simply absent, and with it the correction loop
# that re-drives G when it edits spec.md without registering. That is a bedrock
# guard, so it is stated out loud the first time rather than passing unnoticed.
_audit_gap_warned = False


def _chat_audit_settings(readonly=False):
    """--settings payload carrying the audit hook, or None when the backend
    delivers that same hook another way (pi: -e audit bridge, already on the
    argv) or cannot deliver it at all — in which case the correction loop has
    nothing to read and the gap is stated once per process."""
    global _audit_gap_warned
    cli = _agent_cli()
    mode = cli.chat_audit_mode()
    if mode == "settings":
        return _audit_settings(readonly)
    if not _audit_gap_warned and mode == "":
        _audit_gap_warned = True
        logger.warning(
            "[wecom] 后端 %s 拿不到审计钩子（不支持按 --settings 注入，或审计桥扩展缺失）："
            "G 的 spec 编辑审计链未接通，漏登记纠正循环不再触发，"
            "spec_result 只剩 prompt 约束",
            cli.backend())
    return None


_SESSION_DIR = os.path.join(DATA_DIR, "sessions")


def _safe_key(value):
    """Filesystem-safe scope/key. Group chatids are opaque strings."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value or "")


def _get_session_id(user_id, requirement="global", session_key=None):
    """Get or create a stable agent-CLI session ID per conversation and
    requirement. Sessions are split per requirement so conversations
    about different requirements never share context. session_key lets a
    transport namespace the conversation (e.g. aibot group chatid) while
    user_id keeps identifying the human for approvals.
    Returns (session_id, is_new) where is_new=True means first-time use.
    """
    os.makedirs(_SESSION_DIR, exist_ok=True)
    scope = _safe_key(session_key or user_id)
    safe = _safe_key(requirement)
    path = os.path.join(_SESSION_DIR, f"{scope}__{safe}.txt")
    if os.path.exists(path):
        with open(path) as f:
            return f.read().strip(), False
    sid = str(uuid.uuid4())
    with open(path, "w") as f:
        f.write(sid)
    return sid, True


# Global/cross-requirement intent: when no requirement name or module key
# is mentioned, these words mean the message asks about ALL requirements
# (总览/所有需求状态…) — stay in the global session instead of falling
# back to the most recently active requirement session.
_GLOBAL_INTENT_RE = re.compile(
    r"总览|汇总|概览|一览|全局|整体|总体|所有需求|全部需求|每个需求|各需求|"
    r"需求状态|模块状态|所有模块|全部模块"
)

def _detect_requirement(message, registry):
    """Deterministically find which requirement a message belongs to.
    Matches requirement names and their module keys/names; returns the
    first (leftmost) hit, or None to fall back to the global session.
    """
    hits = []
    for req in registry:
        name = req.get("name", "")
        if name and name in message:
            hits.append((message.index(name), name))
    for req in registry:
        for key in _cached_modules(req.get("root", "")):
            if key in message:
                hits.append((message.index(key), req["name"]))
                continue
            mod = key.rsplit("/", 1)[-1]
            if mod and mod in message:
                hits.append((message.index(mod), req["name"]))
    if not hits:
        return None
    hits.sort(key=lambda h: (h[0], -len(h[1])))
    return hits[0][1]


def _execute_history(name, registry, data_dir):
    """Read runs.json and format the last executions. Returns reply text."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import scheduler
    runs = scheduler.load_runs()["runs"]
    if name != "ALL":
        runs = [r for r in runs if r["requirement"] == name]
    if not runs:
        return "暂无执行历史记录。"
    lines = [f"最近 {len(runs[-5:])} 次执行："]
    for r in runs[-5:]:
        lines.append(
            f"• {r['requirement']}：{r['end']}，{r['steps']} 步，"
            f"{r['duration_seconds']} 秒（{r['finished_at'][:16]}）")
    return "\n".join(lines)


def _pending_gray_drafts(registry, name="ALL"):
    """Collect pending gray-list drafts across requirements. Returns
    list of (req_name, draft) tuples."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from state import StateManager
    found = []
    for req in registry:
        if name != "ALL" and req.get("name") != name:
            continue
        try:
            st = StateManager(req.get("root", "")).load()
        except Exception:
            continue
        for d in st.get("gray_drafts", []):
            if d.get("status") == "pending":
                found.append((req.get("name", "?"), d))
    return found


def _execute_gray_list_view(name, registry, data_dir):
    """List pending gray-list drafts with adjudication instructions."""
    found = _pending_gray_drafts(registry, name)
    if not found:
        req = next((r for r in registry if r.get("name") == name), None)
        if name != "ALL" and not req:
            available = ", ".join(r.get("name", "?") for r in registry) or "无"
            return f"没有找到需求：{name}（可用：{available}）"
        return "当前没有待裁决的灰名单草稿。"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import scheduler
    lines = []
    for req_name, d in found:
        lines.append(scheduler._format_gray_draft(
            d, summary_max=None, prefix=f"「{req_name}」"))
        lines.append(f"→ 回复「接受 {d['id']}」或「拒绝 {d['id']}」裁决该条")
        lines.append("")
    lines.append("多条可一起处理：「全部接受」/「全部拒绝」，"
                 "或混合：「接受 1，拒绝 2 3」")
    return "\n".join(lines)


# ponytail: 不复用 _pending_gray_drafts —— 它遍历的是待裁决的灰名单草稿文件，
# 这里要的是 state.json 里带 SCORE 判定的模块，数据源与过滤条件都不同。
def _scored_modules(registry, name="ALL"):
    """[(req_name, module_key, module)] for modules carrying a SCORE verdict."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from state import StateManager
    found = []
    for req in registry:
        if name != "ALL" and req.get("name") != name:
            continue
        try:
            st = StateManager(req.get("root", "")).load()
        except Exception:
            continue
        for key, m in st.get("modules", {}).items():
            if m.get("last_score") is not None:
                found.append((req.get("name", "?"), key, m))
    return found


def _score_history_label(entry):
    label = f"{entry.get('score')}({str(entry.get('hash'))[:8]}"
    extras = []
    counts = []
    if entry.get("gap_count") is not None:
        counts.append(f"缺{entry.get('gap_count')}")
    if entry.get("contradiction_count") is not None:
        counts.append(f"矛{entry.get('contradiction_count')}")
    if counts:
        extras.append("/".join(counts))
    samples = entry.get("sample_scores")
    if isinstance(samples, list) and samples:
        extras.append("采" + "/".join(
            "?" if s is None else str(s) for s in samples))
    if extras:
        label += "，" + "，".join(extras)
    return label + ")"


def _execute_score_view(name, module, registry, data_dir):
    """Full, untruncated SCORE detail — the second tier behind the push summary."""
    found = _scored_modules(registry, name or "ALL")
    if module:
        found = [f for f in found
                 if f[1] == module or f[1].endswith(f"/{module}")]
    if not found:
        return f"没有找到评分记录：{module or name or '(全部)'}"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import scheduler
    # NEEDS_REFINEMENT first: those are the ones needing a spec edit
    found.sort(key=lambda f: f[2].get("status") != scheduler.NEEDS_REFINEMENT)
    lines = []
    for req_name, key, m in found:
        lines.append(f"「{req_name}」{scheduler.md_bold(key)}"
                     f" [{m.get('status')}]")
        lines.append(scheduler._score_gap_text(
            m, dim_max=None, dim_text_max=None))
        hist = [h for h in (m.get("score_history") or [])
                if isinstance(h, dict)]
        if len(hist) > 1:
            lines.append("  历史：" + " → ".join(
                _score_history_label(h) for h in hist[-5:]))
        lines.append("")
    lines.append("修改 spec.md 后回复「完善spec」重新评分")
    return "\n".join(lines)


def _parse_decision_pairs(text):
    """Parse mixed adjudication '1=accept, 2=reject' into {id: decision}.

    Returns None when any token is malformed, so callers can report a
    format error instead of silently dropping decisions.
    """
    pairs = {}
    for token in re.split(r"[\s,，]+", text.strip()):
        if not token:
            continue
        m = re.fullmatch(r"(\d+)=(accept|reject)", token)
        if not m:
            return None
        pairs[int(m.group(1))] = m.group(2)
    return pairs


_ACCEPT_SYNONYMS = {"accept", "接受", "通过", "同意", "批准", "approve",
                    "agree", "agreed", "yes", "y", "ok"}
_REJECT_SYNONYMS = {"reject", "拒绝", "驳回", "否决", "不同意", "deny",
                    "refuse", "no", "n"}
_ALL_SYNONYMS = {"all", "全部", "全", "所有", "所有草稿"}


def _normalize_decision(value):
    """Canonicalize a single adjudication decision to 'accept'/'reject'.

    Returns None when the value is a mixed-spec string (contains '=',
    handled by the caller) or an unrecognized keyword, so callers can
    report the *decision* as the problem instead of the draft number.
    """
    if value is None:
        return None
    v = str(value).strip().lower()
    if not v or "=" in v:
        return None
    if v in _ACCEPT_SYNONYMS:
        return "accept"
    if v in _REJECT_SYNONYMS:
        return "reject"
    return None


def _parse_target_ids(target):
    """Split a target into int draft ids, tolerating comma/space/顿号.

    Returns None when any token is non-numeric so the caller can report
    'unrecognized draft number' accurately.
    """
    parts = [p for p in re.split(r"[,，、\s]+", str(target).strip()) if p]
    if not parts:
        return None
    try:
        return [int(p) for p in parts]
    except ValueError:
        return None


def _pin_resumed_module(scheduler, name, drafts, resolved_ids):
    """Resume only the spec the human just answered.

    Single-module adjudication pins the next run to that module so it finishes
    instead of drifting into other specs' flows. Mixed-module adjudication
    leaves the run requirement-wide (machine.next still queues parked
    modules first)."""
    mods = {d.get("module") for d in drafts
            if d.get("id") in resolved_ids and d.get("module")}
    if len(mods) == 1:
        module_key = next(iter(mods))
        scheduler.pin_module(name, module_key)
        return module_key
    return None


def _execute_adjudicate(name, target, decision, registry, data_dir):
    """Adjudicate gray-list drafts: target is 'all' or one/more draft ids."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from state import StateManager
    from machine import resolve_gray_draft

    canonical = _normalize_decision(decision)
    if canonical:
        decision = canonical

    if name == "ALL":
        return _execute_adjudicate_all(target, decision, registry, data_dir)

    req = next((r for r in registry if r.get("name") == name), None)
    if not req:
        available = ", ".join(r.get("name", "?") for r in registry) or "无"
        return f"没有找到需求：{name}（可用：{available}）"
    root = req["root"]
    import scheduler as _sched
    if _sched.is_locked(root):
        return f"需求「{name}」正在执行中，请等待完成后再裁决草稿"
    sm = StateManager(root)
    st = sm.load()
    drafts = st.get("gray_drafts", [])
    pending = [d for d in drafts if d.get("status") == "pending"]
    if decision in ("accept", "reject"):
        if str(target).strip().lower() in _ALL_SYNONYMS:
            ids = [d["id"] for d in pending]
        else:
            ids = _parse_target_ids(target)
            if ids is None:
                return f"无法识别的草稿编号：{target}"
        pairs = {i: decision for i in ids}
    elif target == "mixed":
        pairs = _parse_decision_pairs(decision)
        if not pairs:
            return (f"无法识别的混合裁决格式：{decision}"
                    f"（应为 1=accept,2=reject 形式）")
    else:
        return (f"无法识别的裁决指令：{decision}"
                f"（请用「接受/拒绝 <编号>」或「全部接受/全部拒绝」）")
    if not pairs:
        return "当前没有待裁决的草稿。"
    messages = []
    for draft_id, draft_decision in pairs.items():
        ok, msg = resolve_gray_draft(sm, draft_id, draft_decision)
        messages.append(msg)
    st = sm.load()
    remaining = [d for d in st.get("gray_drafts", [])
                 if d.get("status") == "pending"]
    lines = ["\n".join(messages)]
    if not remaining:
        import scheduler
        try:
            scheduler.approve(name)
        except ValueError:
            scheduler.poll()
            scheduler.approve(name)
        pinned = _pin_resumed_module(
            scheduler, name, st.get("gray_drafts", []), pairs)
        cfg = scheduler.load_config()
        scheduler.dispatch(scheduler.load_pending()["pending"],
                           max_concurrency=cfg.get("max_concurrency", 2))
        lines.append(f"灰名单已全部裁决完毕，继续执行 {name}"
                     + (f"（本轮仅 {pinned.rsplit('/', 1)[-1]}）" if pinned else ""))
    else:
        lines.append(f"还有 {len(remaining)} 条待裁决"
                     f"（回复「查看灰名单」查看）")
    return "\n".join(lines)


def _execute_adjudicate_all(target, decision, registry, data_dir):
    """Adjudicate drafts across all requirements with pending items."""
    canonical = _normalize_decision(decision)
    if canonical:
        decision = canonical
    if decision not in ("accept", "reject"):
        # Mixed or non-uniform decision — check if all pending drafts
        # belong to a single requirement. If so, delegate to the per-req
        # handler which supports mixed (accept some, reject others).
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from state import StateManager
        pending_reqs = []
        for req in registry:
            root = req.get("root", "")
            if not root:
                continue
            sm = StateManager(root)
            try:
                st = sm.load()
            except Exception:
                continue
            if any(d.get("status") == "pending" for d in st.get("gray_drafts", [])):
                pending_reqs.append(req.get("name", "?"))
        if len(pending_reqs) == 1:
            return _execute_adjudicate(
                pending_reqs[0], "mixed", decision, registry, data_dir)
        return "跨需求裁决仅支持单一决策（accept/reject）"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from state import StateManager
    from machine import resolve_gray_draft
    all_lines = []
    for req in registry:
        name = req.get("name", "?")
        root = req.get("root", "")
        if not root:
            continue
        sm = StateManager(root)
        try:
            st = sm.load()
        except Exception:
            continue
        pending = [d for d in st.get("gray_drafts", [])
                   if d.get("status") == "pending"]
        if not pending:
            continue
        if str(target).strip().lower() in _ALL_SYNONYMS:
            ids = [d["id"] for d in pending]
        else:
            ids = _parse_target_ids(target) or []
        messages = []
        for draft_id in ids:
            ok, msg = resolve_gray_draft(sm, draft_id, decision)
            messages.append(msg)
        st = sm.load()
        remaining = [d for d in st.get("gray_drafts", [])
                     if d.get("status") == "pending"]
        all_lines.append(f"【{name}】 " + "; ".join(messages))
        if not remaining:
            import scheduler
            try:
                scheduler.approve(name)
            except ValueError:
                scheduler.poll()
                scheduler.approve(name)
            pinned = _pin_resumed_module(
                scheduler, name, st.get("gray_drafts", []), ids)
            cfg = scheduler.load_config()
            scheduler.dispatch(scheduler.load_pending()["pending"],
                               max_concurrency=cfg.get("max_concurrency", 2))
            all_lines.append(f"  → 灰名单已全部裁决完毕，继续执行 {name}"
                             + (f"（本轮仅 {pinned.rsplit('/', 1)[-1]}）"
                                if pinned else ""))
        else:
            all_lines.append(f"  → 还有 {len(remaining)} 条待裁决（回复「查看灰名单」查看）")
    if not all_lines:
        return "当前没有待裁决的草稿。"
    return "\n".join(all_lines)


def _approve_prefix_block(name, registry):
    """Fast reject approve when no module status in the requirement's
    state permits APPROVE (per STATUS_TABLE entries), avoiding a full
    scheduler.approve round-trip. Returns None when approval may proceed."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from constants import STATUS_TABLE
    from state import StateManager
    req = next((r for r in registry if r.get("name") == name), None)
    if not req:
        return None
    try:
        st = StateManager(req.get("root", "")).load()
    except Exception:
        return None
    modules = st.get("modules", {})
    if not modules:
        return None
    for m in modules.values():
        if "APPROVE" in STATUS_TABLE.get(m.get("status"), {}).get(
                "prefixes", ()):
            return None
    # poll 已检测到自动执行条目（如 NEEDS_REFINEMENT 模块 spec 完善后
    # 触发 SPEC_CHANGED）时放行：state.json 的状态要等 run 持锁后才转换
    import scheduler as _sched
    entry = _sched._find_entry(_sched.load_pending(), name)
    if entry and _sched._entry_auto_exec(entry):
        return None
    return (f"无法批准：{name} 当前没有可批准执行的工作"
            f"（模块状态不支持自动执行）")


def _execute_approve(name, registry, data_dir, user_id=None):
    """Approve + dispatch a requirement for real execution. Returns reply text."""
    req = next((r for r in registry if r.get("name") == name), None)
    if not req:
        available = ", ".join(r.get("name", "?") for r in registry) or "无"
        return f"没有找到需求：{name}（可用：{available}）"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import scheduler
    try:
        count = scheduler.approve(name, approved_by=user_id)
    except ValueError as e:
        return f"无法批准：{e}"
    if count == 0:
        return f"{name} 没有待批准的自动执行项（可能已批准）"
    cfg = scheduler.load_config()
    forked = scheduler.dispatch(scheduler.load_pending()["pending"],
                                max_concurrency=cfg.get("max_concurrency", 2))
    if name in forked:
        return f"已批准并开始执行：{name}"
    return f"已批准 {name}，等待调度（并发上限或正在运行）"


def _execute_run_spec(name, module, registry, data_dir, user_id=None):
    """Run ONE spec (module) to completion, without bypassing any safety
    gate: gray drafts / lock / module-executability are all enforced, then
    'run <name> --module <key>' is forked detached."""
    req = next((r for r in registry if r.get("name") == name), None)
    if not req:
        available = ", ".join(r.get("name", "?") for r in registry) or "无"
        return f"没有找到需求：{name}（可用：{available}）"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import scheduler
    from constants import STATUS_TABLE
    from state import StateManager
    root = req.get("root", "")
    if scheduler.is_locked(root):
        return f"需求「{name}」正在执行中，请等待完成后再单独执行 spec"
    if scheduler._has_pending_gray_drafts(root):
        return (f"需求「{name}」有待裁决的灰名单草稿，请先裁决再单独执行 spec"
                f"（与批准整需求时的同一道闸）")
    try:
        st = StateManager(root).load()
    except Exception as e:
        return f"读取状态失败：{e}"
    try:
        key = _resolve_module_key(st, module)
    except ValueError as e:
        return str(e)
    entry = STATUS_TABLE.get(st["modules"][key].get("status"), {})
    if "APPROVE" not in entry.get("prefixes", ()):
        return (f"「{key.split('/')[-1]}」当前不可单独执行"
                f"（状态：{entry.get('label', '?')}）；"
                f"需处于 待执行 / Spec变更 状态")
    proc = subprocess.Popen(
        scheduler._engine_cmd("run", name, "--module", key),
        stdout=open(scheduler.LOG_PATH, "a"),
        stderr=subprocess.STDOUT, start_new_session=True)
    _log_line = getattr(scheduler, "_log", None)
    if callable(_log_line):
        _log_line(f"wecom run_spec: forked {name} --module {key} "
                  f"(pid {proc.pid})")
    return f"已开始单独执行 spec：{name} / {key.split('/')[-1]}"


def _execute_score(name, module, registry, data_dir, user_id=None, force=False):
    """Run ONLY the SCORE step for one module — no approval, no MAKER.

    Lock and gray-draft gates are enforced by the forked CLI itself; the
    pre-checks here only make the refusal legible in chat."""
    req = next((r for r in registry if r.get("name") == name), None)
    if not req:
        available = ", ".join(r.get("name", "?") for r in registry) or "无"
        return f"没有找到需求：{name}（可用：{available}）"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import scheduler
    root = req.get("root", "")
    if scheduler.is_locked(root):
        return f"需求「{name}」正在执行中，请等结束后再评分"
    if scheduler._has_pending_gray_drafts(root):
        return (f"需求「{name}」有待裁决的灰名单草稿，先裁决再评分"
                f"（评分会把状态推进到待执行，绕过裁决恢复点）")
    # Resolve the target HERE: the forked CLI writes its rejection to
    # schedule.log only, which left the user waiting forever for a reply.
    from state import StateManager
    try:
        st = StateManager(root).load()
    except Exception as e:
        return f"读取状态失败：{e}"
    key, err = scheduler.resolve_score_module(st, module)
    if err:
        return f"无法评分：{err}"
    if not force:
        hit = scheduler.score_cache_entry(root, st, key)
        if hit:
            return scheduler.score_cached_text(name, hit)
    cmd = scheduler._engine_cmd("score", name, "--module", key)
    if force:
        cmd.append("--force")
    proc = subprocess.Popen(
        cmd,
        stdout=open(scheduler.LOG_PATH, "a"),
        stderr=subprocess.STDOUT, start_new_session=True)
    _log_line = getattr(scheduler, "_log", None)
    if callable(_log_line):
        _log_line(f"wecom score: forked {name} {key} (pid {proc.pid})")
    return (f"已开始评分：{name} / {key.rsplit('/', 1)[-1]}"
            f"（只跑 SCORE 一步，完成后自动推送结果）")


def _execute_regate(name, module, registry, data_dir, user_id=None):
    """Re-run ONLY the final gate of a gate-blocked module — no agent step.

    The forked CLI enforces the lock and the refusal rules itself; the
    pre-checks here only make a refusal legible in chat."""
    req = next((r for r in registry if r.get("name") == name), None)
    if not req:
        available = ", ".join(r.get("name", "?") for r in registry) or "无"
        return f"没有找到需求：{name}（可用：{available}）"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import scheduler
    root = req.get("root", "")
    if scheduler.is_locked(root):
        return f"需求「{name}」正在执行中，请等结束后再重跑门禁"
    key, err = scheduler.resolve_regate_module(
        scheduler._read_state(root), module, root)
    if err:
        return f"无法重跑门禁：{err}"
    proc = subprocess.Popen(
        scheduler._engine_cmd("regate", name, "--module", key),
        stdout=open(scheduler.LOG_PATH, "a"),
        stderr=subprocess.STDOUT, start_new_session=True)
    scheduler._log(f"wecom regate: forked {name} {key} (pid {proc.pid})")
    return (f"已开始重跑门禁：{name} / {key.rsplit('/', 1)[-1]}"
            f"（只跑最终测试，不重跑实现与审查；完成后自动推送结果）")


def _execute_module_remove(name, module, registry, data_dir):
    """Remove one module: archive spec, drop state entry."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import scheduler
    result = scheduler.remove_module(name, module)
    if "error" in result:
        return f"无法删除模块：{result['error']}"
    short = result["module"].rsplit("/", 1)[-1]
    backup = result.get("backup")
    note = f"，spec 已归档到 {backup}" if backup else "（无 spec 文件）"
    warn = ""
    if result.get("was_synced"):
        warn = ("\n注意：该模块曾实现过代码，项目仓库中的代码不受影响，"
                "如需清理请手动处理。")
    return f"已删除模块 {name} / {short}{note}{warn}"


def _audit_line(text):
    """Append a line to the shared audit log (same file as audit_hook.sh)."""
    try:
        log_path = os.path.join(DATA_DIR, "audit.log")
        ts = datetime.datetime.now().isoformat(timespec="seconds")
        with open(log_path, "a") as f:
            f.write(f"[{ts}] {text}\n")
    except Exception:
        logger.exception("[wecom] audit log write failed")


def _resolve_module_key(st, key):
    """Resolve a user-supplied module key, auto-completing bare names."""
    modules = st.get("modules", {})
    if key in modules:
        return key
    if "/" in key:
        raise ValueError(
            f"模块 {key} 不在状态机中（可用：{', '.join(modules) or '无'}）")
    matches = [k for k in modules if k.rsplit("/", 1)[-1] == key]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(
            f"模块名 {key} 对应多个模块（{'、'.join(sorted(matches))}），"
            "请在回复末尾追加 __JSON_ACTION__ {\"action\":\"spec_result\",\"requirement\":\"<需求名>\",\"module\":\"<change_id>/<module_name>\"}")
    raise ValueError(f"找不到模块 {key}（可用：{', '.join(modules) or '无'}）")


def _execute_spec_result(name, module_key, registry, data_dir):
    """Register a G-edited spec change: verify hash changed, backup, PARTIAL.

    The spec file itself is edited by the assistant (audited by the hook);
    this function only controls the registration gate so the scheduler picks
    the change up only after the user approves execution. New modules not
    yet in state.json are registered here (full change_id/module_name key
    with an existing spec file).
    """
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from constants import SPEC_PATH_TEMPLATE, PARTIAL, DRAFT, SYNCED
    import spec_utils
    from state import StateManager
    from machine import record_spec_change

    req = next((r for r in registry if r.get("name") == name), None)
    if not req:
        available = ", ".join(r.get("name", "?") for r in registry) or "无"
        return f"没有找到需求：{name}（可用：{available}）"
    root = req["root"]
    import scheduler as _sched
    if _sched.is_locked(root):
        return f"需求「{name}」正在执行中，请等待完成后再注册 spec 变更"
    sm = StateManager(root)
    st = sm.load()
    try:
        module_key = _resolve_module_key(st, module_key)
    except ValueError as e:
        # New module: state has no key to auto-complete from. A bare name is
        # still the chat contract, so resolve it from existing spec files;
        # a full change_id/module_name key remains valid as before.
        if "/" not in module_key:
            if not _MODULE_SEGMENT_RE.fullmatch(module_key):
                return str(e)
            candidates = []
            for path in glob.glob(os.path.join(root, spec_utils.SPEC_GLOB)):
                parts = os.path.relpath(path, root).split(os.sep)
                if len(parts) == 6 and parts[-1] == "spec.md" \
                        and parts[-2] == module_key:
                    candidates.append(f"{parts[2]}/{parts[4]}")
            candidates = sorted(set(candidates))
            if len(candidates) == 1:
                module_key = candidates[0]
            elif len(candidates) > 1:
                return (f"模块名 {module_key} 对应多个模块"
                        f"（{'、'.join(candidates)}），请使用完整 "
                        "change_id/module_name")
            else:
                return str(e)
        change_id, module_name = module_key.split("/", 1)
        if not _MODULE_SEGMENT_RE.fullmatch(change_id) or \
                not _MODULE_SEGMENT_RE.fullmatch(module_name):
            return (f"非法模块 key：{module_key}（change_id/module_name "
                    "只允许字母、数字、点、横线、下划线）")
        probe = os.path.join(root, SPEC_PATH_TEMPLATE.format(
            change_id=change_id, module_name=module_name))
        if not os.path.exists(probe):
            return str(e)
    else:
        change_id, module_name = module_key.split("/", 1)
    spec_path = os.path.join(root, SPEC_PATH_TEMPLATE.format(
        change_id=change_id, module_name=module_name))
    if not os.path.exists(spec_path):
        return (f"找不到 spec 文件：{spec_path}。"
                "请先编辑 spec，再在回复末尾追加 __JSON_ACTION__ {\"action\":\"spec_result\",...}")
    new_hash = spec_utils.compute_spec_hash(spec_path)
    new_norm_hash = spec_utils.compute_spec_norm_hash(spec_path)
    if module_key not in st["modules"]:
        project_root = spec_utils.resolve_project_root(root, module_name)
        StateManager.add_module(
            st, module_key, change_id, module_name,
            project_roots=[project_root] if project_root else ["."],
            spec_hash=new_hash, spec_norm_hash=new_norm_hash)
        old_hash = None
    else:
        module = st["modules"][module_key]
        old_hash = module.get("spec_hash")
        if old_hash == new_hash:
            status = module.get("status")
            if status == PARTIAL:
                return (f"{module_key} 已登记（spec hash {new_hash[:8]}），"
                        f"等待『批准执行 {name}』触发实现")
            if status == SYNCED:
                return (f"{module_key} 已登记且已同步（spec hash {new_hash[:8]}），"
                        "无未登记的变更——无需补登记；"
                        "如需发起新的 spec 变更，请先编辑 spec.md 再登记")
            if status != DRAFT:
                return f"{module_key} 的 spec 没有变化（hash 未变），请先修改 spec.md"
    record_spec_change(st, module_key, st["modules"][module_key],
                       new_hash, new_norm_hash)
    backup_dir = os.path.join(root, ".loop", "backup")
    os.makedirs(backup_dir, exist_ok=True)
    backup_path = os.path.join(
        backup_dir, f"spec-{module_name}-{int(time.time())}.md")
    rel = os.path.relpath(spec_path, root)
    old = subprocess.run(["git", "-C", root, "show", f"HEAD:{rel}"],
                         capture_output=True, text=True)
    if old.returncode == 0:
        with open(backup_path, "w") as f:
            f.write(old.stdout)
        backup_note = backup_path + " (HEAD)"
    else:
        # no git HEAD for this spec — snapshot current content so there is
        # at least a registration-time rollback point
        shutil.copy2(spec_path, backup_path)
        backup_note = backup_path + " (registration-time copy, NOT pre-edit: no git HEAD)"
    sm.save(st)
    _audit_line(f"SPEC {name} {module_key} {old_hash or 'new'}->{new_hash} "
                f"backup={backup_note}")
    # Change-size summary from the latest pre-edit snapshot (taken by the
    # audit hook before each Edit) so the user sees how big the change is
    # before approving execution.
    summary = ""
    snap_dir = os.path.join(data_dir, "spec-snapshots")
    try:
        snaps = sorted(
            glob.glob(os.path.join(snap_dir, f"*-{module_name}.md")),
            key=os.path.getmtime)
    except OSError:
        snaps = []
    if snaps:
        try:
            old_text = open(snaps[-1], encoding="utf-8").read()
            new_text = open(spec_path, encoding="utf-8").read()
            lines = difflib.unified_diff(
                old_text.splitlines(), new_text.splitlines(), lineterm="")
            added = sum(1 for l in lines
                        if l.startswith("+") and not l.startswith("+++"))
            removed = sum(1 for l in lines
                          if l.startswith("-") and not l.startswith("---"))
            summary = f"变更规模: +{added} 行 / -{removed} 行\n"
        except OSError:
            pass
    # Refresh pending.json so approve works immediately
    import scheduler as _sched
    _sched.poll()
    bind_hint = ""
    if module_key in st["modules"]:
        _roots = spec_utils.coerce_roots(
            st["modules"][module_key].get("project_roots",
                                          st["modules"][module_key].get("project_root")))
        if _roots == ["."]:
            bind_hint = ("新模块尚未绑定项目，请先确认所属项目"
                         "（set-project-root 支持一次绑定多个仓库）\n")
    return (f"spec 变更已登记：{module_key}\n"
            f"{summary}"
            f"旧 hash: {(old_hash or 'new')[:8]}  新 hash: {new_hash[:8]}\n"
            f"备份: {backup_note}\n"
            f"{bind_hint}请回复『批准执行 {name}』开始实现")


def _classify_requirement(message, registry):
    """Semantic fallback: ask the LLM which requirement a message is about.
    Returns a requirement name, or None when nothing matches. One-off
    call with no session context, so it never pollutes any conversation.
    """
    names = [r.get("name") for r in registry if r.get("name")]
    if not names:
        return None
    prompt = (
        "你只做需求归属分类，不回答其他问题。可选需求："
        + "、".join(names)
        + "\n判断下面这条用户消息在聊哪个需求。消息没有明确指向任何需求，"
          "就回答「无」。只输出一个需求名或「无」，不要输出任何其他内容。\n\n"
        + f"消息：{message}"
    )
    try:
        cli = _agent_cli()
        r = subprocess.run(
            cli.build_chat_cmd(str(uuid.uuid4()), step=cli.CLASSIFY_STEP),
            input=prompt, capture_output=True, text=True, timeout=30,
        )
    except Exception as e:
        logger.warning("[wecom] requirement classify failed: %s", e)
        return None
    reply = cli.clean_reply(r.stdout)
    for name in names:
        if name in reply:
            return name
    return None


_APPROVE_INTENT_RE = re.compile(r"批准|同意执行|可以执行|开始实现|执行吧|批了")
_APPROVE_NEGATION_RE = re.compile(r"不批准|不要批准|别批准|不同意|取消批准")
_REMOVE_INTENT_RE = re.compile(r"删除模块|移除模块|删掉模块|去掉模块|删除\s*\S+|移除\s*\S+")
_REMOVE_NEGATION_RE = re.compile(r"不要删|别删|不删|不要移除|别移除|取消删除")


def _user_intends_approve(message):
    """approve 必须由用户本人的批准意图触发，防止 G 自行批准自己的登记。

    G 的 LLM 回复可以携带 __JSON_ACTION__ approve；若最近一条用户消息
    没有『批准』等确认词（或明确否定），说明是 G 自作主张，拒绝并请
    用户本人确认。
    """
    if not message:
        return False
    if _APPROVE_NEGATION_RE.search(message):
        return False
    return bool(_APPROVE_INTENT_RE.search(message))


def _user_intends_remove(message):
    """module_remove 必须由用户明确说出删除意图，防止 G 误判删模块。"""
    if not message:
        return False
    if _REMOVE_NEGATION_RE.search(message):
        return False
    return bool(_REMOVE_INTENT_RE.search(message))


_ADJUDICATE_INTENT_RE = re.compile(
    r"(?:接受|拒绝)\s*(?:\d+|草稿\s*\d+|全部)|全部\s*(?:接受|拒绝)")
_ADJUDICATE_NEGATION_RE = re.compile(
    r"不要|别接受|别拒绝|不接受|不拒绝|先不|暂不|暂缓|取消裁决")


def _user_intends_adjudicate(message):
    """adjudicate 会改状态并重启本轮，必须由用户本人给出裁决
    （接受/拒绝 + 编号）才执行；「怎么处理/建议」是咨询，不是指令。
    12-07 草稿 26：用户问处理建议，G 同时回复建议并 emit accept。"""
    if not message:
        return False
    if _ADJUDICATE_NEGATION_RE.search(message):
        return False
    return bool(_ADJUDICATE_INTENT_RE.search(message))


_CLOSED_BLOCKED_ACTIONS = {"approve", "run_spec", "score", "regate",
                           "spec_result", "adjudicate", "module_remove"}

# Group chats are read-only: only these JSON actions may run there.
_GROUP_READONLY_ACTIONS = frozenset({"history", "gray_list", "score_view"})
GROUP_READONLY_ACTIONS = _GROUP_READONLY_ACTIONS  # public alias for transports

_READONLY_NOTE = (
    "\n\n当前是群聊只读模式：禁止执行 close / prune-worktrees / approve / "
    "run_spec / score / regate / spec_result / adjudicate，禁止编辑 spec 或代码；只回答问题和"
    "查看状态。需要变更时请用户到单聊操作。\n"
)


def _dispatch_json_action(payload, registry, data_dir, user_id,
                          allowed_actions=None):
    """Dispatch a __JSON_ACTION__ payload. Returns reply text, or an
    error message for unknown actions / missing parameters."""
    action = payload.get("action")
    if allowed_actions is not None and action not in allowed_actions:
        return (f"群聊只读：动作 {action or '(空)'} 只能在单聊触发。"
                f"群内可用：history / gray_list / score_view。")
    if action in _CLOSED_BLOCKED_ACTIONS:
        name = payload.get("requirement")
        entry = next((r for r in registry if r.get("name") == name), None) \
            if name else None
        if entry and entry.get("status") == "CLOSED":
            # bedrock freeze: a closed requirement accepts no mutating action,
            # no matter how the message was routed here (det match, recent
            # fallback, classifier). Read-only actions pass through below.
            domain = os.path.dirname(os.path.abspath(entry.get("root", "")))
            return (f"需求「{entry['name']}」已结项（{entry.get('closed_at', '-')}），"
                    f"动作 {action} 已被拦截（规格已冻结）。"
                    f"主 spec 在 {domain}/openspec/specs/。")
    if action == "approve":
        name = payload.get("requirement")
        if not name:
            return "缺少参数：requirement"
        blocked = _approve_prefix_block(name, registry)
        if blocked:
            return blocked
        return _execute_approve(name, registry, data_dir, user_id)
    if action == "run_spec":
        name = payload.get("requirement")
        module = payload.get("module")
        if not name or not module:
            return "缺少参数：requirement/module"
        return _execute_run_spec(name, module, registry, data_dir, user_id)
    if action == "score":
        name = payload.get("requirement")
        if not name:
            return "缺少参数：requirement"
        return _execute_score(name, payload.get("module"), registry,
                              data_dir, user_id,
                              force=payload.get("force") is True)
    if action == "regate":
        name = payload.get("requirement")
        if not name:
            return "缺少参数：requirement"
        return _execute_regate(name, payload.get("module"), registry,
                               data_dir, user_id)
    if action == "module_remove":
        name = payload.get("requirement")
        module = payload.get("module")
        if not name or not module:
            return "缺少参数：requirement/module"
        return _execute_module_remove(name, module, registry, data_dir)
    if action == "spec_result":
        name = payload.get("requirement")
        module = payload.get("module")
        if not name or not module:
            return "缺少参数：requirement/module"
        return _execute_spec_result(name, module, registry, data_dir)
    if action == "adjudicate":
        name = payload.get("requirement") or "ALL"
        target = payload.get("target")
        decision = payload.get("decision")
        if not target or not decision:
            return "缺少参数：target/decision"
        return _execute_adjudicate(name, target, decision, registry, data_dir)
    if action == "gray_list":
        return _execute_gray_list_view(payload.get("requirement") or "ALL",
                                       registry, data_dir)
    if action == "score_view":
        return _execute_score_view(payload.get("requirement") or "ALL",
                                   payload.get("module"), registry, data_dir)
    if action == "history":
        return _execute_history(payload.get("requirement") or "ALL",
                                registry, data_dir)
    return f"未知 action：{action or '(空)'}"


_JSON_ACTION_RE = re.compile(r"__JSON_ACTION__\s*(\{[^{}]*\})", re.DOTALL)

# Per-SESSION LLM lock: one agent session must never have two overlapping
# turns (that would interleave its jsonl history). The key is the session id
# — NOT the focus string: sessions are already per conversation/requirement,
# and keying by "global" made every user's global question share one lock,
# so one person's long turn delayed everyone else's.
# ponytail: 队列按 detect 结果分流，classify 结果只有执行时才知道，
# 锁是防同 session 并发写的兜底，key 与 session 维度一致
_llm_locks = {}
_llm_locks_guard = threading.Lock()


def _llm_lock(session_id):
    with _llm_locks_guard:
        return _llm_locks.setdefault(session_id, threading.Lock())


# Recent-activity routing fallback: when a reply lacks any requirement
# keyword (typical for short grill-me answers), route to the requirement
# this conversation most recently talked to. Daemons call configure_recent()
# at startup so affinity survives a restart; tests leave it unset and stay
# in-memory.
_RECENT_WINDOW = 1800  # 30 min covers a grill-me round-trip
# Sentinel stored in place of a requirement after a turn routed to the global
# session. Without it a keywordless follow-up (e.g. answering the bot's own
# clarifying question) fell back to an unrelated requirement touched earlier
# in the same conversation and resumed that stale session.
_FOCUS_GLOBAL = "__global__"
_recent_activity = {}  # (scope, requirement|_FOCUS_GLOBAL) -> last-active ts
_recent_guard = threading.Lock()
_RECENT_PATH = ""


def configure_recent(path):
    """Enable disk persistence for recent-requirement affinity."""
    global _RECENT_PATH
    _RECENT_PATH = path or ""
    with _recent_guard:
        _recent_activity.clear()
    if not _RECENT_PATH:
        return
    try:
        with open(_RECENT_PATH) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    now = time.time()
    with _recent_guard:
        for scope, items in (data.get("scopes") or {}).items():
            if not isinstance(items, dict):
                continue
            for req, ts in items.items():
                try:
                    ts = float(ts)
                except (TypeError, ValueError):
                    continue
                if req and now - ts < _RECENT_WINDOW:
                    _recent_activity[(scope, req)] = ts


def _save_recent():
    if not _RECENT_PATH:
        return
    now = time.time()
    with _recent_guard:
        snapshot = dict(_recent_activity)
    # Merge entries written by another daemon since we last loaded.
    try:
        with open(_RECENT_PATH) as f:
            disk = json.load(f)
    except (OSError, ValueError):
        disk = {}
    for scope, items in (disk.get("scopes") or {}).items():
        if not isinstance(items, dict):
            continue
        for req, ts in items.items():
            try:
                snapshot.setdefault((scope, req), float(ts))
            except (TypeError, ValueError):
                continue
    scopes = {}
    for (scope, req), ts in snapshot.items():
        if now - ts < _RECENT_WINDOW:
            scopes.setdefault(scope, {})[req] = ts
    tmp = _RECENT_PATH + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump({"scopes": scopes}, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, _RECENT_PATH)
    except OSError as e:
        logger.warning("[wecom] recent save failed: %s", e)


def _touch_recent(user_id, requirement, session_key=None):
    """Record the focus this turn was routed to, including the global session.

    A global turn must overwrite an older requirement affinity: the next
    keywordless message is usually an answer to the bot's clarifying
    question, so it belongs in the same (global) session.
    """
    with _recent_guard:
        _recent_activity[(session_key or user_id,
                          requirement or _FOCUS_GLOBAL)] = time.time()
    _save_recent()


def _recent_requirement(user_id, session_key=None):
    """Most recent focus: a requirement name, _FOCUS_GLOBAL, or None."""
    now = time.time()
    scope = session_key or user_id
    with _recent_guard:
        candidates = [
            (ts, req) for (uid, req), ts in _recent_activity.items()
            if uid == scope and now - ts < _RECENT_WINDOW
        ]
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][1]


_WORKSPACE_PATH = os.path.join(DATA_DIR, "workspace.json")


def _workspace_snapshot():
    """Local source-repo and worktree roots from workspace.json.

    Injected into every prompt so the bot can locate an unregistered
    system's code itself instead of asking the user for paths it already
    knows. Read per message so edits need no daemon restart.
    """
    try:
        with open(_WORKSPACE_PATH) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return ""
    roots = [os.path.expanduser(r) for r in (data.get("repo_roots") or [])
             if isinstance(r, str) and r.strip()]
    worktree = data.get("worktree_root") or ""
    worktree = os.path.expanduser(worktree) if isinstance(worktree, str) \
        and worktree.strip() else ""
    if not roots and not worktree:
        return ""
    lines = ["\n\n【本地工作区】"]
    if roots:
        lines.append("- 原始代码仓库根目录（只读检索）：" + "、".join(roots))
    if worktree:
        lines.append(f"- 需求 worktree 根目录：{worktree}/<需求名>")
    lines.append(
        "- 用 codegraph 查询某个仓库前，先执行 `codegraph sync <仓库路径>` "
        "更新索引（增量，通常 1 秒内）；未建索引的仓库不要自动 init，直接用 "
        "grep/Read；只读会话只查询现有索引，不执行 sync。")
    lines.append(
        "当用户提到未注册的需求或系统、要求按代码整理逻辑/设计时：先在上述"
        "仓库根目录下按业务关键词检索目录名、README 和代码。一个业务/系统可能"
        "跨多个仓库，凡有涉及的仓库都要纳入只读分析，不要只挑一个；证据足以"
        "确定涉及范围时，直接给出结论、涉及仓库清单和依据并继续整理，无需再"
        "确认；只有在无法确定、候选之间无法区分或证据冲突时，才列出候选请"
        "用户确认。先看目录名和 README，再按关键词定向搜索，避免全量扫描。"
        "不要凭空编造路径。新建需求时 root 用 "
        f"{worktree}/<需求名>，--projects 填定位到的真实仓库路径。")
    return "\n".join(lines)


def _system_state_snapshot(registry):
    """Compact real-time state across requirements: every registered
    requirement (closed / unclosed), modules not yet SYNCED, whether a run
    holds the lock, and pending approvals.
    Injected into every G prompt so answers about the current state come
    from a shared fact layer, not session memory — a spec edit made in one
    session is visible to every other session."""
    import scheduler as _sched
    lines = []
    for req in registry:
        root = req.get("root", "")
        name = req.get("name")
        if not root or not name:
            continue
        if req.get("status") == "CLOSED":
            domain = os.path.dirname(os.path.abspath(root))
            lines.append(f"- {name}：已结项（{req.get('closed_at', '-')}），"
                         f"主 spec 见 {domain}/openspec/specs/")
            continue
        run = ("；当前有任务在执行" if _sched.is_locked(root)
               else "；当前无任务在执行")
        try:
            with open(os.path.join(root, ".loop", "state.json")) as f:
                st = json.load(f)
        except (OSError, ValueError):
            lines.append(f"- {name}：未结项（无法读取 .loop/state.json）{run}")
            continue
        mods = sorted(f"{key}:{m.get('status')}"
                      for key, m in st.get("modules", {}).items()
                      if m.get("status") != "SYNCED")
        total = len(st.get("modules", {}))
        if mods:
            # Name the SYNCED ones too: absence from the unsynced list let a
            # long resumed session answer from stale memory instead.
            done = sorted(key.split("/", 1)[-1]
                          for key, m in st.get("modules", {}).items()
                          if m.get("status") == "SYNCED")
            synced = f"，已 SYNCED {', '.join(done)}" if done else ""
            lines.append(f"- {name}：未结项（{total} 个模块，"
                         f"未同步 {', '.join(mods)}{synced}）{run}")
        elif total:
            lines.append(f"- {name}：未结项（全部 {total} 个模块已 SYNCED）{run}")
        else:
            lines.append(f"- {name}：未结项（无模块）{run}")
    try:
        with open(_sched.PENDING_PATH) as f:
            pend = json.load(f)
        for p in pend.get("pending", []):
            state = "已批准" if p.get("approved") else "待批准"
            keys = ", ".join(m.get("key", "?") for m in p.get("modules", []))
            lines.append(f"- 待办 {p.get('requirement')}：{state}（触发 "
                         f"{p.get('trigger')}，模块 {keys}）")
    except (OSError, ValueError):
        pass
    if not lines:
        return ("\n\n【当前系统状态】所有需求模块已同步，无待办变更。回答"
                "『当前变更/状态』类问题时直接据此作答，不要用 git 提交历史推测。")
    return ("\n\n【当前系统状态】（server 从 .loop/state.json 与 pending.json "
            "实时生成，所有会话一致；回答『当前变更/状态』类问题以此为准，"
            "不要用 git 提交历史推测。『有/无任务在执行』来自对内核文件锁的"
            "实时探测；.loop/lock 文件每次运行后都会留下，它的存在、内容、"
            "修改时间都不代表正在执行，不要据此判断）\n" + "\n".join(lines))


def _recent_spec_snapshots(session_id, now=None):
    """Modules this session edited within the window, per audit-hook
    SPEC_SNAPSHOT files. Returns {module_name: mtime}; empty when none."""
    if not session_id:
        return {}
    now = time.time() if now is None else now
    edited = {}
    try:
        names = os.listdir(_SPEC_SNAP_DIR)
    except OSError:
        return edited
    for name in names:
        m = _SPEC_SNAP_RE.match(name)
        if not m or m.group(2) != session_id:
            continue
        try:
            ts = time.mktime(time.strptime(m.group(1), "%Y%m%dT%H%M%S"))
        except ValueError:
            continue
        if now - ts <= _SPEC_EDIT_WINDOW:
            edited.setdefault(m.group(3), ts)
    return edited


def _json_action_payloads(reply):
    """All __JSON_ACTION__ payloads in a reply, in order; malformed blocks
    are skipped. G may emit one block per module, so dispatch must not
    stop at the first match."""
    payloads = []
    for m in _JSON_ACTION_RE.finditer(reply):
        try:
            payloads.append(json.loads(m.group(1)))
        except ValueError:
            continue
    return payloads


def _spec_registered(module_name, registry):
    """True when the module's registered spec_hash matches the file on disk.

    Authoritative "already registered" signal — the same comparison
    machine.next uses for SPEC_CHANGED. The snapshot window alone only says
    "edited in the last 5 minutes"; treating that as unregistered re-fired the
    correction loop on every turn after the edit had been registered, and
    each correction reply replaced the user's substantive answer.

    A module with no state entry (edited before registration) counts as
    unregistered; a module present in several requirements counts as
    unregistered when any of them is out of sync.
    """
    import spec_utils
    from state import StateManager
    seen = False
    for req in registry or []:
        root = req.get("root") or ""
        if not root:
            continue
        try:
            st = StateManager(root).load()
        except Exception:
            continue
        for key, m in (st.get("modules") or {}).items():
            name = m.get("module_name") or key.rsplit("/", 1)[-1]
            if name != module_name:
                continue
            path = spec_utils.derive_spec_path(
                m.get("change_id") or key.split("/", 1)[0], module_name, root)
            current = spec_utils.compute_spec_hash(path)
            if current and current != m.get("spec_hash"):
                return False
            seen = True
    return seen


def _unregistered_edits(session_id, reply, registry):
    """Modules this session edited within the window that are still not
    registered: no spec_result in this reply, and the on-disk spec hash does
    not match state.json. Drives the correction loop."""
    edited = set(_recent_spec_snapshots(session_id))
    registered = {p.get("module", "").rsplit("/", 1)[-1]
                  for p in _json_action_payloads(reply)
                  if p.get("action") == "spec_result"}
    return {name for name in edited - registered
            if not _spec_registered(name, registry)}


def _spec_correction_prompt(session_id):
    """Prompt re-driving G to append a spec_result registration when it
    edited spec.md but replied without one. None when nothing to register."""
    modules = sorted(_recent_spec_snapshots(session_id))
    if not modules:
        return None
    return (
        "[系统纠正] 你刚才编辑了 spec：" + "、".join(modules) +
        "，但回复中没有 __JSON_ACTION__ spec_result 登记。硬性规则："
        "编辑 spec.md 后必须在回复末尾追加 "
        "__JSON_ACTION__ {\"action\":\"spec_result\",\"requirement\":"
        "\"<需求名>\",\"module\":\"<change_id>/<module_name>\"} 完成登记"
        "（服务器会备份旧 spec、置 PARTIAL、刷新 pending），登记后由用户"
        "『批准执行』触发实现，不要直接 approve。请补充 spec_result 登记"
        "动作后回复。"
    )


def _run_llm_turn(session_id, is_new, prompt, settings=None, timeout=1800):
    """One chat turn through the backend seam: prompt on stdin, reply from
    stdout. Returns the reply text ('' when the process produced none)."""
    cli = _agent_cli()
    r = subprocess.run(
        cli.build_chat_cmd(session_id, is_new, settings),
        input=prompt, capture_output=True, text=True, timeout=timeout)
    return cli.clean_reply(r.stdout)


def _closed_context(entry):
    """(session_focus, prompt_note) for a CLOSED requirement.

    Closed requirements are live: the worktree/loop session describes the
    change process and is no longer the source of truth. Route to a separate
    main-spec session when the main spec exists; otherwise stay in the
    requirement session and say why."""
    name = entry.get("name", "")
    root = entry.get("root", "")
    domain = os.path.dirname(os.path.abspath(root)) if root else ""
    spec_dir = os.path.join(domain, "openspec", "specs") if domain else ""
    try:
        has_spec = bool(spec_dir and os.path.isdir(spec_dir)
                        and os.listdir(spec_dir))
    except OSError:
        has_spec = False
    if not has_spec:
        return None, (
            f"\n\n【已结项需求 · 主 spec 未找到】\n"
            f"需求「{name}」已结项（{entry.get('closed_at', '-')}），但未在 "
            f"{spec_dir or '(未知路径)'} 找到主 spec。请只基于现有需求 worktree "
            f"的只读信息回答，不要修改代码或 spec；如需演进请先确认归档状态。\n")
    repos = [f"- {p.get('name', '?')}: {p.get('source')}"
             for p in (entry.get("projects") or [])
             if p.get("source") and os.path.isdir(p["source"])]
    lines = [
        "\n\n【已结项需求】",
        f"需求「{name}」已结项（{entry.get('closed_at', '-')}），"
        f"代码与 spec 已合入主库。",
        f"主 spec：{spec_dir}",
    ]
    if repos:
        lines.append("主代码库（以主干/发布分支为准，读取前确认分支）：")
        lines.extend(repos)
    lines.append(
        "需求 worktree 与 loop 状态可能已清理，不作为事实来源；请以主 spec "
        "和主代码回答。不要修改代码或 spec；approve / run_spec / "
        "spec_result / adjudicate 会被拦截。如需演进，基于主 spec 开新需求。")
    return f"closed:{name}", "\n".join(lines)


def _llm_dispatch(message, registry, data_dir, user_id, session_key=None,
                  allowed_actions=None, detect_text=None):
    """Background LLM direct response with per-conversation/per-requirement
    session. user_id identifies the human (approval attribution); session_key
    identifies the conversation (aibot group chatid vs single user).
    detect_text is the user's current text only (quote/media excluded), so a
    quoted bot reply can never steer requirement routing."""
    focus_text = detect_text if detect_text is not None else message
    requirement = _detect_requirement(focus_text, registry)
    if not requirement and not _GLOBAL_INTENT_RE.search(focus_text):
        # No keyword hit — continue the focus of the previous turn (covers
        # short grill-me answers), then fall back to the LLM classifier.
        # A previous global turn must stay global: otherwise a keywordless
        # answer to the bot's clarifying question jumps into an unrelated
        # requirement session that was active within the window.
        # Global-intent questions (总览/所有需求状态…) skip this block.
        if session_key:
            recent = _recent_requirement(user_id, session_key)
        else:
            recent = _recent_requirement(user_id)
        if recent != _FOCUS_GLOBAL:
            requirement = recent or _classify_requirement(focus_text, registry)
    entry = next((r for r in registry if r.get("name") == requirement), None) \
        if requirement else None
    closed = bool(entry and entry.get("status") == "CLOSED")
    closed_session, closed_note = _closed_context(entry) if closed else (None, "")
    session_focus = closed_session or requirement or "global"
    if session_key:
        _touch_recent(user_id, requirement, session_key)
        session_id, is_new = _get_session_id(user_id, session_focus, session_key)
    else:
        _touch_recent(user_id, requirement)
        session_id, is_new = _get_session_id(user_id, session_focus)
    prompt = _LLM_SYSTEM_PROMPT.replace("__SKILLS_DIR__", _agent_cli().skills_dir())
    prompt = prompt.replace("__MESSAGE__", message, 1)
    # Shared fact layer: real-time state injected into every session so
    # answers never depend on which session the message landed in.
    prompt += _system_state_snapshot(registry)
    prompt += _workspace_snapshot()
    # Tell G about background files so it can read them when needed, instead
    # of relying on static injection that would waste tokens on every message.
    # A closed requirement with a main spec skips the stale worktree paths.
    if requirement and (not closed or not closed_session):
        root = entry.get("root", "") if entry else ""
        if root:
            prompt += (
                f"\n\n本需求的相关背景文件路径，需要时可自行读取：\n"
                f"- {root}/.loop/state.json —— 模块状态、spec 哈希、灰名单草稿、SCORE 评分明细（评分不足时含具体缺口原因）\n"
                f"- {root}/.loop/context.json —— 环境上下文（数据库/Nacos/网关；setup 时可选写入，存在则被注入到每步指令）\n"
                f"- {os.path.join(DATA_DIR, 'requirements.json')} —— 全局需求注册表"
            )
    if closed:
        prompt += closed_note
    if allowed_actions is not None:
        prompt += _READONLY_NOTE
    # first message creates session, subsequent messages resume it
    settings = _chat_audit_settings(readonly=allowed_actions is not None)
    with _llm_lock(session_id):
        try:
            reply = _run_llm_turn(session_id, is_new, prompt, settings)
            # resume failed (session lost, e.g. after server restart) → create fresh
            if not reply and not is_new:
                logger.info("[wecom] session %s not found, creating new",
                            session_id)
                reply = _run_llm_turn(session_id, True, prompt, settings)
        except Exception as e:
            logger.error("[wecom] LLM dispatch error: %s", e)
            return f"处理失败：{e}"
    if not reply:
        return "无响应，请稍后再试。"
    # Correction loop: G edited spec.md this round (audit-hook snapshot
    # within the window) but its reply did not register every edited module.
    # Re-drive the same session so it appends __JSON_ACTION__ spec_result
    # before we act on its reply — approve must not run on unregistered
    # spec changes. Give up after a few rounds so a stubborn G can't hang
    # the reply; its last action then goes through the normal dispatch.
    rounds = 0
    # Read-only sessions cannot register a spec edit, so re-driving G for a
    # missing spec_result would only burn turns and loop.
    missing = (set() if allowed_actions is not None
               else _unregistered_edits(session_id, reply, registry))
    while rounds < _CORRECTION_MAX_ROUNDS and missing:
        correction = _spec_correction_prompt(session_id)
        if not correction:
            break
        logger.info("[wecom] correction round %d for session %s",
                    rounds + 1, session_id)
        approved_before = [p for p in _json_action_payloads(reply)
                           if p.get("action") == "approve"]
        corrected = _run_llm_turn(session_id, False, correction, settings)
        if not corrected:
            break
        # G re-focusing on registration may drop the approve it already
        # declared — carry it back so "register first, approve after"
        # completes in this same dispatch and the user's approval is not
        # swallowed by the correction round.
        if approved_before and not any(
                p.get("action") == "approve"
                for p in _json_action_payloads(corrected)):
            keep = "\n\n".join(
                f"__JSON_ACTION__ {json.dumps(p, ensure_ascii=False)}"
                for p in approved_before)
            corrected = corrected.rstrip() + "\n\n" + keep
        reply = corrected
        rounds += 1
        missing = _unregistered_edits(session_id, reply, registry)
    return _process_llm_reply(reply, message, requirement, registry,
                              data_dir, user_id, allowed_actions,
                              closed=closed, approve_text=focus_text)


_REPLY_PREFIX_RE = re.compile(r"^【([^】]+)】")


def _normalize_reply_prefix(reply, requirement, registry):
    """Force the label to the registered requirement name when G uses the
    change id (e.g. outbound-optimization-v1) instead. Aliases (战略备货)
    and 【通用】 are left untouched."""
    m = _REPLY_PREFIX_RE.match(reply)
    if not m or not requirement:
        return reply
    label = m.group(1)
    if label == requirement:
        return reply
    change_ids = set()
    entry = next((r for r in registry if r.get("name") == requirement), None)
    root = entry.get("root") if entry else None
    if root:
        try:
            with open(os.path.join(root, ".loop", "state.json")) as f:
                st = json.load(f)
            change_ids = {k.split("/", 1)[0] for k in st.get("modules", {})}
        except (OSError, ValueError):
            pass
    if label in change_ids or label.startswith(requirement + "-"):
        return f"【{requirement}】" + reply[m.end():]
    return reply


def _normalize_action_requirement(payload, registry):
    """Map a change id (e.g. outbound-optimization-v1) or a <name>-* label
    in payload['requirement'] to the registered requirement name. Unknown
    values are left untouched so the not-found error still fires."""
    req = payload.get("requirement")
    if not req or any(r.get("name") == req for r in registry):
        return payload
    candidates = [r.get("name") for r in registry
                  if r.get("name") and req.startswith(r["name"] + "-")]
    if candidates:
        return {**payload, "requirement": max(candidates, key=len)}
    for r in registry:
        root = r.get("root")
        if not root:
            continue
        try:
            with open(os.path.join(root, ".loop", "state.json")) as f:
                st = json.load(f)
        except (OSError, ValueError):
            continue
        if req in {k.split("/", 1)[0] for k in st.get("modules", {})}:
            return {**payload, "requirement": r["name"]}
    return payload


def _process_llm_reply(reply, message, requirement, registry, data_dir,
                       user_id, allowed_actions=None, closed=False,
                       approve_text=None):
    """Parse and execute a G reply: __JSON_ACTION__ block wins over legacy
    prefixes; otherwise plain text passes through. Returns user-facing text.
    approve_text is the current user text only, so a quoted approval phrase
    cannot authorize an approve action."""
    reply = _normalize_reply_prefix(reply, requirement, registry)
    if requirement and not reply.startswith(("__", "【")):
        reply = f"【{requirement}】\n{reply}"
    if closed and requirement:
        label = f"【{requirement}】"
        if reply.startswith(label):
            reply = f"【{requirement} · 已结项】" + reply[len(label):]
    payloads = _json_action_payloads(reply)
    if payloads:
        # Same-turn registration: G may run `requirement-add` during this
        # turn, so the registry snapshot taken at message receipt predates
        # the new requirement. Resolve actions against a fresh registry when
        # one names a requirement the snapshot doesn't know — otherwise every
        # spec_result answers 没有找到需求.
        unknown = {p.get("requirement") for p in payloads
                   if p.get("requirement")} - {r.get("name") for r in registry}
        if unknown:
            import registry as _registry
            fresh = _registry.list_requirements()
            if {r.get("name") for r in fresh} & unknown:
                registry = fresh
        payloads = [_normalize_action_requirement(p, registry)
                    for p in payloads]
        body = _JSON_ACTION_RE.sub("", reply).strip()
        results = []
        approve_basis = approve_text if approve_text is not None else message
        for payload in payloads:
            if payload.get("action") == "approve" and \
                    not _user_intends_approve(approve_basis):
                name = payload.get("requirement") or ""
                results.append(
                    f"无法自动批准：本条对话中未检测到你的『批准执行』确认。"
                    f"如需执行，请本人回复：批准执行 {name}")
            elif payload.get("action") == "module_remove" and \
                    not _user_intends_remove(approve_basis):
                mod = payload.get("module") or ""
                results.append(
                    f"无法自动删除：本条对话中未检测到你的『删除模块』确认。"
                    f"如需删除，请本人回复：删除模块 {mod}")
            elif payload.get("action") == "adjudicate" and \
                    not _user_intends_adjudicate(approve_basis):
                results.append(
                    "无法自动裁决：本条对话中未检测到你的『接受/拒绝』指令。"
                    "如需裁决，请本人回复：接受 <编号> 或 拒绝 <编号>")
            elif allowed_actions is None:
                results.append(_dispatch_json_action(
                    payload, registry, data_dir, user_id))
            else:
                results.append(_dispatch_json_action(
                    payload, registry, data_dir, user_id, allowed_actions))
        result = "\n\n".join(r for r in results if r)
        if not body:
            return result
        # G 正文（含 spec 变更披露）与动作结果拼接，避免动作执行吞掉正文
        return f"{body}\n\n{result}"
    # All actions now go through __JSON_ACTION__ only
    return reply


def dispatch(message, registry, data_dir, user_id="default",
             session_key=None, allowed_actions=None, detect_text=None):
    """Classify and dispatch to the right handler.

    Returns Callable[[], str] for async (return "success" immediately,
    push result via WeCom API in background). The callable carries the
    deterministically detected requirement so the server can queue messages
    per requirement (serial within, parallel across).

    session_key namespaces the LLM session per conversation (defaults to
    user_id). allowed_actions, when set, hard-limits __JSON_ACTION__ to that
    set (aibot group chats pass the read-only actions). detect_text is the
    current user text only; quoted/media content stays in the prompt but
    never steers routing.
    """
    focus_text = detect_text if detect_text is not None else message
    fn = lambda: _llm_dispatch(message, registry, data_dir, user_id,
                               session_key, allowed_actions, detect_text)
    fn.requirement = _detect_requirement(focus_text, registry)
    return fn
