# agent-kit

Shared agent workflow: skills, subagents, git hooks and guard

## Layout

| Path | Holds |
|---|---|
| `skills/`, `agents/` | skills and subagent definitions a project takes by name |
| `blocks/` | shared text a project keeps between `<!-- agent-kit:<name> -->` markers: `subagents`, `prose`, `comments`, `reviews`, `verify`, `ui-workflow`, `ui-driver` |
| `hooks/` | git hooks |
| `bin/` | `agent-kit`, the agent guard and the commit checker |
| `lib/` | modules behind `bin/`, importable by project scripts |
| `tests/` | the kit's tests and fixtures |

## Consuming

A project commits a copy of the kit paths it takes in `.agent-kit/`, pinned to one kit
version and commit in `agent-kit.json`. Relative links in `.claude/` and `.agents/` point
agents at the skills and agents; the project's agent settings call the guard. Shared text
sits between a pair of block markers in the project's own files. A block carries its `##`
heading and takes the place of the project's section.

From the project root, with `agent-kit.json` written (its fields: the `bin/agent-kit` header;
include `"version": "", "commit": ""`, which the first install fills in place rather than
re-laying out the file):

```sh
<kit checkout>/bin/agent-kit install v1      # first install: copy, link, fill the blocks, pin
git config core.hooksPath .agent-kit/hooks   # once per clone
.agent-kit/bin/agent-kit check               # the project's ladder, level 0
```

Every checkout and worktree runs its own copy. `agent-kit update <version>` replaces
`.agent-kit/`, refills the blocks and moves the pin; the update lands as an ordinary diff
through the project's review. `bin/agent-kit` says what each command does and checks.

## Agent settings

The agent guard, `.agent-kit/bin/guard-git-command`, blocks an agent's git mistakes: rewriting
history, discarding work, changing `main`, skipping the hooks and setting `KIT_ALLOW_MAIN`. It
hands each command to the guard of the checkout the agent works in, so every worktree runs its
own copy. `agent-kit check` requires these entries beside the project's own:

| File | Entries |
|---|---|
| `.claude/settings.json` | a `PreToolUse` hook with the matcher `Bash` alone running `"$CLAUDE_PROJECT_DIR"/.agent-kit/bin/guard-git-command`; deny entries for force pushes, hard resets and commits that skip the hooks; ask entries for edits to `.agent-kit/`, `agent-kit.json`, `.claude/settings*.json` and `.codex/hooks.json` |
| `.codex/hooks.json` | a `PreToolUse` hook with the matcher `Bash` alone running `"$(git rev-parse --show-toplevel)/.agent-kit/bin/guard-git-command"` |

The exact entries are the constants in `bin/agent-kit`. Codex has no ask entries, so its edits to
the guard, hooks and settings go unasked. Codex runs a project hook once you approve it with
`/hooks`, again after an update changes `.codex/hooks.json`.

After an install, an update or approving the Codex hook, run `agent-kit check --live`: each
installed agent CLI tries a command the guard blocks, and the check reports whether the guard
stopped it.

## Other agents

An agent with a pre-command hook calls the guard with the command and the directory it runs in.
Exit 0 allows the command; exit 2 blocks it, with the reason on stderr:

```sh
#!/bin/sh
# Pre-command hook: $1 is the shell command the agent is about to run in $PWD.
guard="$(git rev-parse --show-toplevel 2>/dev/null)/.agent-kit/bin/guard-git-command"
[ -x "$guard" ] || exit 0 # a checkout from before the kit runs unguarded
exec "$guard" --cwd "$PWD" -- "$1"
```

An agent without a pre-command hook has the git hooks alone.

## Workflow keys

A project's `AGENTS.md` sets its values in `## Workflow`, one `- **Key**: value` bullet per
key; skills and agents cite them as (Workflow: *Key*). A key left out takes the default.

| Key | Holds | Left out |
|---|---|---|
| Models | worker and senior model; per role in `CLAUDE.md` | worker = Opus, senior = Fable |
| Spec | the document deciding behaviour, and how work cites it | absent |
| Increments | the spec's units of work, each with a status | absent |
| Epic preconditions | what holds before an epic starts | absent |
| Plan | where plan docs live and how they are committed | `plan/<nn>-<slug>.md` |
| Commit format | the commit message rules | the Git section of `AGENTS.md` |
| Branches | branch names per kind of work | `<type>/<slug>` for a change, `epic/<nn>-<slug>` for an epic |
| Worktree | the commands creating and removing a change's or epic's worktree | `git worktree add` in `../<repo>.worktrees/`, one folder per branch; `git worktree remove` |
| Base check | what passes on a base before work starts on it | level 0 of the `verify` ladder |
| Gates | the gates per change, milestone and close | the `verify` skill: Gate per change kind, Milestone, Close |
| Always reviewed | paths whose changes are always reviewed | `.agent-kit/`, `agent-kit.json`, `.claude/`, `.codex/` |
| Architecture | the module map and dependency rules | absent |
| Acceptance | the accepted designs UI work cites | absent |
| User checks | what only the user verifies | the `verify` ladder's user levels |
| UI driver | the skill and agent driving the running app | absent |
| Design phase | the skill producing proposed designs | absent |

## UI driver

A project checking its running app through an agent (Workflow key UI driver) keeps a workflow
skill holding the `ui-workflow` block and a driver agent holding the `ui-driver` block; a Codex
`.toml` agent holds it inside `developer_instructions`. Each block names the project sections
that follow it:

| Section | In | Supplies |
|---|---|---|
| Driver | skill | the driver agent, its tools and their setup |
| Launch and session | skill | launch into a known state, session start and end, the device or page and the app identity, relaunch after a fix, the driver's tools the main agent calls |
| Limits | skill | what the driver cannot check, which goes to the user checks |
| Tools | agent | the driver's tool table: loading, calls and arguments, outputs, the app's state |
| App notes | agent | how the app's elements read and are reached, if any |

A project may add its own sections after the named ones.

## Development

`./check` runs the tests. Workflow and conventions: `AGENTS.md`.
