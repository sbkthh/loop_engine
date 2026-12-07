"""Tests for phase0.py — worktree creation, requirement init, full setup flow."""

import sys
import os
import json
import tempfile
import subprocess
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from phase0 import (create_worktree, init_requirement, setup_requirement,
                    add_project_to_requirement, init_from_prd)
from state import StateManager
import registry


def _make_repo(path):
    """Repo whose master is pushed to a bare origin — create_worktree
    baselines on origin/master, so tests need a real origin to fetch."""
    os.makedirs(path)
    subprocess.run(["git", "init", "-q", "-b", "master"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=path)
    subprocess.run(["git", "config", "user.name", "T"], cwd=path)
    with open(os.path.join(path, "README.md"), "w") as f:
        f.write("# Test\n")
    subprocess.run(["git", "add", "."], cwd=path)
    subprocess.run(["git", "commit", "-q", "-m", "init"],
                   cwd=path, capture_output=True)
    subprocess.run(["git", "init", "-q", "--bare", path + "-remote.git"],
                   check=True)
    subprocess.run(["git", "remote", "add", "origin", path + "-remote.git"],
                   cwd=path, check=True)
    subprocess.run(["git", "push", "-q", "origin", "master"],
                   cwd=path, capture_output=True, check=True)


class TestCreateWorktree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.source = os.path.join(self.tmp.name, "source")
        _make_repo(self.source)

    def tearDown(self):
        self.tmp.cleanup()

    def test_worktree_success(self):
        target = os.path.join(self.tmp.name, "wt")
        success, msg = create_worktree(self.source, target, "test-change")
        self.assertTrue(success)
        self.assertTrue(os.path.exists(target))
        result = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=target, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "feature/test-change")

    def test_worktree_syncs_local_qoder_config(self):
        """worktree add only materializes tracked files; the source repo's
        git-ignored .qoder/ (engine reads .qoder/AGENTS.md there) must be
        carried over or every fresh worktree loses the test command."""
        qoder = os.path.join(self.source, ".qoder")
        os.makedirs(qoder)
        with open(os.path.join(qoder, "AGENTS.md"), "w") as f:
            f.write("mvn clean test -Dcustom=1\n")
        target = os.path.join(self.tmp.name, "wt-qoder")
        success, msg = create_worktree(self.source, target, "test-change")
        self.assertTrue(success, msg)
        copied = os.path.join(target, ".qoder", "AGENTS.md")
        self.assertTrue(os.path.exists(copied))
        with open(copied) as f:
            self.assertEqual(f.read(), "mvn clean test -Dcustom=1\n")

    def test_worktree_without_source_qoder(self):
        target = os.path.join(self.tmp.name, "wt-no-qoder")
        success, msg = create_worktree(self.source, target, "test-change")
        self.assertTrue(success, msg)
        self.assertFalse(os.path.exists(os.path.join(target, ".qoder")))

    def test_hung_fetch_is_bounded_and_falls_back_to_the_existing_baseline(self):
        """The fetch is the one network call in registration: an unreachable
        origin must cost a bounded wait and a warning, not a hung registration."""
        from unittest import mock
        real, seen = subprocess.run, {}

        def fake(argv, **kw):
            if argv[:2] == ["git", "fetch"]:
                seen["timeout"] = kw.get("timeout")
                raise subprocess.TimeoutExpired(argv, kw.get("timeout") or 0)
            return real(argv, **kw)

        target = os.path.join(self.tmp.name, "wt-hung")
        with mock.patch("phase0.subprocess.run", side_effect=fake):
            success, msg = create_worktree(self.source, target, "test-change")
        self.assertTrue(seen["timeout"], "fetch ran without a timeout")
        self.assertTrue(success, msg)
        self.assertIn("fetch 失败", msg)
        self.assertTrue(os.path.exists(target))

    def test_worktree_not_git_repo(self):
        non_git = os.path.join(self.tmp.name, "notgit")
        os.makedirs(non_git)
        target = os.path.join(self.tmp.name, "wt2")
        success, msg = create_worktree(non_git, target, "test-change")
        self.assertFalse(success)
        self.assertTrue(len(msg) > 0)

    def test_worktree_baselines_on_origin_master_not_head(self):
        """Regression: the old HEAD-based version silently inherited whatever
        branch the source repo had checked out (test line / stale master)."""
        with open(os.path.join(self.source, "m2.txt"), "w") as f:
            f.write("m2\n")
        subprocess.run(["git", "add", "."], cwd=self.source)
        subprocess.run(["git", "commit", "-q", "-m", "m2"],
                       cwd=self.source, capture_output=True)
        subprocess.run(["git", "push", "-q", "origin", "master"],
                       cwd=self.source, capture_output=True, check=True)
        # source HEAD now sits on an older side branch; origin/master is ahead
        subprocess.run(["git", "checkout", "-q", "-b", "test-line", "HEAD~1"],
                       cwd=self.source, check=True)
        target = os.path.join(self.tmp.name, "wt-baseline")
        success, msg = create_worktree(self.source, target, "test-change")
        self.assertTrue(success, msg)

        def rev(repo, ref):
            return subprocess.run(["git", "rev-parse", ref], cwd=repo,
                                  capture_output=True, text=True).stdout.strip()

        self.assertEqual(rev(target, "HEAD"),
                         rev(self.source, "origin/master"))
        self.assertNotEqual(rev(target, "HEAD"), rev(self.source, "HEAD"))
        self.assertTrue(os.path.exists(os.path.join(target, "m2.txt")))

    def _upstream_merge(self, repo, branch):
        return subprocess.run(
            ["git", "config", "--get", f"branch.{branch}.merge"],
            cwd=repo, capture_output=True, text=True).stdout.strip()

    def test_new_branch_tracks_its_own_remote_branch_not_master(self):
        """`worktree add -b … origin/master` makes git set the new branch's
        upstream to origin/master (branch.autoSetupMerge), so `git pull` merges
        master into the feature branch and git's own push hint aims at master."""
        target = os.path.join(self.tmp.name, "wt-upstream")
        success, msg = create_worktree(self.source, target, "test-change")
        self.assertTrue(success, msg)
        self.assertEqual(self._upstream_merge(target, "feature/test-change"),
                         "refs/heads/feature/test-change")
        pushed = subprocess.run(
            ["git", "ls-remote", "--heads", "origin", "feature/test-change"],
            cwd=target, capture_output=True, text=True).stdout.strip()
        self.assertTrue(pushed, "branch was not pushed to origin")

    def test_failed_push_never_leaves_the_branch_tracking_master(self):
        """Offline registration must still yield a worktree, but a branch
        pointing at origin/master is a live mis-push/mis-pull hazard."""
        from unittest import mock
        real = subprocess.run

        def fake(argv, **kw):
            if argv[:2] == ["git", "push"]:
                raise subprocess.TimeoutExpired(argv, kw.get("timeout") or 0)
            return real(argv, **kw)

        target = os.path.join(self.tmp.name, "wt-nopush")
        with mock.patch("phase0.subprocess.run", side_effect=fake):
            success, msg = create_worktree(self.source, target, "test-change")
        self.assertTrue(success, msg)
        self.assertNotEqual(self._upstream_merge(target, "feature/test-change"),
                            "refs/heads/master")
        self.assertIn("推送", msg)

    def test_existing_remote_branch_is_adopted_without_force_push(self):
        """Re-adding a project reuses a branch name that already exists on the
        remote with other commits: adopt it as upstream, never overwrite it."""
        branch = "feature/test-change"
        subprocess.run(["git", "push", "-q", "origin", f"master:{branch}"],
                       cwd=self.source, capture_output=True, check=True)
        clone = os.path.join(self.tmp.name, "other-dev")
        subprocess.run(["git", "clone", "-q", "-b", branch,
                        self.source + "-remote.git", clone], check=True)
        subprocess.run(["git", "config", "user.email", "o@o.com"], cwd=clone)
        subprocess.run(["git", "config", "user.name", "O"], cwd=clone)
        with open(os.path.join(clone, "other.txt"), "w") as f:
            f.write("other dev work\n")
        subprocess.run(["git", "add", "."], cwd=clone, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "other"],
                       cwd=clone, capture_output=True, check=True)
        subprocess.run(["git", "push", "-q", "origin", branch],
                       cwd=clone, capture_output=True, check=True)
        def remote_tip():
            return subprocess.run(
                ["git", "--git-dir", self.source + "-remote.git",
                 "rev-parse", f"refs/heads/{branch}"],
                capture_output=True, text=True).stdout.strip()

        before = remote_tip()
        target = os.path.join(self.tmp.name, "wt-existing")
        success, msg = create_worktree(self.source, target, "test-change")
        self.assertTrue(success, msg)
        self.assertEqual(self._upstream_merge(target, branch),
                         f"refs/heads/{branch}")
        self.assertEqual(remote_tip(), before, "remote branch was overwritten")

    def test_worktree_requires_origin_master(self):
        """A repo without origin/master fails loudly instead of silently
        baselining on HEAD."""
        local_only = os.path.join(self.tmp.name, "local-only")
        os.makedirs(local_only)
        subprocess.run(["git", "init", "-q", "-b", "master"],
                       cwd=local_only, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"],
                       cwd=local_only)
        subprocess.run(["git", "config", "user.name", "T"], cwd=local_only)
        with open(os.path.join(local_only, "a.txt"), "w") as f:
            f.write("a\n")
        subprocess.run(["git", "add", "."], cwd=local_only)
        subprocess.run(["git", "commit", "-q", "-m", "init"],
                       cwd=local_only, capture_output=True)
        success, msg = create_worktree(local_only,
                                       os.path.join(self.tmp.name, "wt-x"),
                                       "c")
        self.assertFalse(success)
        self.assertIn("origin/master", msg)


class TestInitRequirement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_creates_state_and_openspec(self):
        root = self.tmp.name
        result = init_requirement(root)
        self.assertTrue(os.path.exists(result["state_path"]))
        self.assertTrue(os.path.exists(result["openspec_dir"]))
        self.assertIsNone(result["context_path"])

    def test_init_with_context(self):
        root = self.tmp.name
        context = {"databases": {"uat": {"host": "10.0.0.1"}}}
        result = init_requirement(root, context=context)
        self.assertIsNotNone(result["context_path"])
        self.assertTrue(os.path.exists(result["context_path"]))
        with open(result["context_path"]) as f:
            loaded = json.load(f)
        self.assertEqual(loaded["databases"]["uat"]["host"], "10.0.0.1")


class TestSetupRequirement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._original_path = registry.REGISTRY_PATH
        registry.REGISTRY_PATH = os.path.join(self.tmp.name, "requirements.json")

        self.src_a = os.path.join(self.tmp.name, "proj-a")
        self.src_b = os.path.join(self.tmp.name, "proj-b")
        for src in (self.src_a, self.src_b):
            _make_repo(src)

    def tearDown(self):
        registry.REGISTRY_PATH = self._original_path
        self.tmp.cleanup()

    def test_multi_project_flow(self):
        root = os.path.join(self.tmp.name, "requirement-root")
        result = setup_requirement("test-req", root, "chg-1",
                                  [("proj-a", self.src_a), ("proj-b", self.src_b)])
        self.assertNotIn("error", result)
        self.assertTrue(os.path.exists(os.path.join(root, "proj-a")))
        self.assertTrue(os.path.exists(os.path.join(root, "proj-b")))
        self.assertTrue(os.path.exists(os.path.join(root, ".loop", "state.json")))
        entry = registry.find_requirement("test-req")
        self.assertIsNotNone(entry)
        self.assertEqual(len(entry["projects"]), 2)

    def test_single_project(self):
        root = os.path.join(self.tmp.name, "single-root")
        result = setup_requirement("single-req", root, "chg-2",
                                  [("proj-a", self.src_a)])
        self.assertNotIn("error", result)
        self.assertTrue(os.path.exists(os.path.join(root, "proj-a")))
        self.assertTrue(os.path.exists(os.path.join(root, ".loop", "state.json")))
        self.assertTrue(os.path.exists(os.path.join(root, "openspec")))
        entry = registry.find_requirement("single-req")
        self.assertIsNotNone(entry)
        self.assertEqual(len(entry["projects"]), 1)

    def test_duplicate_requirement_name(self):
        root = os.path.join(self.tmp.name, "dup-root")
        setup_requirement("dup-req", root, "chg-3", [("proj-a", self.src_a)])
        result = setup_requirement("dup-req", root, "chg-4", [("proj-a", self.src_a)])
        self.assertIn("error", result)

    def test_add_project_full_flow(self):
        root = os.path.join(self.tmp.name, "add-root")
        result = setup_requirement("add-req", root, "chg-5",
                                   [("proj-a", self.src_a)])
        self.assertNotIn("error", result)
        added = add_project_to_requirement("add-req", "proj-c", self.src_b)
        self.assertNotIn("error", added)
        self.assertEqual(added["project"], "proj-c")
        self.assertTrue(os.path.exists(added["worktree"]))
        self.assertEqual(added["branch"], "feature/chg-5")  # inherited from proj-a
        entry = registry.find_requirement("add-req")
        self.assertEqual(len(entry["projects"]), 2)
        self.assertEqual(entry["projects"][1]["name"], "proj-c")
        self.assertEqual(entry["projects"][1]["branch"], "feature/chg-5")
        branch = subprocess.run(["git", "branch", "--show-current"],
                                cwd=added["worktree"],
                                capture_output=True, text=True)
        self.assertEqual(branch.stdout.strip(), "feature/chg-5")

    def test_add_project_explicit_branch(self):
        root = os.path.join(self.tmp.name, "add-root2")
        setup_requirement("add-req2", root, "chg-6", [("proj-a", self.src_a)])
        added = add_project_to_requirement("add-req2", "proj-c", self.src_b,
                                           branch="feature/custom")
        self.assertNotIn("error", added)
        self.assertEqual(added["branch"], "feature/custom")
        entry = registry.find_requirement("add-req2")
        self.assertEqual(entry["projects"][1]["branch"], "feature/custom")

    def test_add_project_unknown_requirement(self):
        result = add_project_to_requirement("ghost", "proj-c", self.src_b)
        self.assertIn("error", result)

    def test_add_project_duplicate(self):
        root = os.path.join(self.tmp.name, "add-root3")
        setup_requirement("add-req3", root, "chg-7",
                          [("proj-a", self.src_a), ("proj-b", self.src_b)])
        result = add_project_to_requirement("add-req3", "proj-b", self.src_a)
        self.assertIn("error", result)

    def test_add_project_existing_target_dir(self):
        root = os.path.join(self.tmp.name, "add-root4")
        setup_requirement("add-req4", root, "chg-8", [("proj-a", self.src_a)])
        os.makedirs(os.path.join(root, "occupied"))
        result = add_project_to_requirement("add-req4", "occupied", self.src_b)
        self.assertIn("error", result)


class TestInitFromPrdProjectRoot(unittest.TestCase):
    """Bug β regression: PRD-registered modules must not stay at "." —
    resolve_project_root in discovery is gated on `key not in state`, so
    an unbound default sticks forever."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_registry = registry.REGISTRY_PATH
        registry.REGISTRY_PATH = os.path.join(self.tmp.name, "requirements.json")
        self.src_a = os.path.join(self.tmp.name, "proj-a")
        self.src_b = os.path.join(self.tmp.name, "proj-b")
        for src in (self.src_a, self.src_b):
            _make_repo(src)
        self.prd = os.path.join(self.tmp.name, "prd.md")
        with open(self.prd, "w") as f:
            f.write("# PRD\n\n## Inventory\n\ncreate item\n\n## Pricing\n\ncalc\n")

    def tearDown(self):
        registry.REGISTRY_PATH = self._orig_registry
        self.tmp.cleanup()

    def _state(self, root):
        return StateManager(root).load()

    def test_binds_first_worktree_path(self):
        root = os.path.join(self.tmp.name, "req-root")
        result = init_from_prd("req-1", root, "chg-a",
                               [("proj-a", self.src_a),
                                ("proj-b", self.src_b)], self.prd)
        self.assertNotIn("error", result)
        state = self._state(root)
        expected = [os.path.join(root, "proj-a"), os.path.join(root, "proj-b")]
        for key, mod in state["modules"].items():
            # Commit 3: bind-all semantics — every PRD module sees every worktree
            self.assertEqual(mod["project_roots"], expected,
                             f"module {key} not bound to all worktrees")
            # Derived scalar stays first for un-migrated readers
            self.assertEqual(mod["project_root"], expected[0])
            self.assertNotEqual(mod["project_root"], ".")

    def test_no_projects_keeps_dot_sentinel(self):
        root = os.path.join(self.tmp.name, "req-root-nop")
        # empty projects list → worktree loop skipped, modules default to "."
        result = init_from_prd("req-nop", root, "chg-nop", [], self.prd)
        self.assertNotIn("error", result)
        state = self._state(root)
        self.assertTrue(state["modules"], "expected modules to be registered")
        for mod in state["modules"].values():
            self.assertEqual(mod["project_roots"], ["."])
            self.assertEqual(mod["project_root"], ".")


if __name__ == '__main__':
    unittest.main()
