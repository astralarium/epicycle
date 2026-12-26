# Development

A release's version folder, `.epicycle/<version>/`, holds this file, `LICENSE`,
`bin/`, `lib/`, `hooks/`, `skills/`, `agents/` and `blocks/`.
Every other path of the kit that this file names is in the kit's repository.
A consumer reads The consumer interface, Git hooks and agent guard, and Repository settings.
What a user needs: `README.md`.
Workflow: `blocks/core.md`; the kit's own rules: `AGENTS.md`.
Commands and config fields: bare `epc` and `epc -h`.

## Setup

The kit runs on git 2.54 or later and Python 3.11 or later;
with the agents' app configured, also `openssl`, which signs the app's tokens.
`./check` needs `openssl` too, and the lint's tools below.
Git 2.54 is the oldest git the kit supports.
Python 3.11 is the first whose standard library reads TOML.
Each `epc` command, hooks and the guard included, and the gh shim refuse an older Python
(`PYTHON_FLOOR` in `lib/epicycle/__init__.py`).
`GIT_FLOOR` in `lib/epicycle/config.py` sets the floor:
commands that change a workspace refuse an older git, and `epc doctor` names one.

Once per machine, build the kit's workspace:

```sh
pipx install epicycle                                   # or: uv tool install epicycle
epc clone https://github.com/astralarium/epicycle.git   # or, in a clone: epc convert
```

Then, in the workspace's `epicycle.json`, set `"version": "main"`
and run `epc sync`.
At the workspace's root,
install the launcher editable from the primary checkout, with pipx:

```sh
pipx install --force --editable ./main/epicycle
```

or with uv:

```sh
uv tool install --force --editable ./main/epicycle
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

| Tool | Pin | Holds |
| -- | -- | -- |
| `ruff` | 0.17.7 | Python's layout; one sorted name per import, annotations, environment reads, docstring and comment width, 3.11 syntax and other lint rules |
| `ty` | 1.5.0 | Python's types |
| `mdformat` | 1.0.0 | Markdown's layout |
| `mdformat-gfm` | 1.0.0 | mdformat's GitHub tables |
| `mdformat-frontmatter` | 2.3.0 | mdformat keeping front matter as written |
| `shellcheck-py` | 0.12.0.1 | ShellCheck 0.12.0: the shell scripts, and the workflows' `run:` scripts |
| `actionlint-py` | 1.7.12.25 | actionlint 1.7.12: the workflows |

Install them once per machine,
into a venv outside the checkout and any temporary folder, and put that venv's `bin` on `PATH`:

```sh
python3 -m venv <lint venv>
<lint venv>/bin/pip install ruff==0.17.7 ty==1.5.0 mdformat==1.0.0 mdformat-gfm==1.0.0 mdformat-frontmatter==2.3.0 shellcheck-py==0.12.0.1 actionlint-py==1.7.12.25
```

In each clone, have `git blame` pass over the commits that reformat the tree:

```sh
git config blame.ignoreRevsFile .git-blame-ignore-revs
```

## Layout

| Path | Holds |
| -- | -- |
| `skills/`, `agents/` | skills and subagents; the workspace links them all, each agent also as a Codex agent in `.codex/agents/<name>.toml` |
| `blocks/` | shared prose a project keeps between `<!-- epicycle:<name> -->` markers: `core`, `style`, `verify`, `ui-workflow`, `ui-driver`, `workspace` |
| `hooks/` | git hooks |
| `bin/` | `epc` and the commit checker |
| `lib/` | modules behind `bin/` |
| `pyproject.toml` | the PyPI package `epicycle`: the kit, in its folder `epicycle_kit/`, and the `epc` command, which starts `lib/epicycle/launcher.py` in it |

A file that commands read sits under `bin/`, `lib/`, `hooks/`, `skills/`, `agents/` or `blocks/`,
since the package holds only these folders.

## The consumer interface

A workspace holds a project's repos and, in `.epicycle/<version>/`, each kit release they pin.
The user decides which repos the workspace holds, and each repo's own setup is in use.
The workspace links each repo's skills and agents.
Where a repo's checkout holds `epicycle.json`, its commands, marked blocks,
commit rules and expected host settings hold.
Without that file, the workspace's entry for the repo holds its check and checkout commands,
and the repo keeps its own conventions.
A repo's checkouts share its hooks:
the kit's shims are on while any of them holds `epicycle.json`,
and pass a commit in one without the file.
In a session opened in the workspace, Claude Code asks the user before `epc repo add`.
`agent` of the workspace's `epicycle.json` names the agents' one identity:
an app, as `app` and `key`, over the machine's `agent.json`,
or `account`, the GitHub login of a machine account.
With an `account` the workspace uses no app.
`epc` holds no token for the account: in an agent session its writes wait for the user.
Where a repo's default branch holds `epicycle.json`,
only branches without the file still use the check and checkout commands of its entry:
`epc doctor` names them, and `epc doctor --fix` removes them.
The workspace's `AGENTS.md`, written by the harness,
imports the kit's `core` block while no repo that uses the kit holds it in its `AGENTS.md`,
then each repo's `AGENTS.md`, else its `CLAUDE.md`.
The conventions note of a repo without `epicycle.json`, `<ws>/.notes/conventions/<repo>.md`,
which the deliver skill writes, follows them.
With the agents' app, `.epicycle/orchestrator` holds the workspace's ID, 8 hex digits,
which the first claim of a feature makes (`lib/epicycle/orchestrator.py`).
Owner lines name the workspace's orchestrator with it, as `<login>/<id>`.
A copy of a workspace that holds the file is the same orchestrator:
delete the file in a copy that runs beside its original.
`epc setup` names each step from a folder to a set-up workspace, and changes nothing.
It names the repos without the kit, which the user may ask an agent to adopt.
An adoption is the patch `chore/epicycle`, holding `epc install`'s files and the repo's check
(`skills/deliver/adopt.md`).

Each user and machine holds one cache folder, `EPICYCLE_CACHE`, else `$XDG_CACHE_HOME/epicycle`,
else `~/.cache/epicycle` (`cache_folder` in `lib/epicycle/layout.py`):
the kit's releases in `kit/<version>/`, the locks in `lock/`
and the agents' tokens in `agent/`.
`lock/check` and `lock/holder` are the check turn's.
An empty file in `lock/workspace/`, `lock/repo/` or `lock/item/`,
named by the SHA-256 of the lowered name,
is the lock of the commands that write that workspace, repo, issue or PR
(`alone` in `lib/epicycle/lock.py`).
These files stay: a deleted one would let two commands in.

The installed `epc` holds a whole release.
It puts that release into the cache ahead of each command but `epc guard` and `epc lock`,
so a workspace that pins it needs no download.
A release that neither the workspace nor the cache holds comes from the index, `EPICYCLE_INDEX`.
Inside a workspace the release that the workspace pins runs every command.
Outside a workspace the installed release runs,
and `epc init`, `clone` and `convert` pin it where no repo names a release.
`epc clone` and `epc convert` refuse a repo or a workspace that needs a newer release than runs,
before they change anything.
An `epc` installed from a checkout is no release and never pins itself:
name one, as in `epc --kit <version> init`.

An adopted repo holds the items below.
`epc install` writes a missing `core` block and `CLAUDE.md`,
and, in a task worktree, a missing config:

| Item | Where |
| -- | -- |
| Workflow | `AGENTS.md`, the `core` block; a `CLAUDE.md` imports it with a line `@AGENTS.md` |
| Writing rules, if adopted | `AGENTS.md`, the `style` block, its markers placed by the project |
| Commit scopes and their meanings, what `!` marks, attribution, pre-authorized actions | `AGENTS.md`, after the `core` block |
| Spec, increments, epic preconditions, accepted designs, architecture doc, design skill, releases, security-sensitive code, if any | `AGENTS.md`, the project's own sections naming them; the deliver and plan skills and the agents follow those sections |
| Kit config | `epicycle.json` (fields: `epc -h`) |
| The check per change kind, the base check and user checks, if any | a verify skill, `.claude/skills/verify/SKILL.md`, opening with the `verify` block; a link `.agents/skills/verify` to its directory for Codex. Without one, the check is `check.feature` of the repo's `epicycle.json`, or, in a repo without its own `epicycle.json`, of the workspace's entry for the repo |
| UI driver, if any | a workflow skill opening with `ui-workflow` (then Driver, Launch and session, Limits) and a driver agent opening with `ui-driver` (then Tools, App notes); a Codex `.toml` agent holds its block in `developer_instructions` |

Each block names the project sections that follow it.

A repo's `check` in `epicycle.json` names up to three shell commands, run from the checkout root:

- `check.commit`, a check scoped to the change:
  the pre-commit hook runs it at each commit and takes no check turn.
- `check.feature`, the full local check:
  `epc task finish`, `epc worktree merge --continue` and `epc check` run it in the check turn.
  A clean base merge runs no `check.feature`.
- `check.pr`, `check.feature` by default:
  `epc worktree check` and `epc check --pr` run it in the check turn.
  A repo whose `check.feature` selects tests, or reads `EPICYCLE_CHECK_KIND`,
  names a whole run here.
  A pass counts for each head that holds the same files.
  A pass judges its own repo's files, so it stands after another repo of the feature changes.
  Where the repo's own `epicycle.json` names the check,
  `epc worktree check` runs nothing on a head with the files of a recorded pass.
  It records its passes, and where `check.pr` and `check.feature` are one command,
  so do `epc task finish`, for a commit holding the files it checked,
  and `epc worktree merge --continue`.

A pass of `check.feature` or `check.pr` counts for files that stood still:
`epc task finish`, `epc worktree merge --continue` and `epc worktree check` fail
where `HEAD`, the index or a file changed during the check.
So the check leaves no uncommitted file: have git ignore what the check writes.

A plain `"check": "<command>"` names `check.feature`.
A workspace entry's `check` holds no `commit`.
A check reads these variables:

- `EPICYCLE_CHECK_KIND`: `commit`, `feature` or `pr`.
- `EPICYCLE_CHECK_BASE`: the merge base of `HEAD` and the branch the checkout's work joins,
  unset where git names none.
  A task joins its feature, a feature its base, any other checkout origin's default branch.
  `git diff --name-only "$EPICYCLE_CHECK_BASE"` lists the changed files.
- `EPICYCLE_CHECK_INDEX`: the absolute path of the index a commit is made from,
  set for the `check.commit` that `pre-commit` runs.
  `GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git diff --cached --name-only`
  lists the files the index changes from `HEAD`.
  Set `GIT_INDEX_FILE` only for that git command:
  a git command in another repository would write into the index.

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
- A turn holds a whole-file `flock` on the lock file `lock/check` of the cache folder
  (`EPICYCLE_CACHE`, else `$XDG_CACHE_HOME/epicycle`, else `~/.cache/epicycle`,
  read as an absolute real path):
  exclusive in v0.2.0's launcher, at least shared in a later one,
  taken before any lock of its own.
- A request made inside a turn runs its command at once, whichever launcher holds the turn;
  every other request waits.
  A request is inside where `lock/holder` holds the pid of its `EPICYCLE_TURN` marker
  or of an ancestor, or where it holds the turn's `lock/check` descriptor.
- So a launcher keeps a line ending in `pid <pid>` in `lock/holder` while it holds a turn,
  and passes the command that descriptor and the marker,
  `<pid>:<absolute real path of lock/check>`.
  It removes or replaces neither file.
- A kit finds the launcher as `epc` on `PATH`, passes its environment to each check it runs
  and reads no launcher variable.

The launcher's own, free to change with the launcher:

- Options precede `--`; v0.2.0's only option is `-h`.
  An unknown option refuses in one line naming `pipx upgrade epicycle`.
- A waiting request says so on stderr and waits without limit.
- A line of `lock/holder` reads
  `<branch> in <workspace>, since <YYYY-MM-DD HH:MM:SS>, pid <pid>`.
- When the command exits, the launcher removes its line and releases the turn,
  so a process left running holds none.
  If the launcher is killed,
  its line stays and the turn lasts until the last process holding the descriptor exits;
  a waiting request then names `lsof`, else `fuser`, on `lock/check`.
- On a termination or a hangup,
  `epc` ends the whole process tree of a check, a finish or a base merge.
  It reads the tree from `/proc/<pid>/stat` where `/proc` exists,
  else from `ps -A -o pid=,ppid=,stat=,lstart=`,
  and kills what is left at a second signal two seconds or more after the first, or 10 s on.
  Under a `ps` lacking those options and no `/proc`,
  and for a process `epc` cannot signal, those processes run on outside the turn.
- The serving order, the wording of its lines,
  files a later launcher adds to `lock/` and locks taken after `lock/check`.

v0.2.0's launcher holds one turn at a time per user and machine.

A kit hands work to another release by running that release's `bin/epc`
with `EPICYCLE_INSTALLER=1`:

- for a checkout, `install` and `update <version>`, run by the release the checkout takes,
  and `doctor`, run by the release it pins;
- for the workspace root, `install` alone, run by the release the workspace takes,
  which writes the harness.

A handed-off `doctor` examines the checkout alone, exits 0 where it passes,
and prints a line on stderr for each problem, with `failed: ` before it.
This holds for every release from v0.2.0.

## Git hooks and agent guard

| Hook | Refuses |
| -- | -- |
| `pre-commit` | a commit while `check.commit` (`epicycle.json`) fails, taking no check turn; a repo without a `check.commit` passes silently |
| `commit-msg` | a message that breaks the commit format (`lib/epicycle/commit_message.py`); any well-formed scope passes |
| `pre-push` | a remote ref deletion, a non-fast-forward update, a push to the remote's default branch or to a `refs/heads/task/` ref, or a term of `<ws>/.epicycle/private-terms` in a commit that neither `origin` nor `upstream` holds |

In the kit, every form of `./check` verifies the marked blocks against `blocks/`.
In a consumer, `epc sync` and `epc doctor` verify the primary checkouts' blocks against the kit's,
and `epc pr ready` a PR head's.

The user's override `git push --no-verify` skips `pre-push` and its Git LFS upload.
Git LFS is on where a tracked `.gitattributes` sets `filter=lfs` on a non-comment line.

When it writes the shims, and after a `checkout.setup`, a `check.feature` or a `check.pr`,
`epc` unsets a `core.hooksPath` of the repo's own that turns them aside,
so the work of the hooks it named belongs in `check.commit`.
Where a user's or system's value turns them aside,
`epc` overrides that value by setting the repo's own to its hooks folder.
Where no checkout of a repo holds `epicycle.json`, the repo keeps its value,
and `epc sync` removes the kit's shims and its `core.hooksPath`.

The agent guard, `epc guard`,
runs from the workspace's `.claude/settings.json` (Claude Code) and `.codex/hooks.json` (Codex:
approve the hook with `/hooks`, again after a change to `.codex/hooks.json`).
Another agent's pre-command hook calls it with `exec epc guard --cwd "$PWD" -- "$1"`,
`$1` the command about to run;
its session also exports `EPICYCLE_AGENT=1`, as `epc agent env` prints,
which makes the commands only the user runs refuse.
To see it at work, ask an agent to run `git stash drop 'stash@{9999}'` in a checkout:
the guard blocks it; unguarded, git reports that no such stash exists.

## Repository settings

The kit expects these settings of each repo on GitHub holding `epicycle.json`,
and of every fork the one below.
`epc doctor` covers those repos: it prints a line with the fix for each setting that differs,
and one naming the settings its token cannot read; the lines leave its result unchanged.

| Setting | Why |
| -- | -- |
| Squash merging only: merge commits and rebase merging off | each PR is one commit on the default branch |
| The default squash merge message: Pull request title and description | the squash commit holds the text `epc pr ready` checks |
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
the Actions secrets and the Actions approvals takes a token with admin access,
and reading an organization's settings takes an owner's token with the scope `admin:org`.

Doctor names each repo-level Actions secret
and each secret of an environment deploying from any branch,
from protected branches, from a branch besides the default, or from a tag.
The fix moves the secret to an environment deploying only from the default branch.

The agent account is the identity `agent` of the workspace's `epicycle.json` names:
the agents' app, where installed on the repo, or the machine account.
On a repo holding `epicycle.json` that is no fork, the kit also expects:

| Setting | Why |
| -- | -- |
| A machine account that can write to the repo has the role Write itself, no custom role, and owns no organization | an admin bypasses `agent limits` |
| On an organization's repo an agent account can write to, a ruleset only admins bypass asks one approval or more of a team for the pattern `*` | the approval of one agent account cannot merge the work of others |
| That team has Write or more on the repo, holds a person and no agent account | only such a team's approval counts |
| Where the machine account is a member, the organization's base permission is Write or less, and members create no public, private or internal repos | the account is admin of the repos it creates |
| The app asks for the permissions `epc agent setup` asks for, and each installation grants them | the agents' commands need these and no others |

A repo owned by a person takes one agents' identity over all workspaces,
which `epc doctor` cannot check, as it knows only its own workspace's.

Doctor finds the team by the ID in the ruleset, so it has any name.
An account without write access to a repo gives no line there.
A repo has the name and the owner of the host's answer, whatever its origin says.

A repo whose origin is a fork, with or without `epicycle.json`,
expects one setting: issues on, which a new fork starts with off.
Its default branch mirrors upstream and takes no merges: upstream holds the settings above.

`epc doctor --fix` repairs the worktrees git records, writes the harness
and deletes the unused version folders, as `epc sync` does.
It then removes the unused check and checkout commands of the workspace's entries,
which only `--fix` does, and changes the host:

- First, where an organization's repos ask no team's approval, which team approves:
  one of the organization's teams, or a new name, an empty answer skipping it.
  A new team holds you and the members you name, is visible to the organization's members
  and is made once you agree.
- Then each organization change, after a question of its own:
  the machine account out of the required team, the base permission to Write,
  members creating no repos, and the machine account from owner to member.
- Then the repos' changes, printed and asked at once, `Apply these changes? [y/N]`:
  the first table's settings, the required team's role up to Write,
  and the machine account's role down to Write from Admin, Maintain or a custom role that can write.
  Where you named a team, its approval of every file joins `agent limits`,
  once the team has Write, holds a person and no agent account.
  Where the team cannot approve, a line says why.
  An `agent limits` that is off, misses the default branch, asks other approval settings
  or lets more than admins bypass it takes the team once these changes correct it.
  Where another ruleset gives the approval they leave it as it is,
  and doctor's line says what to do first.
  It creates or updates the repo's rulesets `default branch rules`,
  `required checks` and `agent limits`, and turns the Actions approvals off.

Each change is read again after its write: `applied` where the setting is then right,
`refused` where it is not, and `unread since the change` where it does not read,
which leaves the exit status as it is.

`--yes` applies the repos' changes unasked and changes no organization.
The user runs it in a terminal;
in an agent session, and without a terminal or `--yes`, it changes nothing on the host.
It never lowers or removes the login running it.

Before it writes, it reads and judges the setting anew, and makes only a change that is still due.
Then it judges again and prints the change as `applied`,
`refused` with the host's reason, or `not applied`.
It ends with doctor's report, whose lines are the steps left to the user,
each with its value and its page.

## Tests

`epicycle.json` names two checks:

- `./check --changed`, `check.commit`, the marked blocks and the lint of the changed files:
  pre-commit runs it at every commit, outside the check turn.
- `./check`, `check.feature`:
  `epc task finish` and `epc worktree merge --continue` run it in the check turn;
  `epc check` runs it alone.
  It is `check.pr` too, so a finish's pass counts before a PR is marked ready.

`./check --full` adds the package tests: CI runs it,
and the `verify` skill names the changes that run it here.

CI runs on each pull request and each push to `main` (`.github/workflows/check.yml`):
a lint job runs `tests/lint` and the lint's tests with the pinned tools,
and `./check --full` runs on Python 3.11 and the latest 3.x.
Those jobs set `KIT_LINT=skip`, since the lint job runs the lint.
The 3.11 job holds what ruff and ty pass,
such as a library call newer than 3.11.

`tests/lint [<path>...]` runs the lint alone, on the tracked files or the paths given;
ty reads every Python source either way.
`tests/lint --fix` first writes what `ruff check --fix`, `ruff format` and mdformat fix.
`KIT_LINT=skip` skips the lint and the tests that run its tools.
Fixture marker pairs stay empty;
`tests/fixtures/epicycle.json` keeps `epc doctor` on the kit out of them.
The check per change kind and reading failures: the `verify` skill (`docs/skills/verify/SKILL.md`).

`tests/run-tests` runs the tests as parallel jobs,
each a `unittest` process for up to eight tests of one class.
`KIT_TEST_JOBS` sets the jobs at a time.
`--durations <n>` prints the slowest tests, on Python 3.12 and later.
Each job gets its own cache folder under a shared temporary root as `XDG_CACHE_HOME`
and drops `EPICYCLE_CACHE` and the marker `EPICYCLE_TURN`.
The jobs share the bytecode of `lib/`, the tests and their imports,
compiled once, through `PYTHONPYCACHEPREFIX`;
a test that reads a tree's bytecode unsets the variable.
The environments `tests/test_environments.py` reads resolve the check lock in a temporary folder:
a module-level `ENV` names one of its own,
an environment built on the host stub (`tests/hoststub.py`) takes the stub's.
Tests that run fixture hooks put `tests/bin` first on `PATH`:
its `epc` runs the working tree's `bin/epc`.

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

Before the first run, the repo's owner makes these settings on GitHub:

1. Settings, Environments, `release`: deploy from the branch `main` only,
   with yourself as required reviewer.
   Turn off "Prevent self-review" and "Allow administrators to bypass configured protection rules".

2. In an organization's repo, first the organization's Settings, Repository, Deploy keys: enabled.
   Settings, Deploy keys: one key with write access, the repo's only deploy key.
   Its private half goes only in the secret `RELEASE_KEY` of the environment `release`:

   ```sh
   ssh-keygen -t ed25519 -N '' -C release -f <file>
   gh repo deploy-key add <file>.pub --allow-write --title release
   gh secret set RELEASE_KEY --env release < <file>
   rm <file> <file>.pub
   ```

3. Settings, Environments, `pypi`: deploy from the branch `main` only.
   Turn off "Allow administrators to bypass configured protection rules".
   On PyPI, the project's trusted publisher names this repo, the workflow `release.yml`
   and the environment `pypi`: without the environment, any branch could publish.

4. Settings, Rules, Rulesets: a tag ruleset on `v*`, its enforcement status Active,
   that restricts creations, updates and deletions, with deploy keys as its one bypass.

Before each release, check the GitHub previews the kit uses:
a preview that reached general availability leaves this list; a changed one is fixed first.

- Issue statuses: the update-issue endpoint's `status` field, which `Session.advance`,
  `Session.set_status` and `Session.reopen` of `lib/epicycle/provider.py` write.

Check also the `core` block's rules that work around a habit of current models:

- Waiting on background work, in Checks:
  retires once the models the kit supports wait on their completion notices unprompted.

Run the `release` workflow (`.github/workflows/release.yml`) on `main`, from Actions or:

```sh
gh workflow run release            # add -f major=true for the next major (v1.0.0 from 0.x)
```

It runs `./check --full` on `main` through the check workflow,
waits for the approval the environment `release` asks,
tags `main` as the next `vMAJOR.MINOR.PATCH`, pushes the tag with `RELEASE_KEY`,
and builds the PyPI package `epicycle` (`pyproject.toml`) at the tag's version,
one file, `epicycle-<version>-py3-none-any.whl`, and no source archive.
The wheel holds `releases.json`, every release up to its own with the message of its tag,
which `python3 -m epicycle.release --notes` prints ahead of the build and git ignores.
It publishes the wheel through PyPI trusted publishing, from the GitHub environment `pypi`.
The commits since the previous tag pick the bump;
the tag message holds their `BREAKING CHANGE:` footers,
and the title of a breaking commit without a readable one.
A footer opening with `none` is left out.
The bump rules and what it refuses:
`release`, `changes` and `next_version` in `lib/epicycle/release.py`.
A run failing after its tag is pushed resumes with "Re-run failed jobs".
A new run refuses while `main`'s head carries that tag; once `main` moves,
it releases the next version, and the failed version stays unpublished.

Yank a broken release on PyPI, with a reason, and never delete it:
a pin of a yanked release still installs, and `epc update` passes over it.
An installed `epc` places the releases after it too, so these stay as they are:
the wheel's name, its folder `epicycle_kit/`, `bin/epc` in it and the form of `releases.json`.
