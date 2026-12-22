---
name: verify
description: The kit's three checks and the check per change kind. Use to verify a change to the kit, pick a task's check, or read a failing check.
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

Run from the checkout root; `epicycle.json` names them.

- `./check --changed [<base>]`, `check.commit`,
  which pre-commit runs at every commit, outside the check turn: the verification
  of the marked blocks in `AGENTS.md` and this skill against `blocks/`,
  then `tests/lint` and the script tests of the paths the index changes from `<base>`,
  `HEAD` by default, deleted paths aside (Check per change kind).
  The index is `EPICYCLE_CHECK_INDEX`, that of the commit in `check.commit`,
  else the checkout's own.
  `KIT_TEST_JOBS` is 4 by default here.
  Deletions alone run `tests/lint` without a path.
  With the variable unset, nothing staged and a tracked file changed, it fails:
  stage by path, then commit.
  Beside staged paths, it names the tracked files whose changes the commit leaves out.
- `./check`, `check.feature`,
  which `epc task finish` and a base merge run in the check turn: the verification,
  the lint (`tests/lint`),
  the script tests (`tests/test_*.py`, parallel jobs through `tests/run-tests`)
  and the distribution into fixture consumers (`tests/test-distribution`).
  Run it alone through `epc check`; 295 s on a 12-core Mac.
- `./check --full`, `check.pr`,
  which `epc worktree check` runs in the check turn before a PR is marked ready:
  `./check` with the package tests in `tests/test_bootstrap.py`,
  which build the PyPI package offline and install it into fresh virtual environments.
  They need `build`, `setuptools>=77` and `setuptools-scm>=8` in `python3`.
  Run it alone through `PATH="<build venv>/bin:$PATH" epc check --pr`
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
In the kit, each of the three checks verifies the marked blocks.
In a consumer, `epc sync` and `epc doctor` verify the primary checkouts' blocks,
and `epc pr ready` a PR head's.

## Base check

`./check` passes on the base before work starts.

## Quick runs

One or two test modules through `tests/run-tests <module>`, at `KIT_TEST_JOBS=4`,
and `tests/lint <path>...` on the files changed.

## Check per change kind

| Change | Check |
| -- | -- |
| any change | `./check` |
| `pyproject.toml`, `MANIFEST.in`, `packaging/`, `lib/epicycle/environment.py`, `lib/epicycle/launcher.py`, `lib/epicycle/layout.py`, `.github/workflows/` | `./check --full` |

`./check --changed` runs these for each changed path:

| Changed path | Runs |
| -- | -- |
| any | the verification of the marked blocks, and `tests/lint` on the path |
| `lib/epicycle/<m>.py` | `test_<m>` where that module exists, and the modules below for `<m>` |
| `tests/test_<m>.py` | `test_<m>` |
| `check`, `bin/`, a hook of `hooks/`, `tests/lint`, `tests/run-tests` | the modules below for the script |
| `agents/`, `skills/`, `packaging/epicycle_bootstrap.py`, the lint's configuration | the modules below for the path |
| any other path | no test, which the script says |

| Path | Test modules beside `test_<m>` |
| -- | -- |
| `lib/epicycle/branches.py` | `test_plan_add`, `test_tasks`, `test_worktree` |
| `lib/epicycle/check.py` | `test_block_gates`, `test_check_turns`, `test_hooks`, `test_lean_hook` |
| `lib/epicycle/cli.py` | `test_essentials` |
| `lib/epicycle/config.py` | `test_agent`, `test_check_command`, `test_epicycle`, `test_hooks`, `test_layout`, `test_model_sizes` |
| `lib/epicycle/harness.py` | `test_agents`, `test_sandbox_settings` |
| `lib/epicycle/hooks.py` | `test_shims` |
| `lib/epicycle/launcher.py` | `test_bootstrap`, `test_harness`, `test_launcher_lock`, `test_lock` |
| `lib/epicycle/layout.py` | `test_check`, `test_plan_add` |
| `lib/epicycle/listing.py` | `test_worktree` |
| `lib/epicycle/lock.py` | `test_check_turns`, `test_launcher_lock` |
| `lib/epicycle/membership.py` | `test_epic`, `test_items`, `test_review`, `test_tracking` |
| `lib/epicycle/plan.py` | `test_plan_add`, `test_plan_move` |
| `lib/epicycle/provider.py` | `test_items`, `test_plan_add`, `test_settings`, `test_status_board`, `test_watch` |
| `lib/epicycle/review.py` | `test_items` |
| `lib/epicycle/sync.py` | `test_block_gates`, `test_epic`, `test_steps`, `test_worktree` |
| `lib/epicycle/tasks.py` | `test_task_waits` |
| `lib/epicycle/workspace.py` | `test_clone`, `test_convert`, `test_epicycle`, `test_repo_add` |
| `lib/epicycle/worktree.py` | `test_check_command`, `test_check_turns`, `test_tasks` |
| `check` | `test_check_script` |
| `bin/epc` | `test_check_command`, `test_cli`, `test_doctor`, `test_epicycle`, `test_essentials`, `test_settings`, `test_shims`, `test_startup` |
| `bin/check-commit-message` | `test_commit_message` |
| `hooks/commit-msg` | `test_commit_message`, `test_shims` |
| `hooks/pre-commit` | `test_check_turns`, `test_hooks`, `test_shims` |
| `hooks/pre-push`, `hooks/post-checkout` | `test_hooks`, `test_shims` |
| `hooks/post-commit`, `hooks/post-merge` | `test_shims` |
| `tests/lint`, `.vale/`, `.vale.ini`, `ruff.toml`, `ty.toml`, `.mdformat.toml` | `test_lint` |
| `tests/run-tests` | `test_run_tests` |
| `agents/` | `test_agents` |
| `skills/deliver/` | `test_deliver`, `test_model_sizes` |
| `skills/plan/` | `test_plan` |
| `skills/plan/templates/epic.md.tmpl` | `test_epic`, `test_plan` |
| `skills/plan/templates/feature.md.tmpl` | `test_plan`, `test_plan_add` |
| `packaging/epicycle_bootstrap.py` | `test_bootstrap` |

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
  Where it names a missing tool or another version, an agent asks the user.
  The script tests print a line per module;
  a failing job prints its output and the command rerunning it.
  A unittest failure names the test, whose name states the behaviour.
  `tests/test-distribution` prints a `FAIL` line per failed check.
- A test run alone through `python3 -m unittest` that leaves a temporary directory
  behind (`epicycle-*` in `$TMPDIR`) failed before its cleanup; delete it.
  `tests/run-tests` removes its temporary root at exit.
