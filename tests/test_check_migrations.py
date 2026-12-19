import contextlib
import io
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
