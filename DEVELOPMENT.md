# Development

Workflow and conventions: `AGENTS.md`. The consumer interface: `README.md`.

## Setup

The kit runs on git 2.39 or later and Python 3.9 or later. Git 2.39 is the oldest the kit tests, Debian 12's;
`git merge-tree --write-tree` needs 2.38. The floor rises only for a git feature the kit needs, its reason
stated here. `GIT_FLOOR` in `lib/epicycle/config.py` holds it: the commands that change a workspace refuse a
git below it, and `epc doctor` names one.

Once per machine, build the kit's workspace (`README.md`, Install):

```sh
pipx install epicycle
epc clone https://github.com/astralarium/epicycle.git   # or, in a clone: epc convert
```

The workspace pins `main`: every command runs the working tree of the primary checkout,
`main/epicycle`, and each checkout of the kit runs its own working tree's hooks
(`lib/epicycle/launcher.py` header).
After editing a block in `blocks/`, copy its text between its markers in `AGENTS.md` or the
`verify` skill.

## Git hooks and agent guard

| Hook | Refuses |
|---|---|
| `pre-commit` | a commit whose marked blocks differ from `blocks/`, or while `./check` fails (`epicycle.json` check.commit) |
| `commit-msg` | a message outside the Git section of `AGENTS.md`; any well-formed scope passes |
| `pre-push` | a remote ref deletion, a non-fast-forward update, a push to the remote's default branch |

`git push --no-verify`, the user's own override, skips `pre-push` and its Git LFS upload.

The agent guard, `epc guard`, runs from the workspace's `.claude/settings.json` (Claude Code)
and `.codex/hooks.json` (Codex: approve the hook with `/hooks`, again after a change to
`.codex/hooks.json`).

## Tests

`./check` is the check every commit runs; `./check --full`, the check before a merge, adds the
package tests. CI runs `./check --full` on each pull request and each push to `main`, on Python
3.9, the latest 3.x and Debian 12 with its git 2.39 (`.github/workflows/check.yml`). Fixture
marker pairs stay empty; `tests/fixtures/epicycle.json` keeps `epc doctor` on the kit out of
them. The check per change kind and reading failures: the `verify` skill
(`docs/skills/verify/SKILL.md`).

The package tests in `tests/test_bootstrap.py` need `build`, `setuptools>=77` and
`setuptools-scm>=8` in the Python running `./check --full`, which fails without them. Run it
from a build venv, once set up anywhere outside the checkout:

```sh
python3 -m venv <build venv>
<build venv>/bin/pip install build 'setuptools>=77' 'setuptools-scm>=8'
PATH="<build venv>/bin:$PATH" ./check --full
```

## Releases

Once, before the first run: the GitHub environment `pypi` deploys from the branch `main`
(Settings, Environments, `pypi`, Deployment branches and tags), as the release workflow
publishes from a run on `main`.

Run the `release` workflow (`.github/workflows/release.yml`) on `main`, from Actions or:

```sh
gh workflow run release            # add -f major=true for the next major (v1.0.0 from 0.x)
```

It runs `./check --full` on `main` through the check workflow, tags `main` as the next
`vMAJOR.MINOR.PATCH`, pushes the tag, and builds the PyPI package `epicycle` (`pyproject.toml`)
at the tag's version and publishes it through PyPI trusted publishing, from the GitHub
environment `pypi`. The commits since the previous tag pick the bump; the tag message holds
their `BREAKING CHANGE:` footers. The bump rules and what it refuses: the header of
`lib/epicycle/release.py`. A run failing after its tag is pushed resumes with "Re-run failed
jobs"; a new run finds `main` released.
