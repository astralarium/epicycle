# Development

What a user needs: `README.md`.
Workflow and conventions: `AGENTS.md`.
Commands and config fields: bare `epc` and `epc -h`.

## Setup

The kit runs on git 2.39 or later and Python 3.9 or later;
with the agents' app configured, also `openssl`, which signs the app's tokens.
`./check` needs `openssl` too.
Git 2.39 is the oldest the kit tests, Debian 12's; `git merge-tree --write-tree` needs 2.38.
The floor rises only for a git feature the kit needs, its reason stated here.
`GIT_FLOOR` in `lib/epicycle/config.py` holds it:
the commands that change a workspace refuse a git below it, and `epc doctor` names one.

Once per machine, build the kit's workspace:

```sh
pipx install epicycle                                   # or: uv tool install epicycle
epc clone https://github.com/astralarium/epicycle.git   # or, in a clone: epc convert
```

Then, at the workspace's root,
install the launcher editable from the primary checkout with the same tool, pipx:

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
so a launcher change reaches the workspace as `main` moves,
with no reinstall; a `pyproject.toml` change takes the editable install again.
After editing a block in `blocks/`,
copy its text between its markers in `AGENTS.md` or the `verify` skill.

## Layout

| Path | Holds |
|---|---|
| `skills/`, `agents/` | skills and subagents; the workspace links them all, each agent also as a Codex agent in `.codex/agents/<name>.toml` |
| `blocks/` | shared text a project keeps between `<!-- epicycle:<name> -->` markers: `conventions`, `verify`, `ui-workflow`, `ui-driver`, `workspace` |
| `hooks/` | git hooks |
| `bin/` | `epc` and the commit checker |
| `lib/` | modules behind `bin/` |
| `pyproject.toml`, `packaging/`, `lib/epicycle/environment.py`, `lib/epicycle/launcher.py`, `lib/epicycle/layout.py` | the PyPI package `epicycle`, installing the `epc` command |

## The consumer interface

A workspace holds a project's repos and, in `.epicycle/<version>/`, each kit release they pin.
A repo whose default branch holds no `epicycle.json` is unmanaged: it holds nothing for the kit,
and the workspace's entry for it holds its check and checkout commands.
The workspace's `AGENTS.md`, which the harness writes,
imports the kit's `conventions` block where no repo's `AGENTS.md` holds it,
then each repo's `AGENTS.md`, followed for an unmanaged repo by its conventions note,
`<ws>/.notes/unmanaged/<repo>.md`, which the deliver skill writes.
`epc setup` makes the current folder the workspace by default
and adopts the repos the user picks: per repo, it opens an adoption issue in the repo
and commits an adoption task on the feature `chore/epicycle` holding `epc install`'s files
and the repo's check; the deliver skill takes the feature from there.

Each user and machine holds one cache folder, `EPICYCLE_CACHE`, else `$XDG_CACHE_HOME/epicycle`,
else `~/.cache/epicycle` (`cache_folder` in `lib/epicycle/layout.py`):
the launcher's kit releases, the check lock in `lock/` and the agents' tokens in `agent/`.

An adopted repo holds for the kit what follows;
`epc install` writes the conventions block and `CLAUDE.md`
where they are missing, and, in a task worktree, a missing config:

| Item | Where |
|---|---|
| Conventions | `AGENTS.md`, the `conventions` block; a `CLAUDE.md` imports it with a line `@AGENTS.md` |
| Commit scopes and their meanings, what `!` marks, attribution, pre-authorized actions | `AGENTS.md`, after the `conventions` block |
| Spec, increments, epic preconditions, accepted designs, architecture doc, design skill, if any | `AGENTS.md`, the project's own sections naming them; deliver, plan and the agents follow what it names |
| Kit config | `epicycle.json` (fields: `epc -h`) |
| The check per change kind, the base check and user checks, if any | a verify skill, `.claude/skills/verify/SKILL.md`, opening with the `verify` block; a link `.agents/skills/verify` to its directory for Codex. Without one, the check is `check.commit` of the repo's `epicycle.json`, or, in a repo without its own `epicycle.json`, of the workspace's entry for the repo |
| UI driver, if any | a workflow skill opening with `ui-workflow` (then Driver, Launch and session, Limits) and a driver agent opening with `ui-driver` (then Tools, App notes); a Codex `.toml` agent holds its block in `developer_instructions` |

Each block names the project sections that follow it.
`epc update`, in one change on a branch, moves the pin and prints the release notes since it,
the `BREAKING CHANGE:` footers naming the edits each consumer makes.

The installed `epc`, the launcher, owns the machine's check turn for every kit a workspace pins.
Its interface holds for every v0.2.x kit and every later launcher:

- `epc lock -- <command> [<arguments>]` runs the command, an argument list with no shell,
  from the current directory with the caller's environment and streams, in the machine's check turn.
- Its exit status is the command's, 128 + n for a command ended by signal n;
  127 for a command it cannot find and 126 for one it cannot run.
  A refusal by the launcher is one line on stderr and exit status 75, the command unrun.
- Options stand before `--`; v0.2.0's one option is `-h`.
  An unknown option refuses in one line naming `pipx upgrade epicycle`.
- A waiting take says so on stderr and waits without limit.
- A command run in a turn hands the turn to what it starts:
  a kit passes its environment to every check it runs and reads no variable of the launcher's.
- The launcher is `epc` on `PATH`, as the hook shims find it.
- `epc hook pre-commit` holds the turn for the hook's length; a kit's hook takes none itself.
- The lock's files live in `lock/` of the cache folder: `EPICYCLE_CACHE`,
  else `$XDG_CACHE_HOME/epicycle`, else `~/.cache/epicycle`, read as an absolute real path.
  The launcher alone writes there, and no launcher removes or replaces a file of it.
- A turn holds a whole-file `flock` on `lock/check`,
  exclusive in v0.2.0's launcher and shared at the least in a later one,
  taken before any lock of its own.
  `lock/holder` holds a line per turn held,
  `<branch> in <workspace>, since <YYYY-MM-DD HH:MM:SS>, pid <pid>`,
  each launcher writing its own line while it holds `lock/check`;
  a waiter opens both files without truncating them.
- The command holds the turn through the descriptor of `lock/check` it inherits.
  Once the command exits, the launcher removes its line and releases the turn,
  so a process the command leaves running holds none.
  Where the launcher is killed,
  its line stays and the turn lasts until the last process holding the descriptor exits;
  a waiting take then names `lsof`, else `fuser`, on `lock/check`.
- `epc` ends a check's or a landing commit's whole process tree at a termination or a hangup,
  as `/proc/<pid>/stat` lists it where `/proc` exists, else `ps -A -o pid=,ppid=,stat=,lstart=`,
  killing what is left at a second signal two seconds or more after the first,
  or 10 s on; under a `ps` lacking those options and no `/proc`,
  and for a process `epc` cannot signal, those processes run on outside the turn.
- The command's environment holds the marker `EPICYCLE_TURN`,
  its value `<pid>:<the absolute real path of lock/check>`.
  A take finding the lock held runs its command at once, inside that turn,
  where a line of `lock/holder` holds the pid of a marker naming that lock
  or of an ancestor of the take,
  or where the take holds the turn's descriptor; every other take waits.
  A turn any launcher holds is one every launcher waits for and nests in.

The launcher's own, free to change with it:
the files a later launcher adds to `lock/`, the locks it takes after `lock/check`,
the order it serves, its lines' wording, and which checkouts the hook's turn covers:
v0.2.0's launcher holds it where the checkout's `epicycle.json` holds a `check.commit`.
v0.2.0's launcher runs one check at a time per user and machine.
A launcher older than the lock passes `epc lock` to the pinned kit's `bin/epc`,
which refuses with exit status 75, naming `pipx upgrade epicycle`.

## Git hooks and agent guard

| Hook | Refuses |
|---|---|
| `pre-commit` | a commit while `./check` fails (`epicycle.json` check.commit), run in the machine's check turn; a repo without check.commit passes with a warning |
| `commit-msg` | a message outside the Git section of `AGENTS.md`; any well-formed scope passes |
| `pre-push` | a remote ref deletion, a non-fast-forward update, a push to the remote's default branch or to a `refs/heads/task/` ref |

In the kit, each commit's `./check` verifies the marked blocks against `blocks/`.
In a consumer, `epc sync` and `epc doctor` verify the primary checkouts' blocks against the kit's,
and `epc pr ready` a PR head's.

`git push --no-verify`, the user's own override, skips `pre-push` and its Git LFS upload.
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
`epc doctor` covers those repos: it prints a line for each setting that differs, with its fix,
and one naming those its token cannot read; these lines leave its result as it is.

| Setting | Why |
|---|---|
| Merge commits only: squash and rebase merging off | a feature's task commits and their `Task:` trailers stay in the history |
| Auto-merge off | the user merges each PR |
| Automatically delete head branches on | `epc sync` removes merged features; GitHub retargets a stacked PR to its merged base's base |
| The default branch protected: a pull request before merging, force pushes and deletion blocked, admins included | every change reaches it through a PR the user merges |
| Its CI checks required, by a ruleset or the branch protection | each check a PR gets, read from the head of the PR last merged into the default branch, passes before a merge |
| One approval required by the ruleset `agent limits`, of the last push too, dismissed by a new push and with the extra approval for unattributed changes off, the repository admin role its one bypass actor | approve and merge the agents' PRs; merge your own PRs through the bypass |
| No Actions secret a workflow on another branch reads | the agents' bot pushes branches, whose workflows run |
| Actions approving no pull request: Allow GitHub Actions to create and approve pull requests off | a workflow on a branch the bot pushed approves as another account |

Each branch rule counts where a ruleset with an empty bypass list gives it (`pull_request`,
`non_fast_forward`, `deletion`) or the branch protection gives it with admins included.
A `pull_request` rule of a ruleset the repository admin role bypasses,
as `agent limits` is, counts for none of them.
Reading the merge methods, the branch protection, a ruleset's bypass list,
the Actions secrets and the Actions approvals takes a token with admin access.

Doctor names each repo-level Actions secret, and each of an environment deploying from any branch,
from protected branches, from a branch besides the default or from a tag;
the fix moves it to an environment deploying from the default branch alone.

A repo whose origin is a fork, an unmanaged one included,
expects one setting: issues on, which a new fork starts with off.
Its default branch mirrors upstream's and takes no merges: the settings above are upstream's.

`epc doctor --fix` prints each change and asks `Apply these changes? [y/N]` before applying them;
`--yes` applies them unasked.
The user runs it in a terminal; it refuses in an agent session.
It creates or updates the repo's rulesets `default branch rules`,
`required checks` and `agent limits`, and turns the Actions approvals off.

## Tests

`./check` is the check every commit runs; `./check --full`,
the check before a merge, adds the package tests.
CI runs `./check --full` on each pull request and each push to `main`, on Python 3.9,
the latest 3.x and Debian 12 with its git 2.39 (`.github/workflows/check.yml`).
Fixture marker pairs stay empty;
`tests/fixtures/epicycle.json` keeps `epc doctor` on the kit out of them.
The check per change kind and reading failures: the `verify` skill (`docs/skills/verify/SKILL.md`).

`tests/run-tests` gives each job a cache folder of its own under its temporary
root as `XDG_CACHE_HOME` and drops `EPICYCLE_CACHE` and the marker `EPICYCLE_TURN`.
The environments `tests/test_environments.py` reads resolve the check lock in a temporary folder:
a module-level `ENV` names one of its own,
an environment built on the host stub (`tests/hoststub.py`) takes the stub's.
`isolated_env` of `tests/test_epicycle.py` and the `epc` calls of `tests/test_tracking.py`,
`tests/test_items.py`, `tests/test_plan_add.py`,
`tests/test_epic.py` and `tests/test_watch.py` hold `tests/bin` first on `PATH`:
its `epc` runs the working tree's `bin/epc` for a fixture's hooks.

The package tests in `tests/test_bootstrap.py` need `build`,
`setuptools>=77` and `setuptools-scm>=8` in the Python running `./check --full`,
which fails without them.
Run it from a build venv, once set up anywhere outside the checkout:

```sh
python3 -m venv <build venv>
<build venv>/bin/pip install build 'setuptools>=77' 'setuptools-scm>=8'
PATH="<build venv>/bin:$PATH" ./check --full
```

## Releases

Once, before the first run:
the GitHub environment `pypi` deploys from the branch `main` (Settings, Environments, `pypi`,
Deployment branches and tags), as the release workflow publishes from a run on `main`.

Before each release, check the GitHub previews the kit uses:
a preview that reached general availability leaves this list; a changed one is fixed first.

- Issue statuses: the update-issue endpoint's `status` field, which `Session.advance`,
  `Session.set_status` and `Session.reopen` of `lib/epicycle/provider.py` write.

Check too the conventions block's rules working around a habit of current models:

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
