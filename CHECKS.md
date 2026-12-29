# Repository checks

Install uv, then run `bash .github/check.sh` from the repository root. The script pins Python 3.12. The same command runs on pull requests and pushes to main.

- Ruff checks lint and formatting everywhere, and requires annotated arguments and returns in `src` and `scripts`. This does not measure inferred type coverage.
- ty checks `src` and `scripts`, with warnings as errors. Tests are not type-checked.
- Pytest requires 100% line and branch coverage of the Python in `src` and `scripts`. Tests use fakes and never contact Telegram or Bale.
- `scripts/run.sh` gets a Bash syntax check. Its line coverage is not measured.
- The package step installs only the locked runtime dependencies in a clean directory and imports the entry modules offline.
