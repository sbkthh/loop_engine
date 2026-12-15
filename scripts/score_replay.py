#!/usr/bin/env python3
"""Offline SCORE replay on the frozen spec regression set.

Stages each fixture in a throwaway root, builds the real SCORE directive,
runs the configured agent CLI with a fresh session, then validates the
result against the spec. Production state.json and pending/registry files
are never touched.

    python3 scripts/score_replay.py --dry-run
    python3 scripts/score_replay.py --case f5ce702f --runs 3
    python3 scripts/score_replay.py --summary
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from constants import SCORE  # noqa: E402
import agent_cli  # noqa: E402
import directives  # noqa: E402
import parser  # noqa: E402
import scheduler  # noqa: E402
import spec_facts  # noqa: E402
from spec_utils import compute_spec_hash  # noqa: E402

DEFAULT_CASES = os.path.join(
    REPO_ROOT, "tests", "fixtures", "score", "cases.json")


def load_cases(path=None):
    with open(path or DEFAULT_CASES, encoding="utf-8") as f:
        return json.load(f).get("cases", [])


def select_cases(cases, ids):
    if not ids:
        return cases
    wanted = set(ids)
    out = [c for c in cases if c.get("id") in wanted]
    missing = wanted - {c.get("id") for c in out}
    if missing:
        raise SystemExit(f"unknown case id(s): {', '.join(sorted(missing))}")
    return out


def _stage(case, root):
    src = os.path.join(os.path.dirname(DEFAULT_CASES), case["file"])
    dst = os.path.join(
        root, "openspec", "changes", case["change_id"],
        "specs", case["module_name"], "spec.md")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    os.makedirs(os.path.join(root, ".loop"), exist_ok=True)
    return dst


def stage_and_build(case, root):
    spec_path = _stage(case, root)
    spec_hash = compute_spec_hash(spec_path)
    module = {
        "change_id": case["change_id"],
        "module_name": case["module_name"],
        "project_root": ".",
        "spec_hash": spec_hash,
        "maker_attempt": 0,
        "hard_errors": [],
        "review_issues": [],
        "files_created": [],
        "files_modified": [],
    }
    key = f"{case['change_id']}/{case['module_name']}"
    payload = directives.build(SCORE, key, module, root)
    return payload, spec_path, spec_hash


def dry_run(case):
    with tempfile.TemporaryDirectory() as root:
        payload, spec_path, spec_hash = stage_and_build(case, root)
        facts = spec_facts.extract(spec_path)
        return {
            "id": case["id"],
            "file": case["file"],
            "md5": spec_hash,
            "md5_matches_manifest": spec_hash == case.get("md5"),
            "line_count": facts["line_count"],
            "requirements": len(facts["requirements"]),
            "scenarios": len(facts["scenarios"]),
            "ambiguity_markers": facts["ambiguity_markers"],
            "has_spec_facts": "spec_facts" in payload["directives"]["context"],
        }


def run_once(case, timeout=600):
    with tempfile.TemporaryDirectory() as root:
        payload, spec_path, spec_hash = stage_and_build(case, root)
        sid = str(uuid.uuid4())
        (sys_prompt, user_text), secrets = agent_cli.redact_secrets(
            scheduler.LOOP_AGENT_PROMPT, json.dumps(payload))
        cmd = agent_cli.build_cmd(root, sid, sys_prompt, user_text, SCORE)
        result_path = os.path.join(root, ".loop", "result.md")
        start = time.monotonic()
        try:
            q = subprocess.run(
                cmd, cwd=root, env={**os.environ, **secrets},
                capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"id": case["id"], "error": f"timeout after {timeout}s",
                    "elapsed": round(time.monotonic() - start, 2)}
        elapsed = round(time.monotonic() - start, 2)
        if q.returncode != 0:
            return {
                "id": case["id"],
                "error": f"agent CLI exited {q.returncode}",
                "elapsed": elapsed,
                "stderr_tail": (q.stderr or "")[-400:],
            }
        text = ""
        if os.path.exists(result_path):
            with open(result_path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        try:
            parsed = parser.parse_score(text)
        except ValueError as e:
            return {"id": case["id"], "error": str(e), "elapsed": elapsed}
        if not parsed:
            return {"id": case["id"], "error": "no parseable result.md",
                    "elapsed": elapsed}
        checked = spec_facts.validate_findings(spec_path, parsed)
        if checked.get("structured") and checked["dropped"]:
            return {
                "id": case["id"],
                "error": "unverifiable SCORE evidence: " + "；".join(
                    f"{d.get('kind')}: {d.get('detail')}"
                    for d in checked["dropped"][:3]),
                "elapsed": elapsed,
                "dropped": len(checked["dropped"]),
            }
        return {
            "id": case["id"],
            "md5": spec_hash,
            "elapsed": elapsed,
            "structured": checked.get("structured", False),
            "score": checked["score"],
            "cross": checked["cross_consistency"],
            "cross_consistency_detail": checked["cross_consistency_detail"],
            "verdicts": checked.get("verdicts"),
            "hard_floor": checked.get("hard_floor"),
            "gap_count": len(checked["gap_items"]),
            "contradiction_count": len(checked["cross_contradictions"]),
            "dropped": len(checked["dropped"]),
            "dimensions": checked["dimensions"],
        }


def replay(case, runs=3, timeout=600):
    return {
        "id": case["id"],
        "label": case.get("label", ""),
        "runs": [run_once(case, timeout=timeout) for _ in range(runs)],
    }


def summarize(replays):
    """Aggregate replay results into the baseline metrics we track."""
    scores = []
    elapsed = []
    errors = 0
    dropped = 0
    structured = 0
    pass_runs = 0
    flip_cases = []
    varying_cases = []
    for case in replays:
        case_scores = []
        case_pass = []
        for run in case.get("runs", []):
            if "error" in run:
                errors += 1
                continue
            scores.append(run["score"])
            elapsed.append(run["elapsed"])
            dropped += run.get("dropped", 0)
            if run.get("structured"):
                structured += 1
            passed = run["score"] >= 90 and run.get("cross") != "FAIL"
            pass_runs += int(passed)
            case_scores.append(run["score"])
            case_pass.append(passed)
        if len(set(case_pass)) > 1:
            flip_cases.append(case["id"])
        if len(set(case_scores)) > 1:
            varying_cases.append(case["id"])
    total = len(scores)
    return {
        "cases": len(replays),
        "runs": total + errors,
        "errors": errors,
        "structured_runs": structured,
        "pass_runs": pass_runs,
        "pass_rate": round(pass_runs / total, 3) if total else 0.0,
        "flip_cases": flip_cases,
        "varying_score_cases": varying_cases,
        "dropped_evidence": dropped,
        "mean_score": round(sum(scores) / total, 1) if total else None,
        "median_elapsed": (round(sorted(elapsed)[len(elapsed) // 2], 2)
                           if elapsed else None),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cases", default=DEFAULT_CASES)
    ap.add_argument("--case", action="append", dest="case_ids",
                    help="case id to run (repeatable; default all)")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--dry-run", action="store_true",
                    help="stage fixtures and print facts without calling LLM")
    ap.add_argument("--summary", action="store_true",
                    help="print aggregate metrics instead of raw runs")
    args = ap.parse_args(argv)
    cases = select_cases(load_cases(args.cases), args.case_ids)
    if args.dry_run:
        out = [dry_run(c) for c in cases]
    else:
        out = [replay(c, runs=args.runs, timeout=args.timeout) for c in cases]
    print(json.dumps(summarize(out) if args.summary and not args.dry_run
                     else out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
