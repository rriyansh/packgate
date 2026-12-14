# Changelog

## 0.3.0 (source; not tagged)

- Validate all CLI strip component counts before opening either archive.

- Explain pass/fail decisions in diff text output when `--fail-on` is used.

- Reject all shipped files inside literal directories via repeatable `check --forbid-tree`.

- Enforce an expanded-byte limit per archived file with `check --max-file-bytes`.

- Gate on selected diff categories with repeatable `--fail-on` flags while
  keeping the full report and existing default behavior.

## 0.2.0

- Compare packages with different wrappers without extracting them.
  `diff` accepts `--base-strip-components` and `--candidate-strip-components`
  independently; the older `--strip-components` option still applies to both
  sides by default.
- Existing report schemas and exit codes are unchanged.

## 0.1.0

- Initial release: inventory, policy checks and content diffs for local
  npm tarballs, wheels and ZIP archives.
