"""Tests for spec_facts.py — deterministic SCORE grounding, evidence checks, score."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spec_facts

_HERE = os.path.dirname(os.path.abspath(__file__))
_F5 = os.path.join(_HERE, "fixtures", "score",
                   "f5ce702f-rf-inbound-box-swap.md")


def _parsed(gaps=None, contradictions=None, verdicts=None):
    dims = {}
    verdicts = verdicts or {}
    for key in ("scenario_coverage", "field_completeness",
                "api_contract", "exception_coverage"):
        items = (gaps or {}).get(key, [])
        verdict = verdicts.get(key)
        if verdict is None:
            verdict = "weak" if items else "strong"
        dims[key] = {"verdict": verdict, "gaps": items}
    return {
        "dimensions": dims,
        "structured": True,
        "cross_contradictions": contradictions or [],
    }


class TestExtract(unittest.TestCase):
    def test_fixture_facts(self):
        facts = spec_facts.extract(_F5)
        self.assertEqual(facts["line_count"], 198)
        self.assertEqual(len(facts["requirements"]), 6)
        self.assertEqual(len(facts["scenarios"]), 22)
        self.assertEqual(facts["scenarios"][0]["line"], 14)
        self.assertEqual(facts["scenarios"][0]["title"], "扫描越库箱作为源")
        self.assertEqual(facts["ambiguity_markers"], 0)
        self.assertEqual(facts["scenarios"][-1]["title"], "从库存页返回")

    def test_prompt_facts_only_exposes_authoritative_keys(self):
        facts = spec_facts.prompt_facts(spec_facts.extract(_F5))
        self.assertEqual(
            set(facts), {"line_count", "requirements", "scenarios",
                         "ambiguity_markers", "ambiguity_lines"})

    def test_missing_spec_returns_empty_facts(self):
        facts = spec_facts.extract("/no/such/spec.md")
        self.assertEqual(facts["line_count"], 0)
        self.assertEqual(facts["scenarios"], [])
        self.assertEqual(facts["ambiguity_markers"], 0)

    def test_markers_exclude_human_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "spec.md")
            with open(path, "w") as f:
                f.write("# spec\n\nTBD one\n@HumanDecision TODO two\n"
                        "待确认 three\n")
            facts = spec_facts.extract(path)
        self.assertEqual(facts["ambiguity_markers"], 2)
        self.assertEqual(facts["ambiguity_lines"], [3, 5])


class TestValidateFindings(unittest.TestCase):
    def test_valid_quote_and_contradiction_pass_through(self):
        parsed = _parsed(
            gaps={"scenario_coverage": [
                {"line": 14, "quote": "扫描越库箱作为源",
                 "claim": "缺少仅越库箱场景的说明"}]},
            contradictions=[{
                "lines": [48, 44],
                "quotes": ["DFT_RCV_LOC", "扫描该目标箱"],
                "detail": "spec.md:48 规则与 :44 场景矛盾",
            }],
        )
        out = spec_facts.validate_findings(_F5, parsed)
        self.assertTrue(out["structured"])
        self.assertEqual(out["dropped"], [])
        self.assertEqual(out["cross_consistency"], "FAIL")
        self.assertEqual(out["cross_consistency_detail"],
                         "spec.md:48 规则与 :44 场景矛盾")
        self.assertEqual(len(out["gap_items"]), 1)
        self.assertEqual(len(out["cross_contradictions"]), 1)
        self.assertIn("spec.md:14", out["dimensions"]["scenario_coverage"])
        self.assertEqual(out["score"], 85)

    def test_invalid_quote_is_dropped_but_valid_gaps_remain(self):
        parsed = _parsed(gaps={"scenario_coverage": [
            {"line": 14, "quote": "扫描越库箱作为源", "claim": "真实缺口"},
            {"line": 14, "quote": "这句话不在原文里", "claim": "编造缺口"},
        ]})
        out = spec_facts.validate_findings(_F5, parsed)
        self.assertEqual(len(out["gap_items"]), 1)
        self.assertEqual(out["gap_items"][0]["claim"], "真实缺口")
        self.assertEqual(len(out["dropped"]), 1)
        self.assertEqual(out["dropped"][0]["kind"], "gap")

    def test_out_of_range_line_is_dropped(self):
        parsed = _parsed(gaps={"field_completeness": [
            {"line": 9999, "quote": "whatever", "claim": "越界"}]})
        out = spec_facts.validate_findings(_F5, parsed)
        self.assertEqual(out["gap_items"], [])
        self.assertEqual(out["dimensions"]["field_completeness"], "ok")
        self.assertEqual(len(out["dropped"]), 1)

    def test_gap_with_no_valid_items_marks_dimension_ok(self):
        parsed = _parsed(gaps={"api_contract": [
            {"line": 5, "quote": "完全编造的引文", "claim": "API 缺口"}]})
        out = spec_facts.validate_findings(_F5, parsed)
        self.assertEqual(out["dimensions"]["api_contract"], "ok")

    def test_all_invalid_cross_contradictions_cannot_hold_fail(self):
        parsed = _parsed(contradictions=[{
            "lines": [999, 998],
            "quotes": ["不存在的引文", "也不存在"],
            "detail": "spec.md:999 编造矛盾",
        }])
        out = spec_facts.validate_findings(_F5, parsed)
        self.assertEqual(out["cross_consistency"], "PASS")
        self.assertIsNone(out["cross_consistency_detail"])
        self.assertEqual(out["cross_contradictions"], [])
        self.assertTrue(any(d["kind"] == "cross" for d in out["dropped"]))

    def test_single_split_quotes_are_adjacent(self):
        # Scenario heading on line 14, WHEN on line 15; a quote spanning the
        # two normalized lines should still resolve to the cited line 14.
        parsed = _parsed(gaps={"scenario_coverage": [
            {"line": 14, "quote": "扫描越库箱作为源 - **WHEN** 源跟踪号命中",
             "claim": "跨行引用"}]})
        out = spec_facts.validate_findings(_F5, parsed)
        self.assertEqual(len(out["gap_items"]), 1)

    def test_ambiguity_markers_come_from_spec_facts(self):
        parsed = _parsed()
        parsed["dimensions"]["ambiguity_markers"] = 99
        out = spec_facts.validate_findings(_F5, parsed)
        self.assertEqual(out["dimensions"]["ambiguity_markers"], 0)
        self.assertEqual(out["ambiguity_markers"], 0)

    def test_legacy_string_dimensions_untouched(self):
        parsed = {
            "score": 82,
            "cross_consistency": "FAIL",
            "cross_consistency_detail": "legacy detail",
            "dimensions": {"scenario_coverage": "spec.md:1 缺口",
                           "field_completeness": "ok",
                           "ambiguity_markers": 0},
            "structured": False,
            "cross_contradictions": [],
        }
        out = spec_facts.validate_findings(_F5, parsed)
        self.assertFalse(out["structured"])
        self.assertEqual(out["dropped"], [])
        self.assertEqual(out["score"], 82)
        self.assertEqual(out["cross_consistency"], "FAIL")
        self.assertEqual(out["cross_consistency_detail"], "legacy detail")
        self.assertEqual(out["dimensions"],
                         {"scenario_coverage": "spec.md:1 缺口",
                          "field_completeness": "ok",
                          "ambiguity_markers": 0})


class TestMergeSamples(unittest.TestCase):
    def _checked(self, gaps=None, contradictions=None, verdicts=None):
        return spec_facts.validate_findings(
            _F5, _parsed(gaps=gaps, contradictions=contradictions,
                         verdicts=verdicts))

    def test_worst_verdict_and_gap_union_with_one_recomputed_score(self):
        strong = self._checked()
        weak_api = self._checked(gaps={"api_contract": [{
            "line": 44, "quote": "扫描该目标箱", "claim": "缺失败响应"}]})

        out = spec_facts.merge_findings(_F5, [strong, weak_api])

        self.assertTrue(out["structured"])
        self.assertEqual(out["verdicts"]["api_contract"], "weak")
        self.assertEqual(out["verdicts"]["scenario_coverage"], "strong")
        self.assertEqual(out["score"], 85)
        self.assertEqual(out["cross_consistency"], "PASS")
        self.assertEqual(len(out["gap_items"]), 1)
        self.assertIn("spec.md:44", out["dimensions"]["api_contract"])
        self.assertEqual(out["sample_scores"], [100, 85])

    def test_distinct_gap_dimensions_union_and_both_penalties_apply(self):
        sample1 = self._checked(gaps={"scenario_coverage": [{
            "line": 14, "quote": "扫描越库箱作为源",
            "claim": "缺异常分支"}]})
        sample2 = self._checked(gaps={"api_contract": [{
            "line": 44, "quote": "扫描该目标箱",
            "claim": "缺失败响应"}]})

        out = spec_facts.merge_findings(_F5, [sample1, sample2])

        self.assertEqual(out["verdicts"]["scenario_coverage"], "weak")
        self.assertEqual(out["verdicts"]["api_contract"], "weak")
        self.assertEqual(out["score"], 70)
        self.assertEqual(len(out["gap_items"]), 2)
        self.assertIn("spec.md:14", out["dimensions"]["scenario_coverage"])
        self.assertIn("spec.md:44", out["dimensions"]["api_contract"])

    def test_duplicate_gaps_dedupe_by_dimension_line_and_claim(self):
        gap = {"line": 14, "quote": "扫描越库箱作为源",
               "claim": "缺异常分支"}
        sample1 = self._checked(gaps={"scenario_coverage": [gap]})
        sample2 = self._checked(gaps={"scenario_coverage": [
            dict(gap, quote="扫描越库箱")]})

        out = spec_facts.merge_findings(_F5, [sample1, sample2])

        self.assertEqual(len(out["gap_items"]), 1)
        self.assertEqual(out["score"], 85)

    def test_duplicate_contradictions_dedupe_by_evidence(self):
        cc1 = {"lines": [48, 44], "quotes": ["DFT_RCV_LOC", "扫描该目标箱"],
               "detail": "spec.md:48 与 :44 矛盾"}
        cc2 = {"lines": [44, 48], "quotes": ["扫描该目标箱", "DFT_RCV_LOC"],
               "detail": "反过来表述同一矛盾"}
        sample1 = self._checked(contradictions=[cc1])
        sample2 = self._checked(contradictions=[cc2])

        out = spec_facts.merge_findings(_F5, [sample1, sample2])

        self.assertEqual(out["cross_consistency"], "FAIL")
        self.assertEqual(len(out["cross_contradictions"]), 1)
        self.assertEqual(out["cross_consistency_detail"],
                         "spec.md:48 与 :44 矛盾")
        self.assertEqual(out["score"], 85)

    def test_both_clean_samples_pass_at_100(self):
        out = spec_facts.merge_findings(_F5, [self._checked(), self._checked()])
        self.assertEqual(out["score"], 100)
        self.assertEqual(out["cross_consistency"], "PASS")
        self.assertEqual(out["gap_items"], [])
        self.assertEqual(out["cross_contradictions"], [])

    def test_mixed_structured_and_legacy_is_a_format_error(self):
        structured = self._checked()
        legacy = spec_facts.validate_findings(_F5, {
            "score": 95, "cross_consistency": "PASS",
            "dimensions": {}, "structured": False,
            "cross_contradictions": [],
        })
        with self.assertRaisesRegex(ValueError, "Output format error"):
            spec_facts.merge_findings(_F5, [legacy, structured])

    def test_legacy_samples_take_lower_score_and_any_cross_fail(self):
        def legacy(score, cross=None, detail=None):
            return spec_facts.validate_findings(_F5, {
                "score": score, "cross_consistency": cross,
                "cross_consistency_detail": detail,
                "dimensions": {"scenario_coverage": f"legacy {score}"},
                "structured": False, "cross_contradictions": [],
            })

        out = spec_facts.merge_findings(
            _F5, [legacy(95, "PASS"), legacy(95, "FAIL", "a vs b")])
        self.assertFalse(out["structured"])
        self.assertEqual(out["score"], 85)
        self.assertEqual(out["cross_consistency"], "FAIL")
        self.assertEqual(out["cross_consistency_detail"], "a vs b")
        self.assertEqual(out["sample_scores"], [95, 95])


class TestDeterministicScore(unittest.TestCase):
    def _checked(self, verdicts, contradictions=None, spec=_F5):
        parsed = _parsed(verdicts=verdicts)
        if contradictions:
            parsed["cross_contradictions"] = contradictions
        return spec_facts.validate_findings(spec, parsed)

    def test_all_strong_is_100(self):
        out = self._checked({k: "strong" for k in spec_facts.SCORED_DIMENSIONS})
        self.assertEqual(out["score"], 100)

    def test_all_adequate_is_fail_band(self):
        out = self._checked({k: "adequate" for k in spec_facts.SCORED_DIMENSIONS})
        self.assertEqual(out["score"], 56)

    def test_single_adequate_is_fail_band(self):
        verdicts = {k: "strong" for k in spec_facts.SCORED_DIMENSIONS}
        verdicts["scenario_coverage"] = "adequate"
        out = self._checked(verdicts)
        self.assertEqual(out["score"], 89)

    def test_any_weak_is_fail_band(self):
        verdicts = {k: "strong" for k in spec_facts.SCORED_DIMENSIONS}
        verdicts["scenario_coverage"] = "weak"
        out = self._checked(verdicts)
        self.assertEqual(out["score"], 85)

    def test_any_missing_is_fail_band(self):
        verdicts = {k: "strong" for k in spec_facts.SCORED_DIMENSIONS}
        verdicts["api_contract"] = "missing"
        out = self._checked(verdicts)
        self.assertEqual(out["score"], 60)

    def test_hard_floor_caps_empty_spec_at_89(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "spec.md")
            with open(path, "w") as f:
                f.write("# Empty\n\nno scenarios here\n")
            out = self._checked(
                {k: "strong" for k in spec_facts.SCORED_DIMENSIONS}, spec=path)
        self.assertTrue(out["hard_floor"])
        self.assertEqual(out["score"], 89)


if __name__ == "__main__":
    unittest.main()
