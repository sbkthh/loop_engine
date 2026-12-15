"""Regression-set integrity + offline replay dry-run + summary metrics."""

import os
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import score_replay  # noqa: E402


class TestScoreReplayFixtures(unittest.TestCase):
    def test_all_fixtures_match_manifest_md5(self):
        cases = score_replay.load_cases()
        self.assertGreaterEqual(len(cases), 7)
        for case in cases:
            with self.subTest(case=case["id"]):
                out = score_replay.dry_run(case)
                self.assertTrue(out["md5_matches_manifest"], out)

    def test_dry_run_reports_scenarios_and_facts(self):
        cases = {c["id"]: c for c in score_replay.load_cases()}
        out = score_replay.dry_run(cases["f5ce702f"])
        self.assertEqual(out["line_count"], 198)
        self.assertEqual(out["requirements"], 6)
        self.assertEqual(out["scenarios"], 22)
        self.assertTrue(out["has_spec_facts"])

    def test_long_fixture_present(self):
        cases = {c["id"]: c for c in score_replay.load_cases()}
        out = score_replay.dry_run(cases["3f34dfec"])
        self.assertGreater(out["line_count"], 300)

    def test_baseline_artifact_matches_corpus(self):
        import json
        path = os.path.join(REPO_ROOT, "tests", "fixtures", "score",
                            "baseline.json")
        with open(path, encoding="utf-8") as f:
            baseline = json.load(f)
        corpus_ids = [c["id"] for c in score_replay.load_cases()]
        baseline_ids = [c["id"] for c in baseline["cases"]]
        self.assertEqual(baseline_ids, corpus_ids)
        self.assertEqual(baseline["summary"]["cases"], len(corpus_ids))
        self.assertEqual(
            baseline["summary"]["runs"],
            sum(len(c["runs"]) for c in baseline["cases"]))


class TestSummarize(unittest.TestCase):
    def test_counts_flips_and_errors(self):
        replays = [
            {"id": "a", "runs": [
                {"score": 95, "cross": "PASS", "elapsed": 10,
                 "structured": True, "dropped": 0},
                {"score": 85, "cross": "FAIL", "elapsed": 12,
                 "structured": True, "dropped": 0},
            ]},
            {"id": "b", "runs": [
                {"score": 92, "cross": "PASS", "elapsed": 8,
                 "structured": True, "dropped": 0},
                {"error": "timeout", "elapsed": 600},
            ]},
        ]
        out = score_replay.summarize(replays)
        self.assertEqual(out["runs"], 4)
        self.assertEqual(out["errors"], 1)
        self.assertEqual(out["pass_runs"], 2)
        self.assertEqual(out["flip_cases"], ["a"])
        self.assertEqual(out["varying_score_cases"], ["a"])


if __name__ == "__main__":
    unittest.main()
