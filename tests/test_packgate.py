from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
import warnings
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from packgate.archive import ArtifactError, Entry, inventory, normalize_member
from packgate.cli import main


def write_tar(target: Path, items: dict[str, bytes], *, compress: bool = False) -> None:
    with tarfile.open(target, "w:gz" if compress else "w") as arch:
        for name, data in items.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            arch.addfile(member, io.BytesIO(data))


class Artifacts(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def zip(self, name: str, items: dict[str, bytes]) -> Path:
        path = self.root / name
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as arch:
            for member, data in items.items():
                arch.writestr(member, data)
        return path

    def cli(self, *args: str | Path) -> subprocess.CompletedProcess[str]:
        # Preserve PYTHONPATH for contributor builds when running from source.
        return subprocess.run(
            [sys.executable, "-m", "packgate", *map(str, args)],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env=os.environ.copy(),
        )

    @unittest.skipIf(os.name == "nt", "closed anonymous pipe behavior is POSIX-specific")
    def test_cli_handles_consumer_closing_stdout(self) -> None:
        path = self.zip("small.zip", {"file.txt": b"a"})
        for output_format in ("text", "json"):
            with self.subTest(output_format=output_format):
                read_end, write_end = os.pipe()
                os.close(read_end)
                try:
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "packgate",
                            "list",
                            str(path),
                            "--format",
                            output_format,
                        ],
                        stdout=write_end,
                        stderr=subprocess.PIPE,
                        text=True,
                        check=False,
                        timeout=10,
                    )
                finally:
                    os.close(write_end)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stderr, "")

    def test_zip_wheel_jar_inventory(self) -> None:
        for suffix in ("zip", "whl", "jar"):
            with self.subTest(suffix=suffix):
                p = self.zip(f"sample.{suffix}", {"pkg/": b"", "pkg/a.txt": b"x", "empty": b""})
                self.assertEqual(
                    inventory(p),
                    {
                        "pkg/a.txt": Entry(1, hashlib.sha256(b"x").hexdigest()),
                        "empty": Entry(0, hashlib.sha256(b"").hexdigest()),
                    },
                )

    def test_tar_variants_and_unicode(self) -> None:
        for suffix in ("tar", "tgz", "tar.gz"):
            p = self.root / f"sample.{suffix}"
            write_tar(p, {"./pkg/café": b"a"}, compress=suffix != "tar")
            self.assertEqual(set(inventory(p)), {"pkg/café"})

    def test_tar_directory_is_not_a_file(self) -> None:
        p = self.root / "sample.tar"
        with tarfile.open(p, "w") as arch:
            for name in (".", "./pkg/"):
                directory = tarfile.TarInfo(name)
                directory.type = tarfile.DIRTYPE
                arch.addfile(directory)
        self.assertEqual(inventory(p), {})

    def test_missing_file_and_unsupported_suffix(self) -> None:
        with self.assertRaisesRegex(ArtifactError, "regular file"):
            inventory(self.root / "missing.zip")
        p = self.root / "bad.txt"
        p.write_text("text", encoding="utf-8")
        with self.assertRaisesRegex(ArtifactError, "expected"):
            inventory(p)

    def test_corrupt_zip_tar_gzip(self) -> None:
        for name in ("bad.zip", "bad.tar", "bad.tgz"):
            with self.subTest(name=name):
                p = self.root / name
                p.write_bytes(b"not a valid package")
                with self.assertRaisesRegex(ArtifactError, "unreadable"):
                    inventory(p)

    def test_gzip_bad_trailer(self) -> None:
        tar = self.root / "sample.tar"
        write_tar(tar, {"pkg/file": b"payload"})
        p = self.root / "broken.tgz"
        p.write_bytes(gzip.compress(tar.read_bytes())[:-2])
        with self.assertRaises(ArtifactError):
            inventory(p)

    def test_path_validation(self) -> None:
        for invalid in (
            "",
            "/abs",
            "C:relative",
            r"a\b",
            "a/../b",
            "a//b",
            "a\n",
            "x\x00",
            "a\u202e",
            "a" * 1025,
        ):
            with self.subTest(path=invalid), self.assertRaises(ArtifactError):
                normalize_member(invalid)
        self.assertEqual(normalize_member("././a.txt"), "a.txt")

    def test_duplicate_and_parent_paths_rejected(self) -> None:
        p = self.root / "dup.zip"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(p, "w") as arch:
                arch.writestr("same", b"a")
                arch.writestr("same", b"b")
        with self.assertRaisesRegex(ArtifactError, "duplicate"):
            inventory(p)
        p = self.zip("parent.zip", {"pkg": b"a", "pkg/nested/child": b"b"})
        with self.assertRaisesRegex(ArtifactError, "parent directory"):
            inventory(p)

    def test_links_are_rejected_in_both_formats(self) -> None:
        tar = self.root / "links.tar"
        with tarfile.open(tar, "w") as arch:
            info = tarfile.TarInfo("link")
            info.type = tarfile.SYMTYPE
            info.linkname = "elsewhere"
            arch.addfile(info)
        with self.assertRaisesRegex(ArtifactError, "non-regular"):
            inventory(tar)
        p = self.root / "links.zip"
        with zipfile.ZipFile(p, "w") as arch:
            zip_info = zipfile.ZipInfo("link")
            zip_info.create_system = 3
            zip_info.external_attr = (stat.S_IFLNK | 0o777) << 16
            arch.writestr(zip_info, b"elsewhere")
        with self.assertRaisesRegex(ArtifactError, "non-regular"):
            inventory(p)

    def test_strip_path_directory_and_collision(self) -> None:
        p = self.zip("file.zip", {"package/dir/a.js": b"x"})
        self.assertEqual(set(inventory(p, strip_components=1)), {"dir/a.js"})
        with self.assertRaisesRegex(ArtifactError, "cannot strip"):
            inventory(p, strip_components=3)
        with self.assertRaisesRegex(ArtifactError, "between"):
            inventory(p, strip_components=33)
        p = self.zip("collide.zip", {"one/x": b"x", "two/x": b"x"})
        with self.assertRaisesRegex(ArtifactError, "after stripping"):
            inventory(p, strip_components=1)

    def test_inventory_limits(self) -> None:
        p = self.zip("file.zip", {"a": b"abc", "b": b"x"})
        for variable, value, expected in (
            ("MAX_SOURCE", 1, "source size"),
            ("MAX_FILE", 2, "file size"),
            ("MAX_TOTAL", 3, "total expanded"),
            ("MAX_MEMBERS", 1, "exceeds 1 members"),
        ):
            with (
                self.subTest(variable=variable),
                patch(f"packgate.archive.{variable}", value),
                self.assertRaisesRegex(ArtifactError, expected),
            ):
                inventory(p)
        p = self.root / "sample.tar"
        write_tar(p, {"a": b"x"})
        with (
            patch("packgate.archive.MAX_TAR_STREAM", 2),
            self.assertRaisesRegex(ArtifactError, "stream limit"),
        ):
            inventory(p)

    def test_cli_list_version_and_json(self) -> None:
        p = self.zip("file.zip", {"z": b"z", "a": b"a"})
        result = self.cli("list", p, "--format", "json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual([item["path"] for item in payload["files"]], ["a", "z"])
        self.assertEqual(self.cli("--version").stdout.strip(), "packgate 0.3.0")
        self.assertIn('"a"', self.cli("list", p).stdout)

    def test_cli_policy_and_exit_codes(self) -> None:
        p = self.zip("file.zip", {"include": b"abc", "dev": b"x"})
        result = self.cli("check", p, "--require", "include", "--max-bytes", "4")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.cli(
            "check",
            p,
            "--require",
            "missing",
            "--forbid",
            "dev",
            "--max-bytes",
            "3",
            "--format",
            "json",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["missing"], ["missing"])
        self.assertEqual(payload["forbidden"], ["dev"])
        self.assertTrue(payload["over_budget"])
        human = self.cli("check", p, "--max-bytes", "0", "--forbid", "dev", "--require", "x")
        self.assertIn('MISSING   "x"', human.stdout)
        self.assertIn('FORBIDDEN "dev"', human.stdout)
        self.assertIn("4 > 0 bytes", human.stdout)

    def test_cli_per_file_budget_is_independent_of_total_budget(self) -> None:
        path = self.zip("release.zip", {"pkg/z.js": b"1234", "pkg/a.js": b"123", "pkg/b": b"12"})
        common = ("check", path, "--strip-components", "1")
        reported = self.cli(
            *common, "--max-bytes", "10", "--max-file-bytes", "2", "--format", "json"
        )
        self.assertEqual(reported.returncode, 1, reported.stderr)
        payload = json.loads(reported.stdout)
        self.assertFalse(payload["over_budget"])
        self.assertEqual(payload["max_file_bytes"], 2)
        self.assertEqual(
            payload["oversized_files"],
            [
                {"path": "a.js", "size": 3},
                {"path": "z.js", "size": 4},
            ],
        )
        self.assertIn(
            'FILE SIZE "z.js": 4 > 2 bytes', self.cli(*common, "--max-file-bytes", "2").stdout
        )
        self.assertEqual(self.cli(*common, "--max-file-bytes", "4").returncode, 0)
        self.assertEqual(self.cli(*common, "--max-file-bytes", "0").returncode, 1)
        self.assertEqual(self.cli(*common, "--max-file-bytes", "-1").returncode, 2)
        no_cap = json.loads(self.cli(*common, "--max-bytes", "9", "--format", "json").stdout)
        self.assertNotIn("oversized_files", no_cap)

    def test_cli_can_forbid_a_release_subtree(self) -> None:
        path = self.zip(
            "release.zip",
            {"package/tests/unit/example.py": b"test", "package/tests-data.py": b"keep"},
        )
        common = ("check", path, "--strip-components", "1")
        result = self.cli(*common, "--forbid-tree", "tests/", "--format", "json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["forbidden"], ["tests/unit/example.py"])
        self.assertIn(
            'FORBIDDEN "tests/unit/example.py"',
            self.cli(*common, "--forbid-tree", "tests").stdout,
        )
        self.assertEqual(self.cli(*common, "--forbid-tree", "test").returncode, 0)
        self.assertEqual(self.cli(*common, "--forbid-tree", "../tests").returncode, 2)
        self.assertEqual(
            self.cli(
                *common, "--forbid-tree", "tests", "--require", "tests/unit/example.py"
            ).returncode,
            2,
        )

    def test_cli_usage_and_input_failures(self) -> None:
        p = self.zip("file.zip", {})
        for args in (
            ("check", p),
            ("check", p, "--require", "x", "--forbid", "x"),
            ("check", p, "--require", "../x"),
            ("check", p, "--max-bytes", "-5"),
            ("check", p, "--max-bytes", "oops"),
            ("list", p, "--strip-components", "33"),
            ("list", self.root / "broken.tgz"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Traceback", result.stderr)

    def test_check_help_distinguishes_literal_files_from_trees(self) -> None:
        result = self.cli("check", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("require this literal file path", result.stdout)
        self.assertIn("reject this literal file path", result.stdout)
        self.assertIn("require at least one file inside a literal directory", result.stdout)

    def test_identical_members_compare_equal_across_archive_formats(self) -> None:
        payload = {"pkg/hello.txt": b"hello", "pkg/empty.txt": b""}
        candidate = self.zip("candidate.whl", payload)
        base = self.root / "base.tgz"
        write_tar(base, payload, compress=True)
        result = self.cli("diff", base, candidate, "--format", "json", "--explain-gate")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "schema_version": 1,
                "added": [],
                "removed": [],
                "changed": [],
                "gate": {
                    "status": "pass",
                    "selected": ["added", "removed", "changed"],
                    "matched": [],
                },
            },
        )

    def test_cli_diff_true_member_bytes_and_archive_metadata(self) -> None:
        base = self.zip("base.zip", {"only-base": b"x", "same": b"x", "change": b"x"})
        head = self.zip("head.zip", {"same": b"x", "only-head": b"x", "change": b"y"})
        result = self.cli("diff", base, head, "--format", "json")
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["added"][0]["path"], "only-head")
        self.assertEqual(payload["removed"][0]["path"], "only-base")
        self.assertEqual(payload["changed"][0]["path"], "change")
        # Identical bytes in a different container and order are not drift.
        p = self.root / "same.tgz"
        write_tar(p, {"change": b"x", "same": b"x", "only-base": b"x"}, compress=True)
        self.assertEqual(self.cli("diff", base, p).returncode, 0)

    def test_cli_diff_selected_categories_preserve_report_and_error_codes(self) -> None:
        base = self.zip("base.zip", {"kept": b"x", "removed": b"x"})
        head = self.zip("head.zip", {"kept": b"x", "added": b"x"})
        updated = self.zip("updated.zip", {"kept": b"y", "removed": b"x"})

        # Selection changes only the gate, not the machine-readable report.
        default = self.cli("diff", base, head, "--format", "json")
        advisory = self.cli("diff", base, head, "--format", "json", "--fail-on", "changed")
        self.assertEqual(default.returncode, 1, default.stderr)
        self.assertEqual(advisory.returncode, 0, advisory.stderr)
        self.assertEqual(default.stdout, advisory.stdout)
        self.assertEqual(self.cli("diff", base, head, "--fail-on", "added").returncode, 1)
        self.assertEqual(
            self.cli("diff", base, head, "--fail-on", "changed", "--fail-on", "removed").returncode,
            1,
        )
        self.assertEqual(
            self.cli(
                "diff", base, updated, "--fail-on", "removed", "--fail-on", "changed"
            ).returncode,
            1,
        )
        self.assertEqual(self.cli("diff", base, base, "--fail-on", "added").returncode, 0)
        self.assertEqual(
            self.cli("diff", base, self.root / "unreadable.zip", "--fail-on", "added").returncode,
            2,
        )

    def test_cli_diff_json_can_explain_the_gate_without_hiding_differences(self) -> None:
        base = self.zip("base.zip", {"old.txt": b"x"})
        head = self.zip("head.zip", {"new.txt": b"x"})
        flags = ("--format", "json", "--explain-gate")
        advisory = self.cli("diff", base, head, *flags, "--fail-on", "changed")
        blocked = self.cli("diff", base, head, *flags, "--fail-on", "removed", "--fail-on", "added")
        default = self.cli("diff", base, head, *flags)
        invalid = self.cli("diff", base, head, "--explain-gate")

        self.assertEqual((advisory.returncode, blocked.returncode, default.returncode), (0, 1, 1))
        advisory_report = json.loads(advisory.stdout)
        self.assertEqual(
            advisory_report["gate"], {"status": "pass", "selected": ["changed"], "matched": []}
        )
        self.assertEqual(advisory_report["added"][0]["path"], "new.txt")
        self.assertEqual(advisory_report["removed"][0]["path"], "old.txt")
        self.assertEqual(
            json.loads(blocked.stdout)["gate"],
            {"status": "fail", "selected": ["added", "removed"], "matched": ["added", "removed"]},
        )
        self.assertEqual(
            json.loads(default.stdout)["gate"]["selected"], ["added", "removed", "changed"]
        )
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("--explain-gate requires --format json", invalid.stderr)

    def test_diff_gate_tree_keeps_advisory_changes_outside_gate(self) -> None:
        base = self.zip("old.zip", {"app/a": b"a", "apple/a": b"x"})
        head = self.zip("new.zip", {"pkg/app/a": b"a", "pkg/apple/a": b"new", "pkg/app/b": b"b"})
        args = ("diff", base, head, "--candidate-strip-components", "1", "--gate-tree", "app/")
        allowed = self.cli(*args, "--fail-on", "changed", "--format", "json", "--explain-gate")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        report = json.loads(allowed.stdout)
        self.assertEqual([row["path"] for row in report["changed"]], ["apple/a"])
        self.assertEqual(report["gate"]["trees"], ["app"])
        self.assertEqual(report["gate"]["matched"], [])
        denied = self.cli(*args, "--fail-on", "added")
        self.assertEqual(denied.returncode, 1, denied.stderr)
        self.assertIn('GATE TREES: "app"', denied.stdout)
        self.assertIn('CHANGED "apple/a"', denied.stdout)
        typo = self.cli(*args, "--gate-tree", "app-typo")
        self.assertEqual(typo.returncode, 2, typo.stderr)
        self.assertIn("gate tree has no files in either artifact", typo.stderr)

    def test_gate_tree_in_process_reports_pass_fail_and_invalid_scope(self) -> None:
        base = self.zip("base.zip", {"dist/a": b"a", "docs/old": b"readme"})
        head = self.zip("head.zip", {"pkg/dist/a": b"a", "pkg/other/new": b"new"})
        args = ["diff", str(base), str(head), "--candidate-strip-components", "1"]
        cases = (
            (["--gate-tree", "dist"], 0, "GATE PASS"),
            (["--gate-tree", "dist", "--gate-tree", "docs"], 1, "GATE FAIL"),
            (["--gate-tree", "typo"], 2, "gate tree has no files"),
            (["--gate-tree", "dist", "--format", "json", "--explain-gate"], 0, '"trees"'),
        )
        for flags, code, message in cases:
            with self.subTest(flags=flags):
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    self.assertEqual(main(args + flags), code)
                self.assertIn(message, stdout.getvalue() + stderr.getvalue())

    def test_cli_diff_text_explains_selective_gate_outcome(self) -> None:
        base = self.zip("base.zip", {"old.txt": b"x"})
        head = self.zip("head.zip", {"new.txt": b"x"})
        default = self.cli("diff", base, head)
        allowed = self.cli("diff", base, head, "--fail-on", "changed")
        blocked = self.cli(
            "diff", base, head, "--fail-on", "removed", "--fail-on", "added", "--fail-on", "added"
        )

        self.assertEqual((default.returncode, allowed.returncode, blocked.returncode), (1, 0, 1))
        self.assertNotIn("GATE", default.stdout)
        self.assertTrue(allowed.stdout.startswith(default.stdout))
        self.assertTrue(blocked.stdout.startswith(default.stdout))
        self.assertTrue(allowed.stdout.endswith("GATE PASS: no selected changes (changed)\n"))
        self.assertTrue(
            blocked.stdout.endswith("GATE FAIL: selected changes found (added, removed)\n")
        )

    def test_cli_diff_normalizes_different_archive_roots(self) -> None:
        base = self.zip("base.zip", {"readme.md": b"x", "src/app.py": b"old"})
        head = self.root / "candidate.tgz"
        write_tar(head, {"package/readme.md": b"x", "package/src/app.py": b"new"}, compress=True)
        result = self.cli(
            "diff", base, head, "--candidate-strip-components", "1", "--format", "json"
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["added"], [])
        self.assertEqual(payload["removed"], [])
        self.assertEqual([row["path"] for row in payload["changed"]], ["src/app.py"])

    def test_cli_diff_side_overrides_shared_default_including_zero(self) -> None:
        wrapped = self.zip("base.zip", {"package/readme.md": b"x"})
        flat = self.zip("candidate.zip", {"readme.md": b"x"})
        for base, head, flag in (
            (wrapped, flat, "--candidate-strip-components"),
            (flat, wrapped, "--base-strip-components"),
        ):
            with self.subTest(flag=flag):
                result = self.cli("diff", base, head, "--strip-components", "1", flag, "0")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("0 added, 0 removed, 0 changed", result.stdout)
        result = self.cli("diff", wrapped, flat, "--candidate-strip-components", "1")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("cannot strip", result.stderr)

    def test_require_tree_checks_stripped_file_descendants(self) -> None:
        path = self.zip(
            "assets.zip",
            {
                "bundle/static/js/app.123.js": b"code",
                "bundle/static-extra/a.js": b"code",
                "bundle/empty/": b"",
            },
        )
        base = ("check", path, "--strip-components", "1")
        present = self.cli(*base, "--require-tree", "static/", "--require-tree", "static/js")
        self.assertEqual(present.returncode, 0, present.stderr)
        missing = self.cli(
            *base,
            "--require-tree",
            "empty",
            "--require-tree",
            "stat",
            "--require-tree",
            "static/js/app.123.js",
            "--format",
            "json",
        )
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertEqual(
            json.loads(missing.stdout)["missing_trees"], ["empty", "stat", "static/js/app.123.js"]
        )
        visible = self.cli(*base, "--require-tree", "empty")
        self.assertIn('MISSING TREE "empty"', visible.stdout)
        contradiction = self.cli(*base, "--require-tree", "static/js", "--forbid-tree", "static")
        self.assertEqual(contradiction.returncode, 2)
        self.assertIn("a required tree cannot be forbidden", contradiction.stderr)

    def test_strip_policy_values_are_validated_before_inventory(self) -> None:
        base = self.zip("base.zip", {"file": b"x"})
        missing = self.root / "absent.zip"
        cases = (
            ("list", missing, "--strip-components", "33"),
            ("diff", missing, base, "--base-strip-components", "33"),
            ("diff", missing, base, "--candidate-strip-components", "33"),
            (
                "diff",
                base,
                base,
                "--strip-components",
                "33",
                "--base-strip-components",
                "0",
                "--candidate-strip-components",
                "0",
            ),
        )
        for arguments in cases:
            with self.subTest(args=arguments):
                result = self.cli(*arguments)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("must be between 0 and 32", result.stderr)
                self.assertNotIn("local regular file", result.stderr)
        wrapped = self.zip("wrapped.zip", {("nested/" * 32) + "file": b"x"})
        result = self.cli("diff", base, wrapped, "--candidate-strip-components", "32")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_main_directly_handles_all_command_paths(self) -> None:
        path = self.zip("direct.zip", {"pkg/file": b"x"})
        name = str(path)
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["list", name]), 0)
            self.assertEqual(main(["diff", name, name]), 0)
            self.assertEqual(main(["check", name, "--require", "pkg/file", "--format", "json"]), 0)
            self.assertEqual(main(["check", name, "--require", "other", "--max-bytes", "0"]), 1)
            self.assertEqual(main(["list", "does-not-exist.zip"]), 2)
            for args in (
                ["check", name],
                ["check", name, "--require", "x", "--forbid", "x"],
                ["check", name, "--require", "../x"],
                ["check", name, "--max-bytes", "oops"],
                ["check", name, "--max-bytes", "-1"],
            ):
                with self.assertRaises(SystemExit) as result:
                    main(args)
                self.assertEqual(result.exception.code, 2)
        self.assertIn('"status": "pass"', out.getvalue())
        self.assertIn("does-not-exist.zip", err.getvalue())

    def test_cli_reads_in_place_and_creates_nothing(self) -> None:
        p = self.zip("file.zip", {"nested/file.txt": b"x"})
        self.assertEqual(self.cli("list", p).returncode, 0)
        self.assertEqual(set(self.root.iterdir()), {p})


if __name__ == "__main__":
    unittest.main()
