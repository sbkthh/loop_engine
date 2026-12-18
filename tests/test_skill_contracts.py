"""Phase 2 skill contracts: intake/recon, decision packet, guardrails."""

import os
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILLS = os.path.join(REPO_ROOT, "skills")


def _read(name):
    with open(os.path.join(SKILLS, name, "SKILL.md"), encoding="utf-8") as f:
        return f.read()


class TestGrillMeSkill(unittest.TestCase):
    def test_structured_intake_and_decision_packet(self):
        text = _read("grill-me")
        for needle in ("spec-intake.md", "coverage matrix",
                       "decision packet", "spec_audit.py",
                       "ai_assumption", "decision-add",
                       "explicit confirmation"):
            self.assertIn(needle, text)

    def test_modes_and_guardrails_preserved(self):
        text = _read("grill-me")
        self.assertIn("ONE", text)
        self.assertIn("WeCom", text)
        self.assertIn("spec.md", text)
        self.assertIn("state.json", text)
        self.assertIn("Never", text)


class TestPrdToSpecSkill(unittest.TestCase):
    def test_recon_intake_and_audit_before_finalize(self):
        text = _read("prd-to-spec")
        for needle in ("../grill-me/SKILL.md", "spec-intake.md",
                       "spec_audit.py", "decision packet",
                       "openspec instructions", "prd_summary.json"):
            self.assertIn(needle, text)

    def test_existing_bootstrap_contracts_retained(self):
        text = _read("prd-to-spec")
        for needle in ("openspec new change", "applyRequires",
                       "Do NOT modify `.loop/prd_summary.json`",
                       "Never overwrite an existing artifact"):
            self.assertIn(needle, text)


class TestSpecSessionSkill(unittest.TestCase):
    def test_decision_flow_integrated_without_dropping_guardrails(self):
        text = _read("spec-session")
        for needle in ("spec-intake.md", "decision-add", "grill-me",
                       "one", "batch", "explicit confirmation",
                       "loop_engine score"):
            self.assertIn(needle, text)


class TestRequirementRegisterSkill(unittest.TestCase):
    def test_keeps_spec_session_link_and_grill_flow(self):
        text = _read("requirement-register")
        self.assertIn("../spec-session/SKILL.md", text)
        self.assertIn("grill-me", text)
        self.assertIn("spec-intake.md", text)


if __name__ == "__main__":
    unittest.main()
