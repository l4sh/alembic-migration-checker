# Changelog

## v0.2.0

Some migration directories that passed v0.1.1 fail v0.2.0. Each such failure
is a case v0.1.1 got wrong.

### Added

- Annotated metadata (`revision: str = "..."`,
  `down_revision: Union[str, None] = ...`, `str | None`) is read like plain
  assignments. v0.1.1 skipped these files and exited 0 without checking them.
- `down_revision`, `branch_labels` and `depends_on` accept lists and sets of
  strings as well as tuples. An empty collection means none.
- A `depends_on` entry may name a branch label. It resolves to the revision
  that declares the label instead of being reported as a missing dependency.
- `--allow-revisions FILE` accepts listed historical forks and merges. A fork
  passes only when every child is listed, a merge only when the merge revision
  is. Allowed items show as `ALLOWED` and do not affect the exit code.

### Changed

- A migration that cannot be read is an error (exit 2), and graph checks are
  skipped. This covers syntax errors, null bytes, files that cannot be opened,
  files that are not valid UTF-8, unsupported values (calls, variables,
  f-strings, tuples with non-strings), chained or unpacking assignment,
  `revision` without `down_revision`, and other metadata without `revision`.
  Module-level bindings inside `if`/`try`/`with`/`for`/`while`, imports,
  `:=`, and annotations never given a value are errors too. v0.1.1 skipped,
  misread or crashed on these. Syntax errors found only at compile time (such
  as a module-level `return`) are caught.
- A directory with `.py` files but no migration exits 2. One with no candidate
  files still prints `No migration files found.` and exits 0.
- A `.py` file that sets no metadata is ignored with a `NOTE` on stderr.
- New `duplicate_branch_label` error: a branch label declared twice, or equal
  to a revision ID. Alembic refuses to load either.

### Fixed

- Heads, bases, forks and merges use `down_revision` only, as Alembic does.
  `depends_on` still feeds the missing-dependency, cycle, orphan and ordering
  checks. v0.1.1 treated it as lineage, so a migration that both follows and
  depends on the same parent was a fork, and a `depends_on` link could hide a
  second head.
- A list `down_revision` (`["a"]`) was read as "no parent"; it is now a parent.
- Repeated references to the same parent count once when looking for forks.
  A repeated `down_revision` parent is still a merge, as in Alembic.
- Files and allow lists with a UTF-8 byte-order mark are read.
- When two files share a revision ID, the first file's edges are used; the
  second file's no longer overwrite them.
- A non-UTF-8 file no longer crashes the checker with a traceback.

## v0.1.1

- Pre-commit hook and README.

## v0.1.0

- Dependency-free Alembic migration graph checker.
