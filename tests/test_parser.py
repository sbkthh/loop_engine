"""Tests for parser.py — all output format parsing (JSON only)."""

import json
import sys
import os
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parser import (
    parse_maker_output, parse_checker_output,
    parse_score, parse_classify_change, parse_code_review, parse,
)


class TestParseMakerOutputStep0(unittest.TestCase):
    def test_step0_success(self):
        text = ('{"status": "SUCCESS", '
                '"plan_path": "plans/cross-dock-v2/dashboard-plan.md"}')
        result = parse_maker_output(text)
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['plan_path'],
                         'plans/cross-dock-v2/dashboard-plan.md')
        self.assertEqual(result['mode'], 'step0')

    def test_step0_failed(self):
        text = '{"status": "FAILED"}'
        result = parse_maker_output(text)
        self.assertEqual(result['status'], 'FAILED')
        self.assertIsNone(result['plan_path'])


class TestParseMakerOutputStep1Red(unittest.TestCase):
    def test_step1_red_confirmed(self):
        text = ('{"status": "SUCCESS", '
                '"tdd_red_evidence": {"test_files_written": '
                '["/src/test/FooTest.java", "/src/test/BarTest.java"], '
                '"red_test_output": "Tests run: 2, Failures: 2, Errors: 0, Skipped: 0\\n'
                '[ERROR] FooTest.testCreate()", '
                '"red_confirmed": true, "tdd_skip": false}}')
        result = parse_maker_output(text)
        self.assertEqual(result['mode'], 'step1_red')
        self.assertEqual(result['status'], 'SUCCESS')
        evidence = result['tdd_red_evidence']
        self.assertEqual(len(evidence['test_files_written']), 2)
        self.assertTrue(evidence['red_confirmed'])
        self.assertIsNotNone(evidence['red_test_output'])

    def test_step1_red_not_confirmed(self):
        text = ('{"status": "FAILED", '
                '"tdd_red_evidence": {"test_files_written": '
                '["/src/test/FooTest.java"], '
                '"red_test_output": "Tests run: 1, Failures: 0, Errors: 1", '
                '"red_confirmed": false, "tdd_skip": false}}')
        result = parse_maker_output(text)
        self.assertFalse(result['tdd_red_evidence']['red_confirmed'])

    def test_step1_red_tdd_skip(self):
        text = ('{"status": "SUCCESS", '
                '"tdd_red_evidence": {"test_files_written": [], '
                '"red_test_output": "Tests run: 19, Failures: 0, Errors: 0\\nBUILD SUCCESS", '
                '"red_confirmed": true, "tdd_skip": true}}')
        result = parse_maker_output(text)
        evidence = result['tdd_red_evidence']
        self.assertTrue(evidence['tdd_skip'])
        self.assertEqual(evidence['test_files_written'], [])


class TestParseMakerOutputStep2Green(unittest.TestCase):
    def test_step2_success(self):
        text = ('{"status": "SUCCESS", '
                '"files_created": ["/src/main/Foo.java", "/src/main/Bar.java"], '
                '"files_modified": ["/src/main/Baz.java"], '
                '"plan_path": "/abs/plan.md", '
                '"test_results": {"class_name": "FooTest", "total": 5, '
                '"passed": 5, "failed": 0, "errors": 0}, '
                '"blockers": "none", "human_decisions": 0}')
        result = parse_maker_output(text)
        self.assertEqual(result['mode'], 'step2_green')
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(len(result['files_created']), 2)
        self.assertEqual(len(result['files_modified']), 1)
        self.assertEqual(result['test_results']['total'], 5)
        self.assertEqual(result['test_results']['passed'], 5)
        self.assertIsNone(result['blockers'])
        self.assertEqual(result['human_decisions'], 0)

    def test_step2_partial(self):
        text = ('{"status": "PARTIAL", '
                '"files_created": ["/src/main/Foo.java"], '
                '"files_modified": [], '
                '"plan_path": "/abs/plan.md", '
                '"test_results": {"class_name": "FooTest", "total": 5, '
                '"passed": 3, "failed": 2, "errors": 0}, '
                '"blockers": "some dependency issue", "human_decisions": 2}')
        result = parse_maker_output(text)
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual(result['blockers'], 'some dependency issue')
        self.assertEqual(result['human_decisions'], 2)


class TestParseMakerOutputFixMode(unittest.TestCase):
    def test_fix_mode(self):
        text = ('{"status": "SUCCESS", '
                '"fixed_items": ["Missing field \'skuCode\' in Entity", '
                '"Method signature mismatch"], '
                '"remaining_items": [], '
                '"build_result": "BUILD SUCCESS"}')
        result = parse_maker_output(text)
        self.assertEqual(result['mode'], 'fix')
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(len(result['fixed_items']), 2)
        self.assertEqual(len(result['remaining_items']), 0)
        self.assertEqual(result['build_result'], 'BUILD SUCCESS')

    def test_fix_mode_requires_build_result(self):
        text = ('{"status": "SUCCESS", '
                '"fixed_items": ["fixed something"], '
                '"remaining_items": []}')
        with self.assertRaises(ValueError) as ctx:
            parse_maker_output(text)
        self.assertIn('build_result', str(ctx.exception))

    def test_fix_mode_carries_declared_files(self):
        text = ('{"status": "SUCCESS", '
                '"fixed_items": ["NPE on null header"], '
                '"remaining_items": [], '
                '"files_created": ["/src/test/FooTest.java"], '
                '"files_modified": ["/src/main/Foo.java"], '
                '"build_result": "BUILD SUCCESS"}')
        result = parse_maker_output(text)
        self.assertEqual(result['mode'], 'fix')
        self.assertEqual(result['files_created'], ['/src/test/FooTest.java'])
        self.assertEqual(result['files_modified'], ['/src/main/Foo.java'])

    def test_fix_mode_without_declared_files_still_parses(self):
        """申报是可见性记账，不是新的硬契约：缺它的既有修复输出不能被拒收。"""
        text = ('{"status": "SUCCESS", "fixed_items": [], '
                '"remaining_items": [], "build_result": "BUILD SUCCESS"}')
        result = parse_maker_output(text)
        self.assertEqual(result['files_created'], [])
        self.assertEqual(result['files_modified'], [])


class TestParseCheckerOutput(unittest.TestCase):
    def test_consistent(self):
        text = ('{"status": "CONSISTENT", "discrepancy_count": 0, '
                '"hard_error_count": 0, "soft_warning_count": 0, '
                '"info_count": 0, "discrepancies": [], '
                '"test_results": {"class_name": "FooTest", "total": 5, '
                '"passed": 5, "failed": 0, "errors": 0}, '
                '"coverage": {"tested": 3, "total": 3}}')
        result = parse_checker_output(text)
        self.assertEqual(result['status'], 'CONSISTENT')
        self.assertEqual(result['hard_error_count'], 0)
        self.assertEqual(result['coverage']['tested'], 3)
        self.assertEqual(result['coverage']['total'], 3)

    def test_inconsistent(self):
        text = ('{"status": "INCONSISTENT", "discrepancy_count": 2, '
                '"hard_error_count": 1, "soft_warning_count": 1, '
                '"info_count": 0, '
                '"discrepancies": ['
                '{"severity": "HARD_ERROR", "type": "A", '
                '"description": "Entity missing field \'skuCode\' (spec L42) — Foo.java:88"}, '
                '{"severity": "SOFT_WARNING", "type": "B", '
                '"description": "Method signature mismatch — Bar.java:15"}'
                '], '
                '"test_results": {"class_name": "FooTest", "total": 5, '
                '"passed": 3, "failed": 2, "errors": 0}, '
                '"coverage": {"tested": 2, "total": 3}}')
        result = parse_checker_output(text)
        self.assertEqual(result['status'], 'INCONSISTENT')
        self.assertEqual(result['hard_error_count'], 1)
        self.assertEqual(result['soft_warning_count'], 1)
        self.assertEqual(len(result['discrepancies']), 2)
        self.assertEqual(result['discrepancies'][0]['severity'], 'HARD_ERROR')
        self.assertEqual(result['discrepancies'][0]['type'], 'A')
        self.assertEqual(result['coverage']['tested'], 2)

    def test_discrepancy_with_hyphenated_types(self):
        text = ('{"status": "CONSISTENT", "discrepancy_count": 4, '
                '"hard_error_count": 0, "soft_warning_count": 1, '
                '"info_count": 3, '
                '"discrepancies": ['
                '{"severity": "SOFT_WARNING", "type": "scenario-coverage", '
                '"description": "Summary 场景\\"日期格式错误\\"无对应测试方法"}, '
                '{"severity": "INFO", "type": "spec-prose", '
                '"description": "spec.md:30 数据源残留"}, '
                '{"severity": "INFO", "type": "field-mapping", '
                '"description": "crossFlag 列位置"}, '
                '{"severity": "INFO", "type": "plan-drift", '
                '"description": "plan 未更新"}'
                ']}')
        result = parse_checker_output(text)
        self.assertEqual(len(result['discrepancies']), 4)
        first = result['discrepancies'][0]
        self.assertEqual(first['severity'], 'SOFT_WARNING')
        self.assertEqual(first['type'], 'scenario-coverage')
        self.assertEqual(result['soft_warning_count'], 1)
        self.assertEqual(result['info_count'], 3)

    def test_discrepancy_with_multiword_type(self):
        text = ('{"status": "INCONSISTENT", "discrepancy_count": 2, '
                '"hard_error_count": 0, "soft_warning_count": 1, '
                '"info_count": 1, '
                '"discrepancies": ['
                '{"severity": "SOFT_WARNING", "type": "test-coverage / plan deviation", '
                '"description": "Plan TDD table T7 mandates a direct test, '
                'implementation is correct"}, '
                '{"severity": "INFO", "type": "dual-write nuance", '
                '"description": "update() writes only new fields"}'
                ']}')
        result = parse_checker_output(text)
        self.assertEqual(len(result['discrepancies']), 2)
        soft = result['discrepancies'][0]
        self.assertEqual(soft['severity'], 'SOFT_WARNING')
        self.assertEqual(soft['type'], 'test-coverage / plan deviation')
        self.assertEqual(soft['description'],
                         'Plan TDD table T7 mandates a direct test, '
                         'implementation is correct')


class TestParseScore(unittest.TestCase):
    def test_pass(self):
        result = parse_score('{"score": 92, "cross_consistency": "PASS"}')
        self.assertEqual(result['score'], 92)
        self.assertEqual(result['cross_consistency'], 'PASS')

    def test_fail(self):
        result = parse_score('{"score": 75, "cross_consistency": "FAIL"}')
        self.assertEqual(result['score'], 75)
        self.assertEqual(result['cross_consistency'], 'FAIL')

    def test_keeps_cross_consistency_detail(self):
        result = parse_score(
            '{"score": 82, "cross_consistency": "FAIL", '
            '"cross_consistency_detail": "spec.md:342 依赖 callbackType，'
            ':338 请求体表未定义"}')
        self.assertEqual(result['cross_consistency_detail'],
                         'spec.md:342 依赖 callbackType，:338 请求体表未定义')

    def test_cross_detail_absent_is_none(self):
        result = parse_score('{"score": 92, "cross_consistency": "PASS"}')
        self.assertIsNone(result['cross_consistency_detail'])

    def test_non_string_cross_detail_becomes_none(self):
        """LLM output is a trust boundary: a dict must not land in state.json,
        and must not raise either — a SCORE raise becomes a commit_error."""
        result = parse_score(
            '{"score": 80, "cross_consistency": "FAIL", '
            '"cross_consistency_detail": {"a": 1}}')
        self.assertIsNone(result['cross_consistency_detail'])
        self.assertEqual(result['score'], 80)


class TestParseStructuredScore(unittest.TestCase):
    def _dims(self, **overrides):
        dims = {
            "scenario_coverage": {"verdict": "strong", "gaps": []},
            "field_completeness": {"verdict": "strong", "gaps": []},
            "api_contract": {"verdict": "strong", "gaps": []},
            "exception_coverage": {"verdict": "strong", "gaps": []},
        }
        dims.update(overrides)
        return dims

    def _json(self, dims=None, cross=None, **extra):
        payload = {"dimensions": dims if dims is not None else self._dims()}
        if cross is not None:
            payload["cross_contradictions"] = cross
        payload.update(extra)
        return json.dumps(payload, ensure_ascii=False)

    def test_structured_without_score_parses(self):
        result = parse_score(self._json())
        self.assertTrue(result["structured"])
        self.assertIsNone(result["score"])
        self.assertEqual(result["cross_contradictions"], [])

    def test_structured_accepts_gaps_and_contradictions(self):
        dims = self._dims(scenario_coverage={
            "verdict": "weak",
            "gaps": [{"line": 14, "quote": "扫描越库箱", "claim": "缺场景"}],
        })
        cross = [{"lines": [48, 44], "quotes": ["DFT_RCV_LOC", "扫描该目标箱"],
                  "detail": "spec.md:48 与 :44 矛盾"}]
        result = parse_score(self._json(dims=dims, cross=cross))
        self.assertTrue(result["structured"])
        self.assertEqual(len(result["cross_contradictions"]), 1)

    def test_invalid_verdict_is_format_error(self):
        dims = self._dims(api_contract={"verdict": "ok", "gaps": []})
        with self.assertRaises(ValueError) as cm:
            parse_score(self._json(dims=dims))
        self.assertIn("Output format error", str(cm.exception))

    def test_strong_with_gaps_is_format_error(self):
        dims = self._dims(field_completeness={
            "verdict": "strong",
            "gaps": [{"line": 1, "quote": "x", "claim": "y"}],
        })
        with self.assertRaises(ValueError) as cm:
            parse_score(self._json(dims=dims))
        self.assertIn("strong but has gaps", str(cm.exception))

    def test_weak_without_gaps_is_format_error(self):
        dims = self._dims(scenario_coverage={"verdict": "weak", "gaps": []})
        with self.assertRaises(ValueError) as cm:
            parse_score(self._json(dims=dims))
        self.assertIn("weak but has no gaps", str(cm.exception))

    def test_missing_dimension_is_format_error(self):
        dims = self._dims()
        del dims["api_contract"]
        with self.assertRaises(ValueError) as cm:
            parse_score(self._json(dims=dims))
        self.assertIn("dimensions.api_contract is missing", str(cm.exception))

    def test_contradiction_needs_two_sides(self):
        cross = [{"lines": [48], "quotes": ["DFT_RCV_LOC"],
                  "detail": "single side"}]
        with self.assertRaises(ValueError) as cm:
            parse_score(self._json(cross=cross))
        self.assertIn(">=2 integers", str(cm.exception))


class TestParseClassifyChange(unittest.TestCase):
    def test_lightweight(self):
        result = parse_classify_change('{"magnitude": "轻量", "reason": "typo fix"}')
        self.assertEqual(result['magnitude'], '轻量')

    def test_heavy(self):
        result = parse_classify_change('{"magnitude": "重量"}')
        self.assertEqual(result['magnitude'], '重量')


class TestParseCodeReview(unittest.TestCase):
    def test_json_format(self):
        text = ('{"issues": [{"severity": "critical", '
                '"text": "null pointer risk in line 42"}, '
                '{"severity": "important", '
                '"text": "missing test for edge case"}, '
                '{"severity": "minor", '
                '"text": "naming convention"}]}')
        result = parse_code_review(text)
        self.assertEqual(result['critical'], 1)
        self.assertEqual(result['important'], 1)
        self.assertEqual(result['minor'], 1)

    def test_no_issues(self):
        result = parse_code_review('{"issues": []}')
        self.assertEqual(result['critical'], 0)
        self.assertEqual(result['issues'], [])


class TestParseDispatcher(unittest.TestCase):
    def test_dispatch_score(self):
        result = parse('{"score": 90}', "SCORE")
        self.assertEqual(result['score'], 90)

    def test_dispatch_checker(self):
        text = ('{"status": "CONSISTENT", "discrepancy_count": 0, '
                '"hard_error_count": 0, "soft_warning_count": 0, '
                '"info_count": 0, "discrepancies": []}')
        result = parse(text, "CHECKER")
        self.assertEqual(result['status'], 'CONSISTENT')


class TestJsonOutput(unittest.TestCase):
    def test_maker_step0_json(self):
        text = '{"status": "SUCCESS", "plan_path": "/abs/plan.md"}'
        result = parse_maker_output(text)
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['plan_path'], '/abs/plan.md')
        self.assertEqual(result['mode'], 'step0')

    def test_maker_step1_red_json(self):
        text = ('{"status": "SUCCESS", "plan_path": "/abs/plan.md", '
                '"tdd_red_evidence": {"test_files_written": ["/t/FooTest.java"], '
                '"red_test_output": "Tests run: 2, Failures: 2", '
                '"red_confirmed": true, "tdd_skip": false}}')
        result = parse_maker_output(text)
        self.assertEqual(result['mode'], 'step1_red')
        ev = result['tdd_red_evidence']
        self.assertEqual(ev['test_files_written'], ['/t/FooTest.java'])
        self.assertTrue(ev['red_confirmed'])
        self.assertFalse(ev['tdd_skip'])

    def test_maker_step2_green_json(self):
        text = ('{"status": "SUCCESS", "plan_path": "/abs/plan.md", '
                '"files_created": ["/s/Foo.java"], "files_modified": [], '
                '"test_results": {"class_name": "FooTest", "total": 7, '
                '"passed": 7, "failed": 0, "errors": 0}, '
                '"blockers": "none", "human_decisions": 0}')
        result = parse_maker_output(text)
        self.assertEqual(result['mode'], 'step2_green')
        self.assertEqual(result['files_created'], ['/s/Foo.java'])
        self.assertEqual(result['test_results']['passed'], 7)
        self.assertIsNone(result['blockers'])

    def test_maker_fix_json(self):
        text = ('{"status": "SUCCESS", "fixed_items": ["fixed a"], '
                '"remaining_items": [], '
                '"build_result": "BUILD SUCCESS"}')
        result = parse_maker_output(text)
        self.assertEqual(result['mode'], 'fix')
        self.assertEqual(result['fixed_items'], ['fixed a'])
        self.assertEqual(result['build_result'], 'BUILD SUCCESS')

    def test_json_inside_markdown_fence(self):
        text = ('Some reasoning text.\n\n```json\n'
                '{"score": 92, "cross_consistency": "PASS", '
                '"dimensions": {"scenario_coverage": "strong"}}\n```\n')
        result = parse_score(text)
        self.assertEqual(result['score'], 92)
        self.assertEqual(result['cross_consistency'], 'PASS')

    def test_score_json_validation(self):
        with self.assertRaises(ValueError) as ctx:
            parse_score('{"cross_consistency": "PASS"}')
        self.assertIn('Output format error', str(ctx.exception))
        self.assertIn('score', str(ctx.exception))

    def test_classify_json(self):
        result = parse_classify_change('{"magnitude": "重量", "reason": "new API"}')
        self.assertEqual(result['magnitude'], '重量')

    def test_classify_json_invalid_magnitude(self):
        with self.assertRaises(ValueError) as ctx:
            parse_classify_change('{"magnitude": "medium"}')
        self.assertIn('Output format error', str(ctx.exception))

    def test_checker_json_counts_must_match(self):
        bad = ('{"status": "INCONSISTENT", "discrepancy_count": 2, '
               '"hard_error_count": 1, "soft_warning_count": 0, '
               '"info_count": 0, '
               '"discrepancies": [{"severity": "HARD_ERROR", "type": "t", '
               '"description": "a"}]}')
        with self.assertRaises(ValueError) as ctx:
            parse_checker_output(bad)
        self.assertIn('Output format error', str(ctx.exception))
        self.assertIn('discrepancy_count', str(ctx.exception))

    def test_checker_json_invalid_severity(self):
        bad = ('{"status": "INCONSISTENT", "discrepancy_count": 1, '
               '"hard_error_count": 0, "soft_warning_count": 0, '
               '"info_count": 1, '
               '"discrepancies": [{"severity": "WARN", "type": "t", '
               '"description": "a"}]}')
        with self.assertRaises(ValueError) as ctx:
            parse_checker_output(bad)
        self.assertIn('Output format error', str(ctx.exception))
        self.assertIn('severity', str(ctx.exception))

    def test_checker_json_full(self):
        text = ('{"status": "INCONSISTENT", "discrepancy_count": 1, '
                '"hard_error_count": 1, "soft_warning_count": 0, '
                '"info_count": 0, '
                '"discrepancies": [{"severity": "HARD_ERROR", '
                '"type": "test-coverage", '
                '"description": "src/Foo.java:42 missing method"}], '
                '"test_results": {"class_name": "FooTest", "total": 7, '
                '"passed": 7, "failed": 0, "errors": 0}, '
                '"coverage": {"tested": 5, "total": 6}}')
        result = parse_checker_output(text)
        self.assertEqual(result['status'], 'INCONSISTENT')
        self.assertEqual(result['hard_error_count'], 1)
        self.assertEqual(result['discrepancies'][0]['severity'], 'HARD_ERROR')
        self.assertEqual(result['discrepancies'][0]['description'],
                         'src/Foo.java:42 missing method')
        self.assertEqual(result['test_results']['passed'], 7)
        self.assertEqual(result['coverage'], {'tested': 5, 'total': 6})

    def test_checker_json_zero_discrepancies(self):
        text = ('{"status": "CONSISTENT", "discrepancy_count": 0, '
                '"hard_error_count": 0, "soft_warning_count": 0, '
                '"info_count": 0, "discrepancies": []}')
        result = parse_checker_output(text)
        self.assertEqual(result['status'], 'CONSISTENT')
        self.assertEqual(result['discrepancies'], [])
        self.assertEqual(result['soft_warning_count'], 0)

    def test_review_json(self):
        text = ('{"issues": [{"severity": "critical", '
                '"text": "src/A.java:1 bug"}, '
                '{"severity": "minor", "text": "src/B.java:2 nit"}]}')
        result = parse_code_review(text)
        self.assertEqual(result['critical'], 1)
        self.assertEqual(result['minor'], 1)
        self.assertEqual(result['important'], 0)
        self.assertEqual(result['issues'][0]['text'], 'src/A.java:1 bug')

    def test_review_json_empty(self):
        result = parse_code_review('{"issues": []}')
        self.assertEqual(result['critical'], 0)
        self.assertEqual(result['issues'], [])

    def test_review_json_invalid_severity(self):
        with self.assertRaises(ValueError) as ctx:
            parse_code_review('{"issues": [{"severity": "major", "text": "x"}]}')
        self.assertIn('Output format error', str(ctx.exception))

    def test_legacy_text_returns_none(self):
        """Old text blocks now return None (format support removed)."""
        text = ("---CHECKER_OUTPUT---\nSTATUS: INCONSISTENT\n"
                "DISCREPANCY_COUNT: 1\nHARD_ERROR_COUNT: 1\n"
                "SOFT_WARNING_COUNT: 0\nINFO_COUNT: 0\n"
                "DISCREPANCIES:\n  1. [HARD_ERROR] [test] missing\n"
                "---END_CHECKER_OUTPUT---")
        self.assertIsNone(parse_checker_output(text))

    def test_garbage_returns_none(self):
        """Non-JSON garbage returns None from all parsers."""
        self.assertIsNone(parse_maker_output("whatever"))
        self.assertIsNone(parse_score("whatever"))
        self.assertIsNone(parse_classify_change("whatever"))
        self.assertIsNone(parse_code_review("whatever"))


if __name__ == '__main__':
    unittest.main()