"""Phase 0: create worktrees, init requirement, register in registry."""

import json
import os
import shutil
import subprocess

from constants import STATE_FILE
from state import StateManager
from spec_utils import parse_prd_sections, write_prd_summary
import registry
import report


def init_from_prd(name, root, change_id, projects, prd_path, modules=None, context=None):
    """Full PRD-driven setup: parse PRD → worktrees → init → write summary → register."""
    root = os.path.abspath(root)
    os.makedirs(root, exist_ok=True, mode=0o755)
    sections = parse_prd_sections(prd_path)
    if modules:
        section_map = dict(sections)
        sections = [(m, section_map.get(m, "")) for m in modules if m in section_map]

    for proj_name, proj_source in projects:
        target = os.path.join(root, proj_name)
        if os.path.exists(target):
            continue
        success, msg = create_worktree(proj_source, target, change_id)
        if not success:
            return {"error": f"Worktree failed for {proj_name}: {msg}"}

    init_requirement(root, context)
    sm = StateManager(root)
    state = sm.load()

    created = []
    # Bug β: PRD-registered modules bind to every worktree up front (M1
    # semantics: one agent session spans N repos). Narrow via set-project-root.
    default_roots = [os.path.join(root, name) for name, _ in projects] or ["."]
    for heading, content in sections:
        module_name = heading.lower().replace(" ", "-").replace("/", "-")
        spec_dir = os.path.join(root, "openspec", "changes", change_id, "specs", module_name)
        os.makedirs(spec_dir, exist_ok=True, mode=0o755)
        key = StateManager.module_key(change_id, module_name)
        if key not in state["modules"]:
            StateManager.add_module(state, key, change_id, module_name,
                                    project_roots=default_roots)
        created.append(module_name)

    write_prd_summary(root, change_id, name, sections, prd_path,
                      projects=[{"name": n, "source": s, "branch": f"feature/{change_id}"}
                                for n, s in projects])
    sm.save(state)
    projects_data = [{"name": n, "source": s, "branch": f"feature/{change_id}"}
                     for n, s in projects]
    entry = registry.add_requirement(name, root, projects=projects_data,
                                     description=f"PRD: {prd_path}")
    report.write(state, root)
    return {
        "entry": entry,
        "root": root,
        "change_id": change_id,
        "modules": created,
        "prd": prd_path,
    }


def _sync_local_qoder(source, target):
    """Carry the source repo's git-ignored .qoder/ into the new worktree.

    `git worktree add` materializes only tracked files, so machine-local
    config the engine reads from .qoder/AGENTS.md (test command, Nacos
    flags) would be missing in every fresh worktree. Never overwrites an
    existing target .qoder — local edits win; missing source .qoder is fine.
    """
    src = os.path.join(source, ".qoder")
    dst = os.path.join(target, ".qoder")
    if not os.path.isdir(src) or os.path.exists(dst):
        return False
    shutil.copytree(src, dst)
    return True


# Hung-call backstop for the only network call in registration; a healthy
# fetch of one branch takes seconds.
FETCH_TIMEOUT_SECONDS = 120


def _publish_branch(target, branch):
    """Push the new branch and point its upstream at origin/<branch>.

    `worktree add -b … origin/master` leaves the branch tracking origin/master
    (git's branch.autoSetupMerge), which aims `git pull` and git's own push hint
    at master. So even a failed push must remove that wrong upstream.
    """
    try:
        pushed = subprocess.run(
            ["git", "push", "-u", "origin", branch], cwd=target,
            capture_output=True, text=True,
            timeout=FETCH_TIMEOUT_SECONDS).returncode == 0
    except subprocess.TimeoutExpired:
        pushed = False
    if pushed:
        return f"；已推送并跟踪 origin/{branch}"
    # A re-added project reuses a branch name that already exists remotely:
    # adopt it as upstream rather than forcing over someone else's commits.
    try:
        subprocess.run(["git", "fetch", "origin", branch], cwd=target,
                       capture_output=True, text=True,
                       timeout=FETCH_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    if subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"origin/{branch}"],
            cwd=target, capture_output=True, text=True).returncode == 0:
        subprocess.run(["git", "branch", "--set-upstream-to",
                        f"origin/{branch}", branch], cwd=target,
                       capture_output=True, text=True)
        return (f"（警告: 推送失败，远程已有 origin/{branch}，已改为跟踪它；"
                f"本地基线仍是 origin/master，合并前先核对差异）")
    subprocess.run(["git", "branch", "--unset-upstream", branch], cwd=target,
                   capture_output=True, text=True)
    return ("（警告: 分支推送失败，已解除 upstream 以免误推 master；"
            f"请手动 git push -u origin {branch}）")


def create_worktree(source, target, change_id, full_branch=None):
    """Create a git worktree with a feature branch. Returns (success, msg).

    Baseline is origin/master, deliberately not the source repo's checked-out
    HEAD: HEAD silently inherits whatever branch happens to be checked out
    (a test line, a stale local master), and every code artifact built in the
    worktree then rides on that wrong baseline.
    """
    if not os.path.exists(os.path.join(source, ".git")):
        return False, "Not a git repository"
    branch = full_branch or f"feature/{change_id}"
    # Best-effort refresh so the baseline is current master, not the repo's
    # last-fetch state; offline keeps the existing ref and reports the risk.
    try:
        fetch_ok = subprocess.run(
            ["git", "fetch", "origin", "master"], cwd=source,
            capture_output=True, text=True,
            timeout=FETCH_TIMEOUT_SECONDS).returncode == 0
    except subprocess.TimeoutExpired:
        fetch_ok = False
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "origin/master"],
        cwd=source, capture_output=True, text=True)
    if probe.returncode != 0:
        return False, ("origin/master not found in source repo — "
                       "fetch it first (git fetch origin master)")
    try:
        subprocess.run(["git", "worktree", "add", "-b", branch, target,
                        "origin/master"],
                       cwd=source, capture_output=True, text=True, check=True)
        synced = _sync_local_qoder(source, target)
        published = _publish_branch(target, branch)
        warn = "" if fetch_ok else " (警告: fetch 失败，基线可能不是最新)"
        note = "；已同步源仓库 .qoder 本地配置" if synced else ""
        return True, (f"Worktree created at {target} on branch {branch}"
                      f"{warn}{published}{note}")
    except subprocess.CalledProcessError as e:
        return False, e.stderr


def add_project_to_requirement(name, project_name, source, branch=None):
    """Add a project to an existing requirement: worktree → registry append."""
    entry = registry.find_requirement(name)
    if not entry:
        return {"error": f"Requirement not found: {name}"}
    root = entry["root"]
    projects = entry.get("projects", [])
    if any(p.get("name") == project_name for p in projects):
        return {"error": f"Project already registered: {project_name}"}
    target = os.path.join(root, project_name)
    if os.path.exists(target):
        return {"error": f"Directory already exists: {target}"}
    if not branch:
        # 同一需求内分支可不同；缺省沿用第一个项目的分支
        branch = next((p.get("branch") for p in projects if p.get("branch")),
                      f"feature/{project_name}")
    success, msg = create_worktree(source, target, project_name, full_branch=branch)
    if not success:
        return {"error": f"Worktree failed for {project_name}: {msg}"}
    try:
        project = registry.add_project(name, project_name, source, branch=branch)
    except ValueError as e:
        return {"error": str(e)}
    return {"entry": registry.find_requirement(name), "project": project_name,
            "worktree": target, "branch": branch}


def init_requirement(root, context=None):
    """Initialize .loop/state.json and openspec/ directory."""
    os.makedirs(os.path.join(root, "openspec", "changes"), exist_ok=True)
    sm = StateManager(root)
    state = sm.init_state()
    result = {
        "state_path": sm.state_path,
        "openspec_dir": os.path.join(root, "openspec"),
        "context_path": None,
    }
    if context:
        context_path = sm.context_path
        with open(context_path, "w") as f:
            json.dump(context, f, indent=2, ensure_ascii=False)
        result["context_path"] = context_path
    return result


def setup_requirement(name, root, change_id, projects, context=None):
    """Full setup: worktrees → init → register. Returns result dict."""
    root = os.path.abspath(root)
    os.makedirs(root, exist_ok=True)
    for proj_name, proj_source in projects:
        target = os.path.join(root, proj_name)
        if os.path.exists(target):
            continue
        success, msg = create_worktree(proj_source, target, change_id)
        if not success:
            return {"error": f"Worktree failed for {proj_name}: {msg}"}
    init_requirement(root, context)
    projects_data = [{"name": n, "source": s, "branch": f"feature/{change_id}"}
                     for n, s in projects]
    try:
        entry = registry.add_requirement(name, root, projects=projects_data)
        return {"entry": entry, "root": root, "change_id": change_id}
    except ValueError as e:
        return {"error": str(e)}