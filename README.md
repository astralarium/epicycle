# agent-kit

Shared agent workflow: skills, subagents, git hooks and guard

## Consuming

A project commits a copy of the kit paths it takes in `.agent-kit/`, pinned to one kit
commit in `agent-kit.json`. Relative links in `.claude/` and `.agents/` point agents at the
skills and agents; the project's agent settings call the guard.

Setup, once per clone:

```sh
git config core.hooksPath .agent-kit/hooks
```

Every checkout and worktree runs its own copy. An update replaces `.agent-kit/` and moves the
pin, and lands as an ordinary diff through the project's review.

`tests/spike-distribution` checks this against fixture consumers.
