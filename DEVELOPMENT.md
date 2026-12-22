# Development

What a user needs: `README.md`.
Workflow and conventions: `AGENTS.md`.
Commands and config fields: bare `epc` and `epc -h`.

## Setup

The kit runs on git 2.39 or later and Python 3.9 or later;
with the agents' app configured, also `openssl`, which signs the app's tokens.
`./check` needs `openssl` too, and the lint's tools below.
Git 2.39 is the oldest the kit tests, Debian 12's; `git merge-tree --write-tree` needs 2.38.
The floor rises only for a git feature the kit needs, with the reason stated here.
`GIT_FLOOR` in `lib/epicycle/config.py` sets the floor:
commands that change a workspace refuse an older git, and `epc doctor` names one.

Once per machine, build the kit's workspace:

```sh
pipx install epicycle                                   # or: uv tool install epicycle
epc clone https://github.com/astralarium/epicycle.git   # or, in a clone: epc convert
```

Then, at the workspace's root,
install the launcher editable from the primary checkout, with pipx:

```sh
pipx install --force --editable ./main/epicycle
```

or with uv:

```sh
uv tool install --force --editable ./main/epicycle
```

A cloud environment's setup script:

```sh
pipx install epicycle && epc convert . && pipx install --force --editable ./main/epicycle
```

The workspace pins `main`:
every command runs the working tree of the primary checkout, `main/epicycle`,
and each checkout of the kit runs its own working tree's hooks
(`kit_tree` in `lib/epicycle/launcher.py`).
The installed `epc` runs the primary checkout's `lib/epicycle/launcher.py` too,
so a launcher change reaches the workspace as `main` moves, with no reinstall;
a `pyproject.toml` change needs the editable install again.
After editing a block in `blocks/`,
copy the block between its markers in `AGENTS.md` or the `verify` skill.

The lint, `tests/lint`, takes each tool at its pinned version from `PATH`;
a missing tool, or one at another version, fails the check:

| Tool                   | Pin    | Holds                                                                                                                                                            |
| ---------------------- | ------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ruff`                 | 0.17.7 | Python's layout; one sorted name per import, annotations, environment reads, docstring and comment width, 3.9 syntax and other lint rules                        |
| `ty`                   | 1.5.0  | Python's types                                                                                                                                                   |
| `mdformat`             | 1.0.0  | Markdown's layout                                                                                                                                                |
| `mdformat-gfm`         | 1.0.0  | mdformat's GitHub tables                                                                                                                                         |
| `mdformat-frontmatter` | 2.3.0  | mdformat keeping front matter as written                                                                                                                         |
| `vale`                 | 3.32.0 | prose: a sentence starting mid-line, Markdown's line width, front matter fields on one line; no model named in the kit's texts; suggestions on wording and lists |

Install them once per machine,
the Python tools into a venv outside the checkout and any temporary folder
(mdformat needs Python 3.10 or later), and put that venv's `bin` on `PATH`:

```sh
python3 -m venv <lint venv>
<lint venv>/bin/pip install ruff==0.17.7 ty==1.5.0 mdformat==1.0.0 mdformat-gfm==1.0.0 mdformat-frontmatter==2.3.0
npm install -g @vale-cli/vale@3.32.0
```

In each clone, have `git blame` pass over the commits that reformat the tree:

```sh
git config blame.ignoreRevsFile .git-blame-ignore-revs
```

## Layout

| Path                                                                                                                | Holds                                                                                                                                     |
| ------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `skills/`, `agents/`                                                                                                | skills and subagents; the workspace links them all, each agent also as a Codex agent in `.codex/agents/<name>.toml`                       |
| `blocks/`                                                                                                           | shared prose a project keeps between `<!-- epicycle:<name> -->` markers: `conventions`, `verify`, `ui-workflow`, `ui-driver`, `workspace` |
| `hooks/`                                                                                                            | git hooks                                                                                                                                 |
| `bin/`                                                                                                              | `epc` and the commit checker                                                                                                              |
| `lib/`                                                                                                              | modules behind `bin/`                                                                                                                     |
| `pyproject.toml`, `packaging/`, `lib/epicycle/environment.py`, `lib/epicycle/launcher.py`, `lib/epicycle/layout.py` | the PyPI package `epicycle`, installing the `epc` command                                                                                 |

## The consumer interface

A workspace holds a project's repos and, in `.epicycle/<version>/`, each kit release they pin.
A repo whose default branch holds no `epicycle.json` is unmanaged: it holds nothing for the kit,
and the workspace's entry for the repo holds its check and checkout commands.
The workspace's `AGENTS.md`, written by the harness,
imports the kit's `conventions` block where no repo's `AGENTS.md` holds it,
then each repo's `AGENTS.md`.
An unmanaged repo's conventions note, `<ws>/.notes/unmanaged/<repo>.md`,
written by the deliver skill, follows its `AGENTS.md`.
`epc setup` makes the current folder the workspace by default
and adopts the repos the user picks.
Per repo, it opens an adoption issue
and commits an adoption task on the feature `chore/epicycle`,
holding `epc install`'s files and the repo's check; the deliver skill takes the feature from there.

Each user and machine holds one cache folder, `EPICYCLE_CACHE`, else `$XDG_CACHE_HOME/epicycle`,
else `~/.cache/epicycle` (`cache_folder` in `lib/epicycle/layout.py`):
the launcher's kit releases, the check lock in `lock/` and the agents' tokens in `agent/`.

An adopted repo holds the items below.
`epc install` writes a missing conventions block and `CLAUDE.md`,
and, in a task worktree, a missing config:

| Item                                                                                           | Where                                                                                                                                                                                                                                                                                                      |
| ---------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Conventions                                                                                    | `AGENTS.md`, the `conventions` block; a `CLAUDE.md` imports it with a line `@AGENTS.md`                                                                                                                                                                                                                    |
| Commit scopes and their meanings, what `!` marks, attribution, pre-authorized actions          | `AGENTS.md`, after the `conventions` block                                                                                                                                                                                                                                                                 |
| Spec, increments, epic preconditions, accepted designs, architecture doc, design skill, if any | `AGENTS.md`, the project's own sections naming them; the deliver and plan skills and the agents follow those sections                                                                                                                                                                                      |
| Kit config                                                                                     | `epicycle.json` (fields: `epc -h`)                                                                                                                                                                                                                                                                         |
| The check per change kind, the base check and user checks, if any                              | a verify skill, `.claude/skills/verify/SKILL.md`, opening with the `verify` block; a link `.agents/skills/verify` to its directory for Codex. Without one, the check is `check.commit` of the repo's `epicycle.json`, or, in a repo without its own `epicycle.json`, of the workspace's entry for the repo |
| UI driver, if any                                                                              | a workflow skill opening with `ui-workflow` (then Driver, Launch and session, Limits) and a driver agent opening with `ui-driver` (then Tools, App notes); a Codex `.toml` agent holds its block in `developer_instructions`                                                                               |

Each block names the project sections that follow it.
`epc update` moves the pin in one change on a branch
and prints the release notes since the old pin:
the `BREAKING CHANGE:` footers, which name the edits each consumer makes.

The installed `epc`, the launcher, owns the machine's check turn for every kit a workspace pins.
Its interface holds for every v0.2.x kit and every later launcher:

- `epc lock -- <command> [<arguments>]` runs the command (an argument list, no shell)
  in the machine's check turn, from the current directory with the caller's environment and streams.
- `epc lock` exits with the command's status:
  128 + n for a command ended by signal n, 127 for one the launcher cannot find,
  126 for one it cannot run.
  A launcher refusal is one line on stderr with exit status 75, the command unrun.
- Options precede `--`; v0.2.0's only option is `-h`.
  An unknown option refuses in one line naming `pipx upgrade epicycle`.
- A waiting take says so on stderr and waits without limit.
- A command in a turn hands the turn to the processes it starts:
  a kit passes its environment to each check it runs and reads no launcher variable.
- The launcher is `epc` on `PATH`, as the hook shims find it.
- `epc hook pre-commit` holds the turn for the hook's length; a kit's hook takes no turn.
- The lock's files live in `lock/` of the cache folder
  (`EPICYCLE_CACHE`, else `$XDG_CACHE_HOME/epicycle`, else `~/.cache/epicycle`,
  read as an absolute real path).
  Only the launcher writes there; no launcher removes or replaces a file.
- A turn holds a whole-file `flock` on `lock/check`:
  exclusive in v0.2.0's launcher, at least shared in a later one,
  taken before any lock of its own.
  `lock/holder` holds a line per held turn,
  `<branch> in <workspace>, since <YYYY-MM-DD HH:MM:SS>, pid <pid>`;
  each launcher writes its own line while it holds `lock/check`.
  A waiter opens both files without truncating them.
- The command holds the turn through the `lock/check` descriptor it inherits.
  When the command exits, the launcher removes its line and releases the turn,
  so a process left running holds none.
  If the launcher is killed,
  its line stays and the turn lasts until the last process holding the descriptor exits;
  a waiting take then names `lsof`, else `fuser`, on `lock/check`.
- On a termination or a hangup,
  `epc` ends the whole process tree of a check or a finish's commit.
  It reads the tree from `/proc/<pid>/stat` where `/proc` exists,
  else from `ps -A -o pid=,ppid=,stat=,lstart=`,
  and kills what is left at a second signal two seconds or more after the first, or 10 s on.
  Under a `ps` lacking those options and no `/proc`,
  and for a process `epc` cannot signal, those processes run on outside the turn.
- The command's environment holds the marker `EPICYCLE_TURN`,
  `<pid>:<absolute real path of lock/check>`.
  A take that finds the lock held runs its command at once, inside that turn,
  if a line of `lock/holder` holds the pid of a marker naming that lock
  or of an ancestor of the take,
  or if the take holds the turn's descriptor; every other take waits.
  Every launcher waits for and nests in a turn any launcher holds.

The launcher's own, free to change with it:
files a later launcher adds to `lock/`, locks taken after `lock/check`, the serving order,
the wording of its lines,
and the checkouts the hook's turn covers
(v0.2.0's launcher holds the turn where the checkout's `epicycle.json` holds a `check.commit`).
v0.2.0's launcher runs one check at a time per user and machine.
A launcher older than the lock passes `epc lock` to the pinned kit's `bin/epc`,
which refuses with exit status 75 and names `pipx upgrade epicycle`.

## Git hooks and agent guard

| Hook         | Refuses                                                                                                                                           |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pre-commit` | a commit while `./check` fails (`epicycle.json` check.commit), run in the machine's check turn; a repo without check.commit passes with a warning |
| `commit-msg` | a message that breaks the commit format (`lib/epicycle/commit_message.py`); any well-formed scope passes                                          |
| `pre-push`   | a remote ref deletion, a non-fast-forward update, a push to the remote's default branch or to a `refs/heads/task/` ref                            |

In the kit, each commit's `./check` verifies the marked blocks against `blocks/`.
In a consumer, `epc sync` and `epc doctor` verify the primary checkouts' blocks against the kit's,
and `epc pr ready` a PR head's.

The user's override `git push --no-verify` skips `pre-push` and its Git LFS upload.
Git LFS is on where a tracked `.gitattributes` sets `filter=lfs` on a non-comment line.

The agent guard, `epc guard`,
runs from the workspace's `.claude/settings.json` (Claude Code) and `.codex/hooks.json` (Codex:
approve the hook with `/hooks`, again after a change to `.codex/hooks.json`).
Another agent's pre-command hook calls it with `exec epc guard --cwd "$PWD" -- "$1"`,
`$1` the command about to run.
To see it at work, ask an agent to run `git stash drop 'stash@{9999}'`:
the guard blocks it; unguarded, git reports that no such stash exists.

## Repository settings

The kit expects these settings of each repo on GitHub holding `epicycle.json`,
and of every fork the one below.
`epc doctor` covers those repos: it prints a line with the fix for each setting that differs,
and one naming the settings its token cannot read; the lines leave its result unchanged.

| Setting                                                                                                                                                                                                     | Why                                                                                                           |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| Merge commits only: squash and rebase merging off                                                                                                                                                           | a feature's task commits and their `Task:` trailers stay in the history                                       |
| Auto-merge off                                                                                                                                                                                              | the user merges each PR                                                                                       |
| Automatically delete head branches on                                                                                                                                                                       | `epc sync` removes merged features; GitHub retargets a stacked PR to its merged base's base                   |
| The default branch protected: a pull request before merging, force pushes and deletion blocked, admins included                                                                                             | every change reaches it through a PR the user merges                                                          |
| Its CI checks required, by a ruleset or the branch protection                                                                                                                                               | each check a PR gets, read from the head of the PR last merged into the default branch, passes before a merge |
| One approval required by the ruleset `agent limits`, of the last push too, dismissed by a new push and with the extra approval for unattributed changes off, the repository admin role its one bypass actor | approve and merge the agents' PRs; merge your own PRs through the bypass                                      |
| No Actions secret a workflow on another branch reads                                                                                                                                                        | the agents' bot pushes branches, whose workflows run                                                          |
| Actions approving no pull request: Allow GitHub Actions to create and approve pull requests off                                                                                                             | a workflow on a branch the bot pushed approves as another account                                             |

Each branch rule counts where a ruleset with an empty bypass list gives it (`pull_request`,
`non_fast_forward`, `deletion`) or the branch protection gives it with admins included.
A `pull_request` rule of a ruleset the repository admin role bypasses,
as `agent limits` is, counts for none of them.
Reading the merge methods, the branch protection, a ruleset's bypass list,
the Actions secrets and the Actions approvals takes a token with admin access.

Doctor names each repo-level Actions secret
and each secret of an environment deploying from any branch,
from protected branches, from a branch besides the default, or from a tag.
The fix moves the secret to an environment deploying from the default branch alone.

A repo whose origin is a fork, an unmanaged one included,
expects one setting: issues on, which a new fork starts with off.
Its default branch mirrors upstream and takes no merges: upstream holds the settings above.

`epc doctor --fix` prints each change and asks `Apply these changes? [y/N]` before applying them;
`--yes` applies them unasked.
The user runs it in a terminal; it refuses in an agent session.
It creates or updates the repo's rulesets `default branch rules`,
`required checks` and `agent limits`, and turns the Actions approvals off.

## Tests

`./check` is the check every commit runs; `./check --full`,
the check before a merge, adds the package tests.
CI runs on each pull request and each push to `main` (`.github/workflows/check.yml`):
a lint job runs `tests/lint` with the pinned tools,
and `./check --full` runs with `KIT_LINT=skip` on Python 3.9, the latest 3.x
and Debian 12 with its git 2.39.
The 3.9 job holds what ruff and ty pass:
a library call newer than 3.9, and a union evaluated at run time.

`tests/lint [<path>...]` runs the lint alone, on the tracked files or the paths given;
ty reads every Python source either way.
`tests/lint --fix` first writes what `ruff check --fix`, `ruff format` and mdformat fix.
`KIT_LINT=skip` skips the lint and the tests that run its tools, on a machine that lacks them.
A Vale suggestion prints on a line changed since the base and never fails.
The first run downloads Vale's Python grammar (`vale sync`), which needs the network.
Fixture marker pairs stay empty;
`tests/fixtures/epicycle.json` keeps `epc doctor` on the kit out of them.
The check per change kind and reading failures: the `verify` skill (`docs/skills/verify/SKILL.md`).

`tests/run-tests` runs the tests as parallel jobs,
each a `unittest` process for up to eight tests of one class.
`KIT_TEST_JOBS` sets the jobs at a time.
`--durations <n>` prints the slowest tests, on Python 3.12 and later.
Each job gets its own cache folder under a shared temporary root as `XDG_CACHE_HOME`
and drops `EPICYCLE_CACHE` and the marker `EPICYCLE_TURN`.
The environments `tests/test_environments.py` reads resolve the check lock in a temporary folder:
a module-level `ENV` names one of its own,
an environment built on the host stub (`tests/hoststub.py`) takes the stub's.
Tests that run fixture hooks put `tests/bin` first on `PATH`:
its `epc` runs the working tree's `bin/epc`.

`tests/test-distribution` builds a fixture consumer workspace
and asserts that each checkout runs the hooks of the kit version it pins.

The package tests in `tests/test_bootstrap.py` need `build`,
`setuptools>=77` and `setuptools-scm>=8` in the Python running `./check --full`;
the run fails without them.
Run it from a build venv set up once outside the checkout:

```sh
python3 -m venv <build venv>
<build venv>/bin/pip install build 'setuptools>=77' 'setuptools-scm>=8'
PATH="<build venv>/bin:$PATH" ./check --full
```

## Releases

Before the first run,
set the GitHub environment `pypi` to deploy from the branch `main`
(Settings, Environments, `pypi`, Deployment branches and tags):
the release workflow publishes from a run on `main`.

Before each release, check the GitHub previews the kit uses:
a preview that reached general availability leaves this list; a changed one is fixed first.

- Issue statuses: the update-issue endpoint's `status` field, which `Session.advance`,
  `Session.set_status` and `Session.reopen` of `lib/epicycle/provider.py` write.

Check also the conventions block's rules that work around a habit of current models:

- Waiting on background work, in Delegation:
  retires once the models the kit supports wait on their completion notices unprompted.

Run the `release` workflow (`.github/workflows/release.yml`) on `main`, from Actions or:

```sh
gh workflow run release            # add -f major=true for the next major (v1.0.0 from 0.x)
```

It runs `./check --full` on `main` through the check workflow,
tags `main` as the next `vMAJOR.MINOR.PATCH`, pushes the tag,
and builds the PyPI package `epicycle` (`pyproject.toml`) at the tag's version
and publishes it through PyPI trusted publishing, from the GitHub environment `pypi`.
The commits since the previous tag pick the bump;
the tag message holds their `BREAKING CHANGE:` footers.
The bump rules and what it refuses:
`release`, `changes` and `next_version` in `lib/epicycle/release.py`.
A run failing after its tag is pushed resumes with "Re-run failed jobs".
A new run refuses while `main`'s head carries that tag; once `main` moves,
it releases the next version, and the failed version stays unpublished.
