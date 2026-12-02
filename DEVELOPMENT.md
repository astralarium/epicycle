# Development

Workflow and conventions: `AGENTS.md`. The consumer interface: `README.md`.

## Setup

Once per clone, from the checkout root:

```sh
git config core.hooksPath .agent-kit/hooks
bin/agent-kit check
```

The kit consumes its own working tree through the `.agent-kit` link (`bin/agent-kit` header).
After editing a block in `blocks/`, copy its text between its markers in `AGENTS.md` or the
`verify` skill.

## Git hooks and agent guard

| Hook | Refuses |
|---|---|
| `pre-commit` | a commit while `./check` fails (`agent-kit.json` gate) |
| `commit-msg` | a message outside the Git section of `AGENTS.md`, with the scopes of `agent-kit.json` |
| `pre-push` | a remote ref deletion, a non-fast-forward update, a push to a branch `agent-kit.json` lists as `protected` |

`git push --no-verify`, the user's own override, skips `pre-push` and its Git LFS upload.

The agent guard runs from `.claude/settings.json` (Claude Code) and `.codex/hooks.json`
(Codex: approve the hook with `/hooks`, again after a change to `.codex/hooks.json`). After a
change to the guard, the hooks or the agent settings, run `bin/agent-kit check --live`.

## Tests

`./check` is the gate. Fixture marker pairs stay empty; `tests/fixtures/agent-kit.json` keeps
`agent-kit check` on the kit out of them. Levels, gates and reading failures: the `verify` skill
(`docs/skills/verify/SKILL.md`).

## Releases

From a clean checkout, with `gh` signed in (`gh auth login`):

```sh
scripts/release
```

It tags `origin/main` as the next `vN` (`v1` first) and creates its GitHub release, noted with
the `BREAKING CHANGE:` footers since the previous `vN`. What it refuses: its header.
