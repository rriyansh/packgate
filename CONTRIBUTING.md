# Contributing to Packgate

Use Python 3.10 or newer. Work in a dedicated branch, make one focused change
per commit, and explain the observed problem and verification in your PR.

```sh
python -m venv .venv
. .venv/bin/activate                       # PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m unittest discover -s tests -v
python -m ruff check src tests
python -m ruff format --check src tests
python -m mypy src tests
python -m coverage run -m unittest discover -s tests
python -m coverage report --fail-under=85
```

Tests generate local archives, not network downloads. When extending the input
formats or policy syntax, add a fixture for the success case and one for every
new error contract. Preserve deterministic output and the existing exit codes.

Before a release, build a wheel, inspect it with Packgate, install that wheel
into a fresh virtual environment, and run the installed CLI. The test suite
and the GitHub Actions matrix should be green before tagging.
