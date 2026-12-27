---
name: verify
description: The kit's three checks and the check per change kind. Use to verify a change to the kit or pick a task's check.
---

# Verify

<!-- epicycle:verify -->

## Contract

- A change is verified when the check its kind runs passes on this machine.
  A commit runs `check.commit` where the repo names that check.
- Checks come from this skill, `epicycle.json` and the workspace's entry for the repo.
  `check.pr` runs at each feature's end, before its PR is marked ready.
- Never re-record a golden file (snapshot reference, fixture output)
  to silence an unexplained failure.
- List user checks for the user; never claim them.

The project part below provides, under these names:

- **Base check**: what passes on the base before work starts;
- **Check per change kind**: the check each kind of change runs;
- **Quick runs**: tests scoped to the code a change touches;
- **User checks**: what only the user can verify, and what passes;
- **Golden file at a revision**: how to view a golden file as of a commit;
- **Review scratch folder**: where reviewers write scratch files.

A part left out falls back:

- quick runs: the tests a change touches
- the check: `check.feature` of the repo's `epicycle.json`,
  or, in a repo without its own `epicycle.json`, of the workspace's entry for the repo
- a golden file: `git show <revision>:<path>`
- scratch files: a `mktemp -d` folder

Where neither this skill's Check per change kind nor that `check.feature` gives a check,
the check is the tests a change touches.
Where the repo names no check, the user gets an item proposing a `check.feature`.

<!-- epicycle:verify -->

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
