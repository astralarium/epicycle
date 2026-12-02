# agent-kit

Shared agent workflow: skills, subagents, git hooks and guard

## Layout

| Path | Holds |
|---|---|
| `skills/`, `agents/` | skills and subagent definitions a project takes by name |
| `blocks/` | shared text a project keeps between `<!-- agent-kit:<name> -->` markers |
| `hooks/` | git hooks |
| `bin/` | `agent-kit`, the agent guard and the commit checker |
| `lib/` | modules behind `bin/`, importable by project scripts |
| `tests/` | the kit's tests and fixtures |

## Consuming

A project commits a copy of the kit paths it takes in `.agent-kit/`, pinned to one kit
version and commit in `agent-kit.json`. Relative links in `.claude/` and `.agents/` point
agents at the skills and agents; the project's agent settings call the guard. Shared text
sits between a pair of block markers in the project's own files.

From the project root, with `agent-kit.json` written (its fields: the `bin/agent-kit` header):

```sh
<kit checkout>/bin/agent-kit install v1      # first install: copy, link, fill the blocks, pin
git config core.hooksPath .agent-kit/hooks   # once per clone
.agent-kit/bin/agent-kit check               # the project's ladder, level 0
```

Every checkout and worktree runs its own copy. `agent-kit update <version>` replaces
`.agent-kit/`, refills the blocks and moves the pin; the update lands as an ordinary diff
through the project's review. `bin/agent-kit` says what each command does and checks.

## Development

`./check` runs the tests. Workflow and conventions: `AGENTS.md`.
