---
name: verify
description: The kit's three checks and the check per change kind. Use to verify a change to the kit or pick a task's check.
---

# Verify

## Checks

Run from the checkout root; `./check -h` prints what each does.

- `./check --changed`, `check.commit`: pre-commit runs it at every commit.
  It runs no test, so run the Quick runs first.
- `./check --task`, `check.feature`: runs at each finish.
  Run it as `epc check`, in the background: `./check --task` by hand runs the whole suite.
  It runs the test modules the change adds or edits,
  and those named after the `lib` modules it changes;
  a change to what every test uses runs the whole suite.
  Run the other tests the change touches as Quick runs.
- `./check`, `check.pr`: the whole suite, runs at each feature's end;
  run it alone through `epc check --pr`, in the background.
- `./check --full`: CI runs it on each PR;
  run it as `PATH="<build venv>/bin:$PATH" epc lock -- ./check --full`, in the background
  (the build venv: `DEVELOPMENT.md`, Tests).

A missing lint tool, or one at another version, is the user's to install.

## Base check

`./check` passes on the base before work starts.

## Quick runs

The tests the change touches,
through `tests/run-tests <module | module.Class | module.Class.test>...` at `KIT_TEST_JOBS=4`,
and `tests/lint <path>...` on the files changed.

## Check per change kind

| Change | Check |
| -- | -- |
| any change | `epc check` |
| `pyproject.toml`, `lib/epicycle/environment.py`, `lib/epicycle/launcher.py`, `lib/epicycle/layout.py`, `lib/epicycle/lock.py`, `lib/epicycle/release.py`, `.github/workflows/` | `./check --full` |

## User checks

A release: run the `release` workflow on `main` (`gh workflow run release`).
The run builds a trial wheel and waits: try it, then approve the run
(`DEVELOPMENT.md`, Try the wheel).

## Golden file at a revision

The kit's golden files are its fixtures: `git show <revision>:tests/fixtures/<path>`.

## Review scratch folder

A directory from `mktemp -d`, outside the checkout; delete it when the review ends.
