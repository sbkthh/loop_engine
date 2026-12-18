"""Phase 1: structured decision log + gray-draft decision trail."""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import decisions
from state import StateManager


class TestDecisionLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.path = os.path.join(self.root, ".loop", "decisions.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_assigns_id_timestamp_and_private_mode(self):
        first = decisions.append(self.root, {
            "source": "ai_elicited",
            "type": "business_rule",
            "question": "超收是否允许？",
            "chosen": "不允许",
        })
        second = decisions.append(self.root, {
            "source": "user_initiated",
            "question": "范围仅广州仓",
            "chosen": "仅广州 C0011",
        })

        self.assertEqual(first["id"], "d-0001")
        self.assertEqual(second["id"], "d-0002")
        self.assertTrue(first["ts"])
        self.assertEqual(first["status"], "decided")
        self.assertTrue(first["blocking"])
        self.assertEqual(first["options"], [])
        self.assertEqual(first["refs"], [])
        self.assertEqual(second["type"], "other")
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

        loaded = decisions.load(self.root)
        self.assertEqual([r["id"] for r in loaded], ["d-0001", "d-0002"])
        self.assertEqual(loaded[0]["question"], "超收是否允许？")
        self.assertEqual(loaded[1]["chosen"], "仅广州 C0011")

    def test_rejects_invalid_enums_without_writing(self):
        with self.assertRaises(ValueError):
            decisions.append(self.root, {"source": "guess", "chosen": "x"})
        with self.assertRaises(ValueError):
            decisions.append(self.root, {"source": "ai_elicited",
                                         "type": "weird", "chosen": "x"})
        with self.assertRaises(ValueError):
            decisions.append(self.root, {"source": "ai_elicited",
                                         "status": "pending", "chosen": "x"})
        self.assertFalse(os.path.exists(self.path))

    def test_load_skips_blank_and_malformed_lines(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n")
            f.write("not json\n")
            f.write("[]\n")
            f.write(json.dumps({"id": "d-0009", "source": "ai_assumption",
                                "chosen": "沿用旧规则"}) + "\n")
        loaded = decisions.load(self.root)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["id"], "d-0009")

    def test_load_missing_file_is_empty(self):
        self.assertEqual(decisions.load(self.root), [])

    def test_clips_long_text(self):
        saved = decisions.append(self.root, {
            "source": "ai_elicited",
            "question": "问" * (decisions.MAX_TEXT + 50),
            "note": "注" * (decisions.MAX_TEXT + 50),
            "chosen": "A",
        })
        self.assertEqual(len(saved["question"]), decisions.MAX_TEXT)
        self.assertEqual(len(saved["note"]), decisions.MAX_TEXT)

    def test_summarize_counts_by_source_type_status_and_via(self):
        records = [
            {"source": "ai_elicited", "type": "scope", "status": "decided",
             "blocking": True, "via": "cli"},
            {"source": "ai_elicited", "type": "scope", "status": "decided",
             "blocking": False, "via": ""},
            {"source": "ai_assumption", "type": "other", "status": "assumed",
             "blocking": False, "via": "cli"},
        ]
        summary = decisions.summarize(records)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["blocking"], 1)
        self.assertEqual(summary["non_blocking"], 2)
        self.assertEqual(summary["by_source"]["ai_elicited"], 2)
        self.assertEqual(summary["by_source"]["ai_assumption"], 1)
        self.assertEqual(summary["by_source"]["user_initiated"], 0)
        self.assertEqual(summary["by_type"]["scope"], 2)
        self.assertEqual(summary["by_status"]["decided"], 2)
        self.assertEqual(summary["by_via"]["cli"], 2)
        self.assertEqual(summary["by_via"]["unknown"], 1)


class TestGrayDecisionTrail(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.sm = StateManager(self.root)
        state = self.sm.init_state()
        state["gray_drafts"] = [{
            "id": 7,
            "module": "change/mod",
            "type_label": "精度",
            "summary": "行号引用漂移",
            "status": "pending",
        }]
        state["modules"] = {"change/mod": {"spec_hash": "abc123"}}
        self.sm.save(state)

    def tearDown(self):
        self.tmp.cleanup()

    def test_accept_marks_draft_and_appends_decision(self):
        from machine import resolve_gray_draft

        ok, _ = resolve_gray_draft(self.sm, 7, "accept", via="cli")
        self.assertTrue(ok)

        draft = self.sm.load()["gray_drafts"][0]
        self.assertEqual(draft["status"], "accepted")
        self.assertTrue(draft.get("decided_at"))

        records = decisions.load(self.root)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["source"], "implementation_discovery")
        self.assertEqual(rec["type"], "other")
        self.assertEqual(rec["module"], "change/mod")
        self.assertEqual(rec["question"], "行号引用漂移")
        self.assertEqual(rec["options"], ["accept", "reject"])
        self.assertEqual(rec["chosen"], "accepted")
        self.assertEqual(rec["status"], "decided")
        self.assertTrue(rec["blocking"])
        self.assertEqual(rec["spec_hash"], "abc123")
        self.assertEqual(rec["via"], "cli")
        self.assertEqual(rec["refs"], ["gray_draft:7"])
        self.assertIn("精度", rec["note"])

    def test_reject_records_rejected(self):
        from machine import resolve_gray_draft

        ok, _ = resolve_gray_draft(self.sm, 7, "reject")
        self.assertTrue(ok)
        rec = decisions.load(self.root)[0]
        self.assertEqual(rec["chosen"], "rejected")
        self.assertEqual(rec["via"], "")

    def test_already_decided_does_not_append_twice(self):
        from machine import resolve_gray_draft

        self.assertTrue(resolve_gray_draft(self.sm, 7, "accept")[0])
        self.assertFalse(resolve_gray_draft(self.sm, 7, "accept")[0])
        self.assertEqual(len(decisions.load(self.root)), 1)

    def test_log_write_failure_does_not_block_decision(self):
        from machine import resolve_gray_draft
        os.makedirs(os.path.join(self.root, ".loop", "decisions.jsonl"))

        ok, msg = resolve_gray_draft(self.sm, 7, "accept")
        self.assertTrue(ok)
        self.assertIn("接受", msg)
        self.assertEqual(self.sm.load()["gray_drafts"][0]["status"],
                         "accepted")

    def test_locked_refusal_does_not_append(self):
        import fcntl
        from machine import resolve_gray_draft

        lock = os.path.join(self.root, ".loop", "lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            ok, _ = resolve_gray_draft(self.sm, 7, "accept")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertFalse(ok)
        self.assertEqual(decisions.load(self.root), [])


class TestDecisionsCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_resolve_draft_cli_passes_channel(self):
        import cli
        with mock.patch("machine.resolve_gray_draft",
                        return_value=(True, "已接受草稿 1")) as resolve, \
                mock.patch.object(sys, "argv", [
                    "loop_engine", "resolve-draft", "1", "accept",
                    "--root", self.root]), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main()
        self.assertEqual(resolve.call_args.kwargs.get("via"), "cli")

    def test_decisions_cli_json_and_limit(self):
        import cli
        decisions.append(self.root, {"source": "ai_elicited",
                                     "question": "Q1", "chosen": "A"})
        decisions.append(self.root, {"source": "ai_assumption",
                                     "question": "Q2", "chosen": "B"})
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", [
                "loop_engine", "decisions", "--root", self.root,
                "--json", "--limit", "1"]), \
                contextlib.redirect_stdout(buf):
            cli.main()
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["stats"]["total"], 2)
        self.assertEqual(len(payload["decisions"]), 1)
        self.assertEqual(payload["decisions"][0]["question"], "Q2")

    def test_decisions_cli_human_output(self):
        import cli
        decisions.append(self.root, {"source": "ai_elicited",
                                     "question": "Q1", "chosen": "A"})
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", [
                "loop_engine", "decisions", "--root", self.root]), \
                contextlib.redirect_stdout(buf):
            cli.main()
        out = buf.getvalue()
        self.assertIn("Decisions: 1", out)
        self.assertIn("ai_elicited=1", out)
        self.assertIn("d-0001", out)


class TestDecisionAddCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, argv, stdin_text=None):
        import cli
        buf = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, "argv", argv))
            stack.enter_context(contextlib.redirect_stdout(buf))
            if stdin_text is not None:
                stack.enter_context(mock.patch.object(
                    sys, "stdin", io.StringIO(stdin_text)))
            cli.main()
        return buf.getvalue()

    def test_add_from_json(self):
        entry = {"module": "c/mod", "source": "ai_elicited",
                 "type": "business_rule", "question": "超收是否允许？",
                 "options": ["允许", "不允许"], "chosen": "不允许",
                 "via": "cli"}
        out = self._run(["loop_engine", "decision-add", "--root", self.root,
                         "--json", json.dumps(entry, ensure_ascii=False)])
        saved = json.loads(out)
        self.assertIsInstance(saved, list)
        self.assertEqual(saved[0]["id"], "d-0001")
        self.assertEqual(saved[0]["chosen"], "不允许")
        self.assertEqual(decisions.load(self.root)[0]["source"],
                         "ai_elicited")

    def test_add_from_file_list_and_stdin(self):
        path = os.path.join(self.root, "batch.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump([
                {"source": "ai_elicited", "question": "Q1", "chosen": "A"},
                {"source": "ai_assumption", "status": "assumed",
                 "question": "Q2", "chosen": "B"},
            ], f, ensure_ascii=False)
        out = self._run(["loop_engine", "decision-add", "--root", self.root,
                         "--file", path])
        saved = json.loads(out)
        self.assertEqual([r["id"] for r in saved], ["d-0001", "d-0002"])
        self.assertEqual(saved[1]["status"], "assumed")

        out = self._run(
            ["loop_engine", "decision-add", "--root", self.root, "--stdin"],
            stdin_text=json.dumps({"source": "user_initiated",
                                   "question": "Q3", "chosen": "C"}))
        self.assertEqual(json.loads(out)[0]["id"], "d-0003")
        self.assertEqual(len(decisions.load(self.root)), 3)

    def test_add_invalid_entry_exits_without_writing(self):
        import cli
        with mock.patch.object(sys, "argv", [
                "loop_engine", "decision-add", "--root", self.root,
                "--json", json.dumps({"source": "guess", "chosen": "A"})]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(decisions.load(self.root), [])


if __name__ == "__main__":
    unittest.main()
