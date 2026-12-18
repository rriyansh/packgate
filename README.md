# Packgate

**Catch missing files before you ship an npm tarball, Python wheel, or ZIP release.**

A repository can build and test successfully while the artifact is missing a
runtime file. Packgate checks the exact local package you're about to publish
and returns an exit code your CI can enforce. It can also tell you which paths
were added, removed, or changed between two builds. It doesn't extract files,
install the package it inspects, or make network requests.

Maintained by [Reyansh Dixit](https://github.com/rriyansh), with related projects in the [portfolio](https://iamreyansh.online/).

## Quickstart & Run Commands

Python 3.10+.

None. No `.env.example` or required runtime variables.

```bash
git clone --branch main https://github.com/rriyansh/packgate.git && cd packgate
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python - <<'PY'
from zipfile import ZipFile
with ZipFile("sample-package.zip", "w") as artifact:
    artifact.writestr("package/README.md", "Example release\n")
PY
.venv/bin/packgate check sample-package.zip --require package/README.md
.venv/bin/packgate list sample-package.zip
```

The generated local ZIP gives a passing check without assuming a pre-existing release artifact. Packgate does not start a server. To verify the failure path, run `.venv/bin/packgate check sample-package.zip --require package/missing.js` separately: a valid ZIP missing a required path exits 1. An unreadable or missing ZIP exits 2 instead.

## Quickstart

Requires Python 3.10 or newer. Install the 0.2.0 release:

```sh
python -m pip install "git+https://github.com/rriyansh/packgate.git@v0.2.0"
```

Check a real npm tarball from your project root:

```sh
npm pack --ignore-scripts
packgate check my-package-1.0.0.tgz \
  --require package/package.json \
  --require package/dist/index.js \
  --forbid package/.env
```

Replace the tarball name and entry point with yours. Run your regular build
first: `--ignore-scripts` is intentional in the example and will not produce
generated files for you. Use your real release command if it runs lifecycle
scripts required to produce the exact published artifact.

Compare local build artifacts, such as the portable ZIP from the last release
and one produced in the current CI job:

```sh
packgate diff old.zip candidate.zip --format json
```

Print path, expanded size, and SHA-256 for each member:

```sh
packgate list dist/packgate-0.2.0-py3-none-any.whl
```

### What a failed gate looks like

```text
FAIL: 2 files, 47 expanded bytes
MISSING   "package/dist/index.js"
FORBIDDEN "package/.env"
```

Paths are case-sensitive, literal, and sorted. For example, use the exact
`package/dist/index.js`, not `dist/*.js`. All output is local; a JSON report
contains paths and fingerprints, so review it before posting publicly.

## CI release gate

Run this after building the final wheel and before any publish step. The
example accepts an explicit artifact path instead of an ambiguous shell glob:

```sh
packgate check dist/your_project-1.0.0-py3-none-any.whl \
  --require your_project/__init__.py \
  --require your_project/cli.py \
  --forbid-tree tests \
  --max-bytes 5242880 \
  --max-file-bytes 2097152
```

Use repeatable `--require-tree` when filenames change between builds, for example
`--require-tree static/js` to require at least one bundled asset under that
literal directory, regardless of its filename. The check looks for regular-file
descendants after strip normalization; directory metadata and a file named
exactly `static/js` do not satisfy it. JSON reports add a `missing_trees` array
when this rule is supplied.

Use repeatable `--forbid-tree` for directories that should not ship, without
listing every fixture. `--forbid-tree tests` catches `tests/unit/test_cli.py`,
but not `tests-data.py` or a regular file named `tests`. This literal path is
relative to the archive after any `--strip-components` adjustment. Matches
appear in the existing `forbidden` report.

`--max-bytes` caps the whole archive's expanded file content.
`--max-file-bytes` independently caps each expanded file, so a bundle can fail
even when the artifact is under budget. Sizes equal to either cap pass.
For per-file failures, text names the oversized paths and JSON adds
`max_file_bytes` and `oversized_files` (path and size), only when that
policy is requested.

The same command works from GitHub Actions, GitLab CI, CircleCI, or Jenkins.
Install Packgate into your release job's environment and pin a reviewed
commit when reproducibility matters. Set the publish stage to run only if the
gate passed. Validate the package's installed behavior separately: this
command verifies files, not dynamic imports or entry-point execution.

| Command | What it checks | Exit behavior |
| --- | --- | --- |
| `list ARTIFACT` | Path, expanded byte size, SHA-256 | `0` for a readable artifact |
| `check ARTIFACT` | Required/forbidden paths and trees, total or per-file byte limits | `0` pass, `1` policy failed |
| `diff BASE CANDIDATE` | Added, removed, and byte-changed members | `0` no selected differences, `1` selected differences found (all categories by default) |

All commands use `2` for usage and artifact errors, take
`--format text|json` (JSON schema version 1), and accept
`--strip-components N` to remove a known archive-root prefix before comparing
paths. Every strip count must be between 0 and 32 and is checked before either
archive is read. If stripping would erase a file path or create a collision, the command
fails instead of guessing. For `diff`, the shared strip count is the default
for both sides; override either side with `--base-strip-components N` or
`--candidate-strip-components N`. Set a side to `0` to leave its members
unchanged. For example, if only the npm tarball puts files under `package/`:

```sh
packgate diff previous.zip candidate.tgz --candidate-strip-components 1
```

### Review expected changes without blocking the release gate

To allow new files while blocking removals and byte changes, gate on those
categories explicitly:

```sh
packgate diff previous.zip candidate.zip --fail-on removed --fail-on changed
```

Repeat `--fail-on` for any combination of `added`, `removed`, and `changed`.
Text and JSON still report every difference. With `--fail-on`, text output
also explains which categories blocked the gate or why it passed. JSON is
unchanged unless you pass `--format json --explain-gate`. That adds a `gate`
object with `status` (`pass` or `fail`), `selected` categories and `matched`
categories without hiding advisory differences. Artifact and usage errors still
exit `2`, independent of selection.

Use `--gate-tree PATH` to limit the release gate to files under a literal
directory while still reporting changes everywhere. The path is evaluated after
prefix stripping, and the option can be repeated. A tree missing from both
artifacts is an error, so a typo cannot silently pass the gate. For example, gate changes
under `dist/` while keeping changes under `docs/` visible in the report:

```sh
packgate diff previous.zip candidate.tgz --candidate-strip-components 1 \
  --gate-tree dist --format json --explain-gate
```

If you expect arbitrary changes, run the default `diff` as a review step. Exit `1` means files differ; exit `2` means the comparison could not run. Do not use `|| true` for both cases:

```sh
status=0
packgate diff previous.zip candidate.zip --format json > packgate-diff.json || status=$?
case "$status" in
  0) echo "No file changes" ;;
  1) echo "Review packgate-diff.json for the expected changes" ;;
  *) exit "$status" ;;
esac
```

Run `packgate check` separately to enforce the actual release policy. The repository's [CI workflow](.github/workflows/ci.yml) also installs its built wheel in a clean environment and verifies that the console script works outside the checkout.

### Diagnose a path mismatch before changing the policy

Run `packgate list CANDIDATE` first and use the regular-file paths it prints.
If the candidate uses a wrapper directory, run the list again with
`--strip-components 1` to preview how the gate will see it. Use the same strip
value with `check`, or a per-side value with `diff` when only one artifact has
the wrapper. Don't add a strip step just to make a missing path disappear: make
sure the intended runtime entry point actually exists in the artifact.

A `diff --fail-on removed` comparison can pass while still showing changed and
added files. Archive inventory errors are separate from that policy: exit `2`
means you did not get a trustworthy comparison at all.

## Scope and design

```mermaid
flowchart LR
  A["Local wheel / ZIP / tarball"] --> B["Read member headers"]
  B --> C["Validate paths and enforce bounds"]
  C --> D["Stream file bytes into SHA-256"]
  D --> E["Sorted file inventory"]
  E --> F["Release policy checks"]
  E --> G["Path-level artifact diff"]
```

Supported suffixes: `.whl`, `.zip`, `.jar`, `.tgz`, `.tar.gz`, and
`.tar`. No runtime dependencies. Packgate won't extract any archive, and
rejects unsupported special entries (including symlinks, hardlinks, sparse
files, and encrypted ZIP entries). It bounds an input to 256 MiB, individual
files to 128 MiB, expanded regular files in an artifact to 512 MiB, archive
members to 20,000, and TAR stream expansion including metadata to 544 MiB.
Hashing reads file bodies incrementally; member indexes stay in memory.

Diff compares regular file bytes and exact path names only. Timestamps,
container order, compression changes, permissions, and archive signatures are
not compared. This is a release sanity check, not a comprehensive package
validator, vulnerability scanner, reproducible-build proof, or substitute for
testing a clean install. Wheel distribution-version directories may appear as
added/removed paths when comparing different versions; review those changes
rather than assuming they are regressions.

## Why this exists

* [OpenClaw #64348](https://github.com/openclaw/openclaw/issues/64348) shows a
  released npm package missing scenario data.
* [OmniRoute #5227](https://github.com/cheaper-inference/OmniRoute/issues/5227)
  documents a global install failing because a required runtime module was
  absent from the shipped package.
* [Developers discussing Diffoscope](https://news.ycombinator.com/item?id=39962303)
  describe the value of artifact-level comparison. Use Diffoscope for deep
  metadata and binary analysis, or [npm diff](https://docs.npmjs.com/cli/commands/npm-diff)
  for npm-specific content diffs. Packgate is intentionally narrower: a
  registry-independent list of shipped paths and a CI policy exit code.

See [CONTRIBUTING.md](CONTRIBUTING.md) for tests and release checks.
