---
name: verify
description: The kit's verification ladder and gates. Use to verify a change to the kit, pick a task's gate, or read a failing check.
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

## Ladder

Run from the checkout root. Each level includes the one before it.

| Level | Command | Checks | Takes |
|---|---|---|---|
| 0 | `bin/epicycle check` | the kit consuming its own working tree: links, the marked blocks in `AGENTS.md` and `docs/skills/verify/SKILL.md` against `blocks/`, `epicycle.json`, `core.hooksPath`, the agent settings, the Workflow keys | seconds |
| 1 | `./check` | level 0, the script tests (`tests/test_*.py`) and the distribution into fixture consumers (`tests/test-distribution`) | about two minutes |
| 2 | `PATH="<build venv>/bin:$PATH" ./check` | level 1 with the package tests in `tests/test_bootstrap.py`, which skip in a Python lacking `build`, `setuptools>=77` and `setuptools-scm>=8`: they build both PyPI packages offline and install them into fresh virtual environments; the build venv: `DEVELOPMENT.md`, Tests | about three minutes |
| user | an agent session runs `git stash drop 'stash@{9999}'` | the guard smoke test: the guard blocks the command; unguarded, it only errors that no such stash exists; run after setting up a machine, upgrading an agent CLI or a change to the guard, the hooks or the agent settings | a minute |
| user | `scripts/release` | tags `origin/main` as the next `vMAJOR.MINOR.PATCH`: see `DEVELOPMENT.md` | minutes |

## Gate per change kind

| Change | Gate | User check |
|---|---|---|
| any change | level 1 | |
| `pyproject.toml`, `MANIFEST.in`, `packaging/`, `.github/workflows/` | level 2 | |
| the guard, the hooks, `.claude/settings.json`, `.codex/hooks.json` | level 1 | the guard smoke test |
| a release | | `scripts/release` |

## Milestone

Level 1.

## Close

Level 1 on the branch head, pushed.

## Golden file at a revision

The kit's golden files are its fixtures: `git show <revision>:tests/fixtures/<path>`.

## Review scratch folder

A directory from `mktemp -d`, outside the checkout; delete it when the review ends.

## Reading failures

- `bin/epicycle check` prints one line per problem, naming the file and, for a block, the
  first differing word; a block change in `blocks/` means updating its copy in `AGENTS.md`
  or this skill to match.
- `./check` prints each step; a failing step prints its full output. A unittest failure names
  the test, whose name states the behaviour; `tests/test-distribution` prints a `FAIL` line
  per failed check.
- A test leaving a temporary directory behind (`epicycle-*` in `$TMPDIR`) failed before its
  cleanup; delete it.
