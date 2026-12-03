---
name: verify
description: The kit's two checks and the gates built on them. Use to verify a change to the kit, pick a task's gate, or read a failing check.
---

# Verify

<!-- epicycle:verify -->

## Contract

- A change is verified when the levels its gate gives it pass on this machine.
- Results a subagent reports count only after you rerun them.
- This skill is the one source for gates.
- Never re-record a golden file (snapshot reference, fixture output) to silence an
  unexplained failure.
- User checks are listed for the user, never claimed.

The project part below provides, under these names:

- **Gate per change kind**: the levels each kind of change runs;
- **Milestone** and **Close**: the gates at epic milestones and before a PR;
- **Golden file at a revision**: how to view a golden file as of a commit;
- **Review scratch folder**: where reviewers write scratch files.
<!-- epicycle:verify -->

## Checks

Run from the checkout root; `epicycle.json` names them.

- `./check`, check.commit, which pre-commit runs on every commit: the verification of the
  marked blocks in `AGENTS.md` and this skill against `blocks/`, the script tests
  (`tests/test_*.py`) and the distribution into fixture consumers (`tests/test-distribution`);
  about two minutes.
- `./check --full`, check.merge: `./check` with the package tests in `tests/test_bootstrap.py`,
  which build the PyPI package offline and install it into fresh virtual environments. They
  need `build`, `setuptools>=77` and `setuptools-scm>=8` in `python3`, and fail without them:
  run `PATH="<build venv>/bin:$PATH" ./check --full` (the build venv: `DEVELOPMENT.md`, Tests);
  about three minutes.

`bin/epc doctor` checks the rest of the kit consuming itself: links, `epicycle.json`,
`core.hooksPath`, the agent settings.

## Base check

`./check` passes on the base before work starts.

## Gate per change kind

| Change | Gate | User check |
|---|---|---|
| any change | `./check` | |
| `pyproject.toml`, `MANIFEST.in`, `packaging/`, `.github/workflows/` | `./check --full` | |
| a release | | `scripts/release`: tags `origin/main` as the next `vMAJOR.MINOR.PATCH` (`DEVELOPMENT.md`) |

## Milestone

`./check --full`.

## Close

`./check --full` on the branch head, pushed.

## Golden file at a revision

The kit's golden files are its fixtures: `git show <revision>:tests/fixtures/<path>`.

## Review scratch folder

A directory from `mktemp -d`, outside the checkout; delete it when the review ends.

## Reading failures

- The verification and `bin/epc doctor` print one line per problem, naming the file and, for
  a block, the first differing word; a block change in `blocks/` means updating its copy in `AGENTS.md`
  or this skill to match.
- `./check` prints each step; a failing step prints its full output. A unittest failure names
  the test, whose name states the behaviour; `tests/test-distribution` prints a `FAIL` line
  per failed check.
- A test leaving a temporary directory behind (`epicycle-*` in `$TMPDIR`) failed before its
  cleanup; delete it.
