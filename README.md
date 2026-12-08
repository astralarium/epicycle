# epicycle

Agentic development with the human outside the loop.

Shared agent workflow: skills, subagents, convention blocks, git hooks, the commit-message
checker and the agent git guard. A project works in a workspace that holds its repos and the kit
release each one pins.

## Layout

| Path | Holds |
|---|---|
| `skills/`, `agents/` | skills and subagents; the workspace links them all, each agent also as a Codex agent in `.codex/agents/<name>.toml` |
| `blocks/` | shared text a project keeps between `<!-- epicycle:<name> -->` markers: `conventions`, `verify`, `ui-workflow`, `ui-driver`, `workspace` |
| `hooks/` | git hooks |
| `bin/` | `epc` and the commit checker |
| `lib/` | modules behind `bin/` |
| `pyproject.toml`, `packaging/`, `lib/epicycle/launcher.py`, `lib/epicycle/layout.py` | the PyPI package `epicycle`, installing the `epc` command |

## Install

Install the `epc` command once per machine, on `PATH`, where the hook shims and the guard hook
call it:

```sh
pipx install epicycle
```

`uvx --from epicycle epc <command>` runs a one-off command.

Make a workspace: `epc init` builds an empty one; `epc clone <url>...` builds one from remotes;
`epc convert` turns an existing checkout into one in place, and `epc convert <path>... --dir <dir>`
gathers several checkouts into one (`--dry-run` prints the plan first, `--worktrees` moves the
linked worktrees too); `epc repo add <url>...`
adds repos, `<name>=<url>` naming one; `epc sync` brings the disk to the workspace's
`epicycle.json`. Each checkout sits under its repo's
name, one repo or several: `main/<repo>` the primary, `<branch folder>/<repo>` a feature worktree,
`.tasks/<branch folder>/<task>/<repo>` a task worktree. `epc worktree squash <task> -m <message>`
lands a reviewed task on its feature branch as one commit; `epc worktree list` shows each feature
with its last landed task, its commits ahead of its base and its PR. The
workspace's `epicycle.json` lists each repo with its remotes. Open editor and agent sessions in
the workspace folder: its harness links the kit's skills and agents and runs the guard. Inside a
workspace, `epc` runs the version it pins (`epc hook`: the checkout's); elsewhere, the newest
release. `epc --kit <version>` runs a given release.

Write `epicycle.json` at the repo root (fields: the `bin/epc` header). Its `check` holds the
project's check, shell commands run from the checkout root: `"check": "<command>"`, or
`"check": {"commit": "<command>", "merge": "<command>"}` where more must pass before a merge.
pre-commit runs `check.commit` on every commit. Then, in the checkout:

```sh
epc install   # pin the workspace's release, fill the blocks, write the hook shims
epc doctor    # name anything missing or stale in the workspace
```

`epc install` reinstalls the pinned release; `install <version>` pins another. The repo holds
`epicycle.json`, its blocks and a `CLAUDE.md` importing `AGENTS.md`; the kit itself lives in the
workspace's `.epicycle/<version>/`. Commands and options: the `bin/epc` header.

## Converting an existing setup

`epc convert` asks nothing; its flags are the consent. `epc convert --dry-run` prints the plan:
each move, each refusal with its fix, the by-hand updates. Linked worktrees move into the layout
under `--worktrees` alone, each as a feature at `<branch folder>/<repo>`. `--worktrees` also makes a
bare repo the primary checkout `main/<repo>`: the linked worktree on the default branch folds into
it, keeping its uncommitted work, else git checks the branch out afresh; a plain bare clone
`repo.git` converts in place, and gains origin's fetch refspec. Convert writes no
feature base: it prints a suggested `epicycleBase` and `epicycleStart` per feature, with the
`git config` commands setting them; an unset base reads as the default branch.

An agent converts a setup with this prompt:

```text
Convert this setup into an epicycle workspace.
1. Run `epc convert --worktrees --dry-run` and show me the plan: each move, each refusal, the
   suggested bases and the by-hand updates.
2. Change nothing until I agree to the plan. Each refusal names its fix; I choose which to apply.
3. Run `epc convert --worktrees`.
4. Set the bases I confirm with the `git config` commands the plan printed.
5. End with `epc doctor` and report what it names.
```

## What a project provides

| Item | Where |
|---|---|
| Conventions | `AGENTS.md`, the `conventions` block (`epc install` adds it, creating `AGENTS.md`); a `CLAUDE.md` imports it with a line `@AGENTS.md` |
| Commit scopes and their meanings, what `!` marks, attribution, pre-authorized actions | `AGENTS.md`, after the `conventions` block |
| Spec, increments, epic preconditions, accepted designs, architecture doc, design skill, if any | `AGENTS.md`, the project's own sections naming them; deliver and the agents follow what it names |
| Kit config | `epicycle.json` |
| The check per change kind, the base check and user checks, if any | a verify skill, `.claude/skills/verify/SKILL.md`, opening with the `verify` block; a link `.agents/skills/verify` to its directory for Codex. Without one, the check is `check.commit` |
| UI driver, if any | a workflow skill opening with `ui-workflow` (then Driver, Launch and session, Limits) and a driver agent opening with `ui-driver` (then Tools, App notes); a Codex `.toml` agent holds its block in `developer_instructions` |

Shared text sits between a pair of block markers in the project's own files; each block names
the project sections that follow it.

## Update

In one change on a branch:

```sh
epc update   # move to the newest release; prints the release notes since the pin
# make the edits the release notes name
git commit   # pre-commit verifies the change
```

`epc doctor` checks the workspace and each repo's primary checkout; a branch's change is verified
by its pre-commit.

A release is an annotated tag `vMAJOR.MINOR.PATCH`; its message, the release notes, lists the
`BREAKING CHANGE:` footers since the previous tag.

## Status board

The PRs and their assignees show the state of all work:

- a draft PR assigned to no one has agents working;
- a draft PR with an assignee has an item of yours pending, under "Needs you" in its body;
- a ready PR, assigned to no one, means merge now;
- an issue assigned to you holds an item due after a merge.

On a host without draft PRs, a ready PR whose title opens with `Draft: ` is a draft. You are
the login `EPICYCLE_USER` names, else the login of the host token. `epc pr needs` and
`epc issue needs` list an item and assign you; `epc pr ready` marks a PR ready once its checks
pass and every item is checked. Watch two saved GitHub searches:

- `is:pr is:open draft:false`: PRs to merge;
- `is:open assignee:@me`: PRs and issues waiting on you.

An epic's plan is its epic issue and the feature issues under it, in the epic's milestone.

Private and local notes live in the workspace folder's `.notes/`, outside every repo.

## Hooks and guard

Before each commit the hooks verify the marked blocks against the kit's and run the project's
check (`check.commit` of `epicycle.json`); they hold messages to conventional commits, any
well-formed scope passing, and refuse remote ref deletions, non-fast-forward pushes and any
push to the remote's default branch. `git push --no-verify`, the user's override, skips
`pre-push` and its Git LFS upload. Git LFS is on where a tracked `.gitattributes` sets
`filter=lfs` on a non-comment line.

The remote keeps `main`: protect it with a ruleset whose bypass list is empty, so it holds
against pushes made with the user's credentials, an agent's included. `pre-push` holds it
where the remote offers no ruleset.

The guard stops agent commands the hooks cannot see: in every checkout, skipping the hooks,
using the shared stash, merging a pull request, naming a new branch without `/`, pushing a
task branch and the host reads `epc` serves (`gh pr view --comments` and
`gh issue view --comments`, read with `epc pr view` and `epc issue view`; `gh pr checkout`,
for which `epc worktree add <branch>` makes a worktree); in the primary checkout, feature
worktrees and peers, which move only by fast-forward, discarding uncommitted work and every
commit, rebase, `git switch` and merge but `--ff-only`. Agents commit in task worktrees. Codex
runs it once you approve its hook with `/hooks`.

To see the guard at work, ask an agent to run `git stash drop 'stash@{9999}'`: the guard blocks
it; unguarded, git reports that no such stash exists.

Another agent's pre-command hook calls the guard; exit 0 allows, exit 2 blocks, and a target
outside a workspace passes:

```sh
exec epc guard --cwd "$PWD" -- "$1"   # $1: the command about to run
```

## Development

`DEVELOPMENT.md`; conventions in `AGENTS.md`.
