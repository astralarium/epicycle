---
name: verify
description: The kit's three checks and the check per change kind. Use to verify a change to the kit or pick a task's check.
---

# Verify

## Checks

Run from the checkout root; `./check -h` prints what each does.

- `./check --changed`, `check.commit`: pre-commit runs it at every commit.
  It runs no test, so run the Quick runs first.
- `./check --task`, `check.task`: runs at each finish.
  Run it as `epc check`, in the background: `./check --task` by hand runs the whole suite.
  It runs the test modules the change adds or edits,
  and those named after the `lib` modules it changes;
  a change to what every test uses runs the whole suite.
  It leaves out tests of the change that are in other modules:
  run those as Quick runs, by class or test.
- `./check`: the whole suite.
  No step of the workflow runs it on this machine.
- `./check --full`: the whole suite and the package tests.
  GitHub runs it on each PR; do not run it yourself.

A missing lint tool, or one at another version, is the user's to install.

## Base check

GitHub's checks of `main` have passed; `epc next` names a failed one.

## Quick runs

The tests of what changed,
through `tests/run-tests <module | module.Class | module.Class.test>...` at `KIT_TEST_JOBS=4`,
and `tests/lint <path>...` on the files changed.
Run a whole module only where the step adds it or changes what all its tests use.

## Check per change kind

| Change | Check |
| -- | -- |
| any change | `epc check` |
| `pyproject.toml`, `lib/epicycle/environment.py`, `lib/epicycle/launcher.py`, `lib/epicycle/layout.py`, `lib/epicycle/lock.py`, `.github/release.py` | `epc check`, and the package tests |

The package tests need the build venv (`DEVELOPMENT.md`, Tests):
`PATH="<build venv>/bin:$PATH" KIT_PACKAGE_TESTS=1 tests/run-tests test_bootstrap`.

## User checks

A release: run the `release` workflow on `main` (`gh workflow run release`).
The run builds a trial wheel and waits: try it, then approve the run
(`DEVELOPMENT.md`, Try the wheel).

## Golden file at a revision

The kit's golden files are its fixtures: `git show <revision>:tests/fixtures/<path>`.

## Review scratch folder

A directory from `mktemp -d`, outside the checkout; delete it when the review ends.
