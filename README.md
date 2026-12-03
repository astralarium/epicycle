# epicycle

Agentic development with the human outside the loop.

Shared agent workflow: skills, subagents, convention blocks, git hooks, the commit-message
checker and the agent git guard. A project takes a plain copy, pinned to a release.

## Layout

| Path | Holds |
|---|---|
| `skills/`, `agents/` | skills and subagents; a project takes them all |
| `blocks/` | shared text a project keeps between `<!-- epicycle:<name> -->` markers: `conventions`, `verify`, `ui-workflow`, `ui-driver` |
| `hooks/` | git hooks |
| `bin/` | `epc`, the agent guard and the commit checker |
| `lib/` | modules behind `bin/`, importable by project scripts |
| `pyproject.toml`, `packaging/` | the PyPI package `epicycle`, installing the `epc` command |

## Install

Install the `epc` command once per machine:

```sh
pipx install epicycle   # or run it as `uvx --from epicycle epc`
```

Inside a project holding `.epicycle/`, `epc` runs that pinned copy's `bin/epc`; elsewhere, the
newest release's. `epc --kit <version>` runs a given release's.

Write `epicycle.json` at the project root (fields: the `bin/epc` header). Its `check` holds the
project's check, shell commands run from the checkout root: `"check": "<command>"`, or
`"check": {"commit": "<command>", "merge": "<command>"}` where more must pass before a merge.
pre-commit runs `check.commit` on every commit. Then:

```sh
epc install                                # copy the newest release into .epicycle/, link, fill the blocks, pin
git config core.hooksPath .epicycle/hooks  # once per clone
.epicycle/bin/epc doctor                   # run in level 0 of the project's verify ladder
```

`epc install` reinstalls the pinned release; `install <version>` pins another. `epc doctor`
names anything missing or out of date. Commands and options: the `bin/epc` header.

## What a project provides

| Item | Where |
|---|---|
| Conventions | `AGENTS.md`, the `conventions` block (`epc install` adds it, creating `AGENTS.md`); a `CLAUDE.md` imports it with a line `@AGENTS.md` |
| Commit scopes and their meanings, what `!` marks, attribution, pre-authorized actions | `AGENTS.md`, after the `conventions` block |
| Workflow keys | `AGENTS.md`, `## Workflow` (below) |
| Kit config | `epicycle.json` |
| Verify ladder | `.claude/skills/verify/SKILL.md`, opening with the `verify` block; a link `.agents/skills/verify` to its directory for Codex |
| UI driver, if any | a workflow skill opening with `ui-workflow` (then Driver, Launch and session, Limits) and a driver agent opening with `ui-driver` (then Tools, App notes); a Codex `.toml` agent holds its block in `developer_instructions` |
| Guard hooks and permission entries | `.claude/settings.json`, `.codex/hooks.json` |
| Hooks setup | the project's setup command: `git config core.hooksPath .epicycle/hooks` |
| Formatter ignores | skip `.epicycle/` |

Shared text sits between a pair of block markers in the project's own files; each block names
the project sections that follow it.

## Update

In one change on a branch:

```sh
epc update   # move to the newest release; prints the release notes since the pin
# make the edits the release notes name
epc doctor
```

A release is an annotated tag `vMAJOR.MINOR.PATCH`; its message, the release notes, lists the
`BREAKING CHANGE:` footers since the previous tag.

## Hooks and guard

Before each commit the hooks verify the marked blocks against the kit's and run the project's
check (`check.commit` of `epicycle.json`); they hold messages to conventional commits, any
well-formed scope passing, and refuse remote ref deletions, non-fast-forward pushes and any
push to the remote's default branch. `git push --no-verify`, the user's override, skips
`pre-push` and its Git LFS upload. Git LFS is on where a tracked `.gitattributes` holds
`filter=lfs`.

The remote keeps `main`: protect it with a ruleset whose bypass list is empty, so it holds
against pushes made with the user's credentials, an agent's included. `pre-push` holds it
where the remote offers no ruleset.

The guard stops agent commands the hooks cannot see: in every checkout, skipping the hooks,
using the shared stash and merging a pull request; in the main checkout, discarding uncommitted
work. Codex runs it once you approve its hook with `/hooks`.

To see the guard at work, ask an agent to run `git stash drop 'stash@{9999}'`: the guard blocks
it; unguarded, git reports that no such stash exists.

Another agent's pre-command hook calls the guard; exit 0 allows, exit 2 blocks:

```sh
guard="$(git rev-parse --show-toplevel 2>/dev/null)/.epicycle/bin/guard-git-command"
[ -x "$guard" ] || exit 0   # a checkout without the kit runs unguarded
exec "$guard" --cwd "$PWD" -- "$1"   # $1: the command about to run
```

## Workflow keys

`AGENTS.md` sets one `- **Key**: value` bullet per key under `## Workflow`; skills and agents
cite them as (Workflow: *Key*). A key left out takes the default.

| Key | Holds | Default |
|---|---|---|
| Models | worker and senior model | worker = Opus, senior = Fable |
| Spec | the document deciding behaviour | absent |
| Increments | the spec's units of work | absent |
| Epic preconditions | what holds before an epic starts | absent |
| Plan | where plan docs live | `plan/<nn>-<slug>.md` |
| Commit format | the commit message rules | the Git section of `AGENTS.md` |
| Branches | branch names per kind of work | `<type>/<slug>` for a change, `epic/<nn>-<slug>` for an epic |
| Worktree | creating and removing a worktree | `git worktree add` in `../<repo>.worktrees/`, one folder per branch; `git worktree remove` |
| Base check | what passes on a base before work | level 0 of the `verify` ladder |
| Gates | gates per change, milestone and close | the `verify` skill: Gate per change kind, Milestone, Close |
| Always reviewed | paths always reviewed | `.epicycle/`, `epicycle.json`, `.claude/`, `.codex/` |
| Architecture | module map and dependency rules | absent |
| Acceptance | accepted designs UI work cites | absent |
| User checks | what only the user verifies | the `verify` ladder's user levels |
| UI driver | the skill and agent driving the running app | absent |
| Design phase | the skill producing proposed designs | absent |

## Development

`DEVELOPMENT.md`; conventions in `AGENTS.md`.
