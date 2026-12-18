"""Offline baseline metrics for spec convergence and human decisions."""

import datetime
import json
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import decisions  # noqa: E402
import spec_metrics  # noqa: E402

SYNC = 1_800_000_000  # epoch seconds, whole minute
START = SYNC - 10 * 86400


class TestSpecMetrics(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        loop = os.path.join(self.root, ".loop")
        os.makedirs(os.path.join(loop, "backup"))
        os.makedirs(os.path.join(loop, "synced-specs"))

        prd = os.path.join(loop, "prd_summary.json")
        with open(prd, "w", encoding="utf-8") as f:
            json.dump({"change_id": "c"}, f)
        os.utime(prd, (START, START))

        state = {
            "modules": {
                "c/mod": {
                    "change_id": "c",
                    "module_name": "mod",
                    "status": "SYNCED",
                    "last_synced": "2027-01-15T16:00:00",
                },
                "c/other": {
                    "change_id": "c",
                    "module_name": "other",
                    "status": "DRAFT",
                    "last_synced": None,
                },
            },
            "audit_trail": [{
                "date": datetime.datetime.fromtimestamp(SYNC)
                .strftime("%Y-%m-%d %H:%M"),
                "module": "c/mod",
                "change": "READY->SYNCED",
            }],
        }
        with open(os.path.join(loop, "state.json"), "w", encoding="utf-8") as f:
            json.dump(state, f)

        self._backup("mod", START + 100, "# spec A\n")
        self._backup("mod", START + 200, "# spec A\n")
        self._backup("mod", START + 300, "# spec B\n")
        self._backup("mod", SYNC + 100, "# spec C\n")
        self._snapshot("mod", SYNC, "# spec B\n")

        decisions.append(self.root, {
            "module": "c/mod", "source": "implementation_discovery",
            "type": "other", "question": "gray", "chosen": "accepted",
            "blocking": True,
        })
        decisions.append(self.root, {
            "module": "c/mod", "source": "ai_elicited",
            "type": "scope", "question": "q", "chosen": "A",
            "blocking": True,
        })

    def tearDown(self):
        self.tmp.cleanup()

    def _backup(self, module, ts, text):
        path = os.path.join(self.root, ".loop", "backup",
                            f"spec-{module}-{ts}.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def _snapshot(self, module, ts, text):
        path = os.path.join(self.root, ".loop", "synced-specs",
                            f"spec-{module}-{ts}.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_collect_counts_pre_and_post_sync_versions(self):
        out = spec_metrics.collect(self.root)
        mod = out["modules"]["c/mod"]

        self.assertEqual(mod["pre_sync_backup_files"], 3)
        self.assertEqual(mod["pre_sync_unique_versions"], 2)
        self.assertEqual(mod["post_sync_backup_files"], 1)
        self.assertEqual(mod["post_sync_unique_versions"], 1)
        self.assertEqual(mod["synced_snapshots"], 1)
        self.assertEqual(mod["first_synced_source"], "audit_trail")
        self.assertAlmostEqual(mod["days_to_first_sync"], 10.0, places=2)

    def test_collect_groups_decisions_by_module(self):
        out = spec_metrics.collect(self.root)
        mod = out["modules"]["c/mod"]
        self.assertEqual(mod["decisions"]["total"], 2)
        self.assertEqual(mod["decisions"]["by_source"]["ai_elicited"], 1)
        self.assertEqual(out["decisions"]["total"], 2)

    def test_module_filter_accepts_name_or_key(self):
        by_name = spec_metrics.collect(self.root, module="mod")
        self.assertEqual(list(by_name["modules"]), ["c/mod"])
        by_key = spec_metrics.collect(self.root, module="c/mod")
        self.assertEqual(list(by_key["modules"]), ["c/mod"])

    def test_first_sync_falls_back_to_synced_snapshot(self):
        state_path = os.path.join(self.root, ".loop", "state.json")
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
        state["audit_trail"] = []
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)
        out = spec_metrics.collect(self.root, module="mod")
        self.assertEqual(out["modules"]["c/mod"]["first_synced_source"],
                         "synced_snapshot")


if __name__ == "__main__":
    unittest.main()
