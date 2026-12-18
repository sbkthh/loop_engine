#!/usr/bin/env python3
"""Deterministic pre-SCORE audit: spec facts + consistency findings.

Read-only helper for grill-me / prd-to-spec / spec-session.

    python3 scripts/spec_audit.py --spec <spec.md>
    python3 scripts/spec_audit.py --spec <spec.md> --json
"""

import argparse
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import spec_consistency  # noqa: E402
import spec_facts  # noqa: E402


def audit(spec_path):
    path = os.path.abspath(spec_path)
    if not os.path.isfile(path):
        raise SystemExit(f"spec not found: {path}")
    facts = spec_facts.extract(path)
    findings = spec_consistency.check(path)
    return {
        "spec": path,
        "facts": {
            "line_count": facts["line_count"],
            "requirement_count": len(facts["requirements"]),
            "scenario_count": len(facts["scenarios"]),
            "ambiguity_markers": facts["ambiguity_markers"],
            "ambiguity_lines": facts["ambiguity_lines"],
            "requirements": facts["requirements"],
            "scenarios": facts["scenarios"],
        },
        "findings": findings,
        "consistent": not findings,
    }


def format_report(data):
    facts = data["facts"]
    findings = data["findings"]
    lines = [
        f"Spec: {data['spec']}",
        f"Facts: {facts['line_count']} lines, "
        f"{facts['requirement_count']} requirements, "
        f"{facts['scenario_count']} scenarios, "
        f"{facts['ambiguity_markers']} ambiguity markers",
    ]
    if findings:
        lines.append(f"Consistency: {len(findings)} finding(s)")
        lines.append(spec_consistency.format_findings(findings))
    else:
        lines.append("Consistency: OK")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Deterministic spec facts + consistency audit")
    parser.add_argument("--spec", required=True, help="Path to spec.md")
    parser.add_argument("--json", action="store_true", help="Print JSON")
    args = parser.parse_args(argv)
    data = audit(args.spec)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(format_report(data))
    return data


if __name__ == "__main__":
    main()
