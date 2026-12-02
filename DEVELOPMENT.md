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
| `reference-transaction` | any move of `main` other than to `origin/main`; a deletion of a `main` holding commits outside `origin/main` |
| `pre-push` | a push to `main`, a remote ref deletion, a non-fast-forward update |

`KIT_ALLOW_MAIN=1` is for the user's own work on `main`. It lifts the `reference-transaction`
refusal and every `pre-push` refusal: pushes to `main`, and deletions and non-fast-forward
updates of any remote ref.

The agent guard runs from `.claude/settings.json` (Claude Code) and `.codex/hooks.json`
(Codex: approve the hook with `/hooks`, again after a change to `.codex/hooks.json`). After a
change to the guard, the hooks or the agent settings, run `bin/agent-kit check --live`.

## Tests

`./check` is the gate. `tests/fixtures/agent-kit.json` keeps `agent-kit check` on the kit out of
the fixtures, whose marker pairs stay empty. Levels, gates and reading failures: the `verify`
skill (`docs/skills/verify/SKILL.md`).

## Releases

From a clean checkout, with `gh` signed in (`gh auth login`):

```sh
scripts/release
```

It tags `origin/main` as the next `vN` (`v1` first), pushes the tag and creates its GitHub
release, whose notes are the `BREAKING CHANGE:` footers since the previous `vN`. Its header
lists what it refuses.
