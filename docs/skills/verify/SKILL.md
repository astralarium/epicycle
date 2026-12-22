---
name: verify
description: The kit's two checks and the check per change kind. Use to verify a change to the kit, pick a task's check, or read a failing check.
---

# Verify

<!-- epicycle:verify -->

## Contract

- A change is verified when the check its kind runs passes on this machine.
  Where that check is `check.commit` and the pre-commit hook runs it, a commit runs it.
- Checks come from this skill, `epicycle.json` and the workspace's entry for the repo.
  `check.merge` runs at each feature's end, before its PR is marked ready.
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
- the check: `check.commit` of the repo's `epicycle.json`,
  or, in a repo without its own `epicycle.json`, of the workspace's entry for the repo
- a golden file: `git show <revision>:<path>`
- scratch files: a `mktemp -d` folder

Where neither this skill's Check per change kind nor that `check.commit` gives a check,
the repo has none; the user gets an item proposing one.

<!-- epicycle:verify -->

## Checks

Run from the checkout root; `epicycle.json` names them.

- `./check`, check.commit, which pre-commit runs on every commit in the machine's check turn:
  the verification of the marked blocks in `AGENTS.md` and this skill against `blocks/`,
  the lint (`tests/lint`),
  the script tests (`tests/test_*.py`, parallel jobs through `tests/run-tests`)
  and the distribution into fixture consumers (`tests/test-distribution`).
  Run it alone through `epc check`; 295 s on a 12-core Mac.
- `./check --full`, check.merge: `./check` with the package tests in `tests/test_bootstrap.py`,
  which build the PyPI package offline and install it into fresh virtual environments.
  They need `build`, `setuptools>=77` and `setuptools-scm>=8` in `python3`.
  Run it alone through `PATH="<build venv>/bin:$PATH" epc check --merge`
  (the build venv: `DEVELOPMENT.md`, Tests); about 320 s on the same Mac.
- `tests/lint [--fix] [<path>...]` runs ruff, ty, mdformat and Vale alone
  (the tools: `DEVELOPMENT.md`, Setup).
- `tests/run-tests [module | module.Class]...` runs the named script tests alone.
  `KIT_TEST_JOBS` sets the jobs at a time, the usable cores by default.
  The usable cores are the CPU affinity, which ignores a cgroup CPU quota:
  in a container with a quota, set `KIT_TEST_JOBS` to the quota's cores.

`epc doctor` checks the workspace and each repo's primary checkout:
`epicycle.json`, the blocks, the verify skill, the `CLAUDE.md` import,
the hook shims, the harness and the repo's settings on the code host.
In the kit, each commit's `./check` verifies the marked blocks.
In a consumer, `epc sync` and `epc doctor` verify the primary checkouts' blocks,
and `epc pr ready` a PR head's.

## Base check

`./check` passes on the base before work starts.

## Quick runs

One or two test modules through `tests/run-tests <module>`, at `KIT_TEST_JOBS=4`,
and `tests/lint <path>...` on the files changed.

## Check per change kind

| Change                                                                                                                                                   | Check            |
| -------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------- |
| any change                                                                                                                                               | `./check`        |
| `pyproject.toml`, `MANIFEST.in`, `packaging/`, `lib/epicycle/environment.py`, `lib/epicycle/launcher.py`, `lib/epicycle/layout.py`, `.github/workflows/` | `./check --full` |

## User checks

A release: run the `release` workflow on `main` (`gh workflow run release`).
It tags `main` as the next `vMAJOR.MINOR.PATCH` and publishes it (`DEVELOPMENT.md`, Releases).

## Golden file at a revision

The kit's golden files are its fixtures: `git show <revision>:tests/fixtures/<path>`.

## Review scratch folder

A directory from `mktemp -d`, outside the checkout; delete it when the review ends.

## Reading failures

- The verification and `bin/epc doctor` print one line per problem,
  naming the file and, for a block, the first differing word.
  After a change in `blocks/`, update its copy in `AGENTS.md` or this skill to match.
- `./check` prints each step; a failing step prints its full output.
  The lint prints a line per finding; where it names `tests/lint --fix`, run that.
  The script tests print a line per module;
  a failing job prints its output and the command rerunning it.
  A unittest failure names the test, whose name states the behaviour.
  `tests/test-distribution` prints a `FAIL` line per failed check.
- A test run alone through `python3 -m unittest` that leaves a temporary directory
  behind (`epicycle-*` in `$TMPDIR`) failed before its cleanup; delete it.
  `tests/run-tests` removes its temporary root at exit.
