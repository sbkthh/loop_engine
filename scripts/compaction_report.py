#!/usr/bin/env python3
"""量化 qodercli session 的自动压缩对 loop 步骤的影响。

回答两个问题：当前 --context-window 够不够用（压缩率），以及压缩是否损害
CHECKER 的检出率。数据来自 ~/.qoder/projects/<slug>/<sid>.jsonl —— 引擎每步
spawn 的 qodercli 把 payload、runtime-config、压缩元数据都写在里面。

    python3 scripts/compaction_report.py
    python3 scripts/compaction_report.py --since 2026-10-01
    python3 scripts/compaction_report.py --all-projects

判定压缩对 CHECKER 的影响时必须看显著性：单组 n<30 时比例差异全是噪声，
脚本会直接标出来，别据此改结构。
"""
import argparse
import collections
import datetime
import glob
import json
import math
import os
import re
import sys

ACT = re.compile(r'"action"\s*:\s*"([A-Z0-9_]+)"')
HE = re.compile(r'"hard_error_count"\s*:\s*(\d+)')
SW = re.compile(r'"soft_warning_count"\s*:\s*(\d+)')
CW = re.compile(r'"contextWindow"\s*:\s*(\d+)')


def _text_of(msg):
    c = (msg or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(x.get("text", "") for x in c
                         if isinstance(x, dict) and x.get("type") == "text")
    return ""


def _dt(ts):
    """session 里的 timestamp 有 epoch 毫秒和 ISO 两种，统一成本地 naive。"""
    if isinstance(ts, int):
        return datetime.datetime.fromtimestamp(ts / 1000)
    if isinstance(ts, str):
        for f in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
                  "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
            try:
                return datetime.datetime.strptime(ts, f).replace(tzinfo=None)
            except ValueError:
                pass
    return None


def scan(projects_root, all_projects):
    """每个 session 一次线性扫，返回 (steps, compactions, spans)。"""
    steps, comps, spans = [], [], []
    for proj in sorted(os.listdir(projects_root)):
        if not os.path.isdir(os.path.join(projects_root, proj)):
            continue
        if not all_projects and not ("loop-work" in proj or "loop-engine" in proj):
            continue
        for path in glob.glob(os.path.join(projects_root, proj, "*.jsonl")):
            sid = os.path.basename(path)
            cw = None
            ts = []
            with open(path, errors="ignore") as f:
                for i, line in enumerate(f):
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    when = _dt(d.get("timestamp"))
                    if when:
                        ts.append(when)
                    kind = d.get("type")
                    if kind == "runtime-config":
                        m = CW.search(line)
                        if m:
                            cw = int(m.group(1))
                    elif kind == "user" and d.get("origin") == {"kind": "human"}:
                        text = _text_of(d.get("message"))
                        m = ACT.search(text)
                        if not m or '"directives"' not in text:
                            continue
                        prev = None
                        try:
                            prev = (json.loads(text).get("directives", {})
                                    .get("context", {}) or {}).get("previous_result")
                        except ValueError:
                            pass
                        steps.append(dict(proj=proj, sid=sid, idx=i, when=when,
                                          action=m.group(1), prev=prev, cw=cw))
                    elif kind == "system" and d.get("isCompactSummary"):
                        cm = d.get("compactMetadata") or {}
                        comps.append(dict(proj=proj, sid=sid, idx=i, when=when, cw=cw,
                                          pre=cm.get("preTokens"),
                                          post=cm.get("postTokens"),
                                          dur=cm.get("durationMs") or 0,
                                          msgs=cm.get("messagesSummarized")))
            if len(ts) >= 2:
                spans.append((proj, sid, (max(ts) - min(ts)).days))
    return steps, comps, spans


def _rate(c, s):
    return f"{c / s * 100:.1f}%" if s else "-"


def _median(vals):
    v = sorted(x for x in vals if x)
    return v[len(v) // 2] if v else 0


def report(steps, comps, spans, since):
    if since:
        steps = [s for s in steps if s["when"] and s["when"] >= since]
        comps = [c for c in comps if c["when"] and c["when"] >= since]

    total_dur = sum(c["dur"] for c in comps)
    print("=== 概览 ===")
    print(f"  session {len({(s['proj'], s['sid']) for s in steps})}  "
          f"步骤 {len(steps)}  压缩 {len(comps)}  "
          f"压缩总耗时 {total_dur / 60000:.1f} 分钟")
    if since:
        print(f"  （已按 --since {since:%Y-%m-%d} 过滤）")

    print("\n=== 按 contextWindow 分组（当前窗口够不够用）===")
    print(f"  {'窗口':<12}{'步骤':>6}{'压缩':>6}{'压缩/步骤':>11}"
          f"{'耗时(分)':>10}{'preTokens中位':>15}{'阈值/窗口':>11}")
    g = collections.defaultdict(lambda: [0, 0, 0, []])
    for s in steps:
        g[s["cw"]][0] += 1
    for c in comps:
        g[c["cw"]][1] += 1
        g[c["cw"]][2] += c["dur"]
        g[c["cw"]][3].append(c["pre"])
    for cw in sorted(g, key=lambda x: (x is None, x or 0)):
        n, nc, dur, pres = g[cw]
        med = _median(pres)
        ratio = f"{med / cw * 100:.0f}%" if cw and med else "-"
        print(f"  {str(cw or '未记录'):<12}{n:>6}{nc:>6}{_rate(nc, n):>11}"
              f"{dur / 60000:>10.1f}{med:>15}{ratio:>11}")

    print("\n=== 按月趋势 ===")
    print(f"  {'月份':<10}{'压缩':>6}{'步骤':>6}{'压缩/步骤':>11}"
          f"{'耗时(分)':>10}{'preTokens中位':>15}")
    m = collections.defaultdict(lambda: [0, 0, 0, []])
    for s in steps:
        if s["when"]:
            m[s["when"].strftime("%Y-%m")][1] += 1
    for c in comps:
        if c["when"]:
            k = c["when"].strftime("%Y-%m")
            m[k][0] += 1
            m[k][2] += c["dur"]
            m[k][3].append(c["pre"])
    for k in sorted(m):
        nc, n, dur, pres = m[k]
        print(f"  {k:<10}{nc:>6}{n:>6}{_rate(nc, n):>11}"
              f"{dur / 60000:>10.1f}{_median(pres):>15}")

    print("\n=== 压缩率 vs session 年龄（检验“跨 run 累积导致压缩”）===")
    # 只看真的跑过 loop 步骤的 session：这些目录里还混着人工开的交互 session，
    # 它们没有 step payload，混进来会把比率算歪。
    stepped = {(s["proj"], s["sid"]) for s in steps}
    age = {(p, s): d for p, s, d in spans if (p, s) in stepped}
    buckets = [("≤1 天", lambda d: d <= 1), ("1-7 天", lambda d: 1 < d <= 7),
               (">7 天", lambda d: d > 7)]
    print(f"  {'跨度':<10}{'session':>9}{'步骤':>6}{'压缩':>6}{'压缩/步骤':>11}")
    for label, pred in buckets:
        sel = {k for k, d in age.items() if pred(d)}
        ns = sum(1 for s in steps if (s["proj"], s["sid"]) in sel)
        nc = sum(1 for c in comps if (c["proj"], c["sid"]) in sel)
        print(f"  {label:<10}{len(sel):>9}{ns:>6}{nc:>6}{_rate(nc, ns):>11}")
    print("  压缩会把历史重置到 postTokens（通常 5-6K），所以 session 年龄"
          "对压缩率的影响有限。")

    by_sess = collections.defaultdict(list)
    for s in steps:
        by_sess[(s["proj"], s["sid"])].append(s)
    comp_by_sess = collections.defaultdict(list)
    for c in comps:
        comp_by_sess[(c["proj"], c["sid"])].append(c)

    print("\n=== 压缩之后紧跟的下一步 ===")
    nxt = collections.Counter()
    for key, cs in comp_by_sess.items():
        ss = sorted(by_sess.get(key, []), key=lambda x: x["idx"])
        for c in cs:
            after = next((s["action"] for s in ss if s["idx"] > c["idx"]), None)
            nxt[after or "(末尾)"] += 1
    for k, v in nxt.most_common():
        print(f"  {k:<20}{v:>5}")

    print("\n=== CHECKER 检出率（按压缩位置分组）===")
    recs = []
    for key, ss in by_sess.items():
        ss.sort(key=lambda x: x["idx"])
        cs = sorted(comp_by_sess.get(key, []), key=lambda x: x["idx"])
        for k, s in enumerate(ss):
            if k == 0 or not s["prev"]:
                continue
            he, sw = HE.search(s["prev"]), SW.search(s["prev"])
            if not he:
                continue
            prev_step = ss[k - 1]
            lo = ss[k - 2]["idx"] if k >= 2 else -1
            recs.append(dict(
                action=prev_step["action"], he=int(he.group(1)),
                sw=int(sw.group(1)) if sw else 0,
                before=sum(1 for c in cs if lo < c["idx"] < prev_step["idx"]),
                during=sum(1 for c in cs if prev_step["idx"] < c["idx"] < s["idx"])))

    def row(label, rs):
        if not rs:
            print(f"  {label:<22}n=0")
            return None
        hs = [r["he"] for r in rs]
        ss_ = [r["sw"] for r in rs]
        hits = sum(1 for h in hs if h > 0)
        print(f"  {label:<22}n={len(rs):<5}hard>0={hits / len(rs) * 100:5.1f}%  "
              f"hard均值={sum(hs) / len(hs):5.2f}  soft均值={sum(ss_) / len(ss_):5.2f}")
        return hits, len(rs)

    chk = [r for r in recs if r["action"] == "CHECKER"]
    clean = [r for r in chk if r["before"] == 0]
    dirty = [r for r in chk if r["before"] > 0]
    row("全部 CHECKER", chk)
    a = row("之前无压缩", clean)
    b = row("之前有压缩", dirty)
    row("期间有压缩", [r for r in chk if r["during"] > 0])
    row("两者皆无", [r for r in chk if r["before"] == 0 and r["during"] == 0])

    if a and b and a[1] and b[1]:
        pooled = (a[0] + b[0]) / (a[1] + b[1])
        se = math.sqrt(pooled * (1 - pooled) * (1 / a[1] + 1 / b[1])) if pooled else 0
        if se:
            z = (b[0] / b[1] - a[0] / a[1]) / se
            p = 2 * (1 - 0.5 * (1 + math.erf(abs(z) / math.sqrt(2))))
            print(f"\n  两比例 z 检验（之前无压缩 vs 之前有压缩）: "
                  f"z={z:+.2f}  p={p:.3f}  → "
                  f"{'差异显著' if p < 0.05 else '差异不显著，属噪声'}")
        if min(a[1], b[1]) < 30:
            print(f"  ⚠️  最小组 n={min(a[1], b[1])} < 30，检验力不足，"
                  f"不要据此下结论")

    print("\n=== session 时间跨度（sid 是否跨 run 永久复用）===")
    loop_spans = [d for p, s, d in spans if (p, s) in stepped]
    if loop_spans:
        print(f"  有 loop 步骤的 session {len(loop_spans)}  "
              f">1天 {sum(1 for d in loop_spans if d > 1)}  "
              f">7天 {sum(1 for d in loop_spans if d > 7)}  "
              f">30天 {sum(1 for d in loop_spans if d > 30)}  "
              f"最长 {max(loop_spans)} 天")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--projects-root",
                    default=os.path.expanduser("~/.qoder/projects"))
    ap.add_argument("--since", type=lambda s: datetime.datetime.strptime(s, "%Y-%m-%d"),
                    help="只看该日期之后的事件（YYYY-MM-DD）")
    ap.add_argument("--all-projects", action="store_true",
                    help="扫全部项目目录（默认只扫 loop-work/loop-engine）")
    args = ap.parse_args()
    if not os.path.isdir(args.projects_root):
        sys.exit(f"找不到 {args.projects_root}")
    steps, comps, spans = scan(args.projects_root, args.all_projects)
    if not steps:
        sys.exit("没有找到 loop 步骤记录")
    report(steps, comps, spans, args.since)


if __name__ == "__main__":
    main()
