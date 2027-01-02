# Development

The installed package holds `LICENSE`, `bin/`, `lib/`, `skills/` and `agents/`.
A consumer reads The consumer interface, Git hooks and agent guard, and Repository settings.
What a user needs: `README.md`.
The rules every agent of a workspace gets: `lib/epicycle/rules.md`; the kit's own: `AGENTS.md`.
Commands and config fields: bare `epc` and `epc -h`.

## Setup

A plain clone runs a test module with `tests/run-tests <module>`.
The workspace is for work with `epc` on the kit itself.

The kit runs on git 2.54 or later and Python 3.11 or later;
with the agents' app configured, also `openssl`, which signs the app's tokens.
`./check` needs `openssl` too, and the lint's tools below.
Git 2.54 is the first that runs hooks named in its config, as the kit installs its own.
Where a system's git is older, get a newer one from Homebrew on macOS
or from the `git-core` PPA on Ubuntu, as `README.md`, Cloud sessions, does.
Python 3.11 is the oldest that still gets security fixes: 3.10's support ended in October 2026.
The oldest Claude Code is 2.1.172, the first that sets `CLAUDE_CODE_CHILD_SESSION`.
Each `epc` command, hooks and the guard included, refuses an older Python
(`PYTHON_FLOOR` in `lib/epicycle/__init__.py`).
`GIT_FLOOR` in `lib/epicycle/config.py` sets the floor:
commands that change a workspace refuse an older git, and `epc doctor` names one.

Once per machine, build the kit's workspace with the release,
then install its primary checkout as editable in the release's place:

```sh
pipx install epicycle                                   # or: uv tool install epicycle
epc clone https://github.com/astralarium/epicycle.git   # or, in a clone: epc convert
cd <workspace>
pipx install --force --editable ./main/epicycle         # or: uv tool install --force --editable ./main/epicycle
epc sync
```

The hooks and commands of every workspace on the machine then run that checkout,
in each worktree of the kit too.
They follow each edit of its code.
The links of a workspace lead to the checkout's skills and agents once `epc sync` has run there.
A new field of `epicycle.json` and its first use in the kit's own repo take two PRs,
the field first.
After a change of `pyproject.toml`, install it again.
While the checkout is missing, no `epc` command runs, and the guard blocks each command of an agent.

To keep the release for the other workspaces, leave it installed,
and install the checkout as editable in a virtual environment outside it:

```sh
python3 -m venv <epc venv>
<epc venv>/bin/pip install --editable ./main/epicycle
PATH="<epc venv>/bin:$PATH" epc sync
```

Put `<epc venv>/bin` first on `PATH` in the kit's workspace only,
in each terminal and for each program that starts an agent's session or commits there.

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
| `skills/`, `agents/` | skills and subagents; the workspace links to each, or to its own file of an agent whose effort it sets |
| `bin/` | `epc` |
| `lib/` | modules behind `bin/`, and beside a module the Markdown file of the rules its command prints; `rules.md`, which `epc sync` writes into a workspace |
| `pyproject.toml` | the PyPI package `epicycle`: the kit, in its folder `epicycle_kit/`, and the `epc` command, which calls `launch` in `lib/epicycle/__init__.py` |

A file that commands read sits under `bin/`, `lib/`, `skills/` or `agents/`,
since the package holds only these folders.

## The consumer interface

A workspace holds a project's repos.
The installed `epc` runs each command and hook there, and one serves every workspace of the machine.
The user decides which repos the workspace holds, and each repo's own setup is in use.
The workspace links each repo's skills and agents.
A session in the workspace loads no other agent settings of a repo, such as its `.mcp.json`:
`epc clone`, `epc repo add` and `epc convert` name those files.
`.epicycle/kit/` is the workspace's own copy of the kit's skills and agents,
and its file `release` names the release.
The harness's links lead there.
The `gh` shim, `.epicycle/shims/gh`, runs the `epc` on `PATH`.
`epc sync` replaces the copy whole where it differs from the kit, and `epc doctor` names it.
`.epicycle/agents/` holds the kit's file of each agent
whose effort the workspace's `epicycle.json` sets, with that effort.
The agent's link in `.claude/agents/` leads there, and `epc sync` replaces that folder whole too.
A plain file in `.claude/agents/` is the user's, and `epc sync` keeps it.
`.epicycle/removed/` holds the folders of removed worktrees until they are deleted;
`epc sync` deletes those that a stopped removal left.
`main/.cloning-*` is the folder of a clone under way;
delete one that a killed `epc` left.
Upgrade `epc` with the tool that installed it:
run `pipx install --force epicycle` or `uv tool install --force epicycle`.
Each command in a workspace then asks for `epc sync` until that has run.
Where the `epc` that runs is an editable install, `.epicycle/kit` is a link to its checkout.
In the kit's workspace, the `bin/epc` of a linked worktree leads it to the primary checkout.
An edit of a skill there shows without `epc sync`.
Where a repo's checkout holds `epicycle.json`, its commands and expected host settings hold,
and `epc` refuses a commit or a PR whose words close an issue.
Without that file, the workspace's entry for the repo holds its check and checkout commands.
With or without it, each repo keeps its own commit rules.
Each clone's git config names the kit's hooks, which its checkouts share.
`pre-commit` runs only in a checkout that holds `epicycle.json`, `pre-push` in every one.
In a session opened in the workspace, Claude Code asks the user
before `epc clone`, `epc convert` and `epc repo add`.
`user` of the workspace's `epicycle.json` is the GitHub login of the person who works there:
`epc` assigns issues to it, and requests its review of a PR that asks no team for one.
It gives no trust, and names another login than the agents' account.
`epc init`, `epc clone` and `epc convert` write it into a workspace they make,
where `gh` has the login of a person.
Whom agents write as: Agents' login, below.
`epc` writes the workspace's `.claude/settings.json` whole;
the user's own settings go in `.claude/settings.local.json`, which `epc` does not write.
`epc sync` leaves a file with an entry that no `epc` wrote as it is,
and `epc sync` and `epc doctor` name each such entry.
An entry that an earlier `epc` wrote is `epc`'s, and `epc sync` replaces it.
In that file, two `claudeMdExcludes` entries keep Claude Code
from loading the `CLAUDE.md` and the `AGENTS.md` of a task worktree:
an agent there works by the primary checkout's instructions.
A `SessionStart` hook of `compact` runs `epc agent compacted`,
and a `PreCompact` hook runs `epc agent compacting`.
`epc doctor` names the settings file that turns the hooks off with `"disableAllHooks": true`,
and each settings file that cannot be read.
Of the workspace's `.claude/settings.local.json`, the workspace's `.claude/settings.json`
and the user's `~/.claude/settings.json`,
the first that can be read and holds the key decides.
A link in place of the workspace's `.claude/settings.json`, or a file there that cannot be read,
fails `epc sync`, which writes the rest.
`epc sync` replaces or removes a link in `.claude/skills/` or `.claude/agents/`
only where it leads to the entry of that name in `.epicycle/kit/`, in `.epicycle/agents/`
or in the same folder of a checkout in `main/`; every other entry there is the user's.
`epc doctor` names each key of the settings where `epc sync` would change something.
The workspace's `AGENTS.md` holds the kit's rules in full.
`epc sync` writes the text between its two `<!-- epicycle:workspace -->` lines anew:
the layout, the rules, then an import of each repo's instructions from its primary checkout:
its `CLAUDE.md` and its `AGENTS.md`, or one of them where a link makes them one file,
and its `AGENTS.md` where it has neither.
An import of the conventions note of each repo without `epicycle.json`,
`<ws>/.notes/conventions/<repo>.md`, which the deliver skill writes, follows them.
The text above and below the two lines is the user's.
A file without them gets them at its top.
`epc sync` refuses a file with one such line or more than two,
and a link in place of the workspace's `AGENTS.md` or `CLAUDE.md`,
unless the `CLAUDE.md` leads to the `AGENTS.md`.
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
It prints what the agent asks the user in lines `ask the user:`, ahead of the step that needs them.
In a session that started before the workspace, its last step hands over to a new session.
It passes on what `epc doctor` finds: the limits that are missing and the recommended settings,
with the command that applies both.
It names the repos without the kit, which the user may ask an agent to adopt.
An adoption is the patch `chore/epicycle`, which adds the repo's `epicycle.json` with its check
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

An adopted repo has an `epicycle.json` (fields: `epc -h`), and nothing else of the kit's.
`epc` writes and checks no other file of a repo.
What a repo may tell the agents in its `AGENTS.md` and its checks:
`skills/deliver/project.md`.

A clean base merge runs no `check.task`.
A pass of `check.feature` counts for each head that holds the same files.
It judges its own repo's files, so it stands after another repo of the feature changes.
Where the repo's own `epicycle.json` names the check,
`epc feature check` runs nothing on a head with the files of a recorded pass.
It records its passes, and where `check.feature` and `check.task` are one command,
so do `epc task finish` and `epc feature merge --continue`.
Where a repo names no `check.feature`, has a workflow file in the commit and has no upstream,
those two record none, and GitHub's checks on a PR's head are its full check:
they pass once each workflow run, check run and commit status has finished,
none has failed and at least one check has succeeded.
A PR is ready while they run, and returns to draft if they fail or none succeeds.
A workspace entry's `check` holds no `commit`.

A repo may state the oldest release that works in it, as `minimum_version` of its `epicycle.json`.
An older `epc` refuses to work there and names the upgrade.
That check comes before every other check of the file, whose fields a newer release may have added.
`epc` never writes the field: whoever uses something that a newer release brought raises it.
An `epc` that is no release, run from a checkout or a commit, meets every minimum.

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

The agents' login is the bot of the agents' app or a machine account.
`agent` of the workspace's `epicycle.json` names it, over the machine's
`$XDG_CONFIG_HOME/epicycle/agent.json`:

- an app, as `{"app": <ID>, "key": <path>}`, which `epc agent setup` makes;
- a machine account, as `{"account": "<login>"}`, the login spelled as GitHub spells it.

Each rule of `epc` holds for both: claims, owner checks, commits, pushes and the watch.

An app's token opens the repos of one owner that the workspace lists, where the app is installed,
and GitHub refuses a write with it to any other repo.
In an agent's session `gh` reads no other private repo with it.

An account's token opens each repo the account can reach.
So, except in `epc api`, which reads any repo as the agents' login,
`epc` gives it to the repos the workspace lists alone,
refuses a write to any other repo, and reads one with the user's token.
Where `gh` holds no login of the user, as in a cloud session,
`epc` reads the `upstream` of a listed repo with the account's token.
The `gh` shim gives a command the account's token, never the user's,
where the command acts on a repo the workspace lists or is known to only read.
It refuses every other command, such as `gh auth token`, `gh gist create`, a GraphQL mutation
and a GraphQL query that `gh` reads from a file.
`epc` takes the token that `gh` holds for the account,
else `GH_TOKEN` where it is that account's.
Without one, `epc` refuses to write, and `epc api` refuses;
its other reads go on only where it has the user's token.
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
| `pre-push` | a remote ref deletion, a non-fast-forward update, a push to the remote's default branch or to a `refs/heads/task/` ref, a push of a branch while the remote's default branch cannot be read, or a term of `<ws>/.epicycle/private-terms` in a new branch or tag name, an annotated tag, or a commit, its author, committer and merged signed tags included, that the repo pushed to lacks, or in a tagged file or folder; in an agent's session also a push to the URL of the repo's `upstream`, to a `send/` branch or a `refs/epicycle/sent/` ref, or of a tag, which the user pushes, and any push while the remote `upstream` cannot be read |

`epc doctor` names the problems of each primary checkout's `epicycle.json`,
and `epc pr ready` refuses a PR for those of its head.
Both hooks refuse in a checkout whose `minimum_version` is newer than the `epc` that runs them.

`epc clone`, `epc convert`, `epc repo add`, `epc sync` and `epc doctor --fix`
write the hooks to each clone's git config, as `hook.epc-pre-commit` and `hook.epc-pre-push`.
Each starts `epc hook <name>`.
So a kit passes a hook name that it lacks.
The scan for private terms leaves out what the repo pushed to holds:
the commits under the tracking refs of each remote whose fetch URL or first push URL git pushes to,
and under the hashes it reports for the refs pushed.
`origin` and `upstream` count together.
In an agent's session every rule of `pre-push` binds each clone of the workspace.
For a person the private terms do, and the other rules bind a checkout that holds an `epicycle.json`.
So where git finds no `epc` on its `PATH`, every push is refused,
and each commit in a checkout that holds an `epicycle.json`.
Another git older than 2.54, or a client without git, runs none of the hooks:
commit and push with the git that `epc` uses.

`epc` links the issues, PRs and commits of a private repo as those of any other,
in the text of a public repo too.
Leaving the links out would hide work, and the repo's name could still get in elsewhere.
To keep a name out of the repos, list it in `private-terms`.

A repo's own hooks, `core.hooksPath` and Git LFS's hooks stay the repo's:
git runs them after the kit's.
The user's override `git push --no-verify` skips them all, and with them the Git LFS upload.

The agent guard, `epc guard`,
runs from the workspace's `.claude/settings.json`,
and in a cloud session from `~/.claude/settings.json`, which `epc agent settings` prints.
A guard that fails blocks the command.
With Claude Code 2.1.295 or later, so does one that runs longer than 60 seconds.
To see it at work, ask an agent to run `git stash drop 'stash@{9999}'` in a checkout:
the guard blocks it; unguarded, git reports that no such stash exists.

A session is an agent's where `EPICYCLE_AGENT` or Claude Code's `CLAUDE_CODE_CHILD_SESSION` is set,
whether or not its start hook ran.
There the commands only the user runs refuse,
`epc` takes the user's token from `gh`, not from `GH_TOKEN`,
and without the agents' login its writes wait for the user.
A process of a stdio MCP server, or of a tmux session that Claude Code starts,
counts as the user's unless `EPICYCLE_AGENT` is set there:
Claude Code's docs list neither as having `CLAUDE_CODE_CHILD_SESSION`.

## Repository settings

PRs merge by any method: squash, rebase or merge commit;
GitHub refuses a rebase where its result would differ from a merge,
such as for a branch that resolved a conflict with its base.
A branch ends with its merge, and new work takes a new branch:
a branch that merges again and again, such as `develop`, is not supported.

Four limits keep the agents' login from merging its own PRs.
`epc doctor` reads them in each repo that has `epicycle.json` or that the agents' login can write to,
and that is not a fork:

| Limit | Why |
| -- | -- |
| A ruleset on the default branch, the kit's own being `agent limits`, asks one approval or more of a PR's last push, dismissed by a new push; only admins bypass it | the user approves and merges the agents' PRs, and merges their own through the bypass |
| The agents' machine account has the role Write, Triage, Read or none, and no custom role; the installation of the agents' app does not have write for `administration`, `organization_administration` or `members` | an admin bypasses the ruleset |
| GitHub Actions cannot approve PRs: Allow GitHub Actions to create and approve pull requests is off | a workflow on a branch that the agents pushed would approve as another account |
| Where agents can write: in an organization, a ruleset that only admins bypass asks one approval or more of a team for the pattern `*`, and the machine account is not in the team; in a repo owned by a person, only one login of agents can write | the approval of one login of agents cannot merge the work of another |

The limits bind the agents' login:
GitHub cannot tell an agent that works as the user from the user, and there only the guard helps.
The login is that of the workspace:
the agents' app, where installed on the repo, or the machine account.
The machine account that `epc doctor --account <login>` names counts beside it:
name another workspace's account there to check both.
A repo has the name and the owner of GitHub's answer, whatever its origin says.

`epc doctor` fails where a limit is missing or cannot be read, or where it cannot read the repo.
Its line has the command `epc doctor --fix` where that can set the limit,
else the page on GitHub, and asks for an admin where the user is not one.
In an agent session it asks for the user to run that command.
For the permissions of the agents' app it asks for the app's owner.
It prints one line and does not fail where:

- agents have no login of their own and `--account` names none;
- the repo's plan has no rulesets;
- the user is not an admin of the repo, and only an admin can read the limit;
- a cloud session refuses the read, as for an organization's teams.

`epc` reads the limits with the user's token.
GitHub shows a ruleset's bypass list only to those who can edit the ruleset;
without the list, `epc` reads with the agents' token whether the agents can bypass the ruleset.
That answer covers only the workspace's login:
with another account in `--account`, an admin has to run `epc doctor`.

Other lines on GitHub, none of which fails:

- Issues are off in a repo with `epicycle.json`, or in any fork:
  every feature has an issue, the home of its plan and its state.
  A new fork starts with Issues off. The line has the `gh repo edit` command that turns them on.
- The app's permissions, or those of an installation, differ from the ones `epc agent setup` asks for.
- Workflows on a branch besides the default one can read Actions secrets:
  the agents push branches, whose workflows run.
  The note has the number of the secrets: those of the repo,
  those of its organization shared with it,
  and those of each environment that does not deploy from the default branch alone.
- GitHub's checks are the full check, and the default branch requires none:
  GitHub then lets a PR merge while its checks run or after they fail.
  Require your CI checks, except those that a path filter can skip.
  The line names the page only where no check qualifies, as below, or you do not administer the repo.
  Where one does, the line is a recommendation.
- The account that `--account` names can write to none of the repos.

`epc doctor --fix` sets the first, the third and the fourth limit, at a terminal.
It lists its changes, asks once, reads GitHub again and makes those that are still due.
With `--recommended`, the list also has the recommended settings, below,
and marks each change required or recommended.
The changes on the limits:

- It creates the ruleset `agent limits`, or corrects the active one:
  the approval on the default branch, no force push, no deletion, and a bypass only for admins.
  A new ruleset lets admins bypass it only through a PR.
  A correction takes everyone but admins off the bypass list, and keeps how admins bypass it.
  It keeps the ruleset's other rules, targets and teams, and a higher number of approvals.
- In an organization it first asks which team approves,
  unless `agent limits` already asks one for every file.
  A new team has you as its one member.
  The team gets the role Write where it has less.
- It stops GitHub Actions from approving PRs.

It leaves alone every other ruleset, an `agent limits` that is not in force
or excludes the default branch,
the roles of the agents' account and the permissions of the agents' app.

`epc doctor` does not check this advice.
The agents' account needs no right to create repos.
For many repos, use an organization's rulesets.

`epc doctor` says how many recommendations there are:
each setting below that a repo lacks, each default branch that can require checks,
and each `check.feature` to delete.
`epc doctor --recommended` reads each repo that has `epicycle.json` and is not a fork,
and prints the `gh repo edit` command for the settings it lacks:

- `--delete-branch-on-merge`: GitHub deletes each merged branch.
- `--enable-auto-merge`: you can set a PR to merge itself once it is approved and its checks pass.
- `--enable-squash-merge --enable-merge-commit=false --enable-rebase-merge=false`:
  PRs merge by squash only.
  A feature's branch has a commit for each task and each merge of its base,
  and a squash makes them one commit on the default branch.

A private repo whose plan has no rulesets is not offered auto-merge,
which GitHub gives to private repos from the same plans on.
GitHub shows these settings only to those who can write to the repo.
`epc doctor --fix --recommended` sets them in each repo that the user administers,
also in one whose `epicycle.json` is on the default branch on GitHub
and not in the primary checkout.
Whether GitHub's checks are the full check goes by the file on GitHub, where there is one.
A change that GitHub's answer does not show is not reported as made.

Where GitHub's checks are the full check and the default branch requires none,
`--recommended` also gives the checks to require, in a repo that you administer.
A check qualifies if GitHub Actions ran it and it passed on each of the last five merged PRs,
or on as many as there are.
A merged PR on which GitHub Actions ran nothing counts too, so then no check qualifies:
such as a PR from before the repo had CI, or one that a path filter skipped.
A check of another app and a commit status do not qualify.
There is no recommendation where the branch has a merge queue
or the repo has a ruleset named `required checks`, also one that is turned off.
`epc doctor --fix --recommended` creates that ruleset on the default branch.
It requires the checks from GitHub Actions, a PR need not be up to date with its base,
and nobody can bypass it, admins included.
A direct push of a commit without these checks is refused too, an admin's included.
Who renames or removes a required job edits the ruleset as well,
else no PR merges: GitHub waits for the old name on every PR.
Require a check that a path filter can skip only once its workflow always runs.
`--recommended` also says to delete a `check.feature`, unless the project needs both,
where GitHub's checks would be the full check without it
and ran on the last PR merged into the default branch.

## Tests

The full check of a pull request is GitHub's checks, `check.yml` and `title.yml`.

CI runs on each pull request and each push to `main` (`.github/workflows/check.yml`):
a lint job runs `tests/lint` and the lint's tests with the pinned tools,
and `./check --full` runs on Python 3.11 and the latest 3.x.
Those jobs set `KIT_LINT=skip`, since the lint job runs the lint.
The 3.11 job holds what ruff and ty pass,
such as a library call newer than 3.11.
A job of `.github/workflows/title.yml` checks each PR's title with `.github/commit_message.py`.

`tests/lint [<path>...]` runs the lint alone, on the tracked files or the paths given;
ty reads every Python source either way.
Beside the tools, it checks the imports of `tests/`, the module docstrings of `lib/`,
and the model names and front matter of the kit's texts, as `tests/lint` states.
`tests/lint --fix` first writes what `ruff check --fix`, `ruff format` and mdformat fix.
`KIT_LINT=skip` skips the lint and the tests that run its tools.

`tests/run-tests` runs the tests as parallel jobs,
each a `unittest` process for up to eight tests of one class.
`--durations <n>` prints the slowest tests, on Python 3.12 and later.
A job ends after ten minutes and names the line it stood on.
Each job gets its own cache folder under a shared temporary root as `XDG_CACHE_HOME`.
The runner sets the tests' environment:
it drops the caller's `GH_*`, `GITHUB_*`, `GIT_*` and `EPICYCLE_*` variables,
those of an agent's session and `PYTHONDONTWRITEBYTECODE`,
and gives `HOME` an empty folder and git the config `tests/fixtures/gitconfig`.
The jobs share the bytecode of `lib/`, the test modules they run and their imports,
compiled once, through `PYTHONPYCACHEPREFIX`;
a test that reads a tree's bytecode unsets the variable.
A test's processes get `kit.ENV` of `tests/kit.py`, which adds to the runner's environment
an address where no host listens, empty config folders and `tests/bin` first on `PATH`:
its `epc` runs the working tree's `bin/epc`.
`tests/kit.py` loads only under the runner.
A test module imports no other.
What two of them use goes in `tests/kit.py`;
a case class, and what builds one, in `tests/cases.py`.
A change to either runs the whole suite at a finish.

`./check --full` runs from a build venv, set up once outside the checkout:

```sh
python3 -m venv <build venv>
<build venv>/bin/pip install --only-binary :all: --require-hashes -r .github/build-requirements.txt
```

To make that file again after a change to `.github/build-requirements.in`,
go to `.github/` and run the command that its header names.

The package tests alone, from that venv:

```sh
PATH="<build venv>/bin:$PATH" KIT_PACKAGE_TESTS=1 tests/run-tests test_bootstrap
```

Run them after a change to `pyproject.toml`, `.github/release.py`
or one of `environment.py`, `launcher.py`, `layout.py` and `lock.py` in `lib/epicycle/`.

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

Before each release, check the previews and undocumented behaviour the kit uses,
in `lib/epicycle/provider.py`:
a preview that reached general availability leaves this list; a changed one is fixed first.

- Issue statuses: the update-issue endpoint's `status` field, which `Session.advance`
  and `Session.set_status` write, with the values of `STATUSES`.
- The route of a cloud session's proxy that marks a PR ready or a draft:
  `GitHub.proxy_draft_url`.
- The proxy's texts: its refusals `GitHub.NO_GRAPHQL` and `GitHub.NO_ACCESS`,
  and the footer of `GitHub.FOOTERS` that it adds to each text it writes.

Check also the rules of `lib/epicycle/rules.md` that work around a habit of current models:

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
4. `publish` sends only the wheel in `dist`, through PyPI trusted publishing,
   from the environment `pypi`.
5. `notes` makes the GitHub release, with GitHub's generated notes since the release below it.

An installed `epc` reads its release from the package's metadata.
Merge this repo's PRs by squash, with the PR's title:
the titles of the commits since the last tag give the version,
a `!` raises the major, or the minor below 1.0, a `feat` the minor, and anything else the patch.

From v0.2.0 on, a release still reads a field of `epicycle.json` that it drops or renames,
until the next minor release:
all repos meet a new release at once, and an unknown field stops every commit.

From v0.2.0 on, a change of a review record, a task line,
an Owner, Base or Waits line, or `refs/epicycle/sent/` takes a `!`,
and its edit is a higher `minimum_version`.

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
An installed `epc` still has to find the workspace
and read the `minimum_version` of an `epicycle.json` that a later release wrote.
