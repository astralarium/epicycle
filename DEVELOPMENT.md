# Development

The installed package holds `LICENSE`, `bin/`, `lib/`, `skills/`, `agents/` and `blocks/`.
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
Python 3.11 is the oldest that still gets security fixes: 3.10's support ended in October 2026.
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

There every command runs the working tree of the primary checkout, `main/epicycle`,
and each checkout of the kit runs its own working tree's hooks
(`kit_tree` in `lib/epicycle/launcher.py`).
The installed `epc` still picks the tree and serves `epc lock` and `epc --version`.
Where the primary checkout is missing, the installed `epc` runs, so `epc sync` clones it.
To run unreleased code as the installed `epc`, install the primary checkout as editable.
At the workspace's root, with pipx:

```sh
pipx install --force --editable ./main/epicycle
```

or with uv:

```sh
uv tool install --force --editable ./main/epicycle
```

It follows each edit of the code;
after a change of `pyproject.toml`, run the command again.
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
| `skills/`, `agents/` | skills and subagents; the workspace links them all |
| `blocks/` | shared prose a project keeps between `<!-- epicycle:<name> -->` markers: `core`, `verify`, `workspace` |
| `bin/` | `epc` |
| `lib/` | modules behind `bin/`, and beside a module the Markdown file of the rules its command prints |
| `pyproject.toml` | the PyPI package `epicycle`: the kit, in its folder `epicycle_kit/`, and the `epc` command, which calls `launch` in `lib/epicycle/__init__.py` |

A file that commands read sits under `bin/`, `lib/`, `skills/`, `agents/` or `blocks/`,
since the package holds only these folders.

## The consumer interface

A workspace holds a project's repos.
The installed `epc` runs each command and hook there, and one serves every workspace of the machine.
The user decides which repos the workspace holds, and each repo's own setup is in use.
The workspace links each repo's skills and agents.
`.epicycle/kit/` is the workspace's own copy of the kit's skills, agents, `core` block and `lib/`,
and its file `release` names the release.
The harness's links, the import of `core` and the `gh` shim lead there.
`epc sync` replaces the copy whole where it differs from the kit, and `epc doctor` names it.
Upgrade `epc` with the tool that installed it:
run `pipx install --force epicycle` or `uv tool install --force epicycle`.
Each command in a workspace then asks for `epc sync` until that has run.
A workspace that runs the kit's checkout has no copy: they lead to the primary checkout.
Where a repo's checkout holds `epicycle.json`, its commands, marked blocks,
commit rules and expected host settings hold.
Without that file, the workspace's entry for the repo holds its check and checkout commands,
and the repo keeps its own conventions.
Each clone's git config names the kit's hooks, which its checkouts share.
`pre-commit` runs only in a checkout that holds `epicycle.json`, `pre-push` in every one.
In a session opened in the workspace, Claude Code asks the user before `epc repo add`.
`user` of the workspace's `epicycle.json` is the GitHub login of the person who works there:
`epc` assigns issues to it and requests its review.
It gives no trust, and names another login than the agents' account.
Whom agents write as: Agents' login, below.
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
With the agents' login, `.epicycle/orchestrator` holds the workspace's ID, 8 hex digits,
which the first claim of a feature makes (`lib/epicycle/orchestrator.py`).
Owner lines name the workspace's orchestrator with it, as `<login>/<id>`.
In a cloud session the ID comes from the session's own ID, and no file holds it.
A copy of a workspace that holds the file is the same orchestrator:
delete the file in a copy that runs beside its original.
A feature sent upstream leaves in the fork the branches `<branch>` and `send/<branch>`,
and for each send the ref `refs/epicycle/sent/<commit>`, which points at the feature's commit sent.
Once the feature ended, the user deletes the two branches on GitHub's page of the fork's branches.
The refs hold no work of their own and can stay.
`epc setup` names each step from a folder to a set-up workspace, and changes nothing.
It names the repos without the kit, which the user may ask an agent to adopt.
An adoption is the patch `chore/epicycle`, holding `epc install`'s files and the repo's check
(`skills/deliver/adopt.md`).

Each user and machine holds one cache folder, `EPICYCLE_CACHE`, else `$XDG_CACHE_HOME/epicycle`,
else `~/.cache/epicycle` (`cache_folder` in `lib/epicycle/layout.py`):
the locks in `lock/` and the agents' tokens in `agent/`.
`lock/check` and `lock/holder` are the check turn's.
An empty file in `lock/workspace/`, `lock/repo/` or `lock/item/`,
named by the SHA-256 of the lowered name,
is the lock of the commands that write that workspace, repo, issue or PR
(`alone` in `lib/epicycle/lock.py`).
These files stay: a deleted one would let two commands in.

An adopted repo holds the items below.
`epc install` writes a missing `core` block and `CLAUDE.md`,
and, in a task worktree, a missing config:

| Item | Where |
| -- | -- |
| Workflow | `AGENTS.md`, the `core` block; a `CLAUDE.md` imports it with a line `@AGENTS.md` |
| Commit scopes and their meanings, what `!` marks, attribution, pre-authorized actions | `AGENTS.md`, after the `core` block |
| Spec, increments, epic preconditions, accepted designs, architecture doc, design skill, UI skill, security-sensitive code, if any | `AGENTS.md`, the project's own sections naming them; the deliver and plan skills and the agents follow those sections |
| Kit config | `epicycle.json` (fields: `epc -h`) |
| The check per change kind, the base check and user checks, if any | a verify skill, `.claude/skills/verify/SKILL.md`, opening with the `verify` block. Without one, the check is `check.feature` of the repo's `epicycle.json`, or, in a repo without its own `epicycle.json`, of the workspace's entry for the repo |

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

A repo may state the oldest release that works in it, as `minimum_version` of its `epicycle.json`.
An older `epc` refuses to work there and names the upgrade.
That check comes before every other check of the file, whose fields a newer release may have added.
`epc install`, on a branch, fills the repo's blocks from the running release
and sets `minimum_version` to it where a block changes or the file has none.
An `epc` that is no release, run from a checkout or a commit, meets every minimum,
and its `epc install` refuses: no minimum fits the text of its blocks.

A caller of `epc lock` can rely on this:

- `epc lock -- <command> [<arguments>]` runs the command (an argument list, no shell)
  in the machine's check turn, from the current directory with the caller's environment and streams.
- It exits with the command's status:
  128 + n for a command ended by signal n, 127 for one it cannot find, 126 for one it cannot run.
  A refusal is one line on stderr with exit status 75, the command unrun.
- A request made inside a turn runs its command at once; every other request waits.

One machine can run two releases of `epc`, which share the turn.
Each release keeps to this:

- A turn holds a whole-file exclusive `flock` on the lock file `lock/check` of the cache folder
  (`EPICYCLE_CACHE`, else `$XDG_CACHE_HOME/epicycle`, else `~/.cache/epicycle`,
  read as an absolute real path), taken before any lock of its own.
- While `epc` holds a turn, `lock/holder` has a line that ends in `pid <pid>`.
- The command gets the descriptor of `lock/check` and the marker `EPICYCLE_TURN`,
  `<pid>:<absolute real path of lock/check>`.
- A request is inside a turn where `lock/holder` holds the pid of its marker or of an ancestor,
  or where it holds the turn's `lock/check` descriptor.
- No release removes or replaces `lock/check` or `lock/holder`.

A release may change the rest:

- Options precede `--`; the only option is `-h`.
  An unknown option refuses in one line naming the upgrade.
- A waiting request says so on stderr and waits without limit.
- A line of `lock/holder` reads
  `<branch> in <workspace>, since <YYYY-MM-DD HH:MM:SS>, pid <pid>`.
- When the command exits, `epc` removes its line and releases the turn,
  so a process left running holds none.
  If `epc` is killed,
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
  files a later release adds to `lock/` and locks taken after `lock/check`.

### Agents' login

The agents' login is the bot of the agents' app or a machine account, never both.
`agent` of the workspace's `epicycle.json` names it, over the machine's
`$XDG_CONFIG_HOME/epicycle/agent.json`:

- an app, as `{"app": <ID>, "key": <path>}`, which `epc agent setup` makes;
- a machine account, as `{"account": "<login>"}`, the login spelled as GitHub spells it.

Each rule of `epc` holds for both: claims, owner checks, commits, pushes and the watch.

An app's token opens the repos of one owner that the workspace lists, where the app is installed,
and GitHub refuses a write with it to any other repo.
In an agent's session `gh` reads no other private repo with it.

An account's token opens each repo the account can reach.
So `epc` gives it to the repos the workspace lists alone,
refuses a write to any other repo, and reads one with the user's token.
The `gh` shim gives a command the account's token, never the user's,
where the command acts on a repo the workspace lists or is known to only read.
It refuses every other command, such as `gh gist create`, a GraphQL mutation
and a GraphQL query that `gh` reads from a file.
`epc` takes the token that `gh` holds for the account,
else `GH_TOKEN` where it is that account's.
Without one, `epc` reads with the user's token and refuses to write.
To give `gh`, 2.40 or later, the account's login beside yours:

1. Run `gh auth login`, and log in as the account in the browser.
   Where agents change workflow files, run `gh auth login -s workflow`.
2. Run `gh auth switch --user <your login>`: `gh` in your own terminal acts as you again.
3. Give the account the role Write on each repo the workspace lists,
   and no access to any other private repo: its token opens each repo the account can reach.

## Git hooks and agent guard

| Hook | Refuses |
| -- | -- |
| `pre-commit` | a commit while `check.commit` (`epicycle.json`) fails, taking no check turn; a repo without a `check.commit` passes silently |
| `pre-push` | a remote ref deletion, a non-fast-forward update, a push to the remote's default branch or to a `refs/heads/task/` ref, or a term of `<ws>/.epicycle/private-terms` in a new branch or tag name, an annotated tag, or a commit, its author, committer and merged signed tags included, that the repo pushed to lacks |

In the kit, every form of `./check` verifies the marked blocks against `blocks/`.
In a consumer, `epc sync` and `epc doctor` verify the primary checkouts' blocks against the kit's,
and `epc pr ready` a PR head's.
Both hooks refuse in a checkout whose `minimum_version` is newer than the `epc` that runs them.

`epc clone`, `epc convert`, `epc repo add`, `epc sync` and `epc doctor --fix`
write the hooks to each clone's git config, as `hook.epc-pre-commit` and `hook.epc-pre-push`.
Each starts `epc hook <name>`.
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
runs from the workspace's `.claude/settings.json`.
Another agent's pre-command hook calls it with `epc guard --cwd "$PWD" -- "$1" || exit 2`,
`$1` the command about to run;
its session also exports `EPICYCLE_AGENT=1`, as `epc agent env` prints.
To see it at work, ask an agent to run `git stash drop 'stash@{9999}'` in a checkout:
the guard blocks it; unguarded, git reports that no such stash exists.

A session is an agent's where `EPICYCLE_AGENT` or Claude Code's `CLAUDECODE` is set,
whether or not its start hook ran.
There the commands only the user runs refuse,
`epc` takes the user's token from `gh`, not from `GH_TOKEN`,
and without the agents' login its writes wait for the user.

## Repository settings

The kit expects these settings of each repo on GitHub holding `epicycle.json`,
and Issues on of every fork.
`epc doctor` covers those repos: it prints a line with the fix for each setting that differs,
and one naming the settings its token cannot read; the lines leave its result unchanged.
PRs merge by any method: squash, rebase or merge commit;
GitHub refuses a rebase where its result would differ from a merge,
such as for a branch that resolved a conflict with its base.
A branch ends with its merge, and new work takes a new branch:
a branch that merges again and again, such as `develop`, is not supported.

| Setting | Why |
| -- | -- |
| Issues on | every feature has an issue, the home of its plan and its state |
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
Reading the head branch deletion, the branch protection, a ruleset's bypass list,
the Actions secrets and the Actions approvals takes a token with admin access,
and reading an organization's settings takes an owner's token with the scope `admin:org`.

Doctor names each repo-level Actions secret
and each secret of an environment deploying from any branch,
from protected branches, from a branch besides the default, or from a tag.
The fix moves the secret to an environment deploying only from the default branch.

The agent account is the agents' login of the workspace:
the agents' app, where installed on the repo, or the machine account.
The machine account that `epc doctor --account <login>` names counts beside it.
On a repo holding `epicycle.json` that is no fork, the kit also expects:

| Setting | Why |
| -- | -- |
| A machine account that can write to the repo has the role Write itself, no custom role, and owns no organization | an admin bypasses `agent limits` |
| On an organization's repo an agent account can write to, a ruleset only admins bypass asks one approval or more of a team for the pattern `*` | the approval of one agent account cannot merge the work of others |
| That team has Write or more on the repo, holds a person and no agent account | only such a team's approval counts |
| Where the machine account is a member, the organization's base permission is Write or less, and members create no public, private or internal repos | the account is admin of the repos it creates |
| The app asks for the permissions `epc agent setup` asks for, and each installation grants them | the agents' commands need these and no others |

A repo owned by a person takes one agents' identity over all workspaces.
`epc doctor` knows only its own workspace's:
`epc doctor --account <login>` checks another workspace's machine account beside it,
and names each such repo that both can write to.

Doctor finds the team by the ID in the ruleset, so it has any name.
An account without write access to a repo gives no line there;
the one `--account` names gives one line where it can write to none of the repos.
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

- Issue statuses: the update-issue endpoint's `status` field, which `Session.advance`
  and `Session.set_status` of `lib/epicycle/provider.py` write.

Check also the `core` block's rules that work around a habit of current models:

- Waiting on background work, in Checks:
  retires once the models the kit supports wait on their completion notices unprompted.

Run the `release` workflow (`.github/workflows/release.yml`) on `main`, from Actions or:

```sh
gh workflow run release            # add -f major=true for the next major (v1.0.0 from 0.x)
```

Its jobs run in this order; `.github/release.py` holds the steps of `build`:

1. `check` runs `./check --full` on `main` through the check workflow.
2. `build` picks the next `vMAJOR.MINOR.PATCH` and builds two wheels of `main`:
   the release's, `epicycle-<version>-py3-none-any.whl`, in the artifact `dist`,
   and the same kit as `<version>rc<run number>` in the artifact `trial`, which is never published.
   It installs the release's wheel, checks what `epc --version` prints,
   makes a workspace with it, and commits there against a failing check.
   The run's page then shows both versions, how to try the wheel
   and a link to the changes since the last release.
3. `tag` waits for your approval, which the environment `release` asks.
   It then pushes the tag with `RELEASE_KEY`, and runs none of the repo's code.
   It refuses where another run released since the build,
   and a tag that stands on another commit.
4. `publish` sends the wheel in `dist`, and no source archive,
   through PyPI trusted publishing, from the environment `pypi`.
5. `notes` makes the GitHub release, with GitHub's generated notes since the release below it.

An installed `epc` reads its release from the package's metadata.
Merge this repo's PRs by squash, with the PR's title:
the titles of the commits since the last tag give the version,
a `!` raises the major, or the minor below 1.0, a `feat` the minor, and anything else the patch.

From v0.2.0 on, a release still reads a field of `epicycle.json` that it drops or renames,
until the next minor release:
all repos meet a new release at once, and an unknown field stops every commit.

### Try the wheel

While the run waits for your approval, install its trial wheel in an environment of its own.
Try it on a throwaway repo without an `epicycle.json`.
In a new shell, with the run's ID from its page:

```sh
mkdir ~/epc-trial && cd ~/epc-trial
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
- `tag`, where the tag stands on another commit or another run released since the build:
  start another run.
- `tag` for another reason, `publish` or `notes`: choose "Re-run failed jobs",
  which sends the same wheel, up to 30 days after the run started.
  A re-run of `tag` asks for your approval again.

Once the tag is pushed, "Re-run all jobs" and a new run refuse while `main`'s head carries it.
Once `main` moves, a new run releases the next version, and the failed version stays unpublished.

### After a release

Yank a broken release on PyPI, with a reason, and never delete it:
`pipx install --force epicycle==<version>` still installs a yanked release.
To go back to the newest release, run `pipx install --force epicycle`
or `uv tool install --force epicycle`:
after an install of an exact version, `pipx upgrade` and `uv tool upgrade` change nothing.
The wheel's layout may change.
An installed `epc` still has to find the workspace and read the `version`
and the `minimum_version` of an `epicycle.json` that a later release wrote.
