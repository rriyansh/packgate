"""Command-line package checks with predictable CI exit codes."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict
from itertools import chain
from pathlib import Path

from packgate import __version__
from packgate.archive import MAX_STRIP_COMPONENTS, ArtifactError, Entry, inventory, normalize_member


def _quoted(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


def _absolute_option(value: str) -> str:
    try:
        return normalize_member(value)
    except ArtifactError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _tree_option(value: str) -> str:
    return _absolute_option(value.removesuffix("/"))


def _ancestors(path: str) -> Iterator[str]:
    parent, _, _ = path.rpartition("/")
    while parent:
        yield parent
        parent, _, _ = parent.rpartition("/")


def _under_tree(path: str, trees: set[str]) -> bool:
    return bool(trees) and any(parent in trees for parent in _ancestors(path))


def _nonnegative(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def _strip_count(value: str) -> int:
    count = _nonnegative(value)
    if count > MAX_STRIP_COMPONENTS:
        raise argparse.ArgumentTypeError(f"must be between 0 and {MAX_STRIP_COMPONENTS}")
    return count


def _rows(entries: dict[str, Entry]) -> list[dict[str, str | int]]:
    return [
        {"path": name, "size": entry.size, "sha256": entry.sha256}
        for name, entry in sorted(entries.items())
    ]


def _emit(result: Mapping[str, object], lines: list[str], output_format: str) -> None:
    if output_format == "json":
        print(
            json.dumps({"schema_version": 1, **result}, ensure_ascii=True, sort_keys=True),
            flush=True,
        )
    else:
        print("\n".join(lines), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="packgate",
        description="Check and compare the files actually shipped in a package. No extraction.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subs = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("list", "list file paths, sizes, and SHA-256 hashes"),
        ("check", "enforce required paths, forbidden paths or trees, and a byte budget"),
        ("diff", "show added, removed, and byte-changed files"),
    ):
        sub = subs.add_parser(name, help=help_text, description=help_text)
        sub.add_argument("--format", default="text", choices=("text", "json"))
        sub.add_argument("--strip-components", type=_strip_count, default=0)
        if name == "diff":
            sub.add_argument("base", type=Path)
            sub.add_argument("candidate", type=Path)
            sub.add_argument(
                "--base-strip-components",
                type=_strip_count,
                help="override --strip-components for the base archive",
            )
            sub.add_argument(
                "--candidate-strip-components",
                type=_strip_count,
                help="override --strip-components for the candidate archive",
            )
            sub.add_argument(
                "--explain-gate",
                action="store_true",
                help="include evaluated change categories in the JSON report",
            )
            sub.add_argument(
                "--gate-tree",
                action="append",
                default=[],
                type=_tree_option,
                metavar="PATH",
                help="gate only changes below this literal directory (repeatable); report all",
            )
            sub.add_argument(
                "--fail-on",
                action="append",
                choices=("added", "removed", "changed"),
                help="exit 1 only for listed change categories (repeatable; default: all)",
            )
        else:
            sub.add_argument("artifact", type=Path)
        if name == "check":
            sub.add_argument(
                "--require-tree",
                action="append",
                default=[],
                type=_tree_option,
                metavar="PATH",
                help="require at least one file inside a literal directory (repeatable)",
            )
            sub.add_argument(
                "--require",
                action="append",
                default=[],
                type=_absolute_option,
                metavar="PATH",
                help="require this literal file path (repeatable)",
            )
            sub.add_argument(
                "--forbid",
                action="append",
                default=[],
                type=_absolute_option,
                metavar="PATH",
                help="reject this literal file path (repeatable)",
            )
            sub.add_argument(
                "--forbid-tree",
                action="append",
                default=[],
                type=_tree_option,
                metavar="PATH",
                help="forbid files inside a literal directory (repeatable)",
            )
            sub.add_argument("--max-bytes", type=_nonnegative, help="maximum total member bytes")
            sub.add_argument(
                "--max-file-bytes", type=_nonnegative, help="maximum expanded bytes per file"
            )
    return parser


def _check(args: argparse.Namespace, entries: dict[str, Entry]) -> int:
    paths = entries.keys()
    size = sum(entry.size for entry in entries.values())
    missing = sorted(set(args.require) - paths)
    pending_trees = set(args.require_tree)
    for path in paths:
        if not pending_trees:
            break
        pending_trees.difference_update(_ancestors(path))
    missing_trees = sorted(pending_trees)
    trees = set(args.forbid_tree)
    forbidden = sorted((set(args.forbid) & paths) | {p for p in paths if _under_tree(p, trees)})
    over_budget = args.max_bytes is not None and size > args.max_bytes
    file_limit: int | None = args.max_file_bytes
    oversized: dict[str, int] = {}
    if file_limit is not None:
        oversized = {
            path: entry.size for path, entry in sorted(entries.items()) if entry.size > file_limit
        }
    passed = not (missing or missing_trees or forbidden or over_budget or oversized)
    result: dict[str, object] = {
        "status": "pass" if passed else "fail",
        "file_count": len(entries),
        "bytes": size,
        "missing": missing,
        "forbidden": forbidden,
        "max_bytes": args.max_bytes,
        "over_budget": over_budget,
    }
    if args.require_tree:
        result["missing_trees"] = missing_trees
    if file_limit is not None:
        result["max_file_bytes"] = file_limit
        result["oversized_files"] = [
            {"path": path, "size": count} for path, count in oversized.items()
        ]
    lines = [f"{'PASS' if passed else 'FAIL'}: {len(entries)} files, {size} expanded bytes"]
    lines += [f"MISSING   {_quoted(path)}" for path in missing]
    lines += [f"MISSING TREE {_quoted(path)}" for path in missing_trees]
    lines += [f"FORBIDDEN {_quoted(path)}" for path in forbidden]
    if over_budget:
        lines.append(f"SIZE      {size} > {args.max_bytes} bytes")
    for path, count in oversized.items():
        lines.append(f"FILE SIZE {_quoted(path)}: {count} > {file_limit} bytes")
    _emit(result, lines, args.format)
    return int(not passed)


def _diff(args: argparse.Namespace) -> int:
    base_strip = args.base_strip_components
    candidate_strip = args.candidate_strip_components
    base = inventory(
        args.base, strip_components=args.strip_components if base_strip is None else base_strip
    )
    head = inventory(
        args.candidate,
        strip_components=args.strip_components if candidate_strip is None else candidate_strip,
    )
    trees = set(args.gate_tree)
    unmatched_trees = trees.copy()
    for path in chain(base, head):
        if not unmatched_trees:
            break
        unmatched_trees.difference_update(_ancestors(path))
    if unmatched_trees:
        missing_trees = ", ".join(_quoted(path) for path in sorted(unmatched_trees))
        raise ArtifactError(f"gate tree has no files in either artifact: {missing_trees}")
    added = sorted(head.keys() - base.keys())
    removed = sorted(base.keys() - head.keys())
    changed = sorted(path for path in base.keys() & head.keys() if base[path] != head[path])
    categories = {"added": added, "removed": removed, "changed": changed}
    selected = [category for category in categories if category in (args.fail_on or categories)]
    matched = [
        category
        for category in selected
        if any(not trees or _under_tree(path, trees) for path in categories[category])
    ]
    gate_lines: list[str] = []
    if trees:
        gate_lines.append("GATE TREES: " + ", ".join(_quoted(path) for path in sorted(trees)))
    if args.fail_on or trees:
        if matched:
            gate_lines.append(f"GATE FAIL: selected changes found ({', '.join(matched)})")
        else:
            gate_lines.append(f"GATE PASS: no selected changes ({', '.join(selected)})")
    result: dict[str, object] = {
        "added": [{"path": name, **asdict(head[name])} for name in added],
        "removed": [{"path": name, **asdict(base[name])} for name in removed],
        "changed": [
            {"path": name, "base": asdict(base[name]), "candidate": asdict(head[name])}
            for name in changed
        ],
    }
    if args.explain_gate:
        gate = {
            "status": "fail" if matched else "pass",
            "selected": selected,
            "matched": matched,
        }
        if trees:
            gate["trees"] = sorted(trees)
        result["gate"] = gate
    _emit(
        result,
        [f"ADDED   {_quoted(name)}" for name in added]
        + [f"REMOVED {_quoted(name)}" for name in removed]
        + [f"CHANGED {_quoted(name)}" for name in changed]
        + [f"{len(added)} added, {len(removed)} removed, {len(changed)} changed"]
        + gate_lines,
        args.format,
    )
    return int(bool(matched))


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "diff" and args.explain_gate and args.format != "json":
        parser.error("--explain-gate requires --format json")
    if args.command == "check":
        if not (
            args.require
            or args.require_tree
            or args.forbid
            or args.forbid_tree
            or args.max_bytes is not None
            or args.max_file_bytes is not None
        ):
            parser.error("check needs a path, tree, or byte-budget rule; see check --help")
        if set(args.require) & set(args.forbid):
            parser.error("a path cannot be both required and forbidden")
        trees = set(args.forbid_tree)
        if any(_under_tree(path, trees) for path in args.require):
            parser.error("a required path cannot be inside a forbidden tree")
        if any(tree in trees or _under_tree(tree, trees) for tree in args.require_tree):
            parser.error("a required tree cannot be forbidden or inside a forbidden tree")
    try:
        if args.command == "diff":
            return _diff(args)
        entries = inventory(args.artifact, strip_components=args.strip_components)
        if args.command == "check":
            return _check(args, entries)
        _emit(
            {"files": _rows(entries)},
            [
                f"{entry.sha256}  {entry.size:>10}  {_quoted(name)}"
                for name, entry in sorted(entries.items())
            ],
            args.format,
        )
        return 0
    except ArtifactError as exc:
        print(f"packgate: {str(exc).encode('unicode_escape').decode('ascii')}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        # Exit without re-flushing a pipe closed by the downstream process.
        try:
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        return 2
