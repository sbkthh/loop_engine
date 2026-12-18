#!/usr/bin/env python3
"""Offline baseline metrics for spec convergence and human decisions.

Reads one requirement root (state.json, backup files, synced snapshots,
decisions.jsonl) and prints per-module convergence metrics. Read-only; never
touches runtime state.

    python3 scripts/spec_metrics.py --root <req_root>
    python3 scripts/spec_metrics.py --root <req_root> --module rf-standard-receipt
    python3 scripts/spec_metrics.py --root <req_root> --json
"""

import argparse
import datetime
import hashlib
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import decisions  # noqa: E402


def _iso(ts):
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts).isoformat(timespec="seconds")


def _md5(path):
    try:
        with open(path, "rb") as f:
            return hashlib.md5(f.read()).hexdigest()
    except OSError:
        return None


def _unique_versions(paths):
    return {h for h in (_md5(p) for _, p in paths) if h}


def _files_with_ts(directory, module_name):
    if not os.path.isdir(directory):
        return []
    prefix = f"spec-{module_name}-"
    out = []
    for name in os.listdir(directory):
        if not (name.startswith(prefix) and name.endswith(".md")):
            continue
        ts_part = name[len(prefix):-3]
        if ts_part.isdigit():
            out.append((int(ts_part), os.path.join(directory, name)))
    out.sort(key=lambda item: (item[0], item[1]))
    return out


def _parse_audit_date(text):
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(str(text), fmt).timestamp()
        except (TypeError, ValueError):
            continue
    return None


def _parse_iso(text):
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(str(text)).timestamp()
    except ValueError:
        return None


def _first_sync(key, module_name, module, audit, synced_snaps):
    candidates = []
    for entry in audit or []:
        if entry.get("module") not in (key, module_name):
            continue
        if "->SYNCED" not in str(entry.get("change", "")):
            continue
        ts = _parse_audit_date(entry.get("date"))
        if ts is not None:
            candidates.append((ts, "audit_trail"))
    for ts, _ in synced_snaps:
        candidates.append((ts, "synced_snapshot"))
    ts = _parse_iso(module.get("last_synced"))
    if ts is not None:
        candidates.append((ts, "last_synced"))
    if not candidates:
        return None, None
    return min(candidates, key=lambda item: item[0])


def _start_ts(root, backups, audit):
    candidates = []
    prd = os.path.join(root, ".loop", "prd_summary.json")
    if os.path.isfile(prd):
        try:
            candidates.append(os.path.getmtime(prd))
        except OSError:
            pass
    if backups:
        candidates.append(backups[0][0])
    for entry in audit or []:
        ts = _parse_audit_date(entry.get("date"))
        if ts is not None:
            candidates.append(ts)
    return min(candidates) if candidates else None


def _module_metrics(root, key, module, audit, all_decisions):
    module_name = module.get("module_name") or key.rsplit("/", 1)[-1]
    backup_dir = os.path.join(root, ".loop", "backup")
    synced_dir = os.path.join(root, ".loop", "synced-specs")
    backups = _files_with_ts(backup_dir, module_name)
    snaps = _files_with_ts(synced_dir, module_name)
    first_ts, first_source = _first_sync(
        key, module_name, module, audit, snaps)
    pre = [(ts, p) for ts, p in backups
           if first_ts is None or ts <= first_ts]
    post = [(ts, p) for ts, p in backups
            if first_ts is not None and ts > first_ts]
    start_ts = _start_ts(root, backups, audit)
    days = None
    if first_ts is not None and start_ts is not None:
        days = round((first_ts - start_ts) / 86400.0, 2)
    mod_decisions = [
        rec for rec in all_decisions
        if rec.get("module") in (key, module_name)
    ]
    return {
        "module": key,
        "module_name": module_name,
        "status": module.get("status"),
        "first_synced_at": _iso(first_ts),
        "first_synced_source": first_source,
        "start_at": _iso(start_ts),
        "days_to_first_sync": days,
        "pre_sync_backup_files": len(pre),
        "pre_sync_unique_versions": len(_unique_versions(pre)),
        "post_sync_backup_files": len(post),
        "post_sync_unique_versions": len(_unique_versions(post)),
        "synced_snapshots": len(snaps),
        "decisions": decisions.summarize(mod_decisions),
    }


def collect(root, module=None):
    root = os.path.abspath(root)
    state_path = os.path.join(root, ".loop", "state.json")
    if not os.path.isfile(state_path):
        raise SystemExit(f"state.json not found: {state_path}")
    with open(state_path, encoding="utf-8") as f:
        state = json.load(f)
    audit = state.get("audit_trail") or []
    all_decisions = decisions.load(root)
    modules = {}
    for key, mod in (state.get("modules") or {}).items():
        name = mod.get("module_name") or key.rsplit("/", 1)[-1]
        if module and module not in (key, name):
            continue
        modules[key] = _module_metrics(
            root, key, mod, audit, all_decisions)
    return {
        "root": root,
        "modules": modules,
        "decisions": decisions.summarize(all_decisions),
    }


def format_report(data):
    lines = [f"Root: {data['root']}",
             f"Decisions: {data['decisions']['total']}"]
    for key, mod in data["modules"].items():
        lines.append("")
        lines.append(f"{key}  status={mod.get('status')}")
        lines.append(
            f"  first_sync={mod.get('first_synced_at')} "
            f"({mod.get('first_synced_source')}) "
            f"days={mod.get('days_to_first_sync')}")
        lines.append(
            f"  pre_sync: {mod['pre_sync_backup_files']} files / "
            f"{mod['pre_sync_unique_versions']} unique; "
            f"post_sync: {mod['post_sync_backup_files']} files / "
            f"{mod['post_sync_unique_versions']} unique; "
            f"synced_snapshots: {mod['synced_snapshots']}")
        dec = mod["decisions"]
        lines.append(
            f"  decisions: {dec['total']} "
            f"(blocking={dec['blocking']}) "
            f"source={dec['by_source']}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Offline spec convergence and decision metrics")
    parser.add_argument("--root", "-r", default=".",
                        help="Requirement root directory")
    parser.add_argument("--module", default=None,
                        help="Filter to one module key or module_name")
    parser.add_argument("--json", action="store_true",
                        help="Print JSON")
    args = parser.parse_args(argv)
    data = collect(args.root, args.module)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(format_report(data))
    return data


if __name__ == "__main__":
    main()
