# epicycle

Agentic development with the human outside the loop.

Shared agent workflow: skills, subagents, convention blocks, git hooks, the commit-message
checker and the agent git guard. A project takes a plain copy, pinned to a release.

## Layout

| Path | Holds |
|---|---|
| `skills/`, `agents/` | skills and subagents a project takes by name |
| `blocks/` | shared text a project keeps between `<!-- epicycle:<name> -->` markers: `conventions`, `verify`, `ui-workflow`, `ui-driver` |
| `hooks/` | git hooks |
| `bin/` | `epicycle`, the agent guard and the commit checker |
| `lib/` | modules behind `bin/`, importable by project scripts |
| `pyproject.toml`, `packaging/` | the PyPI packages installing the `epicycle` command |

## Install

Install the `epicycle` command once per machine:

```sh
pipx install epicycle   # or run it as `uvx epicycle`
```

Inside a project holding `.epicycle/`, `epicycle` runs that pinned copy's `bin/epicycle`;
elsewhere, the newest release's. `epicycle --kit <version>` runs a given release's. `ecy` is the
short form for typing: the same command, also a package of its own.

Write `epicycle.json` at the project root (fields: the `bin/epicycle` header), then:

```sh
epicycle install                           # copy the newest release into .epicycle/, link, fill the blocks, pin
git config core.hooksPath .epicycle/hooks  # once per clone
.epicycle/bin/epicycle check               # run in level 0 of the project's verify ladder
```

`epicycle install` reinstalls the pinned release; `install <version>` pins another. `epicycle
check` names anything missing or out of date. Commands and options: the `bin/epicycle` header.

## What a project provides

| Item | Where |
|---|---|
| Conventions | `AGENTS.md`, the `conventions` block (`epicycle install` adds it, creating `AGENTS.md`); a `CLAUDE.md` imports it with a line `@AGENTS.md` |
| Scope meanings, what `!` marks, attribution, pre-authorized actions | `AGENTS.md`, after the `conventions` block |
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
epicycle update   # move to the newest release; prints the release notes since the pin
# make the edits the release notes name
epicycle check
```

A release is an annotated tag `vMAJOR.MINOR.PATCH`; its message, the release notes, lists the
`BREAKING CHANGE:` footers since the previous tag. After an update touching the guard, the hooks
or the agent settings, run the guard smoke test (Hooks and guard).

## Hooks and guard

The hooks run the project's gate before each commit, hold messages to conventional commits and
refuse remote ref deletions, non-fast-forward pushes and any push to a branch `epicycle.json`
lists as `protected`. `git push --no-verify`, the user's override, skips `pre-push` and its Git
LFS upload.

The remote keeps `main`: protect it with a ruleset whose bypass list is empty, so it holds
against pushes made with the user's credentials, an agent's included. Where the remote offers
no ruleset, list `main` in `protected`.

The guard stops agent commands the hooks cannot see: in every checkout, skipping the hooks,
dropping the shared stash and merging a pull request; in the main checkout, discarding uncommitted
work. Codex runs it once you approve its hook with `/hooks`.

The guard smoke test, after setting up a machine or upgrading an agent CLI: an agent session
runs `git stash drop 'stash@{9999}'`, and the guard blocks it. Unguarded, the command only errors
that no such stash exists.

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
