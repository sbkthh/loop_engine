"""Append-only structured decision log at <root>/.loop/decisions.jsonl."""

import datetime
import json
import os

SOURCES = ("user_initiated", "ai_elicited", "ai_assumption",
           "implementation_discovery")
TYPES = ("business_rule", "scope", "interface", "exception", "priority",
         "risk", "other")
STATUSES = ("decided", "assumed", "deferred", "rejected")
MAX_TEXT = 1000

_DEFAULTS = {
    "requirement": "",
    "module": "",
    "question": "",
    "options": [],
    "chosen": "",
    "recommendation": "",
    "decided_by": "",
    "via": "",
    "blocking": True,
    "spec_hash": "",
    "refs": [],
    "note": "",
}


def path(root):
    return os.path.join(os.path.abspath(root), ".loop", "decisions.jsonl")


def _now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _clip(value):
    text = "" if value is None else str(value)
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT]


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def load(root):
    p = path(root)
    if not os.path.isfile(p):
        return []
    records = []
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                records.append(rec)
    return records


def _check_entry(entry):
    if not isinstance(entry, dict):
        raise ValueError("decision entry must be a dict")
    source = entry.get("source")
    if source not in SOURCES:
        raise ValueError(f"invalid decision source: {source!r}")
    dtype = entry.get("type", "other")
    if dtype not in TYPES:
        raise ValueError(f"invalid decision type: {dtype!r}")
    status = entry.get("status", "decided")
    if status not in STATUSES:
        raise ValueError(f"invalid decision status: {status!r}")


def validate(entry):
    _check_entry(entry)


def append(root, entry):
    _check_entry(entry)
    rec = dict(entry)
    source = rec.get("source")
    dtype = rec.get("type", "other")
    status = rec.get("status", "decided")

    existing = load(root)
    if not rec.get("id"):
        last = 0
        for item in existing:
            rid = str(item.get("id", ""))
            if rid.startswith("d-") and rid[2:].isdigit():
                last = max(last, int(rid[2:]))
        rec["id"] = f"d-{last + 1:04d}"
    if not rec.get("ts"):
        rec["ts"] = _now()

    for key, default in _DEFAULTS.items():
        rec.setdefault(key, list(default) if isinstance(default, list)
                       else default)
    rec["source"] = source
    rec["type"] = dtype
    rec["status"] = status
    rec["question"] = _clip(rec.get("question"))
    rec["note"] = _clip(rec.get("note"))
    rec["options"] = _as_list(rec.get("options"))
    rec["refs"] = _as_list(rec.get("refs"))
    if rec.get("blocking") is None:
        rec["blocking"] = True
    rec["blocking"] = bool(rec.get("blocking"))
    rec["via"] = rec.get("via") or ""

    p = path(root)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def summarize(records):
    by_source = {key: 0 for key in SOURCES}
    by_type = {key: 0 for key in TYPES}
    by_status = {key: 0 for key in STATUSES}
    by_via = {}
    blocking = 0
    for rec in records:
        source = rec.get("source")
        by_source[source] = by_source.get(source, 0) + 1
        dtype = rec.get("type", "other")
        by_type[dtype] = by_type.get(dtype, 0) + 1
        status = rec.get("status", "decided")
        by_status[status] = by_status.get(status, 0) + 1
        via = rec.get("via") or "unknown"
        by_via[via] = by_via.get(via, 0) + 1
        if rec.get("blocking"):
            blocking += 1
    total = len(records)
    return {
        "total": total,
        "blocking": blocking,
        "non_blocking": total - blocking,
        "by_source": by_source,
        "by_type": by_type,
        "by_status": by_status,
        "by_via": by_via,
    }


def stats(root):
    return summarize(load(root))
