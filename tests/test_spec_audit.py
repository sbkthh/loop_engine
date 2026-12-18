"""Deterministic pre-finalization spec audit (facts + consistency)."""

import json
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import spec_audit  # noqa: E402

CLEAN = (
    "### Requirement: 正常\n"
    "- 本仓系统参数 `GREEN_CHANNEL_RCV_TRACEID_CTRL2` 开启且非绿通时，"
    "SHALL 放行。\n"
    "#### Scenario: 绿通放行\n"
    "- **WHEN** 本仓 `GREEN_CHANNEL_RCV_TRACEID_CTRL2` 开启且非绿通\n"
    "- **THEN** 系统允许收货\n"
)

CONFLICT = (
    "### Requirement: 时序\n"
    "采集判定已在扫描跟踪号前完成。\n"
    "采集判定应在扫描跟踪号后执行。\n"
)


class TestSpecAudit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, content):
        path = os.path.join(self.root, "spec.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def test_clean_spec_reports_facts_and_no_findings(self):
        data = spec_audit.audit(self._write(CLEAN))
        self.assertEqual(data["facts"]["line_count"], 5)
        self.assertEqual(data["facts"]["requirement_count"], 1)
        self.assertEqual(data["facts"]["scenario_count"], 1)
        self.assertEqual(data["facts"]["ambiguity_markers"], 0)
        self.assertEqual(data["findings"], [])
        self.assertTrue(data["consistent"])

    def test_conflict_spec_reports_finding_and_formatted_text(self):
        data = spec_audit.audit(self._write(CONFLICT))
        self.assertFalse(data["consistent"])
        self.assertEqual([f["kind"] for f in data["findings"]],
                         ["timing_conflict"])
        text = spec_audit.format_report(data)
        self.assertIn("Consistency: 1 finding", text)
        self.assertIn("timing_conflict", text)

    def test_missing_spec_fails(self):
        with self.assertRaises(SystemExit):
            spec_audit.audit(os.path.join(self.root, "absent.md"))


if __name__ == "__main__":
    unittest.main()
