# Development

A release's version folder, `.epicycle/<version>/`, holds this file, `LICENSE`,
`releases.json`, `bin/`, `lib/`, `skills/`, `agents/` and `blocks/`.
Every other path of the kit that this file names is in the kit's repository.
A consumer reads The consumer interface, Git hooks and agent guard, and Repository settings.
What a user needs: `README.md`.
Workflow: `blocks/core.md`; the kit's own rules: `AGENTS.md`.
Commands and config fields: bare `epc` and `epc -h`.

## Setup

A plain clone runs a test module with `tests/run-tests <module>`.
The workspace is for work with `epc` on the kit itself.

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
| `blocks/` | shared prose a project keeps between `<!-- epicycle:<name> -->` markers: `core`, `verify`, `workspace` |
| `bin/` | `epc` |
| `lib/` | modules behind `bin/`, and beside a module the Markdown file of the rules its command prints |
| `pyproject.toml` | the PyPI package `epicycle`: the kit, in its folder `epicycle_kit/`, and the `epc` command, which starts `lib/epicycle/launcher.py` in it |

A file that commands read sits under `bin/`, `lib/`, `skills/`, `agents/` or `blocks/`,
since the package holds only these folders.

## The consumer interface

A workspace holds a project's repos and, in `.epicycle/<version>/`, each kit release they pin.
The user decides which repos the workspace holds, and each repo's own setup is in use.
The workspace links each repo's skills and agents.
Where a repo's checkout holds `epicycle.json`, its commands, marked blocks,
commit rules and expected host settings hold.
Without that file, the workspace's entry for the repo holds its check and checkout commands,
and the repo keeps its own conventions.
Each clone's git config names the kit's hooks, which its checkouts share.
`pre-commit` runs only in a checkout that holds `epicycle.json`, `pre-push` in every one.
In a session opened in the workspace, Claude Code asks the user before `epc repo add`.
`user` of the workspace's `epicycle.json` is the GitHub login of the person who works there:
`epc` assigns issues to it and requests its review.
It gives no trust, and names another login than `agent.account`.
`agent` of the same file names the agents' one identity:
an app, as `app` and `key`, over the machine's `agent.json`,
or `account`, the GitHub login of a machine account.
An app's token opens the repos of one owner that the workspace lists, where the app is installed,
and GitHub refuses a write with it to any other repo.
In an agent's session `gh` reads no other private repo with it.
With an `account` the workspace uses no app.
`epc` holds no token for the account: in an agent's session its writes wait for the user.
In the workspace's `.claude/settings.json`, `claudeMdExcludes` keeps Claude Code
from loading a second copy of an imported repo's instructions from a checkout,
a `SessionStart` hook of `compact` runs `epc agent compacted`,
and a `PreCompact` hook runs `epc agent compacting`.
The harness removes its own stale excludes and keeps every other entry of the settings.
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
Behind an index that asks for a login,
`pip install epicycle==<version>` and then one `epc` command put that release into the cache.
Inside a workspace the release that the workspace pins runs every command but two:
the installed `epc` serves `epc lock`,
and the release that a checkout pins runs the checkout's hooks.
Outside a workspace the installed release runs,
and `epc init`, `clone` and `convert` pin it where no repo names a release.
Where the workspace that `epc clone`, `convert` or `setup` joins pins another release,
or the newest pin of the repos that make a new one names another,
that release runs the command instead, before anything changes.
The installed `epc` refuses a release newer than itself, before anything changes;
only `epc guard` runs the release that the workspace pins, whatever its version.
An `epc` installed from a checkout is no release: it runs any, and never pins itself.
Name one, as in `epc --kit <version> init`.

An adopted repo holds the items below.
`epc install` writes a missing `core` block and `CLAUDE.md`,
and, in a task worktree, a missing config:

| Item | Where |
| -- | -- |
| Workflow | `AGENTS.md`, the `core` block; a `CLAUDE.md` imports it with a line `@AGENTS.md` |
| Commit scopes and their meanings, what `!` marks, attribution, pre-authorized actions | `AGENTS.md`, after the `core` block |
| Spec, increments, epic preconditions, accepted designs, architecture doc, design skill, UI skill, releases, security-sensitive code, if any | `AGENTS.md`, the project's own sections naming them; the deliver and plan skills and the agents follow those sections |
| Kit config | `epicycle.json` (fields: `epc -h`) |
| The check per change kind, the base check and user checks, if any | a verify skill, `.claude/skills/verify/SKILL.md`, opening with the `verify` block; a link `.agents/skills/verify` to its directory for Codex. Without one, the check is `check.feature` of the repo's `epicycle.json`, or, in a repo without its own `epicycle.json`, of the workspace's entry for the repo |

Each block names the project sections that follow it.

A repo's `check` in `epicycle.json` names up to three shell commands, run from the checkout root:

- `check.commit`, a check scoped to the change:
  the pre-commit hook runs it at each commit and takes no check turn.
- `check.feature`, the full local check:
  `epc task finish`, `epc feature merge --continue` and `epc check` run it in the check turn.
  A clean base merge runs no `check.feature`.
- `check.pr`, `check.feature` by default:
  `epc feature check` and `epc check --pr` run it in the check turn.
  A repo whose `check.feature` selects tests, or reads `EPICYCLE_CHECK_KIND`,
  names a whole run here.
  A pass counts for each head that holds the same files.
  A pass judges its own repo's files, so it stands after another repo of the feature changes.
  Where the repo's own `epicycle.json` names the check,
  `epc feature check` runs nothing on a head with the files of a recorded pass.
  It records its passes, and where `check.pr` and `check.feature` are one command,
  so do `epc task finish`, for a commit holding the files it checked,
  and `epc feature merge --continue`.

A pass of `check.feature` or `check.pr` counts for files that stood still:
`epc task finish`, `epc feature merge --continue` and `epc feature check` fail
where `HEAD`, the index or a file changed during the check.
So the check, and the setup that `epc feature check` runs before it, leave no uncommitted file:
have git ignore what they write.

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
the edits each consumer makes (Releases).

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

`epc clone`, `convert` and `setup` hand over as `--kit <version>` does:
the pinned release's `bin/epc` runs the same arguments in the process's place.

## Git hooks and agent guard

| Hook | Refuses |
| -- | -- |
| `pre-commit` | a commit while `check.commit` (`epicycle.json`) fails, taking no check turn; a repo without a `check.commit` passes silently |
| `pre-push` | a remote ref deletion, a non-fast-forward update, a push to the remote's default branch or to a `refs/heads/task/` ref, or a term of `<ws>/.epicycle/private-terms` in a new branch or tag name, an annotated tag, or a commit, its author, committer and merged signed tags included, that the repo pushed to lacks |

In the kit, every form of `./check` verifies the marked blocks against `blocks/`.
In a consumer, `epc sync` and `epc doctor` verify the primary checkouts' blocks against the kit's,
and `epc pr ready` a PR head's.

`epc clone`, `epc convert`, `epc repo add`, `epc sync` and `epc doctor --fix`
write the hooks to each clone's git config, as `hook.epc-pre-commit` and `hook.epc-pre-push`.
Each starts `epc hook <name>` of the release that the checkout pins.
So a kit passes a hook name that it lacks.
The scan for private terms leaves out what the repo pushed to holds:
the commits under the tracking refs of each remote whose fetch URL or first push URL git pushes to,
and under the hashes it reports for the refs pushed.
`origin` and `upstream` count together.
The private terms bind each clone of the workspace;
the other rules bind a checkout that holds an `epicycle.json`.
So where git finds no `epc` on its `PATH`, every push is refused,
and each commit in a checkout that holds an `epicycle.json`.
Another git older than 2.54, or a client without git, runs none of the hooks:
commit and push with the git that `epc` uses.

A repo's own hooks, `core.hooksPath` and Git LFS's hooks stay the repo's:
git runs them after the kit's.
The user's override `git push --no-verify` skips them all, and with them the Git LFS upload.

The agent guard, `epc guard`,
runs from the workspace's `.claude/settings.json` (Claude Code) and `.codex/hooks.json` (Codex:
approve the hook with `/hooks`, again after a change to `.codex/hooks.json`).
Another agent's pre-command hook calls it with `epc guard --cwd "$PWD" -- "$1" || exit 2`,
`$1` the command about to run;
its session also exports `EPICYCLE_AGENT=1`, as `epc agent env` prints.
To see it at work, ask an agent to run `git stash drop 'stash@{9999}'` in a checkout:
the guard blocks it; unguarded, git reports that no such stash exists.

A session is an agent's where `EPICYCLE_AGENT`, Claude Code's `CLAUDECODE`,
or Codex's `CODEX_SESSION_ID` or `CODEX_THREAD_ID` is set,
whether or not its start hook ran.
There the commands only the user runs refuse,
`epc` takes the user's token from `gh`, not from `GH_TOKEN`,
and without the agents' app its writes wait for the user.

## Repository settings

The kit expects these settings of each repo on GitHub holding `epicycle.json`,
and Issues on of every fork.
`epc doctor` covers those repos: it prints a line with the fix for each setting that differs,
and one naming the settings its token cannot read; the lines leave its result unchanged.

| Setting | Why |
| -- | -- |
| Issues on | every feature has an issue, the home of its plan and its state |
| Squash merging only: merge commits and rebase merging off | each PR is one commit on the default branch |
| Default commit message under Allow squash merging: Pull request title | each commit on the default branch is its PR's title and links the PR, which holds the text |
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
takes the row Issues on alone; a new fork starts with it off.
Its default branch mirrors upstream and takes no merges: upstream holds the settings above.

`epc doctor --fix` makes the settings it can and prints the steps left to you.
It judges each setting again right before its write.
It never lowers or removes the login running it.

## Tests

The checks `epicycle.json` names and `./check --full`:
the `verify` skill (`docs/skills/verify/SKILL.md`).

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

`tests/run-tests` runs the tests as parallel jobs,
each a `unittest` process for up to eight tests of one class.
`--durations <n>` prints the slowest tests, on Python 3.12 and later.
A job ends after ten minutes and names the line it stood on.
Each job gets its own cache folder under a shared temporary root as `XDG_CACHE_HOME`.
The runner sets the tests' environment:
it drops the caller's `GH_*`, `GITHUB_*`, `GIT_*` and `EPICYCLE_*` variables
and those of an agent's session,
and gives `HOME` an empty folder and git the config `tests/fixtures/gitconfig`.
The jobs share the bytecode of `lib/`, the test modules they run and their imports,
compiled once, through `PYTHONPYCACHEPREFIX`;
a test that reads a tree's bytecode unsets the variable.
The environments `tests/test_environments.py` reads resolve the check lock in a temporary folder:
a module-level `ENV` names one of its own,
an environment built on the host stub (`tests/hoststub.py`) takes the stub's.
Tests that commit in a workspace's clones put `tests/bin` first on `PATH`:
its `epc` runs the working tree's `bin/epc`.

`./check --full` runs from a build venv, set up once outside the checkout:

```sh
python3 -m venv <build venv>
<build venv>/bin/pip install build 'setuptools>=77' 'setuptools-scm>=8'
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

Its jobs run in this order; `lib/epicycle/release.py` holds their steps:

1. `check` runs `./check --full` on `main` through the check workflow.
2. `build` tags `main` as the next `vMAJOR.MINOR.PATCH` in its own clone and builds two wheels:
   the release's, `epicycle-<version>-py3-none-any.whl`, in the artifact `dist`,
   and the same kit as `<version>rc<run number>` in the artifact `trial`, which is never published.
   It installs the release's wheel, makes a workspace with it, without an index,
   and commits there against a failing check.
   The run's page then shows both versions and the message of the tag.
3. `tag` waits for your approval, which the environment `release` asks.
   It then makes the tag again, refuses where the tag or its message differs from the build's,
   and pushes it with `RELEASE_KEY`.
4. `publish` sends the wheel in `dist`, and no source archive,
   through PyPI trusted publishing, from the environment `pypi`.

Each wheel holds `releases.json`, every release up to its own with the message of its tag;
the build writes it, and git ignores it.
The commits since the previous tag pick the bump,
each read as the title and description of the PR merged as it, its fenced blocks left out.
A commit that no PR merged gives its own message.
Where the released commit holds `releases/<tag>.md`, its text is the tag message,
the release's notes; an empty file is refused.
Else the tag message holds each `BREAKING CHANGE:` footer,
and the title of a breaking change without a readable one.
A footer opening with `none` is left out.
A release refuses where a PR it needs goes unread.
The bump rules and what it refuses:
`release`, `changes` and `next_version` in `lib/epicycle/release.py`.

### Try the wheel

While the run waits for your approval, install its trial wheel in an environment of its own.
Try it on a throwaway repo without an `epicycle.json`:
its workspace and an adoption there pin the trial, so each command and hook runs it.
In a new shell, with the run's ID from its page:

```sh
mkdir ~/epc-trial && cd ~/epc-trial
export EPICYCLE_CACHE="$PWD/cache"
gh run download <run id> --repo astralarium/epicycle --name trial
python3 -m venv venv
venv/bin/pip install ./epicycle-*.whl
export PATH="$PWD/venv/bin:$PATH"
epc --version                       # epc <version>rc<run number>
epc clone <url> --dir workspace     # the throwaway repo
```

Start the trial's agent sessions from this shell too: only there does `epc` run the trial.
Your installed `epc` stays as it is.

Then approve or reject the run on its page, and delete `~/epc-trial` and the throwaway repo.
GitHub fails a run that waits 30 days, and a waiting run holds back the next one.

### When a job fails

- `check` or `build`: there is no tag. Fix the cause on `main` and start another run.
- `build` or `tag`, where a PR went unread: do what the job's last line says.
- `tag`, where its tag or message differs from the build's: start another run.
- `tag` for another reason, or `publish`: choose "Re-run failed jobs",
  which sends the same wheel, up to 30 days after the run started.
  A re-run of `tag` asks for your approval again.

Once the tag is pushed, "Re-run all jobs" and a new run refuse while `main`'s head carries it.
Once `main` moves, a new run releases the next version, and the failed version stays unpublished.

### After a release

Yank a broken release on PyPI, with a reason, and never delete it:
a pin of a yanked release still installs, and `epc update` passes over it.
An installed `epc` refuses the releases after it, so the wheel's layout
and the form of `releases.json` may change.
It still has to find the workspace and read the `version` of an `epicycle.json`
that a later release wrote.
