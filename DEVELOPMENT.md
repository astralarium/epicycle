# Development

Workflow and conventions: `AGENTS.md`. The consumer interface: `README.md`.

## Setup

Once per clone, from the checkout root:

```sh
git config core.hooksPath .epicycle/hooks
bin/epicycle check
```

The kit consumes its own working tree through the `.epicycle` link (`bin/epicycle` header).
After editing a block in `blocks/`, copy its text between its markers in `AGENTS.md` or the
`verify` skill.

## Git hooks and agent guard

| Hook | Refuses |
|---|---|
| `pre-commit` | a commit while `./check` fails (`epicycle.json` gate) |
| `commit-msg` | a message outside the Git section of `AGENTS.md`, with the scopes of `epicycle.json` |
| `pre-push` | a remote ref deletion, a non-fast-forward update, a push to a branch `epicycle.json` lists as `protected` |

`git push --no-verify`, the user's own override, skips `pre-push` and its Git LFS upload.

The agent guard runs from `.claude/settings.json` (Claude Code) and `.codex/hooks.json`
(Codex: approve the hook with `/hooks`, again after a change to `.codex/hooks.json`). After a
change to the guard, the hooks or the agent settings, run the guard smoke test (`README.md`,
Hooks and guard).

## Tests

`./check` is the gate. Fixture marker pairs stay empty; `tests/fixtures/epicycle.json` keeps
`epicycle check` on the kit out of them. Levels, gates and reading failures: the `verify` skill
(`docs/skills/verify/SKILL.md`).

The package tests in `tests/test_bootstrap.py` need `build`, `setuptools>=77` and
`setuptools-scm>=8` in the Python running `./check`, and skip without them. Run them from a
build venv, once set up anywhere outside the checkout:

```sh
python3 -m venv <build venv>
<build venv>/bin/pip install build 'setuptools>=77' 'setuptools-scm>=8'
PATH="<build venv>/bin:$PATH" ./check
```

## Releases

From a clean checkout:

```sh
scripts/release
```

It tags `origin/main` as the next `vMAJOR.MINOR.PATCH` and pushes the tag; the commits since
the previous tag pick the bump (`v0.1.0` first). The tag message holds the `BREAKING CHANGE:`
footers since the previous tag (`First release` for the first). `--major` cuts the next major
(`v1.0.0` from 0.x). The bump rules and what it refuses: its header.

The tag runs `.github/workflows/release.yml`, which builds the PyPI packages `epicycle`
(`pyproject.toml`) and `ecy` (`packaging/ecy/`) at the tag's version and publishes both through
PyPI trusted publishing, from the GitHub environments `pypi` and `pypi-ecy`.

Both packages install the `ecy` command, since pipx and `uv tool` install a package only for
commands of its own. Uninstalling `ecy` from an environment holding both removes the command;
reinstalling `epicycle` restores it.
