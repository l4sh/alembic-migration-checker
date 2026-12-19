#!/usr/bin/env python3
"""Alembic migration dependency checker.

Parses migration files via AST (no DB required) and validates the
dependency graph for issues that would break `alembic upgrade head`.

Exit codes:
    0 — no issues
    1 — warnings only
    2 — at least one error
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple, Union


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

class Severity(Enum):
    ERROR = "error"
    WARNING = "warning"
    ALLOWED = "allowed"


@dataclass
class MigrationInfo:
    file_path: Path
    revision: str
    down_revision: Union[Tuple[str, ...], str, None] = None
    branch_labels: Union[Tuple[str, ...], str, None] = None
    depends_on: Union[Tuple[str, ...], str, None] = None


@dataclass
class Issue:
    severity: Severity
    check: str
    message: str
    file: Optional[str] = None


# ---------------------------------------------------------------------------
# AST parsing
# ---------------------------------------------------------------------------

_TARGET_VARS = ("revision", "down_revision", "branch_labels", "depends_on")


class UnreadableMigration(Exception):
    """A candidate file that cannot be read as a migration."""


@dataclass
class LoadResult:
    migrations: List[MigrationInfo] = field(default_factory=list)
    helpers: List[Path] = field(default_factory=list)
    unreadable: List[Tuple[Path, str]] = field(default_factory=list)
    candidates: int = 0


def _extract_value(node: ast.expr) -> Union[str, Tuple[str, ...], None]:
    """Extract a string, None, or a tuple, list or set of strings.

    Anything else raises UnreadableMigration. An empty collection is None.
    """
    if isinstance(node, ast.Constant):
        if node.value is None or isinstance(node.value, str):
            return node.value
    elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        elements: list[str] = []
        for elt in node.elts:
            if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
                raise UnreadableMigration(
                    f"collection contains a non-string ({type(elt).__name__})"
                )
            elements.append(elt.value)
        return tuple(elements) if elements else None
    raise UnreadableMigration(f"unsupported value: {type(node).__name__}")


def _names_in(target: ast.expr) -> List[str]:
    """All plain names bound by an assignment target, including unpacking."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for elt in target.elts for n in _names_in(elt)]
    if isinstance(target, ast.Starred):
        return _names_in(target.value)
    return []


def _read_source(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise UnreadableMigration(f"cannot be opened: {exc.strerror or exc}")
    try:
        return data.decode("utf-8-sig")  # Python accepts a UTF-8 BOM
    except UnicodeDecodeError as exc:
        raise UnreadableMigration(f"not valid UTF-8 (byte {exc.start})")


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _nested_binding(node: ast.AST) -> Optional[str]:
    """A metadata name bound at module level other than by a simple top-level
    assignment: inside if/try/with/for/while, by import, or by ':='.
    Function and class bodies are their own scope and are skipped."""
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, _SCOPES):
            continue
        if isinstance(cur, ast.Name) and isinstance(cur.ctx, (ast.Store, ast.Del)):
            if cur.id in _TARGET_VARS:
                return cur.id
        if isinstance(cur, (ast.Import, ast.ImportFrom)):
            for alias in cur.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound in _TARGET_VARS:
                    return bound
        stack.extend(ast.iter_child_nodes(cur))
    return None


def parse_migration_file(path: Path) -> Optional[MigrationInfo]:
    """Parse one candidate file.

    Returns None for a helper that sets none of the metadata names.
    Raises UnreadableMigration when the file cannot be read as a migration.
    """
    source = _read_source(path)
    try:
        tree = ast.parse(source, filename=str(path))
        # Compiling (not running) catches errors ast.parse lets through,
        # such as a module-level 'return'.
        compile(tree, str(path), "exec", dont_inherit=True)
    except SyntaxError as exc:
        raise UnreadableMigration(f"syntax error: {exc.msg} (line {exc.lineno})")
    except ValueError as exc:  # null bytes on Python < 3.12
        raise UnreadableMigration(f"syntax error: {exc}")

    values: dict[str, Union[str, Tuple[str, ...], None]] = {}
    declared: set[str] = set()  # annotated without a value
    for node in tree.body:
        simple = isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
        if simple:
            nested = _nested_binding(node.value) if node.value is not None else None
        else:
            nested = _nested_binding(node)
        if nested is None and not simple:
            continue
        if nested is not None:
            raise UnreadableMigration(
                f"'{nested}' is set inside a compound statement, by import or by ':='"
            )
        if isinstance(node, ast.Assign):
            if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if name in _TARGET_VARS:
                    try:
                        values[name] = _extract_value(node.value)
                    except UnreadableMigration as exc:
                        raise UnreadableMigration(f"'{name}': {exc}")
                continue
            bound = [n for t in node.targets for n in _names_in(t)]
            hit = [n for n in bound if n in _TARGET_VARS]
            if hit:
                raise UnreadableMigration(
                    f"'{hit[0]}' is set by chained or unpacking assignment"
                )
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
            if name not in _TARGET_VARS:
                continue
            if node.value is None:
                declared.add(name)  # binds nothing, like Python
                continue
            try:
                values[name] = _extract_value(node.value)
            except UnreadableMigration as exc:
                raise UnreadableMigration(f"'{name}': {exc}")
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            if node.target.id in _TARGET_VARS:
                raise UnreadableMigration(
                    f"'{node.target.id}' is set by augmented assignment"
                )

    unassigned = sorted(declared - set(values))
    if unassigned:
        raise UnreadableMigration(f"'{unassigned[0]}' is annotated but not assigned")
    if not values:
        return None  # helper module
    if "revision" not in values:
        raise UnreadableMigration(
            f"sets {', '.join(sorted(values))} but not 'revision'"
        )
    revision = values["revision"]
    if not isinstance(revision, str) or not revision:
        raise UnreadableMigration("'revision' must be a non-empty string")
    if "down_revision" not in values:
        raise UnreadableMigration("sets 'revision' but not 'down_revision'")

    return MigrationInfo(
        file_path=path,
        revision=revision,
        down_revision=values.get("down_revision"),
        branch_labels=values.get("branch_labels"),
        depends_on=values.get("depends_on"),
    )


def load_migrations(dir_path: Path) -> LoadResult:
    """Load every candidate file in a directory, sorting them into
    migrations, helpers and unreadable files."""
    result = LoadResult()
    for path in sorted(dir_path.glob("*.py")):
        if path.name.startswith("__"):
            continue
        result.candidates += 1
        try:
            info = parse_migration_file(path)
        except UnreadableMigration as exc:
            result.unreadable.append((path, str(exc)))
            continue
        if info is None:
            result.helpers.append(path)
        else:
            result.migrations.append(info)
    return result


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _to_list(val: Union[str, Tuple[str, ...], None]) -> List[str]:
    """Normalize a revision reference to a flat list of strings."""
    if val is None:
        return []
    if isinstance(val, str):
        return [val]
    return list(val)


def _dedup(items: List[str]) -> List[str]:
    """Drop repeats, keeping first-seen order."""
    return list(dict.fromkeys(items))


# ---------------------------------------------------------------------------
# Graph analysis
# ---------------------------------------------------------------------------

@dataclass
class MigrationGraph:
    migrations: List[MigrationInfo]
    branch_mode: str = "error"
    merge_mode: str = "error"
    ordering_mode: str = "off"
    # Revisions listed in --allow-revisions
    allowed: Set[str] = field(default_factory=set)

    # built in __post_init__
    by_revision: Dict[str, MigrationInfo] = field(default_factory=dict, repr=False)
    # All edges (down_revision and depends_on): ordering, cycles, orphans.
    successors: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list), repr=False)
    parents: Dict[str, List[str]] = field(default_factory=dict, repr=False)
    # Lineage (down_revision only): heads, bases, forks, merges.
    children: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list), repr=False)
    down_parents: Dict[str, List[str]] = field(default_factory=dict, repr=False)
    _duplicate_issues: List[Issue] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        # Build lookup, detect duplicates; the first file wins
        for m in self.migrations:
            if m.revision in self.by_revision:
                other = self.by_revision[m.revision]
                self._duplicate_issues.append(Issue(
                    severity=Severity.ERROR,
                    check="duplicate_revision",
                    message=(
                        f"Duplicate revision '{m.revision}' in "
                        f"{m.file_path.name} and {other.file_path.name}"
                    ),
                    file=m.file_path.name,
                ))
            else:
                self.by_revision[m.revision] = m

        # A depends_on entry may name a branch label
        # Alembic refuses a label used twice or equal to a revision ID.
        labels: dict[str, str] = {}
        for m in self.by_revision.values():
            for label in _dedup(_to_list(m.branch_labels)):
                if label in labels or label in self.by_revision:
                    other = labels.get(label, label)
                    self._duplicate_issues.append(Issue(
                        severity=Severity.ERROR,
                        check="duplicate_branch_label",
                        message=(
                            f"Branch label '{label}' in revision '{m.revision}' "
                            f"is already used by revision '{other}'"
                        ),
                        file=m.file_path.name,
                    ))
                    continue
                labels[label] = m.revision

        def resolve(ref: str) -> str:
            if ref not in self.by_revision and ref in labels:
                return labels[ref]
            return ref

        # Build edges; repeated references to the same parent count once
        self.successors = defaultdict(list)
        self.children = defaultdict(list)
        for m in self.by_revision.values():
            down_ids = _dedup(_to_list(m.down_revision))
            dep_ids = [resolve(d) for d in _to_list(m.depends_on)]
            parent_ids = _dedup(down_ids + dep_ids)
            self.down_parents[m.revision] = down_ids
            self.parents[m.revision] = parent_ids
            for pid in down_ids:
                self.children[pid].append(m.revision)
            for pid in parent_ids:
                self.successors[pid].append(m.revision)

    # -- individual checks --------------------------------------------------

    def _check_duplicates(self) -> List[Issue]:
        return list(self._duplicate_issues)

    def _check_missing_dependencies(self) -> List[Issue]:
        issues: list[Issue] = []
        for rev, parent_ids in self.parents.items():
            m = self.by_revision[rev]
            for pid in parent_ids:
                if pid not in self.by_revision:
                    issues.append(Issue(
                        severity=Severity.ERROR,
                        check="missing_dependency",
                        message=f"Migration '{rev}' references unknown dependency '{pid}'",
                        file=m.file_path.name,
                    ))
        return issues

    def _check_cycles(self) -> List[Issue]:
        """Kahn's algorithm — nodes left after topo-sort are in cycles."""
        in_degree: dict[str, int] = {rev: 0 for rev in self.by_revision}
        for rev, parent_ids in self.parents.items():
            for pid in parent_ids:
                if pid in self.by_revision:
                    in_degree[rev] = in_degree.get(rev, 0) + 1

        queue = deque(rev for rev, deg in in_degree.items() if deg == 0)
        visited = 0
        while queue:
            node = queue.popleft()
            visited += 1
            for succ in self.successors.get(node, []):
                if succ in in_degree:
                    in_degree[succ] -= 1
                    if in_degree[succ] == 0:
                        queue.append(succ)

        if visited < len(self.by_revision):
            cycle_nodes = [rev for rev, deg in in_degree.items() if deg > 0]
            return [Issue(
                severity=Severity.ERROR,
                check="circular_dependency",
                message=f"Circular dependency involving {len(cycle_nodes)} migration(s): {', '.join(cycle_nodes[:10])}",
            )]
        return []

    def _get_heads(self) -> List[str]:
        """Revisions that no other revision names in its down_revision."""
        return sorted(rev for rev in self.by_revision if not self.children.get(rev))

    def _get_bases(self) -> List[str]:
        """Revisions whose down_revision is None."""
        return sorted(rev for rev, pids in self.down_parents.items() if not pids)

    def _check_divergent_heads(self) -> List[Issue]:
        heads = self._get_heads()
        if len(heads) > 1:
            head_details = ", ".join(
                f"{h} ({self.by_revision[h].file_path.name})" for h in heads
            )
            return [Issue(
                severity=Severity.ERROR,
                check="divergent_heads",
                message=f"Found {len(heads)} heads (expected 1): {head_details}",
            )]
        return []

    def _check_branching(self) -> List[Issue]:
        severity = Severity.ERROR if self.branch_mode == "error" else Severity.WARNING
        issues: list[Issue] = []
        for rev in self.by_revision:
            succs = self.children.get(rev, [])
            if len(succs) > 1:
                m = self.by_revision[rev]
                succ_list = ", ".join(succs)
                message = f"Revision '{rev}' has {len(succs)} successors (fork point): {succ_list}"
                # A fork is allowed only when every child is listed
                unlisted = [s for s in succs if s not in self.allowed]
                if not unlisted:
                    fork_severity = Severity.ALLOWED
                else:
                    fork_severity = severity
                    if self.allowed:
                        message += f"; not in allow list: {', '.join(unlisted)}"
                issues.append(Issue(
                    severity=fork_severity,
                    check="branching",
                    message=message,
                    file=m.file_path.name,
                ))
        return issues

    def _check_merge_migrations(self) -> List[Issue]:
        severity = Severity.ERROR if self.merge_mode == "error" else Severity.WARNING
        issues: list[Issue] = []
        for m in self.by_revision.values():
            # Alembic counts a repeated parent here: ("a", "a") is a merge
            down_list = _to_list(m.down_revision)
            if len(down_list) > 1:
                issues.append(Issue(
                    severity=Severity.ALLOWED if m.revision in self.allowed else severity,
                    check="merge_migration",
                    message=f"Migration '{m.revision}' is a merge of {len(down_list)} parents: {', '.join(down_list)}",
                    file=m.file_path.name,
                ))
        return issues

    def _topo_order(self) -> List[str]:
        """Return revisions in topological order (Kahn's). Empty if cycles exist."""
        in_degree: dict[str, int] = {rev: 0 for rev in self.by_revision}
        for rev, parent_ids in self.parents.items():
            for pid in parent_ids:
                if pid in self.by_revision:
                    in_degree[rev] = in_degree.get(rev, 0) + 1

        queue = deque(rev for rev, deg in in_degree.items() if deg == 0)
        order: list[str] = []
        while queue:
            node = queue.popleft()
            order.append(node)
            for succ in sorted(self.successors.get(node, [])):
                if succ in in_degree:
                    in_degree[succ] -= 1
                    if in_degree[succ] == 0:
                        queue.append(succ)
        return order

    def _check_file_ordering(self) -> List[Issue]:
        """Check that filename alphabetical order matches dependency order."""
        if self.ordering_mode == "off":
            return []

        severity = Severity.ERROR if self.ordering_mode == "error" else Severity.WARNING
        topo = self._topo_order()
        if len(topo) != len(self.by_revision):
            return []  # cycles present, skip — already reported

        # Map revision -> position in dependency order
        topo_pos = {rev: i for i, rev in enumerate(topo)}
        # Map revision -> filename for sorting
        file_order = sorted(
            self.by_revision.keys(),
            key=lambda rev: self.by_revision[rev].file_path.name,
        )

        issues: list[Issue] = []
        for rev, parent_ids in self.parents.items():
            m = self.by_revision[rev]
            for pid in parent_ids:
                if pid not in self.by_revision:
                    continue
                parent_m = self.by_revision[pid]
                # Child filename must sort after parent filename
                if m.file_path.name <= parent_m.file_path.name:
                    issues.append(Issue(
                        severity=severity,
                        check="file_ordering",
                        message=(
                            f"Migration '{rev}' depends on '{pid}' but its filename "
                            f"sorts before its parent: {m.file_path.name} <= {parent_m.file_path.name}"
                        ),
                        file=m.file_path.name,
                    ))
        return issues

    def _check_orphans(self) -> List[Issue]:
        """Migrations unreachable from any base via forward traversal."""
        bases = self._get_bases()
        visited: set[str] = set()
        queue = deque(bases)
        while queue:
            node = queue.popleft()
            if node in visited:
                continue
            visited.add(node)
            for succ in self.successors.get(node, []):
                if succ in self.by_revision and succ not in visited:
                    queue.append(succ)

        orphans = set(self.by_revision.keys()) - visited
        # Don't flag orphans whose parents are missing — already caught by missing_dependency
        missing_parent_revs = {
            rev for rev, pids in self.parents.items()
            if any(pid not in self.by_revision for pid in pids)
        }
        true_orphans = orphans - missing_parent_revs

        issues: list[Issue] = []
        for rev in sorted(true_orphans):
            m = self.by_revision[rev]
            issues.append(Issue(
                severity=Severity.ERROR,
                check="orphan",
                message=f"Migration '{rev}' is unreachable from any base",
                file=m.file_path.name,
            ))
        return issues

    # -- run all checks ------------------------------------------------------

    def check_all(self) -> List[Issue]:
        issues: list[Issue] = []
        issues.extend(self._check_duplicates())
        issues.extend(self._check_missing_dependencies())
        issues.extend(self._check_cycles())
        issues.extend(self._check_divergent_heads())
        issues.extend(self._check_branching())
        issues.extend(self._check_merge_migrations())
        issues.extend(self._check_orphans())
        issues.extend(self._check_file_ordering())
        return issues


# ---------------------------------------------------------------------------
# Report formatting
# ---------------------------------------------------------------------------

def format_report(graph: MigrationGraph, issues: List[Issue]) -> str:
    lines: list[str] = []
    lines.append("=== Migration Check Report ===")
    lines.append("")

    # Summary
    heads = graph._get_heads()
    bases = graph._get_bases()
    lines.append("Summary:")
    lines.append(f"  Total migrations: {len(graph.by_revision)}")

    if bases:
        base_strs = [
            f"{b} ({graph.by_revision[b].file_path.name})" for b in bases
        ]
        lines.append(f"  Base(s): {', '.join(base_strs)}")
    else:
        lines.append("  Base(s): (none)")

    if heads:
        head_strs = [
            f"{h} ({graph.by_revision[h].file_path.name})" for h in heads
        ]
        lines.append(f"  Head(s): {', '.join(head_strs)}")
    else:
        lines.append("  Head(s): (none)")

    lines.append("")

    # Issues
    errors = [i for i in issues if i.severity == Severity.ERROR]
    warnings = [i for i in issues if i.severity == Severity.WARNING]
    allowed = [i for i in issues if i.severity == Severity.ALLOWED]
    counts = f"{len(errors)} error(s), {len(warnings)} warning(s)"
    if allowed:
        counts += f", {len(allowed)} allowed"
    lines.append(f"Issues: ({counts})")
    lines.append("")

    if not issues:
        lines.append("  No issues found. Migration chain is clean.")
    else:
        for issue in issues:
            tag = issue.severity.value.upper()
            lines.append(f"  {tag} [{issue.check}] {issue.message}")
            if issue.file:
                lines.append(f"    File: {issue.file}")
            lines.append("")

    lines.append("")

    # Result
    if errors:
        lines.append(f"Result: FAIL ({len(errors)} error(s))")
    elif warnings:
        lines.append(f"Result: WARN ({len(warnings)} warning(s))")
    else:
        lines.append("Result: PASS")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check Alembic migration files for dependency issues.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exit codes:\n"
            "  0  no issues\n"
            "  1  warnings only\n"
            "  2  at least one error\n"
        ),
    )
    parser.add_argument(
        "migrations_dir",
        type=Path,
        help="Path to the Alembic versions directory",
    )
    parser.add_argument(
        "--branch-mode",
        choices=["warn", "error"],
        default="error",
        help="Treat branching migrations as warn or error (default: error)",
    )
    parser.add_argument(
        "--merge-mode",
        choices=["warn", "error"],
        default="error",
        help="Treat merge migrations as warn or error (default: error)",
    )
    parser.add_argument(
        "--ordering-mode",
        choices=["off", "warn", "error"],
        default="off",
        help="Check filename order matches dependency order (default: off)",
    )
    parser.add_argument(
        "--allow-revisions",
        type=Path,
        metavar="FILE",
        help=(
            "File listing revision IDs, one per line, whose historical forks "
            "and merges are accepted"
        ),
    )
    return parser.parse_args(argv)


def read_allowlist(path: Path) -> Set[str]:
    """Read revision IDs, one per line; blank lines and '#' comments ignored.

    Raises OSError or UnicodeDecodeError when the file cannot be read.
    """
    ids: set[str] = set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        rev = line.split("#", 1)[0].strip()
        if rev:
            ids.add(rev)
    return ids


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    migrations_dir: Path = args.migrations_dir
    if not migrations_dir.is_dir():
        print(f"Error: '{migrations_dir}' is not a directory", file=sys.stderr)
        return 2

    allowed: set[str] = set()
    if args.allow_revisions is not None:
        try:
            allowed = read_allowlist(args.allow_revisions)
        except (OSError, UnicodeDecodeError) as exc:
            print(
                f"Error: cannot read allow list '{args.allow_revisions}': {exc}",
                file=sys.stderr,
            )
            return 2

    loaded = load_migrations(migrations_dir)
    if loaded.candidates == 0:
        if allowed:
            print(
                f"Error: allow list '{args.allow_revisions}' names unknown "
                f"revision(s): {', '.join(sorted(allowed))}",
                file=sys.stderr,
            )
            return 2
        print("No migration files found.")
        return 0

    if loaded.unreadable:
        for path, reason in loaded.unreadable:
            print(f"  ERROR {path.name}: {reason}", file=sys.stderr)
        print(
            f"Error: {len(loaded.unreadable)} migration file(s) could not be read; "
            "graph checks skipped.",
            file=sys.stderr,
        )
        return 2

    if not loaded.migrations:
        print(
            f"Error: {loaded.candidates} .py file(s) found in '{migrations_dir}', "
            "but none is a migration.",
            file=sys.stderr,
        )
        return 2

    for path in loaded.helpers:
        print(f"  NOTE  {path.name}: no Alembic metadata, ignored", file=sys.stderr)

    known = {m.revision for m in loaded.migrations}
    unknown = sorted(allowed - known)
    if unknown:
        print(
            f"Error: allow list '{args.allow_revisions}' names unknown "
            f"revision(s): {', '.join(unknown)}",
            file=sys.stderr,
        )
        return 2

    graph = MigrationGraph(
        migrations=loaded.migrations,
        branch_mode=args.branch_mode,
        merge_mode=args.merge_mode,
        ordering_mode=args.ordering_mode,
        allowed=allowed,
    )
    issues = graph.check_all()

    report = format_report(graph, issues)
    print(report)

    errors = [i for i in issues if i.severity == Severity.ERROR]
    warnings = [i for i in issues if i.severity == Severity.WARNING]

    if errors:
        return 2
    if warnings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
