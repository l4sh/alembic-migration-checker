# Alembic migration checker

Dependency-free Alembic migration graph checker for pre-commit hooks and CI/CD
pipelines.

The tool validates migration metadata without importing Alembic, connecting to a
database, or executing migration code. It statically parses Python migration
files with the standard-library `ast` module and checks whether the resulting
revision graph is structurally safe.

## Purpose

Use this script when you need a lightweight gate that catches migration-chain
problems before `alembic upgrade head` reaches CI, deploy, or production.

Benefits:

- No third-party Python dependencies.
- No database required.
- No Alembic runtime import required.
- Suitable for local pre-commit hooks and CI jobs.
- Fails fast on common dependency graph errors.

Trade-offs:

- It validates revision graph structure only, not SQL, schema state, or
  `upgrade()` / `downgrade()` behavior.
- It only understands statically assigned Alembic metadata. A migration it
  cannot read is an error, never silently skipped (see
  [Unreadable migrations](#unreadable-migrations)).

## Requirements

- Python 3.9 or newer.
- Alembic migration files using top-level metadata assignments, plain or
  annotated:

```python
revision = "202604160001"
down_revision = "202604150001"
branch_labels = None
depends_on = None
```

```python
revision: str = "202604160001"
down_revision: Union[str, Sequence[str], None] = "202604150001"
branch_labels: str | Sequence[str] | None = None
depends_on: Union[str, Sequence[str], None] = None
```

The annotation is never inspected, and a file may mix both styles. When a name
is assigned more than once, the last assignment wins.

Supported metadata values are:

- `str`
- `None`
- a tuple, list or set of strings, for example `("rev_a", "rev_b")`. An empty
  collection means none.

A `depends_on` entry may name a branch label; it resolves to the revision that
declares that label.

## Usage

```bash
python check_migrations.py alembic/versions
```

Full CLI:

```bash
python check_migrations.py \
  alembic/versions \
  --branch-mode error \
  --merge-mode error \
  --ordering-mode off \
  --allow-revisions migration-allowlist.txt
```

Options:

| Option | Values | Default | Meaning |
| --- | --- | --- | --- |
| `migrations_dir` | path | required | Directory containing Alembic version files. |
| `--branch-mode` | `warn`, `error` | `error` | Severity for migrations that fork from the same parent. |
| `--merge-mode` | `warn`, `error` | `error` | Severity for merge migrations with multiple `down_revision` parents. |
| `--ordering-mode` | `off`, `warn`, `error` | `off` | Checks whether child filenames sort after parent filenames. |
| `--allow-revisions` | file | none | Accepts the historical forks and merges it lists. See [Allowing historical branches and merges](#allowing-historical-branches-and-merges). |

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | No issues found. |
| `1` | Warnings found, but no errors. |
| `2` | At least one error, an unreadable migration, an invalid migrations directory or allow list, or another fatal checker error. |

Important: `warn` still exits with code `1`. That fails most pre-commit and CI
steps unless you explicitly allow that exit code.

If the directory has no candidate `.py` files, the script prints
`No migration files found.` and exits `0`. If it has `.py` files but none of
them is a migration, it exits `2`.

## What It Checks

The checker loads every `*.py` file in the migration directory, excluding files
whose names start with `__`. A file that sets any of `revision`,
`down_revision`, `branch_labels` or `depends_on` is a migration. A file that
sets none of them is a helper: it is ignored with a `NOTE` on stderr.

Checks performed:

| Check | Severity | Description |
| --- | --- | --- |
| `duplicate_revision` | error | Two files define the same `revision`. |
| `duplicate_branch_label` | error | A branch label is declared twice, or equals a revision ID. Alembic refuses both. |
| `missing_dependency` | error | `down_revision` or `depends_on` references an unknown revision. |
| `circular_dependency` | error | The graph contains a dependency cycle. |
| `divergent_heads` | error | More than one head revision exists. |
| `branching` | configurable | One revision is the `down_revision` of more than one migration. |
| `merge_migration` | configurable | A migration has multiple `down_revision` parents. |
| `orphan` | error | A migration is unreachable from any base revision. |
| `file_ordering` | configurable | A child migration filename sorts before or equal to its parent filename. |

`down_revision` defines the lineage, as in Alembic: heads, bases, forks and
merges use it alone. `depends_on` only affects the order migrations run in, so
it feeds the missing-dependency, cycle, orphan and file-ordering checks but
never creates or hides a head. Repeated references to the same parent count
once when looking for forks; Alembic still treats `("a", "a")` as a merge, and
so does the checker. When two files share a revision ID, the first file's edges are used.

### Unreadable migrations

Each of these is an error. Every such file is listed on stderr with the
reason, and the checker exits `2` without running graph checks, because
results from a partial graph would mislead:

- a syntax error, including one Python only reports when compiling (such as
  a module-level `return`), null bytes, or a file that cannot be opened;
- a file that is not valid UTF-8 (a UTF-8 byte-order mark is accepted);
- a metadata name set to anything but a supported value, such as a call, a
  variable, an f-string or a tuple containing a non-string;
- a metadata name set by chained (`a = b = ...`) or unpacking
  (`a, b = ...`) assignment, or bound at module level inside `if`, `try`,
  `with`, `for` or `while`, by an import, or by `:=` (function and class
  bodies are ignored);
- an annotation without a value (`revision: str`) for a name that is never
  assigned;
- `revision` set without `down_revision`, or other metadata set without
  `revision`;
- `.py` files present, but none of them a migration.

### Allowing historical branches and merges

A project that once forked and merged its history fails the `branching` and
`merge_migration` checks forever. `--allow-revisions FILE` accepts those old
forks and merges without accepting new ones.

The file is UTF-8 text (a byte-order mark is accepted) with one revision ID per line. Blank lines and text
after `#` are ignored. A relative path is resolved from the working directory.

```text
# 2023 billing split
b1f0c2   # child of the old fork
c7d9e4   # child of the old fork
d4a8b6   # merge of the two
```

- A fork is allowed only if **every** child of the fork point is listed.
  Listing the fork point itself has no effect.
- A merge is allowed only if the merge revision is listed.
- Nothing else can be allowed: multiple heads, missing dependencies, cycles,
  duplicates, orphans and ordering are reported as usual.

Allowed items appear in the report as `ALLOWED` and do not affect the exit
code. When a fork fails because of unlisted children, the message names them.
A missing or unreadable file, or an ID that matches no loaded revision, exits
`2`; the second case catches typos and entries left behind after a squash.

The list trusts a listed ID: editing the parents of an already listed
migration is not detected. That is a rewrite of history and belongs in code
review.

## Architecture

```mermaid
flowchart TD
    A[Migration directory] --> B[Find *.py files]
    B --> C[Parse top-level metadata with ast]
    C --> D[Build revision lookup]
    D --> E[Build dependency graph]
    E --> F[Run graph checks]
    F --> G[Format report]
    G --> H{Errors?}
    H -- yes --> I[Exit 2]
    H -- no --> J{Warnings?}
    J -- yes --> K[Exit 1]
    J -- no --> L[Exit 0]
```

Dependency model:

```mermaid
flowchart LR
    P[down_revision parent] -->|lineage| C[Child revision]
    D[depends_on revision] -.->|order only| C
    C --> H[Head if no migration names it in down_revision]
```

## Example Output

```text
=== Migration Check Report ===

Summary:
  Total migrations: 3
  Base(s): 001 (001_create_users.py)
  Head(s): 003 (003_add_email.py)

Issues: (0 error(s), 0 warning(s))

  No issues found. Migration chain is clean.

Result: PASS
```

## Pre-commit

This repository publishes one pre-commit hook in
`.pre-commit-hooks.yaml`:

```yaml
- id: check-alembic-migrations
  entry: check_migrations.py
  language: script
```

Install it from the repository and set behavior with `args` in your own
`.pre-commit-config.yaml`.

Basic usage:

```yaml
repos:
  - repo: https://github.com/l4sh/alembic-migration-checker
    rev: <tag-or-commit>
    hooks:
      - id: check-alembic-migrations
        args:
          - alembic/versions
```

Strict variant:

```yaml
repos:
  - repo: https://github.com/l4sh/alembic-migration-checker
    rev: <tag-or-commit>
    hooks:
      - id: check-alembic-migrations
        args:
          - alembic/versions
          - --branch-mode
          - error
          - --merge-mode
          - error
          - --ordering-mode
          - error
```

Lenient variant:

```yaml
repos:
  - repo: https://github.com/l4sh/alembic-migration-checker
    rev: <tag-or-commit>
    hooks:
      - id: check-alembic-migrations
        args:
          - alembic/versions
          - --branch-mode
          - warn
          - --merge-mode
          - warn
          - --ordering-mode
          - warn
```

With an allow list for historical forks and merges:

```yaml
repos:
  - repo: https://github.com/l4sh/alembic-migration-checker
    rev: <tag-or-commit>
    hooks:
      - id: check-alembic-migrations
        args:
          - alembic/versions
          - --allow-revisions
          - alembic/migration-allowlist.txt
```

pre-commit runs hooks from the repository root, so the relative path resolves
there.

Multiple levels in the same config:

```yaml
repos:
  - repo: https://github.com/l4sh/alembic-migration-checker
    rev: <tag-or-commit>
    hooks:
      - id: check-alembic-migrations
        name: Alembic migrations (default)
        args:
          - alembic/versions

      - id: check-alembic-migrations
        name: Alembic migrations (strict ordering)
        args:
          - alembic/versions
          - --ordering-mode
          - error
```

Severity matrix:

| Goal | Args |
| --- | --- |
| Default | `--branch-mode error --merge-mode error --ordering-mode off` |
| Strict | `--branch-mode error --merge-mode error --ordering-mode error` |
| Advisory | `--branch-mode warn --merge-mode warn --ordering-mode warn` |

Important: pre-commit treats any non-zero exit code as failure. That means
`warn` still blocks the commit because this script exits `1` when warnings are
present. The `warn` modes are useful when you want softer classification in the
report, not when you want pre-commit to pass.

## GitHub Actions

```yaml
name: migrations

on:
  pull_request:
  push:
    branches:
      - main

jobs:
  check-migrations:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Check Alembic migration graph
        run: python check_migrations.py alembic/versions
```

## GitLab CI

```yaml
check_migrations:
  image: python:3.12-slim
  script:
    - python check_migrations.py alembic/versions
```

## Limitations

This checker does not:

- Import or execute migration files.
- Validate `upgrade()` or `downgrade()` logic.
- Validate generated SQL.
- Compare migrations against a live database.
- Interpret dynamically computed revision metadata; such files are reported
  as unreadable.

For semantic validation, run this checker alongside normal Alembic commands and
project tests.

## License

MIT. See [LICENSE](LICENSE).
