"""Deterministic spec facts + evidence validation + score for SCORE.

Pure functions, no state. Three jobs:

- extract(): ground the SCORE directive in facts the model must not recount
  (line count, requirement/scenario lines, ambiguity markers).
- validate_findings(): verify structured SCORE output against the spec text.
  A gap/contradiction survives only when its cited line is in range and its
  verbatim quote resolves near that line.
- score: fixed penalty table over verified verdicts (no model free-score).
  Pass/fail threshold (90) and cross-consistency cap (85) are unchanged.
"""

import os
import re

_SCENARIO_RE = re.compile(r"^####\s+Scenario:\s*(.+?)\s*$")
_REQUIREMENT_RE = re.compile(r"^###\s+Requirement:\s*(.+?)\s*$")
_MARKER_RE = re.compile(r"TBD|TODO|待定|待确认|待明确|待补|FIXME")
_HUMAN_DECISION_RE = re.compile(r"@HumanDecision")

SCORED_DIMENSIONS = (
    "scenario_coverage",
    "field_completeness",
    "api_contract",
    "exception_coverage",
)
SCORE_VERDICTS = ("strong", "adequate", "weak", "missing")
_VERDICT_PENALTY = {"strong": 0, "adequate": 11, "weak": 15, "missing": 40}
_VERDICT_SEVERITY = {v: i for i, v in enumerate(SCORE_VERDICTS)}
_HARD_FLOOR_CAP = 89
_CROSS_FAIL_CAP = 85

# Fields the SCORE directive treats as authoritative.
PROMPT_FACT_KEYS = (
    "line_count",
    "requirements",
    "scenarios",
    "ambiguity_markers",
    "ambiguity_lines",
)


def read_spec_lines(spec_path):
    with open(spec_path, encoding="utf-8", errors="replace") as f:
        return f.read().splitlines()


def extract(spec_path):
    """Deterministic facts derived from the spec bytes on disk."""
    if not spec_path or not os.path.isfile(spec_path):
        return {
            "line_count": 0,
            "requirements": [],
            "scenarios": [],
            "ambiguity_markers": 0,
            "ambiguity_lines": [],
        }
    lines = read_spec_lines(spec_path)
    requirements = []
    scenarios = []
    ambiguity_lines = []
    for lineno, line in enumerate(lines, 1):
        m = _REQUIREMENT_RE.match(line)
        if m:
            requirements.append({"line": lineno, "title": m.group(1)})
        m = _SCENARIO_RE.match(line)
        if m:
            scenarios.append({"line": lineno, "title": m.group(1)})
        if _MARKER_RE.search(line) and not _HUMAN_DECISION_RE.search(line):
            ambiguity_lines.append(lineno)
    return {
        "line_count": len(lines),
        "requirements": requirements,
        "scenarios": scenarios,
        "ambiguity_markers": len(ambiguity_lines),
        "ambiguity_lines": ambiguity_lines,
    }


def prompt_facts(facts):
    """Only the facts that are safe to declare authoritative to the model."""
    return {k: facts.get(k) for k in PROMPT_FACT_KEYS}


def _norm(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _quote_matches(lines, line, quote):
    if isinstance(line, bool) or not isinstance(line, int):
        return False
    if line < 1 or line > len(lines):
        return False
    q = _norm(quote)
    if not q:
        return False
    # One line of slack on either side so a wrapped bullet still resolves.
    lo = max(0, line - 2)
    hi = min(len(lines), line + 1)
    return q in _norm(" ".join(lines[lo:hi]))


def _validate_gap(lines, dimension, item):
    if not isinstance(item, dict):
        return None, "gap item is not an object"
    line = item.get("line")
    quote = item.get("quote")
    claim = item.get("claim")
    if isinstance(line, bool) or not isinstance(line, int):
        return None, "gap line is not an integer"
    if line < 1 or line > len(lines):
        return None, f"line {line} out of range 1..{len(lines)}"
    if not isinstance(quote, str) or not quote.strip():
        return None, f"line {line} gap has no quote"
    if not _quote_matches(lines, line, quote):
        return None, f"quote not found at line {line}"
    if not isinstance(claim, str) or not claim.strip():
        return None, f"line {line} gap has no claim"
    return {
        "dimension": dimension,
        "line": line,
        "quote": quote.strip(),
        "claim": claim.strip(),
    }, None


def _validate_contradiction(lines, item):
    if not isinstance(item, dict):
        return None, "contradiction is not an object"
    ref_lines = item.get("lines")
    quotes = item.get("quotes")
    detail = item.get("detail")
    if (not isinstance(ref_lines, list) or not isinstance(quotes, list)
            or len(ref_lines) < 2 or len(ref_lines) != len(quotes)):
        return None, "contradiction needs >=2 matching lines/quotes"
    if not isinstance(detail, str) or not detail.strip():
        return None, "contradiction has no detail"
    for ln, quote in zip(ref_lines, quotes):
        if not _quote_matches(lines, ln, quote):
            return None, f"contradiction quote not found at line {ln}"
    return {
        "lines": list(ref_lines),
        "quotes": [q.strip() for q in quotes],
        "detail": detail.strip(),
    }, None


def compute_score(facts, verdicts, cross):
    """Fixed aggregation: verdict penalties, then hard-floor/cross caps.

    PASS requires all four dimensions strong (100). Any adequate/weak/missing
    lands at <=89 (FAIL band), so only a clean spec can reach the 90 line.
    """
    penalty = sum(_VERDICT_PENALTY.get(verdicts.get(dim), 0)
                  for dim in SCORED_DIMENSIONS)
    raw = max(0, 100 - penalty)
    hard_floor = len(facts.get("scenarios") or []) == 0
    if hard_floor:
        raw = min(raw, _HARD_FLOOR_CAP)
    if cross == "FAIL":
        raw = min(raw, _CROSS_FAIL_CAP)
    return raw, hard_floor


def validate_findings(spec_path, parsed):
    """Validate a parse_score() result against the spec text.

    - structured=False: legacy results pass through untouched (old state and
      old tests keep working).
    - structured=True: gaps and cross contradictions are verified; invalid
      ones are collected in ``dropped``. Cross PASS/FAIL is derived from the
      surviving contradictions, never from the model's self-report.
    """
    if not parsed.get("structured"):
        return {
            "structured": False,
            "score": parsed.get("score"),
            "dimensions": parsed.get("dimensions"),
            "verdicts": {},
            "gap_items": [],
            "cross_contradictions": [],
            "cross_consistency": parsed.get("cross_consistency"),
            "cross_consistency_detail": parsed.get("cross_consistency_detail"),
            "dropped": [],
            "hard_floor": False,
            "ambiguity_markers": (parsed.get("dimensions") or {}).get(
                "ambiguity_markers", 0)
            if isinstance(parsed.get("dimensions"), dict) else 0,
        }

    facts = extract(spec_path)
    lines = (read_spec_lines(spec_path)
             if spec_path and os.path.isfile(spec_path) else [])
    raw_dims = parsed.get("dimensions") or {}
    gap_items = []
    dropped = []
    display_dims = {}
    verdicts = {}
    for dim in SCORED_DIMENSIONS:
        spec_dim = raw_dims.get(dim)
        if not isinstance(spec_dim, dict):
            dropped.append({
                "kind": "dimension",
                "dimension": dim,
                "detail": "dimension entry is not an object",
            })
            verdicts[dim] = "missing"
            display_dims[dim] = "ok"
            continue
        verdict = spec_dim.get("verdict")
        if verdict not in SCORE_VERDICTS:
            dropped.append({
                "kind": "dimension",
                "dimension": dim,
                "detail": f"invalid verdict {verdict!r}",
            })
            verdict = "missing"
        verdicts[dim] = verdict
        items = spec_dim.get("gaps", [])
        if not isinstance(items, list):
            dropped.append({
                "kind": "dimension",
                "dimension": dim,
                "detail": "gaps is not a list",
            })
            items = []
        rendered = []
        for item in items:
            gap, err = _validate_gap(lines, dim, item)
            if err:
                dropped.append({
                    "kind": "gap",
                    "dimension": dim,
                    "detail": err,
                    "item": item if isinstance(item, dict) else str(item),
                })
                continue
            gap_items.append(gap)
            rendered.append(f"spec.md:{gap['line']} {gap['claim']}")
        display_dims[dim] = "；".join(rendered) if rendered else "ok"

    ambiguity = facts["ambiguity_markers"]
    display_dims["ambiguity_markers"] = ambiguity

    valid_contradictions = []
    for item in parsed.get("cross_contradictions") or []:
        cc, err = _validate_contradiction(lines, item)
        if err:
            dropped.append({
                "kind": "cross",
                "detail": err,
                "item": item if isinstance(item, dict) else str(item),
            })
            continue
        valid_contradictions.append(cc)

    cross = "FAIL" if valid_contradictions else "PASS"
    detail = ("；".join(c["detail"] for c in valid_contradictions)
              if valid_contradictions else None)
    score, hard_floor = compute_score(facts, verdicts, cross)

    return {
        "structured": True,
        "score": score,
        "dimensions": display_dims,
        "verdicts": verdicts,
        "gap_items": gap_items,
        "cross_contradictions": valid_contradictions,
        "cross_consistency": cross,
        "cross_consistency_detail": detail,
        "dropped": dropped,
        "hard_floor": hard_floor,
        "ambiguity_markers": ambiguity,
    }


def _merge_legacy(checks):
    scores = [c.get("score") for c in checks if c.get("score") is not None]
    if not scores:
        raise ValueError("SCORE score missing from samples")
    score = min(scores)
    cross = ("FAIL" if any(c.get("cross_consistency") == "FAIL"
                           for c in checks)
             else next((c.get("cross_consistency") for c in checks
                        if c.get("cross_consistency") is not None), None))
    if cross == "FAIL":
        score = min(score, _CROSS_FAIL_CAP)
    detail = next((c.get("cross_consistency_detail") for c in checks
                   if c.get("cross_consistency_detail")), None)
    lowest = min(checks, key=lambda c: c.get("score")
                 if isinstance(c.get("score"), int) else 10 ** 9)
    return {
        "structured": False,
        "score": score,
        "dimensions": lowest.get("dimensions"),
        "verdicts": {},
        "gap_items": [],
        "cross_contradictions": [],
        "cross_consistency": cross,
        "cross_consistency_detail": detail,
        "dropped": [],
        "hard_floor": False,
        "ambiguity_markers": 0,
        "sample_count": len(checks),
        "sample_scores": [c.get("score") for c in checks],
    }


def merge_findings(spec_path, checks):
    """Merge two-or-more independently validated SCORE samples.

    Deterministic strict merge: worst verdict per dimension, union of
    verified gaps (deduped by dimension + line + claim), union of verified
    contradictions (deduped by line/quote evidence), then one score computed
    from the merged facts. Any failing sample keeps the merged verdict in the
    FAIL band; PASS requires every sample to be all-strong and contradiction
    free.
    """
    if len(checks) < 2:
        raise ValueError("Output format error: merge needs two SCORE samples")
    formats = {bool(c.get("structured")) for c in checks}
    if len(formats) > 1:
        raise ValueError(
            "Output format error: SCORE samples mixed structured and legacy "
            "formats")
    if not formats.pop():
        return _merge_legacy(checks)

    facts = extract(spec_path)
    verdicts = {}
    for dim in SCORED_DIMENSIONS:
        verdicts[dim] = max(
            (c.get("verdicts", {}).get(dim, "missing") for c in checks),
            key=lambda v: _VERDICT_SEVERITY.get(v, len(SCORE_VERDICTS)))
    gap_items = []
    seen_gaps = set()
    for check in checks:
        for gap in check.get("gap_items") or []:
            key = (gap.get("dimension"), gap.get("line"),
                   _norm(gap.get("claim")))
            if key in seen_gaps:
                continue
            seen_gaps.add(key)
            gap_items.append(dict(gap))

    contradictions = []
    seen_contradictions = set()
    for check in checks:
        for cc in check.get("cross_contradictions") or []:
            evidence = tuple(sorted(
                (line, _norm(quote))
                for line, quote in zip(cc.get("lines") or [],
                                       cc.get("quotes") or [])))
            if evidence in seen_contradictions:
                continue
            seen_contradictions.add(evidence)
            contradictions.append(cc)

    cross = "FAIL" if contradictions else "PASS"
    detail = "；".join(cc.get("detail") for cc in contradictions
                      if cc.get("detail")) or None
    score, hard_floor = compute_score(facts, verdicts, cross)
    display_dims = {}
    for dim in SCORED_DIMENSIONS:
        rendered = [f"spec.md:{g['line']} {g['claim']}" for g in gap_items
                    if g.get("dimension") == dim]
        display_dims[dim] = "；".join(rendered) if rendered else "ok"
    display_dims["ambiguity_markers"] = facts["ambiguity_markers"]
    return {
        "structured": True,
        "score": score,
        "dimensions": display_dims,
        "verdicts": verdicts,
        "gap_items": gap_items,
        "cross_contradictions": contradictions,
        "cross_consistency": cross,
        "cross_consistency_detail": detail,
        "dropped": [],
        "hard_floor": hard_floor,
        "ambiguity_markers": facts["ambiguity_markers"],
        "sample_count": len(checks),
        "sample_scores": [c.get("score") for c in checks],
    }
