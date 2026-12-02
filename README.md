# agent-kit

Shared agent workflow: skills, subagents, git hooks and guard

## Layout

| Path | Holds |
|---|---|
| `skills/`, `agents/` | skills and subagent definitions a project takes by name |
| `blocks/` | shared text a project keeps between `<!-- agent-kit:<name> -->` markers: `subagents`, `prose`, `comments`, `reviews` |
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

From the project root, with `agent-kit.json` written (its fields: the `bin/agent-kit` header):

```sh
<kit checkout>/bin/agent-kit install v1      # first install: copy, link, fill the blocks, pin
git config core.hooksPath .agent-kit/hooks   # once per clone
.agent-kit/bin/agent-kit check               # the project's ladder, level 0
```

Every checkout and worktree runs its own copy. `agent-kit update <version>` replaces
`.agent-kit/`, refills the blocks and moves the pin; the update lands as an ordinary diff
through the project's review. `bin/agent-kit` says what each command does and checks.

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
| Worktree | the commands creating and removing a task's worktree | `git worktree add`, `git worktree remove` |
| Base check | what passes on a base before work starts on it | level 0 of the `verify` ladder |
| Gates | the gates per change, milestone and close | the `verify` skill: Gate per change kind, Milestone, Close |
| Always reviewed | paths whose changes are always reviewed | `.agent-kit/`, `agent-kit.json`, `.claude/`, `.codex/` |
| Architecture | the module map and dependency rules | absent |
| Acceptance | the accepted designs UI work cites | absent |
| User checks | what only the user verifies | the `verify` ladder's user levels |
| UI driver | the skill and agent driving the running app | absent |
| Design phase | the skill producing proposed designs | absent |

## Development

`./check` runs the tests. Workflow and conventions: `AGENTS.md`.
