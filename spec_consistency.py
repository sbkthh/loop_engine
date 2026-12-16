"""Deterministic pre-SCORE consistency checks for shared concepts.

Only high-confidence mechanical rules run before SCORE: each finding points at
a concrete line (and refs) that a human can verify. Semantic contradictions
stay with the model-based SCORE gate.
"""

import os
import re

_SWITCH_RE = re.compile(r"`([A-Z][A-Z0-9_]{3,})`\s*开启")
_KLS_RE = re.compile(r"KLS-\d+")
_MSG_RE = re.compile(r"报错「([^」]+)」")
_REF_CHECK_RE = re.compile(
    r"与([^\s，。；]{1,15}?)校验相同的([一二三四五六七八九十\d]+)项.*?校验（([^）]*)）")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _parse_blocks(lines):
    blocks = []
    cur = None
    scen = None
    for lineno, line in enumerate(lines, 1):
        if line.startswith("### Requirement:"):
            cur = {"rule": [], "scenarios": []}
            blocks.append(cur)
            scen = None
            continue
        if cur is None:
            continue
        if line.startswith("## ") or (line.startswith("### ")
                                      and not line.startswith("### Requirement:")):
            cur = None
            scen = None
            continue
        if line.startswith("#### Scenario:"):
            scen = {"title_line": lineno,
                    "title": line.split(":", 1)[-1].strip(),
                    "lines": [(lineno, line)]}
            cur["scenarios"].append(scen)
            continue
        if scen is not None:
            scen["lines"].append((lineno, line))
        else:
            cur["rule"].append((lineno, line))
    return blocks


def _block_lines(block):
    lines = list(block["rule"])
    for scen in block["scenarios"]:
        lines.extend(scen["lines"])
    return sorted(lines, key=lambda item: item[0])


def _strip_quoted(text):
    return re.sub(r"「[^」]*」|`[^`]*`", "", text)


def _check_timing(lines):
    text = "\n".join(lines)
    forms = {}
    for m in re.finditer(r"([\u4e00-\u9fff]{2,10})(前|后)", text):
        stem = m.group(1)
        for size in range(3, min(len(stem), 8) + 1):
            forms.setdefault(stem[-size:], set()).add(m.group(2))
    candidates = [tok for tok, sides in forms.items() if len(sides) == 2]
    tokens = [tok for tok in candidates
              if not any(tok != other and tok in other for other in candidates)]
    findings = []
    for tok in sorted(tokens):
        if (tok + "前后") in text or re.search(
                re.escape(tok) + r"前\s*[/／、]\s*后", text):
            continue
        before = [ln for ln, line in enumerate(lines, 1) if (tok + "前") in line]
        after = [ln for ln, line in enumerate(lines, 1) if (tok + "后") in line]
        if not before or not after:
            continue
        findings.append({
            "kind": "timing_conflict",
            "line": after[0],
            "refs": [before[0]],
            "message": (f"同一动作「{tok}」同时出现「{tok}前」与「{tok}后」，"
                        "时序口径冲突"),
        })
    return findings


def _check_switch(blocks):
    findings = []
    for block in blocks:
        for ln, text in block["rule"]:
            for m in _SWITCH_RE.finditer(text):
                switch = m.group(1)
                before = text[max(0, m.start() - 60):m.start()]
                keywords = list(dict.fromkeys(
                    re.findall(r"非([\u4e00-\u9fff]{2})", before)))
                if not keywords:
                    continue
                for scen in block["scenarios"]:
                    full = "\n".join(line for _, line in scen["lines"])
                    if switch in full or "开关" in full:
                        continue
                    when = "\n".join(line for _, line in scen["lines"]
                                     if "WHEN" in line)
                    then = "\n".join(line for _, line in scen["lines"]
                                     if "THEN" in line)
                    if not when or not then:
                        continue
                    if not any(kw in when for kw in keywords):
                        continue
                    then_clean = _strip_quoted(then)
                    if not re.search(r"允许|放行|通过|可收", then_clean):
                        continue
                    if re.search(r"报错|拦截|禁止|不允许|不可", then_clean):
                        continue
                    findings.append({
                        "kind": "switch_precondition",
                        "line": scen["title_line"],
                        "refs": [ln],
                        "message": (f"Scenario「{scen['title']}」依赖系统参数 "
                                    f"{switch} 开启，但未写明开关状态"),
                    })
    return findings


def _check_interface(lines):
    findings = []
    for header_ln, header in enumerate(lines, 1):
        if not ("公共报文头" in header and "各接口必带" in header
                and "由 WMS" in header):
            continue
        if any(word in header for word in ("不适用", "例外", "入站")):
            continue
        for ln, line in enumerate(lines, 1):
            if "公共头" not in line:
                continue
            for m in _KLS_RE.finditer(line):
                kid = m.group(0)
                tail = line[m.end():m.end() + 60]
                if not ("入站" in tail or "KLS→" in tail):
                    continue
                if kid in header:
                    continue
                findings.append({
                    "kind": "interface_direction",
                    "line": ln,
                    "refs": [header_ln],
                    "message": (f"{kid} 为入站接口，却按公共报文头「各接口必带、"
                                "由 WMS 生成/填齐」口径描述，正文未给出例外说明"),
                })
    return findings


def _check_message_coverage(blocks):
    findings = []
    for block in blocks:
        scen_text = "\n".join(
            line for scen in block["scenarios"] for _, line in scen["lines"])
        for ln, line in block["rule"]:
            for m in _MSG_RE.finditer(line):
                msg = m.group(1)
                if msg in scen_text:
                    continue
                # Compound messages name multiple conditions; they are the
                # ones most likely to need their own Scenario.
                if not re.search(r"[和或]", msg):
                    continue
                findings.append({
                    "kind": "rule_message_coverage",
                    "line": ln,
                    "refs": [],
                    "message": f"报错文案「{msg}」并列多个条件，但本节 Scenario 未覆盖",
                })
    return findings


def _check_check_counts(blocks):
    findings = []
    for block in blocks:
        entries = _block_lines(block)
        for idx, (ln, line) in enumerate(entries):
            m = _REF_CHECK_RE.search(line)
            if not m:
                continue
            ref, count_text, items_text = m.groups()
            count = (_CN_NUM.get(count_text) if count_text in _CN_NUM
                     else int(count_text) if count_text.isdigit() else None)
            if count is None:
                continue
            items = [item.strip() for item in re.split(r"[、,，]", items_text)
                     if item.strip()]
            if items and len(items) != count:
                findings.append({
                    "kind": "check_count_mismatch",
                    "line": ln,
                    "refs": [],
                    "message": (f"枚举 {len(items)} 项，与声明的 {count} 项不一致"),
                })
            definition = None
            for prev_ln, prev in entries[:idx]:
                if prev.strip().startswith(ref + "校验："):
                    definition = (prev_ln, prev)
            if not definition:
                continue
            def_ln, def_text = definition
            clauses = []
            for clause in re.split(r"[；;]", def_text):
                if not re.search(r"报错|报[「『]", clause):
                    continue
                if re.search(r"SHALL NOT[^；;]{0,20}(报错|报[「『])", clause):
                    continue
                clauses.append(clause)
            if len(clauses) != count:
                findings.append({
                    "kind": "check_count_mismatch",
                    "line": ln,
                    "refs": [def_ln],
                    "message": (f"声明与「{ref}校验」相同的 {count} 项，"
                                f"但定义中有 {len(clauses)} 条报错校验"),
                })
    return findings


def check(spec_path):
    """Run all enabled consistency rules and return sorted findings."""
    if not spec_path or not os.path.isfile(spec_path):
        return []
    with open(spec_path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    blocks = _parse_blocks(lines)
    findings = []
    findings.extend(_check_timing(lines))
    findings.extend(_check_switch(blocks))
    findings.extend(_check_interface(lines))
    findings.extend(_check_message_coverage(blocks))
    findings.extend(_check_check_counts(blocks))
    seen = set()
    unique = []
    for f in findings:
        key = (f["kind"], f["line"], tuple(f.get("refs") or []),
               f["message"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(f)
    unique.sort(key=lambda f: (f["line"], f["kind"]))
    return unique


def format_findings(findings):
    lines = []
    for f in findings or []:
        refs = f.get("refs") or []
        where = f"spec.md:{f.get('line')}"
        if refs:
            where += "（关联 " + "、".join(f":{r}" for r in refs) + "）"
        lines.append(f"- [{f.get('kind')}] {where}：{f.get('message')}")
    return "\n".join(lines)
