"""CLI: argparse dispatch for loop_engine commands."""

import argparse
import datetime
import json
import re
import shutil
import subprocess
import sys
import os
import time

from state import StateManager
from machine import StateMachine
from constants import BLOCKED, DRAFT, SCORE, ALL_STATUSES, DATA_DIR
from phase0 import setup_requirement, init_from_prd, add_project_to_requirement
from spec_utils import coerce_roots, compute_spec_hash
import report
import registry
import scheduler
import scope_audit
import decisions
from wecom_server.wecom_api import md_bold


def _require_lock(root, cmd):
    """next/commit must run under a lock holder (scheduler run or
    manual-begin); otherwise G could drive the loop unaccounted."""
    if scheduler.is_locked(root):
        return
    print(f"{cmd} 被拒绝：{root} 无持有锁。请先回复「批准执行」由调度器接管，"
          f"或 manual-begin 手动接管。")
    sys.exit(1)


def cmd_next(args):
    _require_lock(args.root, "next")
    machine = StateMachine(args.root)
    result = machine.next(only_key=getattr(args, "module", None))
    print(json.dumps(result, indent=2, ensure_ascii=False))


def cmd_commit(args):
    _require_lock(args.root, "commit")
    machine = StateMachine(args.root)
    result = machine.commit()
    # count this step in an active manual session (no-op for scheduler runs)
    scheduler.manual_step(args.root)
    print(json.dumps(result, indent=2, ensure_ascii=False))


def cmd_gate(args):
    _require_lock(args.root, "gate")
    result = StateMachine(args.root).regate(args.module)
    print(json.dumps(result, indent=2, ensure_ascii=False))


def cmd_status(args):
    sm = StateManager(args.root)
    state = sm.load()
    modules = state.get("modules", {})
    current = state.get("current", {})
    print(f"Root: {sm.root_dir}")
    print(f"Modules: {len(modules)}")
    print(f"Current: {current.get('module', '-')} / {current.get('action', '-')}")
    print()
    if modules:
        print(f"{'Module':<45} {'Status':<20} {'Hash':<10}")
        print("-" * 75)
        for key, m in sorted(modules.items()):
            h = (m.get("spec_hash") or "")[:8]
            print(f"{key:<45} {m['status']:<20} {h}")
    drafts = state.get("gray_drafts", [])
    pending = [d for d in drafts if d.get("status") == "pending"]
    if pending:
        print(f"\nGray-list drafts: {len(pending)} pending")


def cmd_init(args):
    sm = StateManager(args.root)
    state = sm.init_state()
    print(f"Initialized: {sm.state_path}")
    print(f"Root: {sm.root_dir}")


def cmd_reset(args):
    sm = StateManager(args.root)
    state = sm.load()
    key = args.module
    if key in state["modules"]:
        m = state["modules"][key]
        m["status"] = DRAFT
        m["maker_attempt"] = 0
        m["review_fix_attempt"] = 0
        m["files_created"] = []
        m["files_modified"] = []
        if state["current"].get("module") == key:
            StateManager.clear_current(state)
        sm.save(state)
        report.write(state, args.root)
        print(f"Reset: {key}")
    else:
        print(f"Module not found: {key}")
        sys.exit(1)


def cmd_add_blocker(args):
    print("add-blocker: not implemented yet")


def cmd_set_status(args):
    if args.status not in ALL_STATUSES:
        print(f"Invalid status: {args.status}. Valid: {', '.join(ALL_STATUSES)}")
        sys.exit(1)
    sm = StateManager(args.root)
    state = sm.load()
    key = args.module
    if key not in state["modules"]:
        print(f"Module not found: {key}")
        sys.exit(1)
    old = state["modules"][key]["status"]
    state["modules"][key]["status"] = args.status
    if old == BLOCKED and args.status != BLOCKED:
        # the counters that caused the block would re-block on the first
        # failure; a spec edit leaving BLOCKED resets them the same way
        state["modules"][key]["maker_attempt"] = 0
        state["modules"][key]["review_fix_attempt"] = 0
        for stale in ("block_reason", "block_kind", "block_fingerprint"):
            state["modules"][key].pop(stale, None)
    if state["current"].get("module") == key:
        StateManager.clear_current(state)
    sm.save(state)
    report.write(state, args.root)
    print(f"{key}: {old} -> {args.status}")


def cmd_set_project_root(args):
    sm = StateManager(args.root)
    state = sm.load()
    key = args.module
    if key not in state["modules"]:
        print(f"Module not found: {key}")
        sys.exit(1)
    paths = [os.path.abspath(p) for p in args.paths]
    for p in paths:
        if not os.path.isdir(p):
            print(f"Directory does not exist: {p}")
            sys.exit(1)
    roots = coerce_roots(paths)
    mod = state["modules"][key]
    old = mod.get("project_roots") or [mod.get("project_root", ".")]
    mod["project_roots"] = roots
    mod["project_root"] = roots[0]
    sm.save(state)
    _record_module_to_project(args.root, key, roots)
    report.write(state, args.root)
    print(f"{key}: project_roots {old} -> {roots}")


def _record_module_to_project(root, module_key, paths):
    """Append every bound path's project name to module_to_project[<module>]
    (list-valued in multi-repo mode; scalar values are promoted on read).
    Paths that don't match any registered project are silently skipped.
    """
    if "/" not in module_key:
        return
    module_name = module_key.split("/", 1)[1]
    root = os.path.abspath(root)
    paths = [os.path.abspath(p) for p in (
        paths if isinstance(paths, (list, tuple)) else [paths])]
    data = registry.load()
    for r in data.get("requirements", []):
        if os.path.abspath(r.get("root", "")) != root:
            continue
        mapping = r.setdefault("module_to_project", {})
        existing = coerce_roots(mapping.get(module_name))
        # Reuse coerce_roots for scalar→list promotion; project names live
        # in the same 1-D slot as paths here (both are strings, dedup order).
        appended = list(existing) if existing != ["."] else []
        for path in paths:
            for p in r.get("projects", []):
                worktree = os.path.abspath(os.path.join(root, p.get("name", "")))
                source = os.path.abspath(p.get("source", "")) if p.get("source") else None
                if path == worktree or (source and path == source):
                    if p["name"] not in appended:
                        appended.append(p["name"])
                    break
        if not appended:
            return
        mapping[module_name] = appended
        registry.save(data)
        print(f"module_to_project: {module_name} -> {appended} (auto-recorded)")
        return


def cmd_resolve_draft(args):
    from machine import resolve_gray_draft
    ok, msg = resolve_gray_draft(StateManager(args.root), args.id,
                                 args.decision, via="cli")
    print(msg)
    if not ok:
        sys.exit(1)


def cmd_decisions(args):
    root = os.path.abspath(args.root)
    records = decisions.load(root)
    summary = decisions.summarize(records)
    limit = getattr(args, "limit", 20)
    shown = records if limit <= 0 else records[-limit:]
    if getattr(args, "json", False):
        print(json.dumps({"root": root, "stats": summary,
                          "decisions": shown},
                         indent=2, ensure_ascii=False))
        return
    print(f"Root: {root}")
    print(f"Decisions: {summary['total']}")
    print(f"Blocking: {summary['blocking']}, "
          f"non-blocking: {summary['non_blocking']}")
    for label, key in (("source", "by_source"), ("type", "by_type"),
                       ("status", "by_status"), ("via", "by_via")):
        items = ", ".join(f"{k}={v}" for k, v in summary[key].items())
        print(f"By {label}: {items or 'none'}")
    if shown:
        print()
        for rec in shown:
            blocking = "blocking" if rec.get("blocking") else "non-blocking"
            print(f"- {rec.get('id', '?')} [{rec.get('ts', '')}] "
                  f"{rec.get('source', '')}/{rec.get('type', '')} "
                  f"{rec.get('status', '')} {blocking} "
                  f"chosen={rec.get('chosen', '')}")
            if rec.get("question"):
                print(f"  {rec['question']}")


def cmd_decision_add(args):
    try:
        if args.file:
            with open(args.file, encoding="utf-8") as f:
                raw = json.load(f)
        elif args.json_text is not None:
            raw = json.loads(args.json_text)
        else:
            raw = json.load(sys.stdin)
        entries = raw if isinstance(raw, list) else [raw]
        if not entries:
            raise ValueError("no decision entries")
        for entry in entries:
            decisions.validate(entry)
        saved = []
        for entry in entries:
            rec = dict(entry)
            if getattr(args, "via", None):
                rec["via"] = args.via
            saved.append(decisions.append(args.root, rec))
    except (OSError, ValueError) as e:
        print(f"记录决策失败: {e}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(saved, indent=2, ensure_ascii=False))


def _load_context_file(path):
    """Load environment context JSON file. Returns dict or None."""
    if not path:
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        print(f"Error: cannot load context file {path}: {e}")
        sys.exit(1)


def cmd_setup(args):
    projects = []
    if args.projects:
        for pair in args.projects.split(","):
            name, _, path = pair.partition("=")
            name = name.strip()
            path = os.path.expanduser(path.strip())
            if not name or not path:
                print(f"Invalid project spec: {pair}")
                sys.exit(1)
            projects.append((name, path))
    context = _load_context_file(args.context)
    result = setup_requirement(args.requirement_name, args.root, args.change,
                               projects, context=context)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if "error" in result:
        sys.exit(1)


def cmd_requirement_add(args):
    if args.prd:
        projects = []
        if args.projects:
            for pair in args.projects.split(","):
                name, _, path = pair.partition("=")
                name = name.strip()
                path = os.path.expanduser(path.strip())
                if not name or not path:
                    print(f"Invalid project spec: {pair}")
                    sys.exit(1)
                projects.append((name, path))
        if not projects:
            print("Error: --projects required with --prd (comma-separated name=path pairs)")
            sys.exit(1)
        if not args.change:
            print("Error: --change required with --prd (change ID for feature branch)")
            sys.exit(1)
        if not os.path.exists(args.prd):
            print(f"Error: PRD file not found: {args.prd}")
            sys.exit(1)
        modules = args.modules.split(",") if args.modules else None
        context = _load_context_file(args.context)
        result = init_from_prd(args.name, args.root_path, args.change, projects,
                               args.prd, modules=modules, context=context)
        if "error" in result:
            print(f"Error: {result['error']}")
            sys.exit(1)
        print(f"Registered: {result['entry']['name']} -> {result['root']}")
        print(f"  Change:   {result['change_id']}")
        print(f"  Modules:  {', '.join(result['modules'])}")
        print(f"  PRD:      {result['prd']}")
        print()
        print("Next steps:")
        print("  1. In qodercli, run '/prd-to-spec' to generate OpenSpec artifacts from the PRD")
        print("  2. Then run '@spec-session' to start SCORE round-trip")
        return
    try:
        entry = registry.add_requirement(args.name, args.root_path,
                                         description=args.description)
        print(f"Registered: {entry['name']} -> {entry['root']}")
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)


def cmd_requirement_list(args):
    requirements = registry.list_requirements()
    if not requirements:
        print("No requirements registered.")
        return
    print(f"{'Name':<32} {'Root':<48} {'Desc':<40} {'Projects':<8} Registered")
    print("-" * 120)
    for r in requirements:
        projects = len(r.get("projects", []))
        desc = (r.get("description") or "")[:38]
        print(f"{r['name']:<32} {r['root']:<48} {desc:<40} {projects:<8} {r.get('registered_at', '-')}")


def cmd_requirement_remove(args):
    if registry.remove_requirement(args.name):
        print(f"Removed: {args.name}")
    else:
        print(f"Requirement not found: {args.name}")
        sys.exit(1)


def cmd_requirement_add_project(args):
    result = add_project_to_requirement(args.requirement, args.name,
                                        args.source, branch=args.branch)
    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)
    print(f"Added project: {result['project']}")
    print(f"  Worktree: {result['worktree']} (branch {result['branch']})")
    print(f"  Requirement: {result['entry']['name']} "
          f"({len(result['entry'].get('projects', []))} projects)")


def cmd_requirement_rename(args):
    try:
        if registry.rename_requirement(args.old_name, args.new_name):
            print(f"Renamed: {args.old_name} -> {args.new_name}")
        else:
            print(f"Requirement not found: {args.old_name}")
            sys.exit(1)
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)


_DELTA_HEADER_RE = re.compile(r"^## (ADDED|MODIFIED|REMOVED) Requirements\s*$")
_LEVEL2_RE = re.compile(r"^##\s+(.+?)\s*$")
_REQUIREMENT_HEADER_RE = re.compile(r"^###\s+Requirement:\s*(.+?)\s*$")
_DELTA_SECTION_KINDS = {
    "added requirements": "added",
    "modified requirements": "modified",
    "removed requirements": "removed",
}


def _transform_delta_spec(src_path, requirement_name):
    """Delta spec -> new main spec (target absent).

    Drops the ADDED/MODIFIED delta header lines and homes every requirement
    under one `## Requirements`. Preamble lines before the first delta block
    and `### Requirement:` bodies survive verbatim. Existing targets are
    handled by _merge_delta_spec instead."""
    module = os.path.basename(os.path.dirname(os.path.abspath(src_path)))
    out = [f"# {module}", "", "## Purpose", "",
           f"{module} 能力的当前规范（自需求 {requirement_name} 结项沉淀，"
           "delta 已解析为主 spec；后续需求基于此文件演化）。", ""]
    seen_requirements = False
    for line in open(src_path).read().splitlines():
        if _DELTA_HEADER_RE.match(line):
            # `## Requirements` lands where the first delta block was, so any
            # preamble (## External Dependencies …) stays ahead of it
            if not seen_requirements:
                out += ["## Requirements", ""]
                seen_requirements = True
            continue
        out.append(line)
    return "\n".join(out).rstrip() + "\n"


def _normalize_req_name(name):
    return re.sub(r"\s+", " ", (name or "").strip())


def _split_sections(lines):
    """[(title, heading_idx, body_start, body_end)] outside code fences."""
    fence = False
    heads = []
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence:
            continue
        m = _LEVEL2_RE.match(line)
        if m:
            heads.append((m.group(1).strip(), i))
    return [(title, i, i + 1,
             heads[n + 1][1] if n + 1 < len(heads) else len(lines))
            for n, (title, i) in enumerate(heads)]


def _parse_requirement_blocks(body):
    """(preamble_lines, [{'name', 'raw'}]) split by ### Requirement headers."""
    preamble, blocks = [], []
    current = None
    fence = False
    for line in body:
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
        if not fence:
            m = _REQUIREMENT_HEADER_RE.match(line)
            if m:
                if current is not None:
                    blocks.append(current)
                current = {"name": m.group(1).strip(), "lines": [line]}
                continue
        if current is not None:
            current["lines"].append(line)
        else:
            preamble.append(line)
    if current is not None:
        blocks.append(current)
    for block in blocks:
        block["raw"] = "\n".join(block.pop("lines")).rstrip()
    return preamble, blocks


def _parse_removed_names(body):
    names = []
    fence = False
    for line in body:
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence:
            continue
        m = _REQUIREMENT_HEADER_RE.match(line)
        if m:
            names.append(m.group(1).strip())
            continue
        m = re.match(r"^\s*-\s*`?###\s+Requirement:\s*(.+?)`?\s*$", line)
        if m:
            names.append(m.group(1).strip())
    return names


def _parse_delta_plan(delta_text):
    """Parse ADDED/MODIFIED/REMOVED sections and extra ## sections."""
    text = delta_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    plan = {"added": [], "modified": [], "removed": [], "extras": []}
    for title, _, start, end in _split_sections(lines):
        key = _normalize_req_name(title).lower()
        body = lines[start:end]
        if key == "requirements":
            raise ValueError(
                "delta 中直接出现 ## Requirements，无法判断 ADDED/MODIFIED；"
                "请使用标准 delta 段")
        if key == "renamed requirements":
            raise ValueError("RENAMED Requirements 暂不支持，请人工处理")
        if key == "purpose":
            continue
        kind = _DELTA_SECTION_KINDS.get(key)
        if kind == "added":
            plan["added"].extend(_parse_requirement_blocks(body)[1])
        elif kind == "modified":
            plan["modified"].extend(_parse_requirement_blocks(body)[1])
        elif kind == "removed":
            plan["removed"].extend(_parse_removed_names(body))
        else:
            extra = list(body)
            while extra and not extra[0].strip():
                extra.pop(0)
            while extra and not extra[-1].strip():
                extra.pop()
            plan["extras"].append((title.strip(), extra))
    if not (plan["added"] or plan["modified"] or plan["removed"]):
        raise ValueError("delta 中没有 ADDED/MODIFIED/REMOVED 变更")
    return plan


def _validate_delta_plan(plan):
    groups = {}
    for kind in ("added", "modified", "removed"):
        seen = set()
        for item in plan[kind]:
            name = _normalize_req_name(
                item["name"] if isinstance(item, dict) else item)
            if not name:
                raise ValueError(f"{kind.upper()} 中存在空需求名")
            if name in seen:
                raise ValueError(f"{kind.upper()} 内重复需求：{name}")
            seen.add(name)
        groups[kind] = seen
    for left, right in (("added", "modified"), ("added", "removed"),
                        ("modified", "removed")):
        overlap = groups[left] & groups[right]
        if overlap:
            raise ValueError(
                f"需求同时出现在 {left.upper()} 和 {right.upper()}："
                f"{sorted(overlap)[0]}")


def _replace_body(lines, start, end, new_body):
    block = list(new_body)
    while block and not block[-1].strip():
        block.pop()
    if end < len(lines):
        block.append("")
    lines[start:end] = block


def _merge_delta_spec(main_text, delta_text, module=""):
    """Merge a delta spec into an existing main spec.

    ADDED appends, MODIFIED replaces by `### Requirement:` name, REMOVED
    deletes. Non-requirement `##` sections replace the same main section (or
    append when absent); `## Purpose` always stays the main spec's. Returns
    (rebuilt_text, counts). Raises ValueError on any unsafe merge.
    """
    label = f"{module} " if module else ""
    plan = _parse_delta_plan(delta_text)
    _validate_delta_plan(plan)

    lines = main_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    req_sec = next((s for s in _split_sections(lines)
                    if _normalize_req_name(s[0]).lower() == "requirements"),
                   None)
    if req_sec:
        _, _, req_start, req_end = req_sec
        preamble, blocks = _parse_requirement_blocks(lines[req_start:req_end])
    else:
        req_start = req_end = None
        preamble, blocks = [], []

    by_name = {}
    for block in blocks:
        key = _normalize_req_name(block["name"])
        if key in by_name:
            raise ValueError(f"{label}主 spec 中需求重复：{key}")
        by_name[key] = block

    counts = {"added": 0, "modified": 0, "removed": 0}
    for name in plan["removed"]:
        key = _normalize_req_name(name)
        if key not in by_name:
            raise ValueError(f"{label}REMOVED 需求在现有主 spec 中不存在：{key}")
        by_name.pop(key)
        counts["removed"] += 1
    for block in plan["modified"]:
        key = _normalize_req_name(block["name"])
        if key not in by_name:
            raise ValueError(f"{label}MODIFIED 需求在现有主 spec 中不存在：{key}")
        by_name[key] = block
        counts["modified"] += 1
    for block in plan["added"]:
        key = _normalize_req_name(block["name"])
        if key in by_name:
            raise ValueError(f"{label}ADDED 需求已存在于主 spec：{key}")
        by_name[key] = block
        counts["added"] += 1

    final_blocks, seen = [], set()
    for block in blocks:
        key = _normalize_req_name(block["name"])
        if key in by_name:
            final_blocks.append(by_name[key])
            seen.add(key)
    for block in plan["added"]:
        key = _normalize_req_name(block["name"])
        if key not in seen:
            final_blocks.append(by_name[key])
            seen.add(key)

    body = []
    pre = [line for line in preamble]
    while pre and not pre[0].strip():
        pre.pop(0)
    while pre and not pre[-1].strip():
        pre.pop()
    if pre:
        body.extend(pre)
        body.append("")
    for n, block in enumerate(final_blocks):
        body.extend(block["raw"].split("\n"))
        if n + 1 < len(final_blocks):
            body.append("")

    if req_sec:
        _replace_body(lines, req_start, req_end, body)
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(["## Requirements", ""])
        lines.extend(body)

    for title, extra in plan["extras"]:
        target = next((s for s in _split_sections(lines)
                       if _normalize_req_name(s[0]).lower()
                       == _normalize_req_name(title).lower()), None)
        if target:
            _, _, start, end = target
            _replace_body(lines, start, end, extra)
        else:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"## {title}")
            if extra:
                lines.append("")
                lines.extend(extra)

    return "\n".join(lines).rstrip() + "\n", counts


def cmd_close(args):
    """Close a finished requirement: verify hashes, sync delta specs to the
    domain-level main specs, archive the openspec changes, mark CLOSED.
    state.json is deliberately left untouched (frozen audit trail), and no
    git commit is made — the domain dir is the user's specs repo."""
    entry = registry.find_requirement(args.name)
    if not entry:
        print(f"Error: requirement not found: {args.name}")
        sys.exit(1)
    root = entry["root"]
    if scheduler.is_locked(root):
        print(f"Error: {root} 正在执行中（持有锁），禁止结项。")
        sys.exit(1)
    state = StateManager(root).load()
    modules = state.get("modules", {})
    not_synced = sorted(k for k, m in modules.items()
                        if m.get("status") != "SYNCED")
    if not_synced:
        print("Error: 以下模块未 SYNCED，不能结项：")
        for k in not_synced:
            print(f"  {k}: {modules[k].get('status')}")
        sys.exit(1)
    pending = [d for d in state.get("gray_drafts", [])
               if d.get("status") == "pending"]
    if pending:
        print(f"Error: 有 {len(pending)} 条灰名单草稿待裁决，先处理完再结项。")
        sys.exit(1)

    # Gate everything before touching anything: hash check + target pre-check.
    specs = []  # (module, src_path, dst_path)
    for key, m in modules.items():
        change_id, _, module = key.partition("/")
        src = os.path.join(root, "openspec", "changes", change_id,
                           "specs", module, "spec.md")
        if compute_spec_hash(src) != m.get("spec_hash"):
            print(f"Error: {key} 的 spec 文件与登记 hash 不一致"
                  f"（可能被外部改动或缺失）: {src}")
            sys.exit(1)
        dst = os.path.join(os.path.dirname(os.path.abspath(root)),
                           "openspec", "specs", module, "spec.md")
        specs.append((module, src, dst))
    merge_existing = getattr(args, "merge_existing", False)
    existing = [dst for _, _, dst in specs if os.path.exists(dst)]
    if existing and not merge_existing:
        print("Error: 以下主 spec 已存在，默认不合并：")
        for p in existing:
            print(f"  {p}")
        print("确认是增量演进后加 --merge-existing 重试"
              "（ADDED 追加 / MODIFIED 同名替换 / REMOVED 删除）。")
        sys.exit(1)

    # Build every output before writing anything, so a merge conflict leaves
    # specs, changes and registry untouched.
    prepared = []  # (module, dst, text, counts, backup_path)
    for module, src, dst in specs:
        if os.path.exists(dst):
            try:
                text, counts = _merge_delta_spec(
                    open(dst).read(), open(src).read(), module)
            except ValueError as e:
                print(f"Error: 合并 {dst} 失败：{e}")
                sys.exit(1)
            backup = os.path.join(
                DATA_DIR, "spec-backups", module,
                datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".md")
            prepared.append((module, dst, text, counts, backup))
        else:
            prepared.append((module, dst,
                             _transform_delta_spec(src, entry["name"]),
                             None, None))

    for module, dst, text, counts, backup in prepared:
        if not backup:
            continue
        os.makedirs(os.path.dirname(backup), exist_ok=True)
        shutil.copy2(dst, backup)
        print(f"备份: {backup}")

    temps = []
    try:
        for module, dst, text, counts, backup in prepared:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp = dst + ".tmp"
            with open(tmp, "w") as f:
                f.write(text)
            temps.append((tmp, dst))
        for tmp, dst in temps:
            os.replace(tmp, dst)
    finally:
        for tmp, _ in temps:
            if os.path.exists(tmp):
                os.remove(tmp)

    for module, dst, text, counts, backup in prepared:
        if counts:
            print(f"主 spec: {dst}（合并 +{counts['added']} "
                  f"~{counts['modified']} -{counts['removed']}）")
        else:
            print(f"主 spec: {dst}")

    changes_dir = os.path.join(root, "openspec", "changes")
    archive_dir = os.path.join(changes_dir, "archive")
    today = datetime.date.today().isoformat()
    for name in sorted(os.listdir(changes_dir)) if os.path.isdir(changes_dir) else []:
        if name == "archive":
            continue
        src_dir = os.path.join(changes_dir, name)
        if not os.path.isdir(src_dir):
            continue
        os.makedirs(archive_dir, exist_ok=True)
        dst_dir = os.path.join(archive_dir, f"{today}-{name}")
        shutil.move(src_dir, dst_dir)
        print(f"归档: {dst_dir}")

    try:
        registry.close_requirement(args.name)
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    print(f"已结项: {args.name} (CLOSED {today})")
    print("提醒: 需求根所在域目录是 git 仓库，主 spec 请自行 commit/push；"
          "后续需求从这些主 spec 继承基线。")
    remaining = [p.get("name", "") for p in entry.get("projects", [])
                 if os.path.isdir(os.path.join(root, p.get("name", "")))]
    if remaining:
        print(f"提醒: 项目 worktree 未删除（{', '.join(remaining)}）。确认 MR 已合并后，"
              f"运行 loop_engine prune-worktrees {args.name} 清理（本地分支保留）。")


_WORKTREE_MAINLINE_REFS = ("origin/HEAD", "origin/master", "origin/main",
                           "origin/develop")


def _worktree_mainline(wt):
    """First existing remote-tracking mainline ref, or None."""
    for ref in _WORKTREE_MAINLINE_REFS:
        r = subprocess.run(
            ["git", "-C", wt, "rev-parse", "--verify", "--quiet", ref],
            capture_output=True, text=True)
        if r.returncode == 0:
            return ref
    return None


def _prune_worktrees(entry):
    """Remove clean, merged project worktrees; keep local branches.

    A worktree is removed only when its checkout has no uncommitted /
    untracked changes AND its HEAD is already an ancestor of a remote
    mainline. Anything else is skipped and reported, never forced.
    """
    root = os.path.abspath(entry["root"])
    removed, skipped = [], []
    for project in entry.get("projects", []):
        name = project.get("name", "")
        wt = os.path.join(root, name)
        if not name or not os.path.isdir(wt):
            continue
        source = project.get("source")
        if not source or not os.path.isdir(source):
            skipped.append(f"{name}: 源仓库不存在（{source}）")
            continue
        status = subprocess.run(["git", "-C", wt, "status", "--porcelain"],
                                capture_output=True, text=True)
        if status.returncode != 0:
            skipped.append(f"{name}: 不是有效的 worktree")
            continue
        if status.stdout.strip():
            skipped.append(f"{name}: 工作区有未提交改动，未删除")
            continue
        mainline = _worktree_mainline(wt)
        if not mainline:
            skipped.append(f"{name}: 找不到远程主干引用（origin/HEAD 等），未删除")
            continue
        merged = subprocess.run(
            ["git", "-C", wt, "merge-base", "--is-ancestor", "HEAD", mainline],
            capture_output=True)
        if merged.returncode != 0:
            skipped.append(f"{name}: 分支未合入 {mainline}，未删除")
            continue
        rm = subprocess.run(["git", "-C", source, "worktree", "remove", wt],
                            capture_output=True, text=True)
        if rm.returncode == 0:
            removed.append(name)
        else:
            skipped.append(
                f"{name}: git worktree remove 失败（{rm.stderr.strip()[:160]}）")
    return removed, skipped


def cmd_prune_worktrees(args):
    """Remove project worktrees of a CLOSED requirement.

    Only clean, already-merged checkouts are removed; local branches are
    kept. Active requirements are refused — their worktrees are in use.
    """
    entry = registry.find_requirement(args.name)
    if not entry:
        print(f"Error: requirement not found: {args.name}")
        sys.exit(1)
    if entry.get("status") != "CLOSED":
        print(f"Error: 需求未结项（status={entry.get('status') or '-'}），"
              "worktree 仍用于执行，禁止清理。")
        sys.exit(1)
    removed, skipped = _prune_worktrees(entry)
    for name in removed:
        print(f"已删除 worktree: {name}（本地分支保留）")
    for msg in skipped:
        print(f"跳过: {msg}")
    if not removed and not skipped:
        print("没有可清理的 worktree。")


def cmd_context_set(args):
    context = _load_context_file(args.file)
    sm = StateManager(args.root)
    os.makedirs(sm.loop_dir, exist_ok=True)
    ctx_path = sm.context_path
    with open(ctx_path, "w") as f:
        json.dump(context, f, indent=2, ensure_ascii=False)
    print(f"Context written: {ctx_path}")


def cmd_context_show(args):
    sm = StateManager(args.root)
    ctx_path = sm.context_path
    if not os.path.exists(ctx_path):
        print("No context.json (environment context not configured).")
        return
    with open(ctx_path) as f:
        print(f.read())


def cmd_poll(args):
    try:
        merged = scheduler.poll()
    except Exception as e:
        scheduler.notify_text(f"[调度失败] poll 异常：{md_bold(str(e))}")
        print(f"Poll failed: {e}")
        sys.exit(1)
    config = scheduler.load_config()
    forked = scheduler.dispatch(merged, config.get("max_concurrency", 2))
    config["last_run"] = datetime.datetime.now().isoformat()
    scheduler.save_config(config)
    if not merged:
        print("No pending work.")
    else:
        for e in merged:
            state = "approved" if e.get("approved") else "pending"
            print(f"{e['requirement']:<28} {e['trigger']:<18} "
                  f"{len(e['modules'])} module(s) [{state}]")
    if forked:
        print(f"Forked: {', '.join(forked)}")


def cmd_pending(args):
    entries = scheduler.load_pending().get("pending", [])
    if not entries:
        print("No pending work.")
        return
    print(f"{'Requirement':<32} {'Trigger':<18} {'Mods':<6} "
          f"{'Approved':<9} Detected")
    print("-" * 100)
    for e in entries:
        print(f"{e['requirement']:<32} {e['trigger']:<18} "
              f"{len(e['modules']):<6} {str(e.get('approved')):<9} "
              f"{e.get('detected_at', '-')}")
    print()
    print("Auto-executable (loop_engine approve <name>): SPEC_CHANGED, READY_PENDING")
    print("Report-only (spec session work): NEEDS_REFINEMENT, BLOCKED, DRAFT")


def cmd_approve(args):
    if not args.requirement and not args.all:
        print("Error: specify a requirement name or --all")
        sys.exit(1)
    try:
        count = scheduler.approve(name=args.requirement, all_=args.all)
        if args.all:
            print(f"Approved {count} pending requirement(s).")
        elif count:
            print(f"Approved: {args.requirement}")
        else:
            print(f"{args.requirement} already approved or no pending work.")
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)


def cmd_run(args):
    result = scheduler.run_requirement(
        args.requirement, module=getattr(args, "module", None),
        skip_precheck=getattr(args, "skip_precheck", False))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if "error" in result:
        sys.exit(1)


def cmd_score(args):
    result = scheduler.run_requirement(
        args.requirement, module=getattr(args, "module", None),
        only_action=SCORE, force=getattr(args, "force", False),
        skip_precheck=getattr(args, "skip_precheck", False))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if "error" in result:
        sys.exit(1)


def cmd_regate(args):
    result = scheduler.regate_requirement(
        args.requirement, module=getattr(args, "module", None))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if "error" in result:
        sys.exit(1)


def cmd_module_remove(args):
    result = scheduler.remove_module(args.requirement, args.module)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if "error" in result:
        sys.exit(1)


def cmd_manual_hold(args):
    """(internal) Detached lock holder spawned by manual-begin."""
    if not scheduler.manual_hold(args.root):
        sys.exit(1)


def cmd_manual_begin(args):
    if not scheduler.manual_begin(args.root):
        print(f"Lock held for {args.root} — manual session not started")
        sys.exit(1)
    print(f"Manual session started for {args.root} (lock acquired)")


def cmd_manual_end(args):
    if not scheduler.manual_end(args.root):
        print(f"No manual session or lock replaced for {args.root}")
        sys.exit(1)
    print(f"Manual session ended for {args.root} (lock released)")


def session_clean(projects_dir, older_than_days, dry_run=False):
    """Delete session files (<project>/<uuid>.jsonl + sibling dir) older than
    N days under *projects_dir*. Called once per backend store — see
    agent_cli.session_dirs()."""
    cutoff = time.time() - older_than_days * 86400
    removed = 0
    if not os.path.isdir(projects_dir):
        return removed
    for project in os.listdir(projects_dir):
        pdir = os.path.join(projects_dir, project)
        if not os.path.isdir(pdir):
            continue
        for entry in os.listdir(pdir):
            jsonl = os.path.join(pdir, entry)
            if not jsonl.endswith(".jsonl"):
                continue
            if os.path.getmtime(jsonl) >= cutoff:
                continue
            if not dry_run:
                os.unlink(jsonl)
                sibling = jsonl[:-6]  # strip ".jsonl" → session dir (attachments)
                if os.path.isdir(sibling):
                    shutil.rmtree(sibling)
            removed += 1
    return removed


def cmd_session_clean(args):
    import agent_cli
    for projects_dir in agent_cli.session_dirs():
        removed = session_clean(projects_dir, args.older_than,
                                dry_run=args.dry_run)
        print(f"{'[dry-run] ' if args.dry_run else ''}"
              f"Removed {removed} session(s) older than "
              f"{args.older_than}d from {projects_dir}")


def cmd_schedule_status(args):
    cfg = scheduler.load_config()
    print(f"Max concurrency: {cfg['max_concurrency']}")
    print(f"Last run: {cfg.get('last_run') or '-'}")
    print(f"Config: {scheduler.CONFIG_PATH}")
    print(f"Log: {scheduler.LOG_PATH}")


def cmd_schedule_max_concurrency(args):
    try:
        cfg = scheduler.set_max_concurrency(args.n)
        print(f"Max concurrency: {cfg['max_concurrency']}")
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)


_SKILLS = ("spec-session", "prd-to-spec", "grill-me",
           "requirement-register", "manual-loop")


def _rebuild_venv(engine_dir):
    """Recreate the runtime venv on a uv-managed interpreter.

    A venv isolates packages, not the interpreter: its python is a symlink
    into Homebrew's Cellar, so `brew upgrade` + `brew cleanup` can delete the
    interpreter out from under it. uv-managed interpreters live under
    ~/.local/share/uv, which brew never touches.
    """
    import shutil
    import subprocess
    uv = shutil.which("uv")
    if not uv:
        sys.exit("uv not found — install it first (brew install uv)")
    venv_dir = os.path.expanduser("~/.local/share/loop_engine/venv")
    venv_python = os.path.join(venv_dir, "bin", "python")
    cmd = [uv, "venv", "--python", "3.14"]
    if os.path.exists(venv_dir):
        cmd.append("--clear")
    subprocess.run(cmd + [venv_dir], check=True)
    subprocess.run([uv, "pip", "install", "--python", venv_python,
                    "-e", f"{engine_dir}[dev]"], check=True)
    return venv_python


def cmd_self_install(args):
    """Install skills, bin shim, and data directory."""
    from __init__ import __version__
    import agent_cli
    engine_dir = os.path.dirname(os.path.abspath(__file__))
    venv_python = (_rebuild_venv(engine_dir)
                   if getattr(args, "rebuild_venv", False) else None)
    skills_dir = agent_cli.skills_dir()
    # 1. Install skills
    for name in _SKILLS:
        src = os.path.join(engine_dir, "skills", name, "SKILL.md")
        if not os.path.exists(src):
            print(f"Skill source not found (skipping): {src}")
            continue
        dst_dir = os.path.join(skills_dir, name)
        os.makedirs(dst_dir, exist_ok=True)
        dst = os.path.join(dst_dir, "SKILL.md")
        with open(src) as f:
            content = f.read()
        with open(dst, "w") as f:
            f.write(content)
        print(f"Skill: {dst}")
    # 2. Install bin shim
    bin_dir = os.path.expanduser("~/.local/bin")
    os.makedirs(bin_dir, exist_ok=True)
    shim_path = os.path.join(bin_dir, "loop_engine")
    if venv_python or not os.path.exists(shim_path):
        target = venv_python or sys.executable
        with open(shim_path, "w") as f:
            f.write("#!/bin/bash\n")
            f.write(f'exec "{target}" "{engine_dir}/__main__.py" "$@"\n')
        os.chmod(shim_path, 0o755)
        print(f"Shim: {shim_path} -> {target}")
    else:
        print(f"Shim: {shim_path} (already exists)")
    # 3. Data directory
    data_dir = DATA_DIR
    os.makedirs(data_dir, exist_ok=True)
    print(f"Data:  {data_dir}")
    # 4. Recommend pip install
    if "loop_engine" not in sys.modules:
        print(f"\nTip: run 'pip install -e {engine_dir}' to register the"
              " loop_engine entry point (requires pip).")
    print("Done.")


def cmd_self_check(args):
    checks = []
    # 1. CLI (shim or pip entry point)
    import subprocess
    shim_path = os.path.expanduser("~/.local/bin/loop_engine")
    pip_installed = os.path.exists(shim_path) or "loop_engine" in getattr(sys, "argv", [""])[0] or ""
    if pip_installed:
        checks.append(("CLI", True, f"available"))
    else:
        r = subprocess.run([sys.executable, "-m", "loop_engine", "--help"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            checks.append(("CLI", True, "python3 -m loop_engine works"))
        else:
            checks.append(("CLI", False, "not found"))
    # 2. Skills
    import agent_cli
    skills_dir = agent_cli.skills_dir()
    for name in _SKILLS:
        skill_path = os.path.join(skills_dir, name, "SKILL.md")
        if os.path.exists(skill_path):
            checks.append((f"Skill-{name}", True, skill_path))
        else:
            checks.append((f"Skill-{name}", False, "not found — run 'loop_engine self-install'"))
    # 3. Data dir
    data_dir = DATA_DIR
    os.makedirs(data_dir, exist_ok=True)
    checks.append(("Data dir", True, data_dir))
    # 4. Registry
    reg_path = os.path.join(data_dir, "requirements.json")
    if os.path.exists(reg_path):
        import json
        with open(reg_path) as f:
            data = json.load(f)
        n = len(data.get("requirements", []))
        checks.append(("Registry", True, f"{n} requirement(s) registered"))
    else:
        checks.append(("Registry", True, "empty — register with 'loop_engine requirement-add'"))
    # 5. Tests
    test_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests")
    if os.path.exists(test_dir):
        r = subprocess.run([sys.executable, "-m", "pytest", test_dir, "-q", "--tb=no"],
                           capture_output=True, text=True)
        line = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "?"
        checks.append(("Tests", r.returncode == 0, line))
    else:
        checks.append(("Tests", False, "no tests/ dir"))

    print(f"{'Check':<12} {'Status':<8} Detail")
    print("-" * 60)
    all_ok = True
    for name, ok, detail in checks:
        status = "OK" if ok else "FAIL"
        if not ok:
            all_ok = False
        print(f"{name:<12} {status:<8} {detail}")
    print()
    if all_ok:
        print("System ready.")
    else:
        print("Some checks failed. Run 'loop_engine self-install' to fix.")
        sys.exit(1)


def cmd_feishu_start(args):
    from feishu_server.server import start
    data_dir = DATA_DIR
    config_path = os.path.join(data_dir, "feishu.json")
    if not os.path.exists(config_path):
        print("Feishu not configured. Run 'loop_engine feishu config' first.")
        sys.exit(1)
    print("Starting Feishu bot (long connection)...")
    start()


def cmd_feishu_stop(args):
    import signal
    import subprocess
    r = subprocess.run(["pgrep", "-f", "loop_engine.*feishu start"],
                       capture_output=True, text=True)
    pids = [p for p in r.stdout.split() if p.strip()]
    if not pids:
        print("Feishu bot is not running.")
        return
    for pid in pids:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass
    print(f"Feishu bot stopped ({len(pids)} process(es)).")


def cmd_feishu_status(args):
    import subprocess
    r = subprocess.run(["pgrep", "-f", "loop_engine.*feishu start"],
                       capture_output=True, text=True)
    pids = [p for p in r.stdout.split() if p.strip()]
    if pids:
        print(f"Feishu bot is running (pid {pids[0]}).")
    else:
        print("Feishu bot is not running.")


def cmd_feishu_config(args):
    import json
    data_dir = DATA_DIR
    config_path = os.path.join(data_dir, "feishu.json")
    if args.show:
        if os.path.exists(config_path):
            with open(config_path) as f:
                print(f.read())
        else:
            print("Not configured.")
        return
    if args.set:
        parts = args.set.split("=", 1)
        if len(parts) != 2:
            print("Usage: --set key=value")
            sys.exit(1)
        config = {}
        if os.path.exists(config_path):
            with open(config_path) as f:
                config = json.load(f)
        if parts[0] == "allowed_users":
            config[parts[0]] = [u.strip() for u in parts[1].split(",")
                                if u.strip()]
        else:
            config[parts[0]] = parts[1]
        with open(config_path, "w") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        os.chmod(config_path, 0o600)
        print(f"Set {parts[0]} = {parts[1]}")
        return
    print("Enter Feishu configuration (press Enter to skip):")
    config = {}
    if os.path.exists(config_path):
        with open(config_path) as f:
            config = json.load(f)
    for key in ["app_id", "app_secret"]:
        val = input(f"  {key}: ").strip()
        if val:
            config[key] = val
    val = input("  allowed_users (full-access open_ids, comma-separated): ").strip()
    if val:
        config["allowed_users"] = [u.strip() for u in val.split(",")
                                   if u.strip()]
    if config:
        os.makedirs(data_dir, exist_ok=True)
        with open(config_path, "w") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        os.chmod(config_path, 0o600)
        print(f"Saved to {config_path}")
    else:
        print("No values entered, config not saved.")


def _aibot_config_path():
    return os.path.join(DATA_DIR, "aibot.json")


def _aibot_port():
    try:
        with open(_aibot_config_path()) as f:
            return int(json.load(f).get("port", 5099))
    except (OSError, ValueError, TypeError):
        return 5099


def _write_aibot_config(config):
    os.makedirs(DATA_DIR, exist_ok=True)
    path = _aibot_config_path()
    with open(path, "w") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    os.chmod(path, 0o600)


def cmd_aibot_config(args):
    config_path = _aibot_config_path()
    if args.show:
        if os.path.exists(config_path):
            with open(config_path) as f:
                print(f.read())
        else:
            print("Not configured.")
        return
    if args.set:
        parts = args.set.split("=", 1)
        if len(parts) != 2:
            print("Usage: --set key=value")
            sys.exit(1)
        config = {}
        if os.path.exists(config_path):
            with open(config_path) as f:
                config = json.load(f)
        if parts[0] == "allowed_users":
            config[parts[0]] = [u.strip() for u in parts[1].split(",")
                                if u.strip()]
        else:
            config[parts[0]] = parts[1]
        _write_aibot_config(config)
        print(f"Set {parts[0]} = {parts[1]}")
        return
    print("Enter aibot configuration (press Enter to skip):")
    config = {}
    if os.path.exists(config_path):
        with open(config_path) as f:
            config = json.load(f)
    for key in ["bot_id", "secret", "port"]:
        val = input(f"  {key}: ").strip()
        if val:
            config[key] = val
    val = input("  allowed_users (full-access userids, comma-separated): ").strip()
    if val:
        config["allowed_users"] = [u.strip() for u in val.split(",")
                                   if u.strip()]
    config.setdefault("port", "5099")
    config.setdefault("receipt_enabled", True)
    _write_aibot_config(config)
    print(f"Saved to {config_path}")


def cmd_aibot_start(args):
    config_path = _aibot_config_path()
    if not os.path.exists(config_path):
        print("aibot not configured. Run 'loop_engine aibot config' first.")
        sys.exit(1)
    with open(config_path) as f:
        config = json.load(f)
    if not config.get("bot_id") or not config.get("secret"):
        print("aibot.json missing bot_id/secret. "
              "Run 'loop_engine aibot config' first.")
        sys.exit(1)
    print(f"Starting aibot long connection (control port {_aibot_port()})...")
    from aibot_server.server import start
    start()


def _aibot_health(timeout=2):
    import http.client
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", _aibot_port(),
                                          timeout=timeout)
        conn.request("GET", "/health")
        resp = conn.getresponse()
        data = json.loads(resp.read() or b"{}")
        return data if resp.status == 200 else None
    except (OSError, ValueError):
        return None
    finally:
        if conn is not None:
            conn.close()


def cmd_aibot_stop(args):
    import http.client
    port = _aibot_port()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        conn.request("POST", "/shutdown", body=b"{}",
                     headers={"Content-Type": "application/json"})
        conn.getresponse().read()
        conn.close()
    except OSError:
        print("aibot is not running.")
        return
    for _ in range(10):
        time.sleep(0.5)
        if not _aibot_health(timeout=1):
            print("aibot stopped.")
            return
    print("aibot stop requested, but it is still responding.")


def cmd_aibot_status(args):
    data = _aibot_health()
    if data:
        print(f"aibot is running (bot_id={data.get('bot_id', '?')}, "
              f"connected={data.get('connected')})")
    else:
        print("aibot is not running.")


def cmd_scope_audit(args):
    scope_audit.cmd_scope_audit(args)


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", "-r", default=".", help="Root directory")

    parser = argparse.ArgumentParser(
        prog="loop_engine",
        description="Loop Engine Python Orchestrator")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("next", parents=[common], help="Get next directives")
    p.add_argument("--module", default=None,
                   help="Pin to one module key (change_id/module_name)")
    p.set_defaults(func=cmd_next)

    p = sub.add_parser("commit", parents=[common], help="Commit result and advance")
    p.set_defaults(func=cmd_commit)

    p = sub.add_parser("gate", parents=[common],
                       help="(internal) Re-run only the final gate of a "
                            "gate-blocked module")
    p.add_argument("module", help="Module key (change_id/module_name)")
    p.set_defaults(func=cmd_gate)

    p = sub.add_parser("status", parents=[common], help="Print state summary")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("init", parents=[common], help="Initialize .loop/ and state.json")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("reset", parents=[common], help="Reset a module to DRAFT")
    p.add_argument("module", help="Module key (change_id/module_name)")
    p.set_defaults(func=cmd_reset)

    p = sub.add_parser("set-status", parents=[common],
                       help="Set module status (e.g. DRAFT to READY)")
    p.add_argument("module", help="Module key (change_id/module_name)")
    p.add_argument("status", choices=ALL_STATUSES,
                   help=f"One of: {', '.join(ALL_STATUSES)}")
    p.set_defaults(func=cmd_set_status)

    p = sub.add_parser("set-project-root", parents=[common],
                       help="Bind module to one or more project worktrees")
    p.add_argument("module", help="Module key (change_id/module_name)")
    p.add_argument("paths", nargs="+",
                   help="Absolute path(s) of the project working copies")
    p.set_defaults(func=cmd_set_project_root)

    p = sub.add_parser("add-blocker", parents=[common])
    p.add_argument("module")
    p.add_argument("description")
    p.set_defaults(func=cmd_add_blocker)

    p = sub.add_parser("resolve-draft", parents=[common])
    p.add_argument("id", type=int)
    p.add_argument("decision", choices=["accept", "reject"])
    p.set_defaults(func=cmd_resolve_draft)

    p = sub.add_parser("decisions", parents=[common],
                       help="Show structured decision log and stats")
    p.add_argument("--json", action="store_true", help="Print JSON")
    p.add_argument("--limit", type=int, default=20,
                   help="Show last N decisions (0 = all)")
    p.set_defaults(func=cmd_decisions)

    p = sub.add_parser("decision-add", parents=[common],
                       help="Append structured decision(s) to decisions.jsonl")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--json", dest="json_text",
                        help="Decision JSON object or array")
    source.add_argument("--file", help="Path to JSON file")
    source.add_argument("--stdin", action="store_true",
                        help="Read JSON from stdin")
    p.add_argument("--via", default=None,
                   help="Decision channel (e.g. cli, wecom)")
    p.set_defaults(func=cmd_decision_add)

    p = sub.add_parser("setup", parents=[common],
                       help="Create requirement: worktrees, init, register")
    p.add_argument("--requirement-name", required=True,
                   help="Requirement name for registry")
    p.add_argument("--change", required=True,
                   help="Change ID for feature branch")
    p.add_argument("--projects", required=True,
                   help="Comma-separated name=path pairs")
    p.add_argument("--context", default=None,
                   help="Path to environment context JSON (databases/nacos, written to .loop/context.json)")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("requirement-add", parents=[common],
                       help="Register an existing requirement")
    p.add_argument("name", help="Requirement business name (e.g. cross-dock-v2, NOT the repo name)")
    p.add_argument("root_path", help="Requirement root directory")
    p.add_argument("--description", "-d", default=None,
                   help="Natural-language description of the requirement (for semantic matching)")
    p.add_argument("--prd", default=None,
                   help="Path to PRD markdown document — enables full setup (worktrees + spec init)")
    p.add_argument("--change", default=None,
                   help="Change ID for feature branch (required with --prd)")
    p.add_argument("--projects", default=None,
                   help="Comma-separated name=path pairs (required with --prd)")
    p.add_argument("--modules", default=None,
                   help="Comma-separated module names matching PRD ## headings (default: all sections)")
    p.add_argument("--context", default=None,
                   help="Path to environment context JSON (databases/nacos, written to .loop/context.json)")
    p.set_defaults(func=cmd_requirement_add)

    p = sub.add_parser("requirement-add-project", parents=[common],
                       help="Add a project (worktree) to an existing requirement")
    p.add_argument("requirement", help="Requirement name")
    p.add_argument("--name", required=True,
                   help="Project directory name (worktree name)")
    p.add_argument("--source", required=True,
                   help="Source git repo path")
    p.add_argument("--branch", default=None,
                   help="Branch name (default: first project's branch, "
                        "else feature/<name>)")
    p.set_defaults(func=cmd_requirement_add_project)

    p = sub.add_parser("requirement-rename", parents=[common],
                       help="Rename a registered requirement")
    p.add_argument("old_name", help="Current requirement name")
    p.add_argument("new_name", help="New requirement business name (NOT the repo name)")
    p.set_defaults(func=cmd_requirement_rename)

    p = sub.add_parser("requirement-list", parents=[common],
                       help="List all registered requirements")
    p.set_defaults(func=cmd_requirement_list)

    p = sub.add_parser("requirement-remove", parents=[common],
                       help="Unregister a requirement")
    p.add_argument("name", help="Requirement name to remove")
    p.set_defaults(func=cmd_requirement_remove)

    p = sub.add_parser("close",
                       help="Close a finished requirement: sync domain main specs, "
                            "archive openspec changes, mark CLOSED in the registry")
    p.add_argument("name", help="Requirement name in the registry")
    p.add_argument("--merge-existing", action="store_true",
                   help="Merge deltas into existing main specs "
                        "(ADDED append / MODIFIED replace / REMOVED delete) "
                        "instead of aborting")
    p.set_defaults(func=cmd_close)

    p = sub.add_parser("prune-worktrees",
                       help="Remove clean, merged worktrees of a CLOSED "
                            "requirement (local branches kept)")
    p.add_argument("name", help="Requirement name in the registry")
    p.set_defaults(func=cmd_prune_worktrees)

    p = sub.add_parser("context", parents=[common],
                       help="Manage .loop/context.json (databases, nacos, gateways)")
    csub = p.add_subparsers(dest="context_command", required=True)
    pc_set = csub.add_parser("set", help="Write context from a JSON file")
    pc_set.add_argument("--file", required=True,
                        help="Path to environment context JSON file")
    pc_set.set_defaults(func=cmd_context_set)
    pc_show = csub.add_parser("show", help="Show current context")
    pc_show.set_defaults(func=cmd_context_show)

    p = sub.add_parser("poll", parents=[common],
                       help="Run one poll cycle (detect pending + dispatch approved)")
    p.set_defaults(func=cmd_poll)

    p = sub.add_parser("pending", parents=[common],
                       help="View pending work list")
    p.set_defaults(func=cmd_pending)

    p = sub.add_parser("approve", parents=[common],
                       help="Approve a pending requirement for auto-execution")
    p.add_argument("requirement", nargs="?", help="Requirement name")
    p.add_argument("--all", action="store_true",
                   help="Approve all auto-executable pending items")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("run", parents=[common],
                       help="(internal) Execute a requirement to completion")
    p.add_argument("requirement", help="Requirement name")
    p.add_argument("--module", default=None,
                   help="Pin to one module key (change_id/module_name)")
    p.add_argument("--skip-precheck", action="store_true",
                   help="Skip deterministic spec consistency precheck before "
                        "SCORE")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("score", parents=[common],
                       help="Run ONLY the SCORE step (no approval, no MAKER)")
    p.add_argument("requirement", help="Requirement name")
    p.add_argument("--module", default=None,
                   help="Module key or bare name; omitted = the single "
                        "scorable module")
    p.add_argument("--force", action="store_true",
                   help="Re-score even when the spec bytes are unchanged")
    p.add_argument("--skip-precheck", action="store_true",
                   help="Skip deterministic spec consistency precheck before "
                        "SCORE")
    p.set_defaults(func=cmd_score)

    p = sub.add_parser("regate", parents=[common],
                       help="Re-run ONLY the final gate of a module the gate "
                            "blocked (no agent steps); green -> SYNCED")
    p.add_argument("requirement", help="Requirement name")
    p.add_argument("--module", default=None,
                   help="Module key or bare name; omitted = the single "
                        "gate-blocked module")
    p.set_defaults(func=cmd_regate)

    p = sub.add_parser("module-remove", parents=[common],
                       help="Remove a module: archive spec to .loop/backup/, "
                            "drop state entry")
    p.add_argument("requirement", help="Requirement name")
    p.add_argument("module", help="Module key or bare name")
    p.set_defaults(func=cmd_module_remove)

    p = sub.add_parser("manual-hold", parents=[common],
                       help="(internal) Hold the requirement lock (spawned by manual-begin)")
    p.set_defaults(func=cmd_manual_hold)

    p = sub.add_parser("manual-begin", parents=[common],
                       help="(internal) Acquire lock for a manual (G-driven) loop")
    p.add_argument("root", help="Requirement root dir")
    p.set_defaults(func=cmd_manual_begin)

    p = sub.add_parser("manual-end", parents=[common],
                       help="(internal) Release a manual-session lock")
    p.add_argument("root", help="Requirement root dir")
    p.set_defaults(func=cmd_manual_end)

    p = sub.add_parser("scope-audit", parents=[common],
                       help="Compare declared file changes against actual git status")
    p.set_defaults(func=cmd_scope_audit)

    p = sub.add_parser("session-clean", parents=[common],
                       help="Delete old qodercli session files (~/.qoder/projects)")
    p.add_argument("--older-than", type=int, default=30,
                   help="Delete sessions older than N days (default: 30)")
    p.add_argument("--dry-run", action="store_true",
                   help="Report without deleting")
    p.set_defaults(func=cmd_session_clean)

    p = sub.add_parser("schedule", parents=[common],
                       help="Scheduler config (max concurrency)")
    ssub = p.add_subparsers(dest="schedule_command", required=True)
    p_status = ssub.add_parser("status", help="Show schedule config")
    p_status.set_defaults(func=cmd_schedule_status)
    p_maxc = ssub.add_parser("max-concurrency", help="Set max parallel runs")
    p_maxc.add_argument("n", type=int)
    p_maxc.set_defaults(func=cmd_schedule_max_concurrency)

    p = sub.add_parser("feishu", help="Feishu integration (long-connection bot)")
    fsub = p.add_subparsers(dest="feishu_command", required=True)

    fs = fsub.add_parser("start", help="Start bot (WebSocket long connection)")
    fs.set_defaults(func=cmd_feishu_start)

    fs = fsub.add_parser("stop", help="Stop bot")
    fs.set_defaults(func=cmd_feishu_stop)

    fs = fsub.add_parser("status", help="Check bot status")
    fs.set_defaults(func=cmd_feishu_status)

    fs = fsub.add_parser("config", help="Configure Feishu settings")
    fs.add_argument("--show", action="store_true", help="Show current config")
    fs.add_argument("--set", help="Set a config value (key=value)")
    fs.set_defaults(func=cmd_feishu_config)

    p = sub.add_parser("aibot", help="WeCom 智能机器人 integration (long connection)")
    asub = p.add_subparsers(dest="aibot_command", required=True)

    a = asub.add_parser("start", help="Start bot (WebSocket long connection)")
    a.set_defaults(func=cmd_aibot_start)

    a = asub.add_parser("stop", help="Stop bot")
    a.set_defaults(func=cmd_aibot_stop)

    a = asub.add_parser("status", help="Check bot status")
    a.set_defaults(func=cmd_aibot_status)

    a = asub.add_parser("config", help="Configure aibot settings")
    a.add_argument("--show", action="store_true", help="Show current config")
    a.add_argument("--set", help="Set a config value (key=value)")
    a.set_defaults(func=cmd_aibot_config)

    p = sub.add_parser("self-install", help="Install skill and verify setup")
    p.add_argument("--rebuild-venv", action="store_true",
                   help="重建 ~/.local/share/loop_engine/venv（uv 托管解释器）"
                        "并把 shim 指向它")
    p.set_defaults(func=cmd_self_install)

    p = sub.add_parser("self-check", help="Verify system integrity")
    p.set_defaults(func=cmd_self_check)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
