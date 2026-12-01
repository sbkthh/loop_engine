"""Tests for spec_utils.py — spec hashing and normalization."""

import hashlib
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from spec_utils import (compute_spec_hash, compute_spec_norm_hash,
                        normalize_spec,
                        count_plan_existing_claims,
                        read_maker_test_command,
                        read_checker_test_command,
                        coerce_roots, resolve_project_root,
                        resolve_project_roots,
                        read_test_commands,
                        read_checker_test_commands,
                        read_maker_test_commands,
                        read_synced_test_commands)
import spec_utils


class TestNormalizeSpec(unittest.TestCase):
    def test_html_comment_stripped(self):
        a = normalize_spec("# T\n\n## S\n\n<!-- note -->\n1. x\n")
        b = normalize_spec("# T\n\n## S\n\n1. x\n")
        self.assertEqual(a, b)

    def test_multiline_html_comment_stripped(self):
        a = normalize_spec("# T\n<!--\nmulti\nline\n-->\n## S\n")
        b = normalize_spec("# T\n## S\n")
        self.assertEqual(a, b)

    def test_crlf_and_trailing_whitespace_normalized(self):
        a = normalize_spec("# T\r\n\r\n## S\r\n1. x  \r\n")
        b = normalize_spec("# T\n\n## S\n1. x\n")
        self.assertEqual(a, b)

    def test_surrounding_blank_lines_trimmed(self):
        a = normalize_spec("\n\n# T\n\n## S\n\n\n")
        b = normalize_spec("# T\n\n## S\n")
        self.assertEqual(a, b)

    def test_prose_change_not_normalized_away(self):
        self.assertNotEqual(normalize_spec("# T\n\n1. create item\n"),
                            normalize_spec("# T\n\n1. create item quickly\n"))


class TestSpecHashes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "spec.md")
        self.base = "# Test\n\n## Scenarios\n\n1. Create item\n"
        with open(self.path, "w") as f:
            f.write(self.base)

    def tearDown(self):
        self.tmp.cleanup()

    def test_raw_hash_changes_norm_hash_stable_on_comment(self):
        raw_before = compute_spec_hash(self.path)
        with open(self.path, "a") as f:
            f.write("\n<!-- review note -->\n")
        self.assertNotEqual(compute_spec_hash(self.path), raw_before)
        expected = hashlib.md5(
            normalize_spec(self.base).encode("utf-8")).hexdigest()
        self.assertEqual(compute_spec_norm_hash(self.path), expected)

    def test_substantive_change_alters_norm_hash(self):
        with open(self.path, "a") as f:
            f.write("\n## New Scenario\n")
        expected = hashlib.md5(
            normalize_spec(self.base).encode("utf-8")).hexdigest()
        self.assertNotEqual(compute_spec_norm_hash(self.path), expected)

    def test_missing_file_returns_none(self):
        missing = os.path.join(self.tmp.name, "nope.md")
        self.assertIsNone(compute_spec_hash(missing))
        self.assertIsNone(compute_spec_norm_hash(missing))


class TestPlanExistingClaimCount(unittest.TestCase):
    """count_plan_existing_claims feeds the gap_audit completeness check."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _plan(self, text):
        path = os.path.join(self.root, "plan.md")
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_count_existing_claims(self):
        path = self._plan(
            "- C1: 已有，见 Foo.java:2\n"
            "- C2: 无需变更，见 Foo.java:3\n"
            "- C3: 新增方法\n")
        self.assertEqual(count_plan_existing_claims(path), 2)

    def test_missing_plan_file(self):
        missing = os.path.join(self.root, "missing.md")
        self.assertEqual(count_plan_existing_claims(missing), 0)


if __name__ == "__main__":
    unittest.main()


class TestMakerTestCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        for m in ("mod-a", "mod-b"):
            os.makedirs(os.path.join(self.root, m, "src/main/java"))
        self.plan = os.path.join(self.root, "plan.md")
        with open(self.plan, "w", encoding="utf-8") as f:
            f.write("- 改 mod-a/src/main/java/Foo.java\n"
                    "- 测 mod-b/src/test/java/FooTest.java\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_scopes_to_plan_modules_and_keeps_clean(self):
        self.assertEqual(
            read_maker_test_command("mvn clean test", self.root, self.plan),
            "mvn clean test -pl mod-a,mod-b -am")

    def test_relative_plan_resolved_against_root(self):
        self.assertEqual(
            read_maker_test_command("mvn clean test", self.root, "plan.md"),
            "mvn clean test -pl mod-a,mod-b -am")

    def test_missing_plan_falls_back(self):
        self.assertEqual(
            read_maker_test_command("mvn clean test", self.root, None),
            "mvn clean test")
        self.assertEqual(
            read_maker_test_command(
                "mvn clean test", self.root,
                os.path.join(self.root, "nope.md")),
            "mvn clean test")

    def test_nonexistent_module_dir_filtered_out(self):
        with open(self.plan, "w", encoding="utf-8") as f:
            f.write("- 改 ghost/src/main/java/Foo.java\n")
        self.assertEqual(
            read_maker_test_command("mvn clean test", self.root, self.plan),
            "mvn clean test")

    def test_already_scoped_cmd_untouched(self):
        self.assertEqual(
            read_maker_test_command(
                "mvn clean test -pl mod-a -am", self.root, self.plan),
            "mvn clean test -pl mod-a -am")


class TestCoerceRoots(unittest.TestCase):
    """Commit 1 helper: canonical project_root(s) normalizer."""

    def test_none_becomes_unbound_sentinel(self):
        self.assertEqual(coerce_roots(None), ["."])

    def test_scalar_promoted_to_list(self):
        self.assertEqual(coerce_roots("./kunhe-wms"), ["./kunhe-wms"])

    def test_list_dedup_preserves_order(self):
        self.assertEqual(coerce_roots(["./b", "./a", "./b"]), ["./b", "./a"])

    def test_blank_and_non_string_entries_collapse(self):
        self.assertEqual(coerce_roots(["", "  ", None]), ["."])

    def test_empty_list_becomes_sentinel(self):
        self.assertEqual(coerce_roots([]), ["."])


class TestResolveProjectRootMappingShape(unittest.TestCase):
    """resolve_project_root tolerates scalar- and list-valued
    module_to_project entries; list resolves to first project (M1 shim,
    plural resolver comes in Commit 4)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "kunhe-wms"))
        os.makedirs(os.path.join(self.root, "opc-sna"))
        self._orig = spec_utils.registry.list_requirements

    def tearDown(self):
        spec_utils.registry.list_requirements = self._orig
        self.tmp.cleanup()

    def _stub(self, mapping_value):
        spec_utils.registry.list_requirements = lambda: [{
            "root": self.root,
            "projects": [{"name": "kunhe-wms"}, {"name": "opc-sna"}],
            "module_to_project": {"inventory": mapping_value},
        }]

    def test_scalar_mapping_still_resolves(self):
        self._stub("kunhe-wms")
        self.assertEqual(
            resolve_project_root(self.root, "inventory"),
            os.path.join(self.root, "kunhe-wms"))

    def test_list_mapping_resolves_to_first(self):
        self._stub(["opc-sna", "kunhe-wms"])
        self.assertEqual(
            resolve_project_root(self.root, "inventory"),
            os.path.join(self.root, "opc-sna"))

    def test_empty_list_falls_back_to_module_name(self):
        # empty list means "no explicit project mapping"; the resolver
        # then treats the module name itself as the project name, matching
        # pre-multi-repo behavior.
        self._stub([])
        self.assertIsNone(resolve_project_root(self.root, "inventory"))


class TestCheckerTestCommandRepoRoot(unittest.TestCase):
    """Bug α regression: -pl scoping must be computed against the OWNING
    REPO root, not the requirement root. Requirement-root callers used to
    strip <req_root>/ and get the repo name as the first segment."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.req_root = self.tmp.name
        self.repo = os.path.join(self.req_root, "kunhe-wms")
        os.makedirs(os.path.join(self.repo, "inventory-service", "src/main/java"))
        # Real maven modules carry a pom.xml; _module_names only trusts a
        # first segment as a module when it does (or when it does not exist).
        for d in (self.repo, os.path.join(self.repo, "inventory-service")):
            with open(os.path.join(d, "pom.xml"), "w"):
                pass

    def tearDown(self):
        self.tmp.cleanup()

    def test_repo_root_produces_module_name(self):
        files = [os.path.join(
            self.repo, "inventory-service/src/main/java/Foo.java")]
        cmd = read_checker_test_command("mvn clean test", self.repo, files)
        self.assertEqual(cmd, "mvn test -pl inventory-service -am")

    def test_requirement_root_would_yield_repo_name(self):
        # Documents the bug shape: same call but with req_root instead of
        # repo_root produces -pl kunhe-wms (wrong). The fix is on the caller
        # side (directives passes module.project_root, not root_dir).
        files = [os.path.join(
            self.repo, "inventory-service/src/main/java/Foo.java")]
        cmd = read_checker_test_command("mvn clean test", self.req_root, files)
        self.assertEqual(cmd, "mvn test -pl kunhe-wms -am")

    def test_cross_repo_files_are_ignored_when_outside_repo(self):
        # Files belonging to a different repo shouldn't leak into -pl.
        other = os.path.join(self.req_root, "opc-sna/whatever/src/main/java/Bar.java")
        mine = os.path.join(
            self.repo, "inventory-service/src/main/java/Foo.java")
        cmd = read_checker_test_command("mvn clean test", self.repo, [mine, other])
        self.assertEqual(cmd, "mvn test -pl inventory-service -am")

    def test_no_matching_files_omits_pl(self):
        cmd = read_checker_test_command("mvn clean test", self.repo, [])
        self.assertEqual(cmd, "mvn test")


class TestResolveProjectRootsPlural(unittest.TestCase):
    """Commit 4 canonical resolver: returns every bound repo path."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "kunhe-wms"))
        os.makedirs(os.path.join(self.root, "opc-sna"))
        self._orig = spec_utils.registry.list_requirements

    def tearDown(self):
        spec_utils.registry.list_requirements = self._orig
        self.tmp.cleanup()

    def _stub(self, mapping_value, projects=None):
        spec_utils.registry.list_requirements = lambda: [{
            "root": self.root,
            "projects": projects if projects is not None
                        else [{"name": "kunhe-wms"}, {"name": "opc-sna"}],
            "module_to_project": {"inventory": mapping_value},
        }]

    def test_list_mapping_returns_all_repos_in_order(self):
        self._stub(["opc-sna", "kunhe-wms"])
        self.assertEqual(
            resolve_project_roots(self.root, "inventory"),
            [os.path.join(self.root, "opc-sna"),
             os.path.join(self.root, "kunhe-wms")])

    def test_scalar_mapping_returns_single_element_list(self):
        self._stub("kunhe-wms")
        self.assertEqual(
            resolve_project_roots(self.root, "inventory"),
            [os.path.join(self.root, "kunhe-wms")])

    def test_unmapped_module_falls_back_to_module_name(self):
        # no explicit mapping; project named "inventory" doesn't exist
        spec_utils.registry.list_requirements = lambda: [{
            "root": self.root,
            "projects": [{"name": "kunhe-wms"}],
            "module_to_project": {},
        }]
        self.assertEqual(resolve_project_roots(self.root, "inventory"), [])

    def test_source_repo_used_when_worktree_missing(self):
        src = os.path.join(self.tmp.name, "src-kunhe-wms")
        os.makedirs(src)
        spec_utils.registry.list_requirements = lambda: [{
            "root": self.root,
            "projects": [{"name": "ghost-wms", "source": src}],
            "module_to_project": {"inventory": ["ghost-wms"]},
        }]
        self.assertEqual(resolve_project_roots(self.root, "inventory"),
                         [os.path.abspath(src)])

    def test_duplicate_entries_deduped(self):
        self._stub(["kunhe-wms", "kunhe-wms", "opc-sna"])
        self.assertEqual(
            resolve_project_roots(self.root, "inventory"),
            [os.path.join(self.root, "kunhe-wms"),
             os.path.join(self.root, "opc-sna")])


class TestPerRepoCommandHelpers(unittest.TestCase):
    """Commit 4 helpers that fan a single-command API out to per-repo dicts."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.repo_a = os.path.join(self.root, "kunhe-wms")
        self.repo_b = os.path.join(self.root, "opc-sna")
        for repo, mod in ((self.repo_a, "inventory"), (self.repo_b, "consumer")):
            os.makedirs(os.path.join(repo, mod, "src/main/java"))
            with open(os.path.join(repo, mod, "pom.xml"), "w"):
                pass

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_test_executables_names_what_the_environment_lacks(self):
        with unittest.mock.patch("spec_utils.shutil.which", return_value=None):
            self.assertEqual(
                spec_utils.missing_test_executables([self.repo_a, self.repo_b]),
                ["mvn"])

    def test_missing_test_executables_is_empty_when_resolvable(self):
        with unittest.mock.patch("spec_utils.shutil.which",
                                 return_value="/usr/local/bin/mvn"):
            self.assertEqual(
                spec_utils.missing_test_executables([self.repo_a]), [])

    def test_read_test_commands_maps_abs_repo_to_cmd(self):
        cmds = read_test_commands([self.repo_a, self.repo_b])
        self.assertEqual(cmds[os.path.abspath(self.repo_a)], "mvn clean test")
        self.assertEqual(cmds[os.path.abspath(self.repo_b)], "mvn clean test")

    def test_checker_per_repo_buckets_files_by_prefix(self):
        cmd_by_repo = {os.path.abspath(self.repo_a): "mvn clean test",
                       os.path.abspath(self.repo_b): "mvn clean test"}
        files = [
            os.path.join(self.repo_a, "inventory/src/main/java/Foo.java"),
            os.path.join(self.repo_b, "consumer/src/main/java/Bar.java"),
        ]
        out = read_checker_test_commands(cmd_by_repo,
                                         [self.repo_a, self.repo_b], files)
        self.assertEqual(out[os.path.abspath(self.repo_a)],
                         "mvn test -pl inventory -am")
        self.assertEqual(out[os.path.abspath(self.repo_b)],
                         "mvn test -pl consumer -am")

    def test_maker_per_repo_uses_plan_modules(self):
        plan = os.path.join(self.root, "plan.md")
        with open(plan, "w", encoding="utf-8") as f:
            f.write("- 改 inventory/src/main/java/Foo.java\n"
                    "- 改 consumer/src/main/java/Bar.java\n")
        cmd_by_repo = {os.path.abspath(self.repo_a): "mvn clean test",
                       os.path.abspath(self.repo_b): "mvn clean test"}
        out = read_maker_test_commands(cmd_by_repo,
                                       [self.repo_a, self.repo_b], plan)
        # Each repo scopes to the maven modules that exist under it.
        self.assertEqual(out[os.path.abspath(self.repo_a)],
                         "mvn clean test -pl inventory -am")
        self.assertEqual(out[os.path.abspath(self.repo_b)],
                         "mvn clean test -pl consumer -am")


class TestSyncedTestCommands(unittest.TestCase):
    """The final gate runs the change's own modules, not the whole reactor.

    Motivation: cross-dock-dashboard was blocked by WmsDashboardTest, a
    pre-existing environmental red in kunhe-report that the module never
    touched. The gate verifies what changed.
    """

    def setUp(self):
        self.cmd_by_repo = {
            os.path.abspath("/repos/kunhe-report"): "mvn clean test",
            os.path.abspath("/repos/opc-sna"): "mvn clean test",
        }

    def test_only_repos_owning_declared_files_are_planned(self):
        out = read_synced_test_commands(
            self.cmd_by_repo, ["/repos/kunhe-report", "/repos/opc-sna"],
            ["/repos/kunhe-report/kunhe-report-server/src/main/java/X.java"])
        self.assertEqual(out, {os.path.abspath("/repos/kunhe-report"):
                               "mvn clean test -pl kunhe-report-server -am"})

    def test_clean_survives_unlike_the_checker_variant(self):
        # CHECKER may skip clean because GREEN just ran it; the last gate may
        # not — a stale target/ must not be able to reach SYNCED.
        out = read_synced_test_commands(
            self.cmd_by_repo, ["/repos/opc-sna"],
            ["/repos/opc-sna/consumer/src/main/java/Y.java"])
        cmd = out[os.path.abspath("/repos/opc-sna")]
        self.assertIn("clean test", cmd)
        self.assertNotEqual(cmd, "mvn test -pl consumer -am")

    def test_files_outside_every_repo_plan_nothing(self):
        # Empty dict is the caller's signal to fall back to the base command;
        # a module that declares no files must not silently skip the gate.
        self.assertEqual(
            read_synced_test_commands(self.cmd_by_repo,
                                      ["/repos/kunhe-report"],
                                      ["/somewhere/else/a.java"]), {})
        self.assertEqual(
            read_synced_test_commands(self.cmd_by_repo,
                                      ["/repos/kunhe-report"], []), {})

    def test_docs_only_repo_plans_no_run(self):
        # sku-management regression: declared files under <repo>/openspec/
        # (plan/spec markdown) used to scope 'mvn clean test -pl openspec',
        # dying in the reactor ("Could not find the selected project in the
        # reactor: openspec") and falsely blocking the module.
        with tempfile.TemporaryDirectory() as root:
            repo = os.path.join(root, "opc-sna")
            os.makedirs(os.path.join(repo, "openspec/changes/chg/plans"))
            out = read_synced_test_commands(
                {os.path.abspath(repo): "mvn clean test"}, [repo],
                [os.path.join(repo, "openspec/changes/chg/plans/p.md")])
            self.assertEqual(out, {})

    def test_docs_files_do_not_poison_code_module_scoping(self):
        with tempfile.TemporaryDirectory() as root:
            repo = os.path.join(root, "opc-sna")
            os.makedirs(os.path.join(repo, "openspec/changes/chg"))
            os.makedirs(os.path.join(repo, "svc/src/main/java"))
            with open(os.path.join(repo, "svc/pom.xml"), "w"):
                pass
            out = read_synced_test_commands(
                {os.path.abspath(repo): "mvn clean test"}, [repo],
                [os.path.join(repo, "openspec/changes/chg/spec.md"),
                 os.path.join(repo, "svc/src/main/java/Foo.java")])
            self.assertEqual(out, {os.path.abspath(repo):
                                   "mvn clean test -pl svc -am"})


class TestFindSpecBaseline(unittest.TestCase):
    """strategic-stockup-creation regression: prev_spec_hash had content on
    disk all along, but nothing resolved a hash back to a file, so MAKER_STEP0
    diffed the spec against a backup that WAS the spec and reported zero tasks.
    """

    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return hashlib.md5(text.encode("utf-8")).hexdigest()

    def test_resolves_audit_hook_snapshot(self):
        with tempfile.TemporaryDirectory() as data, \
                tempfile.TemporaryDirectory() as root:
            old = self._write(os.path.join(
                data, "spec-snapshots",
                "20260821T181839-48d41cc6-8852-49d1-ae89-3e4d013d746a-m1.md"),
                "19 columns")
            with unittest.mock.patch.object(spec_utils, "DATA_DIR", data):
                got = spec_utils.find_spec_baseline(root, "m1", old)
            self.assertEqual(got, os.path.join(data, "spec-snapshots",
                             "20260821T181839-48d41cc6-8852-49d1-ae89-3e4d013d746a-m1.md"))

    def test_falls_back_to_registration_backup(self):
        with tempfile.TemporaryDirectory() as data, \
                tempfile.TemporaryDirectory() as root:
            old = self._write(os.path.join(
                root, ".loop", "backup", "spec-m1-1789399293.md"), "v1")
            self._write(os.path.join(
                root, ".loop", "backup", "spec-m1-1789399999.md"), "v2")
            with unittest.mock.patch.object(spec_utils, "DATA_DIR", data):
                self.assertEqual(
                    spec_utils.find_spec_baseline(root, "m1", old),
                    os.path.join(root, ".loop", "backup", "spec-m1-1789399293.md"))

    def test_unresolvable_hash_returns_empty(self):
        with tempfile.TemporaryDirectory() as data, \
                tempfile.TemporaryDirectory() as root:
            self._write(os.path.join(
                root, ".loop", "backup", "spec-m1-1.md"), "v2")
            with unittest.mock.patch.object(spec_utils, "DATA_DIR", data):
                self.assertEqual(
                    spec_utils.find_spec_baseline(root, "m1", "deadbeef"), "")

    def test_empty_hash_skips_the_scan(self):
        self.assertEqual(spec_utils.find_spec_baseline("/nope", "m1", ""), "")


def _git(repo, *args):
    import subprocess
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _git_repo(path):
    os.makedirs(path)
    _git(path, "init", "-q", "-b", "master")
    _git(path, "config", "user.email", "t@t.com")
    _git(path, "config", "user.name", "T")
    with open(os.path.join(path, "Foo.java"), "w") as f:
        f.write("class Foo {}\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    return path


class TestWorktreeFingerprint(unittest.TestCase):
    """The fingerprint answers one question for regate: is the code the gate
    would run byte-identical to the code CHECKER and CODE_REVIEW approved?"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(os.path.join(self.tmp.name, "repo"))
        self.base = spec_utils.worktree_fingerprint(self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def _fp(self):
        return spec_utils.worktree_fingerprint(self.repo)

    def test_is_stable_while_nothing_changes(self):
        self.assertTrue(self.base)
        self.assertEqual(self._fp(), self.base)

    def test_changes_with_a_tracked_edit_and_returns_when_reverted(self):
        self._write("Foo.java", "class Foo { int x; }\n")
        self.assertNotEqual(self._fp(), self.base)
        self._write("Foo.java", "class Foo {}\n")
        self.assertEqual(self._fp(), self.base)

    def test_sees_the_content_of_untracked_files(self):
        # maker output is never committed: a new file's bytes are invisible
        # to `git diff`, and a name-only listing misses a later edit to it
        self._write("src/Bar.java", "class Bar {}\n")
        first = self._fp()
        self.assertNotEqual(first, self.base)
        self._write("src/Bar.java", "class Bar { int y; }\n")
        self.assertNotEqual(self._fp(), first)

    def test_changes_with_a_new_commit(self):
        self._write("Foo.java", "class Foo { int x; }\n")
        _git(self.repo, "commit", "-qam", "edit")
        self.assertNotEqual(self._fp(), self.base)

    def test_staging_alone_is_not_a_change(self):
        self._write("Foo.java", "class Foo { int x; }\n")
        unstaged = self._fp()
        _git(self.repo, "add", "Foo.java")
        self.assertEqual(self._fp(), unstaged)

    def test_ignores_what_the_engine_and_its_config_write(self):
        # .qoder/AGENTS.md is where the test command lives: fixing it is the
        # main reason to regate, so it must not count as a code change
        for rel in (".loop/state.json", ".codegraph/db", ".qoder/AGENTS.md",
                    "LOOP_REPORT.md"):
            self._write(rel, "x")
        self.assertEqual(self._fp(), self.base)

    def test_is_none_when_a_nested_repo_hides_its_content(self):
        # git reports a nested repo as one untracked directory and never
        # looks inside: its edits would hash identically. Unknown, not equal.
        _git_repo(os.path.join(self.repo, "nested"))
        self.assertIsNone(self._fp())

    def test_is_none_when_git_cannot_answer(self):
        plain = os.path.join(self.tmp.name, "plain")
        os.makedirs(plain)
        self.assertIsNone(spec_utils.worktree_fingerprint(plain))


class TestRegateRefusal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.repo = _git_repo(os.path.join(self.root, "repo"))
        spec = spec_utils.derive_spec_path("chg", "m", self.root)
        os.makedirs(os.path.dirname(spec))
        with open(spec, "w") as f:
            f.write("# spec\n")
        self.spec = spec
        self.module = {
            "change_id": "chg", "module_name": "m", "status": "BLOCKED",
            "block_kind": "gate_failed", "project_roots": ["repo"],
            "spec_hash": spec_utils.compute_spec_hash(spec),
            "block_fingerprint": {
                self.repo: spec_utils.worktree_fingerprint(self.repo)},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _refusal(self, **overrides):
        return spec_utils.regate_refusal(
            self.root, dict(self.module, **overrides))

    def test_unchanged_gate_block_may_regate(self):
        self.assertIsNone(self._refusal())

    def test_every_gate_kind_may_regate(self):
        for kind in ("gate_error", "gate_timeout", "gate_no_tests",
                     "gate_failed"):
            self.assertIsNone(self._refusal(block_kind=kind), kind)

    def test_quality_blocks_and_guard_must_go_through_the_spec(self):
        for kind in ("checker_exhausted", "review_exhausted", "guard", None):
            self.assertIn("spec", self._refusal(block_kind=kind), kind)

    def test_a_module_that_is_not_blocked_is_refused(self):
        self.assertIn("READY", self._refusal(status="READY"))

    def test_code_changed_after_the_block_is_refused(self):
        with open(os.path.join(self.repo, "Foo.java"), "w") as f:
            f.write("class Foo { int x; }\n")
        refusal = self._refusal()
        self.assertIn("改动", refusal)
        self.assertIn(self.repo, refusal)

    def test_spec_changed_after_the_block_is_refused(self):
        # in worktree mode the spec lives outside every bound repo, so the
        # fingerprint cannot see it; _execute_synced would absorb the new hash
        with open(self.spec, "a") as f:
            f.write("more\n")
        self.assertIn("spec", self._refusal())

    def test_repos_rebound_after_the_block_are_refused(self):
        # the gate would now run in a repo nobody fingerprinted
        other = _git_repo(os.path.join(self.root, "other"))
        self.assertIn("指纹", self._refusal(project_roots=["repo", other]))

    def test_a_block_without_a_fingerprint_is_refused(self):
        self.assertIn("指纹", self._refusal(block_fingerprint=None))
        self.assertIn("指纹", self._refusal(
            block_fingerprint={self.repo: None}))
