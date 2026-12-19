import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import check_migrations as cm  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


def run(directory, *args):
    """Run the CLI; return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cm.main([str(directory), *args])
    return code, out.getvalue(), err.getvalue()


def graph(directory, **kwargs):
    loaded = cm.load_migrations(Path(directory))
    assert not loaded.unreadable, loaded.unreadable
    return cm.MigrationGraph(migrations=loaded.migrations, **kwargs)


def issue_types(directory, **kwargs):
    """(check, severity) pairs reported for a directory."""
    return sorted(
        (i.check, i.severity.value) for i in graph(directory, **kwargs).check_all()
    )


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def copy(self, fixture):
        dest = self.tmp / "versions"
        shutil.copytree(FIXTURES / fixture, dest)
        return dest


class AnnotationStyles(unittest.TestCase):
    GRAPHS = {
        "linear": (0, []),
        "branch": (2, ["branching", "divergent_heads"]),
        "second_head": (2, ["divergent_heads"]),
        "fork_merge": (2, ["branching", "merge_migration"]),
    }
    MODES = [
        [],
        ["--branch-mode", "warn", "--merge-mode", "warn"],
        ["--ordering-mode", "error"],
    ]

    def test_styles_agree_in_every_mode(self):
        for name, (code, checks) in self.GRAPHS.items():
            for mode in self.MODES:
                results = {}
                for style in ("plain", "union", "pipe"):
                    d = FIXTURES / "styles" / style / name
                    c, out, _ = run(d, *mode)
                    results[style] = (c, out)
                with self.subTest(graph=name, mode=mode):
                    self.assertEqual(results["plain"], results["union"])
                    self.assertEqual(results["plain"], results["pipe"])
            with self.subTest(graph=name):
                d = FIXTURES / "styles" / "union" / name
                self.assertEqual(run(d)[0], code)
                self.assertEqual(sorted({c for c, _ in issue_types(d)}), checks)

    def test_annotated_fork_merge_is_read(self):
        g = graph(FIXTURES / "styles" / "pipe" / "fork_merge")
        self.assertEqual(g.by_revision["a4"].down_revision, ("a2", "a3"))
        self.assertEqual(g._get_heads(), ["a4"])


class Values(unittest.TestCase):
    def test_list_and_set_parents(self):
        d = FIXTURES / "graph" / "list_parent"
        code, out, _ = run(d)
        self.assertEqual(code, 0, out)
        g = graph(d)
        self.assertEqual(g._get_bases(), ["a1"])
        self.assertIsNone(g.by_revision["a3"].depends_on)  # empty list means none


class GraphRules(unittest.TestCase):
    def test_depends_on_same_parent_is_linear(self):
        d = FIXTURES / "graph" / "depends_on_same_parent"
        self.assertEqual(issue_types(d), [])
        self.assertEqual(run(d)[0], 0)

    def test_depends_on_sibling_leaves_two_heads(self):
        d = FIXTURES / "graph" / "depends_on_sibling"
        g = graph(d)
        self.assertEqual(g._get_heads(), ["b1", "c1"])
        self.assertIn(("divergent_heads", "error"), issue_types(d))
        self.assertIn(("branching", "error"), issue_types(d))

    def test_depends_on_second_root_leaves_two_heads(self):
        d = FIXTURES / "graph" / "depends_on_second_root"
        g = graph(d)
        self.assertEqual(g._get_heads(), ["c1", "m1"])
        self.assertEqual(g._get_bases(), ["a1", "c1"])
        self.assertEqual(issue_types(d), [("divergent_heads", "error")])

    def test_repeated_parent_counts_once_for_forks(self):
        # Alembic still calls ("a1", "a1") a merge point, so only the fork
        # check deduplicates.
        d = FIXTURES / "graph" / "repeated_parent"
        self.assertEqual(issue_types(d), [("merge_migration", "error")])
        self.assertEqual(graph(d).children["a1"], ["a2"])

    def test_label_dependency_resolves(self):
        d = FIXTURES / "graph" / "label_dependency"
        self.assertEqual(issue_types(d), [])
        self.assertEqual(graph(d).parents["a3"], ["a2", "a1"])

    def test_duplicate_branch_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "001_a1.py").write_text(
                'revision = "a1"\ndown_revision = None\nbranch_labels = ("core",)\n'
            )
            (d / "002_a2.py").write_text(
                'revision = "a2"\ndown_revision = "a1"\nbranch_labels = "core"\n'
            )
            (d / "003_a3.py").write_text(
                'revision = "a3"\ndown_revision = "a2"\ndepends_on = "core"\n'
            )
            self.assertEqual(issue_types(d), [("duplicate_branch_label", "error")])
            (d / "002_a2.py").write_text(
                'revision = "a2"\ndown_revision = "a1"\nbranch_labels = "a3"\n'
            )
            self.assertIn(("duplicate_branch_label", "error"), issue_types(d))

    def test_duplicate_keeps_first_files_edges(self):
        d = FIXTURES / "graph" / "duplicate_first_wins"
        g = graph(d)
        self.assertEqual(g.down_parents["a2"], ["a1"])
        self.assertEqual(g._get_bases(), ["a1"])
        self.assertEqual(issue_types(d), [("duplicate_revision", "error")])
        self.assertEqual(run(d)[0], 2)

    def test_dependency_edges_still_checked(self):
        d = FIXTURES / "graph" / "depends_on_second_root"
        g = graph(d)
        self.assertEqual(g.parents["m1"], ["a2", "c1"])
        self.assertEqual(g.down_parents["m1"], ["a2"])
        self.assertIn("m1", g.successors["c1"])

    def test_dependency_edges_feed_missing_cycles_and_ordering(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "001_a1.py").write_text('revision = "a1"\ndown_revision = None\n')
            (d / "002_a2.py").write_text(
                'revision = "a2"\ndown_revision = "a1"\ndepends_on = "zz"\n'
            )
            self.assertIn(("missing_dependency", "error"), issue_types(d))
            (d / "002_a2.py").write_text(
                'revision = "a2"\ndown_revision = "a1"\ndepends_on = "a3"\n'
            )
            (d / "003_a3.py").write_text('revision = "a3"\ndown_revision = "a2"\n')
            self.assertIn(("circular_dependency", "error"), issue_types(d))
            # a2 depends on a second root whose file sorts after it
            (d / "002_a2.py").write_text(
                'revision = "a2"\ndown_revision = "a1"\ndepends_on = "b1"\n'
            )
            (d / "003_a3.py").unlink()
            (d / "003_b1.py").write_text('revision = "b1"\ndown_revision = None\n')
            types = issue_types(d, ordering_mode="error")
            self.assertIn(("file_ordering", "error"), types)


class AllowRevisions(TempDirTest):
    ALLOW = str(FIXTURES / "allowlist" / "allow.txt")

    def add(self, d, fname, rev, down):
        (d / fname).write_text(f"revision = {rev!r}\ndown_revision = {down!r}\n")

    def check(self, d, allow=None):
        return run(d, "--allow-revisions", allow or self.ALLOW)

    def test_without_list_history_fails(self):
        code, _, _ = run(FIXTURES / "allowlist" / "history")
        self.assertEqual(code, 2)

    def test_history_passes(self):
        code, out, _ = self.check(FIXTURES / "allowlist" / "history")
        self.assertEqual(code, 0, out)
        self.assertIn("ALLOWED [branching]", out)
        self.assertIn("ALLOWED [merge_migration]", out)
        self.assertIn("2 allowed", out)
        self.assertIn("Result: PASS", out)

    def test_new_linear_revision_passes(self):
        d = self.copy("allowlist/history")
        self.add(d, "006_f1.py", "f1", "e1")
        code, out, _ = self.check(d)
        self.assertEqual(code, 0, out)

    def test_new_child_of_old_fork_fails_even_when_merged(self):
        d = self.copy("allowlist/history")
        self.add(d, "006_x1.py", "x1", "a1")
        self.add(d, "007_y1.py", "y1", ("e1", "x1"))
        code, out, _ = self.check(d)
        self.assertEqual(code, 2)
        self.assertIn("ERROR [branching] Revision 'a1'", out)
        self.assertIn("not in allow list: x1", out)
        self.assertIn("ERROR [merge_migration] Migration 'y1'", out)

    def test_new_fork_at_listed_merge_fails(self):
        d = self.copy("allowlist/history")
        self.add(d, "006_f1.py", "f1", "d1")
        code, out, _ = self.check(d)
        self.assertEqual(code, 2)
        self.assertIn("ERROR [branching] Revision 'd1'", out)
        self.assertIn("not in allow list: e1, f1", out)

    def test_new_merge_fails(self):
        d = self.copy("allowlist/history")
        self.add(d, "006_z1.py", "z1", None)
        self.add(d, "007_m1.py", "m1", ("e1", "z1"))
        code, out, _ = self.check(d)
        self.assertEqual(code, 2)
        self.assertIn("ERROR [merge_migration] Migration 'm1'", out)

    def test_listing_fork_point_has_no_effect(self):
        allow = self.tmp / "allow.txt"
        allow.write_text("a1\nd1\n")
        code, out, _ = self.check(FIXTURES / "allowlist" / "history", str(allow))
        self.assertEqual(code, 2)
        self.assertIn("not in allow list: b1, c1", out)

    def test_other_issues_not_allowed(self):
        d = self.copy("allowlist/history")
        self.add(d, "006_f1.py", "f1", None)  # second head
        code, out, _ = self.check(d)
        self.assertEqual(code, 2)
        self.assertIn("ERROR [divergent_heads]", out)

    def test_unknown_id_fails(self):
        allow = self.tmp / "allow.txt"
        allow.write_text("b1\nc1\nd1\nq9  # left behind by a squash\n")
        code, out, err = self.check(FIXTURES / "allowlist" / "history", str(allow))
        self.assertEqual(code, 2)
        self.assertIn("unknown revision(s): q9", err)
        self.assertEqual(out, "")

    def test_unknown_id_with_empty_directory_fails(self):
        allow = self.tmp / "allow.txt"
        allow.write_text("q9\n")
        empty = self.tmp / "empty"
        empty.mkdir()
        code, _, err = self.check(empty, str(allow))
        self.assertEqual(code, 2)
        self.assertIn("unknown revision(s): q9", err)

    def test_bom_in_list(self):
        allow = self.tmp / "allow.txt"
        allow.write_bytes(b"\xef\xbb\xbfb1\nc1\nd1\n")
        code, out, err = self.check(FIXTURES / "allowlist" / "history", str(allow))
        self.assertEqual(code, 0, err)

    def test_missing_file_fails(self):
        code, _, err = self.check(
            FIXTURES / "allowlist" / "history", str(self.tmp / "nope.txt")
        )
        self.assertEqual(code, 2)
        self.assertIn("cannot read allow list", err)

    def test_relative_path_from_working_directory(self):
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(FIXTURES / "allowlist")
        code, out, _ = run("history", "--allow-revisions", "allow.txt")
        self.assertEqual(code, 0, out)


class Unreadable(TempDirTest):
    REASONS = {
        "syntax_error": "syntax error",
        "value_call": "unsupported value",
        "value_variable": "unsupported value",
        "value_fstring": "unsupported value",
        "value_tuple_nonstring": "non-string",
        "chained": "chained or unpacking",
        "unpacking": "chained or unpacking",
        "no_down_revision": "not 'down_revision'",
        "no_revision": "not 'revision'",
    }

    def assertUnreadable(self, directory, fname, reason):
        code, out, err = run(directory)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")  # no report from a partial graph
        self.assertIn(f"ERROR {fname}: ", err)
        self.assertIn(reason, err)
        self.assertIn("graph checks skipped", err)

    def test_fixture_rows(self):
        for name, reason in self.REASONS.items():
            with self.subTest(name):
                self.assertUnreadable(
                    FIXTURES / "unreadable" / name, "002_bad.py", reason
                )

    def test_null_bytes(self):
        d = self.copy("unreadable/no_revision")
        (d / "002_bad.py").write_bytes(b'revision = "b9"\x00\ndown_revision = "a1"\n')
        self.assertUnreadable(d, "002_bad.py", "syntax error")

    def test_not_utf8(self):
        d = self.copy("unreadable/no_revision")
        (d / "002_bad.py").write_bytes(b'revision = "b9"\ndown_revision = "a1"  # \xe9\n')
        self.assertUnreadable(d, "002_bad.py", "not valid UTF-8")

    def test_cannot_open(self):
        d = self.copy("unreadable/no_revision")
        (d / "002_bad.py").unlink()
        (d / "002_bad.py").mkdir()
        self.assertUnreadable(d, "002_bad.py", "cannot be opened")

    def test_compile_time_syntax_error(self):
        d = self.copy("unreadable/no_revision")
        (d / "002_bad.py").write_text(
            'revision = "b9"\ndown_revision = "a1"\nreturn 1\n'
        )
        self.assertUnreadable(d, "002_bad.py", "syntax error")

    def test_nested_bindings(self):
        d = self.copy("unreadable/no_revision")
        cases = [
            'revision = "b9"\ndown_revision = None\nif True:\n    down_revision = "a1"\n',
            'revision = "b9"\ntry:\n    down_revision = "a1"\nexcept Exception:\n    pass\n',
            'from x import down_revision\nrevision = "b9"\n',
            'revision = "b9"\ndown_revision = "a1"\nprint(depends_on := None)\n',
        ]
        for text in cases:
            with self.subTest(text=text):
                (d / "002_bad.py").write_text(text)
                self.assertUnreadable(d, "002_bad.py", "compound statement")

    def test_function_scope_is_ignored(self):
        d = self.copy("unreadable/no_revision")
        (d / "002_bad.py").write_text(
            'revision = "a2"\ndown_revision = "a1"\n'
            'def upgrade():\n    revision = "x"\n    for depends_on in []:\n        pass\n'
        )
        self.assertEqual(run(d)[0], 0)

    def test_utf8_bom_is_accepted(self):
        d = self.copy("unreadable/no_revision")
        (d / "002_bad.py").write_bytes(
            b'\xef\xbb\xbfrevision = "a2"\ndown_revision = "a1"\n'
        )
        self.assertEqual(run(d)[0], 0)

    def test_annotation_after_assignment_is_fine(self):
        d = self.copy("unreadable/no_revision")
        (d / "002_bad.py").write_text(
            'revision = "a2"\ndown_revision = "a1"\nrevision: str\n'
        )
        self.assertEqual(run(d)[0], 0)

    def test_annotated_without_value(self):
        d = self.copy("unreadable/no_revision")
        (d / "002_bad.py").write_text('revision: str\ndown_revision = "a1"\n')
        self.assertUnreadable(d, "002_bad.py", "annotated but not assigned")

    def test_every_unreadable_file_is_listed(self):
        d = self.copy("unreadable/chained")
        shutil.copy(
            FIXTURES / "unreadable" / "value_call" / "002_bad.py", d / "003_bad.py"
        )
        code, _, err = run(d)
        self.assertEqual(code, 2)
        self.assertIn("ERROR 002_bad.py", err)
        self.assertIn("ERROR 003_bad.py", err)
        self.assertIn("2 migration file(s)", err)

    def test_only_helpers(self):
        code, out, err = run(FIXTURES / "unreadable" / "only_helpers")
        self.assertEqual(code, 2)
        self.assertIn("none is a migration", err)


class NotFailing(unittest.TestCase):
    def test_helper_next_to_migration(self):
        code, out, err = run(FIXTURES / "helper_with_migration")
        self.assertEqual(code, 0, out)
        self.assertIn("NOTE  utils.py", err)

    def test_no_candidates(self):
        code, out, _ = run(FIXTURES / "empty")
        self.assertEqual(code, 0)
        self.assertIn("No migration files found.", out)


if __name__ == "__main__":
    unittest.main()
