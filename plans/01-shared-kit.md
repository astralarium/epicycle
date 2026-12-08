# 01 Shared kit

epicycle: one stack-neutral agent workflow kit, consumed by several projects. Tagline:
"Agentic development with the human outside the loop".

This is the design of the kit's part of epic 01: aim and scope, the delivery model,
workspaces, config, guard and hooks, releases, the features and their task specs, the
milestones and the binding decisions. Milestone "01 Shared kit" on `astralarium/epicycle`
tracks the statuses, the user's checks and the open questions. Each consumer's part lives in
its own repo.

## Scope

Aim:

- Every project runs one well-vetted workflow. Process belongs to the kit.
- A project keeps its domain knowledge: specs, architecture docs, its own app and UI skills.
- Configuration is declared explicitly, under names the kit fixes, and holds only facts the
  kit cannot know.
- The human stays outside the loop: agents plan, implement, check, review and open PRs; the
  user reads the PR list, does the items marked for them and merges.

The kit is `astralarium/epicycle`: public; merge commits only; `main` protected, admins
included; head branches deleted on merge. Its primary checkout is `<ws>/main/epicycle` in the kit's
workspace, `user.email` the user's GitHub noreply address.

Delivers:

- The kit: `deliver`, `implementer`, `reviewer`, the conventions block, the verify
  contract, the UI-driver contract, the git hooks, the commit-message checker, the agent git
  guard, workspaces, the worktree commands, their tests, `epc doctor`, install scaffolding and
  a README of essentials.
- `epc`, the launcher each developer installs (`pipx install epicycle`): setting up a
  development environment for a repo that uses the kit is installing `epc` and running
  `epc clone` or `epc convert`.
- The delivery model: an epic as a stack of feature PRs, each feature a branch and a
  worktree the user watches, each task one squashed commit on its feature; PRs as the status
  board.
- Workspaces: a folder holding one repo or several, each branch in its own folder, and the
  agent harness at its root.
- Distribution without a kit copy in any repo: each repo pins a version, the workspace holds
  each pinned release once, and an update procedure moves a pin.
- Consumers on the commit policy: branches, a commit and push per checked task, PRs merged by
  the user with merge commits, conventional commits, the hooks running the repo's
  `check.commit`, the guard, a workspace, a `verify` skill where the ladder goes beyond the
  check, and each repo's first PR. Each consumer's design, milestone and feature issue live in
  its own repo.
- Branch protection on `main`, admins included, in each consumer whose host plan offers it.

Leaves out:

- A Claude Code plugin.
- Project skills, and the stack and project sections of each `AGENTS.md`.
- Hosted CI gates.
- Guarding against deliberate workarounds.
- Personal skills in `~/.agents/skills`.
- A repo with no `check` in either config serves as a peer alone.
- Package managers: installs and links between repos belong to a repo's `setup` or a project
  skill.
- Ad hoc workspaces for repos that keep their own conventions: a later epic, an issue on the
  milestone.
- Tested guard adapters for agents other than Claude Code and Codex; an agent without a
  pre-command hook has the git hooks alone.

### The kit at `v0.1.0`

The kit on `main` of `astralarium/epicycle`, released as `v0.1.0`: PRs epicycle#1–#8.

| Part | Today |
|---|---|
| Command | `bin/epicycle`: `install`, `update`, `check`, each taking `--from <kit checkout>`. `install` copies the kit into `.epicycle/`, links the skills and agents the config names, fills the marked blocks, adds the conventions block to `AGENTS.md` and pins. `update` moves to the newest release and prints the release notes since the pin. `check` names each missing or stale piece: copy, links, blocks, `CLAUDE.md` import, config, `core.hooksPath`, agent settings, Workflow keys, verify skill |
| Package | PyPI `epicycle`: a standard-library bootstrap (`packaging/epicycle_bootstrap.py`) running the pinned copy's `bin/epicycle` inside a checkout holding `.epicycle/`, else the newest release's; it routes `clone` and `convert` to the newest release everywhere, where no kit implements them yet; `--kit <version>`. 0.1.0 on PyPI installs `epicycle` and `ecy`; `main` installs `epicycle` and `epc` |
| Config | `epicycle.json`: `version`, `commit`, `skills`, `agents`, `gate` (`command`, `directory`, `skip`), `scopes` (`list`, `command`), `lfs`, `protected` (`lib/epicycle/config.py`) |
| Hooks | `pre-commit` runs the gate unless the commit touches only skip paths; `commit-msg` holds conventional commits with the listed scopes; `pre-push` refuses a remote ref deletion, a non-fast-forward update and an update of a `protected` branch; the Git LFS pass-through hooks; `post-checkout` hands off to a new worktree's own copy |
| Guard | `epc guard`, a rule table in `lib/epicycle/guard.py`, serving Claude Code and Codex `PreToolUse` hooks and `--cwd <dir> -- <command>`. Every checkout: `commit -n`/`--no-verify`, `push --no-verify`, every `git stash` but `list` and `show`, `gh pr merge`. The main checkout: `reset --hard`, `checkout -f`, `switch -f`/`--discard-changes`, `clean -f` without `-n`. A literal `cd` or `git -C` sets the target, else the payload's `cwd`; an unresolved target takes the every-checkout rules; unparseable text passes; a guard crash blocks |
| Blocks | `conventions` (Writing, Git, Delegation), `verify`, `ui-workflow`, `ui-driver`, kept between `<!-- epicycle:<name> -->` markers and compared word for word |
| Skills and agents | `skills/deliver/` (232 lines: changes and epics, an epic branch receiving task branches by `--no-ff` merge, sixteen Workflow keys); `agents/implementer.md`, `agents/reviewer.md`, both `model: opus`; the kit's own verify skill in `docs/skills/verify/` |
| Tests | `./check`: `bin/epicycle check` on the kit, `tests/test_*.py`, `tests/test-distribution` against fixture consumers; the package tests need a build venv (`DEVELOPMENT.md`) |
| Releases | `scripts/release` tags `origin/main` as the next `vMAJOR.MINOR.PATCH` from the conventional commits, the tag message holding the `BREAKING CHANGE:` footers; `--major` cuts `v1.0.0`. The tag runs `.github/workflows/release.yml`: PyPI trusted publishing from the environment `pypi`. Dependabot keeps the workflow's pinned actions current |
| The kit on itself | `.epicycle` links to `.`; `AGENTS.md` carries the conventions block and a `## Workflow` section; no attribution lines; no guard smoke test |

No consumer has adopted the kit: every `!` change below costs the kit's own files alone.

## Working now

Until the workspace commands land (features 4 and 5), the orchestrator works by hand in the
layout's places.

- An agent loads deliver and the kit's `AGENTS.md` from `main`. This section replaces
  deliver's epic branch `epic/<nn>-<slug>` (§1) and its `--no-ff` task merges (§3 step 6).
  The rest of deliver applies: briefs, checks, review rounds, rulings, stop rules.
- Kit PRs follow the status board (Delivery model) from the first PR; the label
  `action-needed` exists on `astralarium/epicycle`.
- Sessions open in the kit's workspace folder, `<ws>`. Until `epc convert` writes its
  files (feature 4), they are made by hand: `.epicycle` links to `main`; `.claude/`,
  `.agents/` and `.codex/` link the kit's skills, agents and guard through it; `AGENTS.md`
  imports `main/AGENTS.md`. Codex checks wait on #28.
- `main/` is the primary checkout. It stays on `main` and only fast-forwards.
- A feature, from `main/`, after `git fetch`:
  `git worktree add --no-track -b <branch> ../<branch folder> <base>`, the base
  `origin/main`, or the previous feature's branch while it is unmerged.
- A task: `git worktree add --no-track -b task/<branch>/<task> ../.tasks/<branch folder>/<task>
  <branch>`. The implementer and the reviewer work there.
- Landing a reviewed task, in its task worktree, until `epc worktree squash` (task 5.5) exists:
  `git switch --detach <branch>`, `git merge --squash task/<branch>/<task>`, a commit with
  the trailer `Task: <n>`, the check; then, in the feature worktree,
  `git merge --ff-only <commit>` and `git push -u origin <branch>`; then `git worktree remove`
  on the task folder and `git branch -D` on its branch.
- A feature's PR opens as a draft at its first push, against its base; the user merges with a
  merge commit, never a squash.
- The kit's check: `./check`, from the checkout root. Before a PR is marked ready it runs with
  the package tests: `./check --full`, the build venv on `PATH` (`DEVELOPMENT.md`, Tests).
- The name check, on every kit branch: `git log -p --format=%B origin/main..HEAD` names no
  private repo, project or person. The same holds for the kit's PR bodies, issues and review
  comments.
- Roles: the orchestrator (the main agent) briefs subagents, runs checks, lands tasks and
  keeps the milestone's issues current; an `implementer` builds each task; a fresh `reviewer`
  reviews its range; a senior-tier reviewer reviews each feature before its PR is marked
  ready.
- This design doc changes with the design, by a `docs` commit on the feature in progress.
  Statuses, the user's items and open questions live on milestone "01 Shared kit" (task 2.4);
  private notes live in `<ws>/.plans/`.
- Each implementer brief names the task's worktree, branch, base commit, trailer and what
  earlier tasks landed.
- The kit's own checkout runs its working tree for every command: `bin/epc` in
  the kit's primary checkout, never a release. Features 1–9 land as one stack of PRs, each
  marked ready in turn; the user merges the stack, cuts `v0.2.0`, installs it and runs
  `epc convert` in `main` (user checks on the milestone): the workspace pins `main`'s working
  tree, `epc` runs it from anywhere in the workspace, and the hook shims replace
  `core.hooksPath`.
- A kit worktree on a branch holding task 4.7 has no `.epicycle` link, so `core.hooksPath`
  finds no hooks there until that conversion: the orchestrator runs `./check` before each
  landing and `bin/check-commit-message` on each commit message.
- Once feature 5 merges, `epc worktree add` and `epc sync` replace the git commands above.

## Delivery model

| Level | Is | Lands as |
|---|---|---|
| Epic | a plan doc | a stack of feature PRs; it has no branch |
| Feature | a branch and a long-lived feature folder; one branch name across the repos it changes | one PR per repo, sized for a human to read, against `main`, or against its parent feature's branch when it builds on unmerged work |
| Task | a short-lived task branch `task/<feature branch>/<task>` and a task folder, in one repo | one squashed, reviewed, checked commit on its feature branch, with a `Task: <n>` trailer |

- **Task loop**: implement, check, review (blocking and advisory findings), settle, land.
- **Landing a task**: the squash is built and checked in the task worktree, then the feature
  worktree fast-forwards to it and the feature branch is pushed. A failed fast-forward
  re-squashes onto the new head. Task branches stay local.
- **Primary checkout**: stays on its default branch and only fast-forwards, by `epc sync`,
  which deliver runs at the start of each session and after the user merges a PR.
- **Feature worktree**: what the user watches. Agents edit in task worktrees; a feature
  worktree moves forward only by fast-forward.
- **Milestone review**: `check.merge`, then a senior-tier review, at the end of each feature,
  before its PRs are marked ready.
- **A feature** is a unit of work of any type: its branch is `<type>/<slug>`, the type the
  conventional commit type (`feat/`, `fix/`, `refactor/`, …).
- **A change** (a bugfix, a small feature, a chore) is a feature of one task; its PR is its
  plan.
- **A feature across repos**: the PRs link each other, and the plan records their merge order.
  Its design doc is committed in the repo leading it; the other repos' PRs link it.
- **Stacked features** are GitHub stacked PRs; GitHub's rebases of a stack are accepted, and
  agents never rewrite pushed history themselves.
- **Two model tiers**: worker, the session's default model, for the orchestrator,
  implementation and review rounds; senior, the most capable model available, for planning an
  epic, milestone reviews, dispute rulings and a stuck check. The orchestrator picks the real
  models at launch.

PRs are the status board:

| State | Means |
|---|---|
| Draft, no label | agents are still working |
| Draft with `action-needed` | an item of the user's is pending: a user check, a decision, a blocked task |
| Ready | merge now: `check.merge` passes, the reviews are settled, the body is final; it never carries the label |
| Issue with `action-needed` | an item of the user's due after a merge: publishing, a release, a repository setting |

- A PR body opens with "What's needed from you", or "Nothing: ready to merge"; then what it
  delivers, verification, and the review summary. Its title is the conventional commit header.
- An item due before the merge sits at the top of its draft PR's body; the user marks the PR
  ready after doing it, or tells the agent.
- The board rests on concepts GitHub, GitLab and Codeberg/Forgejo share: a PR or MR, its
  draft state, labels, issues and a CLI. GitHub through `gh` is the first provider.
- The user watches two saved GitHub searches: `is:pr is:open draft:false` and
  `is:open label:action-needed`.
- Agents add the label when they need the user and remove it once answered.

## Workspaces

A workspace is a folder holding a collection of repos; a single-repo project is a collection
of one. The user opens the editor and agent sessions there. The folder holds plain files; it
is no git repository. The branch folder is the branch name with `/` as `-`; the primary
folder is `main`, whatever each repo's default branch. One repo or several, the layout is the
same, so adding a repo moves no checkout.

| Checkout | Path |
|---|---|
| primary | `<ws>/main/<repo>` |
| feature worktree | `<ws>/<branch folder>/<repo>` |
| task worktree | `<ws>/.tasks/<branch folder>/<task>/<repo>` |

- Every feature and task folder holds every repo of the workspace by default, so `../<repo>`
  resolves in every folder. `epc worktree add --peers` limits the peers to a subset.
- A peer is a folder's worktree of a repo off the folder's branch: detached, locked, no
  branch, read-only by the guard's rule. In a feature folder it is each repo the feature leaves unchanged, at
  `origin/<default branch>`, moved forward by `sync`. In a task folder it is every repo but
  the task's, at the feature folder's `HEAD` for that repo, fixed for the task's life.
- A directory's checkout is the nearest folder up holding `.git`; its kind comes from that `.git`
  and git's own worktree lock. A `.git` directory at a listed repo's primary path is the
  primary. A linked worktree of a listed repo whose admin dir holds a `locked` file with the
  reason `epicycle peer` is a peer; any other one is a task under `<ws>/.tasks/` and a feature
  elsewhere, wherever it sits. Any other `.git` directory or file (a clone, a submodule, a
  separate git dir) gives no kind, and the guard's every-checkout rules alone. The repo, branch
  folder and task come from the checkout's place in the layout where it sits at one.
- The kind is read as files, running no git: the worktree's `.git` file names its gitdir (a
  relative path is relative to the worktree), and the gitdir holds `locked`. It holds under
  git's reftable ref format, mid-rebase and mid-bisect, and a feature worktree an agent
  detached (`git checkout --detach`) stays a feature.
- A peer is created with `git worktree add --detach --lock --reason "epicycle peer" <path>
  <rev>`; `git worktree list` shows it as `locked: epicycle peer`. Its removal, by
  `worktree remove` and `sync`, runs `git worktree unlock`, then `git worktree remove`. The
  lock leaves the worktree writable: the guard blocks commits in a peer.
- A feature's base, plan doc and peers live in git's branch config, in each repo the feature
  changes, written with `git config` and read with `git config get`:
  `branch.<name>.epicycleBase`, the branch it was cut from and merges into (`main`, or the
  parent feature's branch when stacked); `branch.<name>.epicycleStart`, the commit it was
  created from; `branch.<name>.epicyclePlan`, the path of its plan
  doc; `branch.<name>.epicyclePeers`, the `--peers` choice its folder was made with. Key names
  are case-insensitive, and the branch name is the case-sensitive subsection. `git branch -m`
  and `-c` carry them; `git branch -d` and `-D` delete them.
- The branch config serves the PR's base, `worktree list`'s commits ahead and its grouping by
  plan, `sync`'s merged test, `worktree remove`'s refusals and the peers of a feature's task
  folders.
- One function computes every path; the guard and the worktree commands use it.
- `epc` works the same from anywhere in a workspace: it finds the workspace root by walking
  up, as git finds `.git`. Path arguments are relative to the current directory.

The workspace root holds the kit and the agent harness; a repo holds neither (Config).

- **`epc`** is a thin launcher, installed from the PyPI package `epicycle` and kept current by
  the developer (`pipx upgrade epicycle`). It picks the kit version a command runs and runs
  that version's `bin/epc`.
- **Version folders**: `<ws>/.epicycle/<version>/` holds each kit release a checkout or the
  workspace pins, whole, and immutable once written. `epc` fetches a missing one at its first
  use: the network is needed once per version.
- **Unused version folders**: `epc sync` deletes each one no pin names, counting the pin of
  every checkout in the workspace (primaries, feature and task worktrees and peers, of every
  repo) and the workspace's own; `epc doctor` reports them. A branch without a worktree keeps
  no folder: its version is fetched again when it is checked out.
- **Which version runs**: `epc hook`, the version the checkout holding the current directory
  pins; every other command, the version `<ws>/epicycle.json` pins; `clone`, `convert` and
  every command outside a workspace, the newest release.
- **The harness**: sessions open at the workspace folder. Its `.claude/`, `.agents/` and
  `.codex/` link the skills and agents of the workspace's pinned version folder, and each
  repo's own; the guard entries in its agent settings call `epc guard`; its `AGENTS.md` states
  the layout and imports each repo's `AGENTS.md`, and its `CLAUDE.md` imports that.
- **Git hooks** are shims in each repo's common hooks dir (Guard and hooks).
- **The kit's own workspace** pins `main`'s working tree in place of a release:
  `"version": "main"` and no `commit` in `<ws>/epicycle.json`. Its links point into the
  primary checkout, and a checkout of the kit runs its own working tree's hooks.
- **Outside any workspace** (a cloud agent, a bare clone) a repo gives an agent its
  conventions block alone: no hooks, guard, skills or agents. A cloud environment's setup
  script runs `pipx install epicycle && epc convert .`.

| Command | Scope |
|---|---|
| `epc init [<dir>]` | runs outside a workspace; builds an empty one at `<dir>` (default: the current directory) |
| `epc clone [<name>=]<url>... [--dir <dir>]` | runs outside a workspace; `init`, then `repo add`; `<dir>` defaults to the repo's name with one URL and is required with several |
| `epc convert [[<name>=]<path>...] [--dir <dir>] [--worktrees] [--dry-run]` | the checkouts holding the paths (default: the current directory): one converts in place, several join one workspace at `<dir>`, an existing workspace included; `--worktrees` moves their linked worktrees into the layout, bare repos included; `--dry-run` prints the plan and changes nothing |
| `epc repo add [<name>=]<url>...` | the workspace; all or none |
| `epc worktree add <branch>`, `--task <task> <branch>` | the workspace; `--repo <name>[,…]`, repeatable, else the repo holding the current directory; `--repo` is required at the root of a workspace of several repos; `--peers <name>,…` or `--peers none` limits the peers |
| `epc worktree remove <branch>...`, `--task <task> <branch>` | the workspace; branch names, never paths |
| `epc worktree list`, `epc sync`, `epc doctor` | the workspace |
| `epc install`, `epc update` | the checkout holding the current directory: its pin and marked blocks; outside any checkout, the workspace: its pin and harness |
| `epc hook <name>` | the checkout holding the current directory; the git hook shims call it |
| `epc guard` | the command an agent is about to run; the harness's pre-command hooks call it |
| `epc watch --pr [<repo>#]<n>... [--since <time>]` | the checkout holding the current directory: its origin's PRs and labelled issues; `<repo>#` names another repo's PR |

## Config

A repo's `epicycle.json`, at its root: `version` and `commit`, the pin `epc install` and
`epc update` write; and two groups of commands, `check` and `checkout`. The kit refuses any
other field.

```json
{
  "check": {"commit": "<command>", "merge": "<command>"},
  "checkout": {"setup": "<command>", "teardown": "<command>", "prune": "<command>"}
}
```

| Command | Runs | Contract |
|---|---|---|
| `check.commit`, required | from the checkout's root: `pre-commit`, and deliver at each task landing | the project's check; a project with a subfolder writes `cd code && …`; every commit runs it whole |
| `check.merge` | from the checkout's root: deliver before a PR is marked ready and at each milestone | what must pass before a merge; defaults to `check.commit` |
| `checkout.setup` | from the checkout's root after its creation: `clone`, `convert`, `repo add`, `worktree add`, peers included | safe to rerun |
| `checkout.teardown` | from the checkout's root before its removal: `worktree remove`, `sync` | best effort: a folder deleted by hand skips it; a failure keeps the checkout and is reported |
| `checkout.prune` | from the primary checkout's root, at the end of `sync` | sweeps the leftovers of checkouts already gone, finding them itself |

- `"check": "<command>"` is shorthand for both moments.
- `checkout` and each of its keys are optional.
- Both groups are closed sets: an unknown key is refused.
- The commands are shell strings and get no kit environment variables: they read `$PWD` and
  git.

The workspace's `<ws>/epicycle.json`: `repos`, name to an object holding `remotes` (remote
name to URL, `origin` required) and, for a repo holding no `epicycle.json` of its own, its
`check` and `checkout` in the repo config's shape; `version` and `commit`, the workspace's
pin, which the harness and every command but `epc hook` run. A checkout takes its own
`epicycle.json`, else its repo's entry in the workspace's.

```json
{
  "repos": {
    "api": {"remotes": {"origin": "git@github.com:acme/api", "upstream": "git@github.com:other/api"}}
  },
  "version": "0.2.0", "commit": "<sha>"
}
```

- A workspace is a folder, itself no checkout, whose `epicycle.json` holds `repos`. `repos`
  may be empty (`epc init`), and a listed repo's primary checkout may be absent (`epc sync`
  clones it). A folder inside another git checkout is a workspace only while it holds a listed
  repo's primary checkout: a fixture committed in a repo is no workspace.
- The config is the record of the workspace's repos; the commands are the interface:
  `repo add` writes an entry, and `sync` brings the disk to a hand-edited or shared config. It
  adds missing checkouts and remotes and changes nothing else: a remote whose URL differs, and
  a remote or checkout the config omits, are reported.
- A repo name is the key and the repo's folder: letters, digits, `.`, `_` and `-`, opening
  with neither `.` nor `-`. Two names equal ignoring case, a name repeated in `repos` and two
  entries with one `origin` are refused. A name defaults to the URL's last segment;
  `<name>=<url>` sets it, and a name already held is refused, suggesting `<owner>-<name>`.

| Fact | Home |
|---|---|
| Git LFS | detected: a tracked `.gitattributes` holding `filter=lfs` |
| Commit scopes | free-form; the project describes them in `AGENTS.md` |
| The protected branch | the remote's default branch, always |
| Skills and agents | the whole kit, linked at the workspace root |
| Model tiers, the plan path, branch names, the commit format | the kit: the conventions block and deliver |
| The check per change kind, the base check, user checks | the optional verify skill |
| The UI driver | found by its block markers |
| Spec, increments, epic preconditions, accepted designs, architecture, the design phase | the project's own prose in `AGENTS.md` and its own skills |

A repo holds three things for the kit: `epicycle.json`; the conventions block in `AGENTS.md`,
followed by the project's scope meanings, what `!` marks, attribution and pre-authorized
actions; and a `CLAUDE.md` importing `AGENTS.md`. Optionally it holds a verify skill and a UI
driver, each opening with the kit's block. `epc install` writes all but the project's own
text.

A repo holds no kit copy (`.epicycle/`), no link to a kit skill or agent, no guard entry in
`.claude/settings.json` or `.codex/hooks.json`, no formatter ignore for the kit, no
`core.hooksPath` and no `post-checkout` hand-off. A project's scripts call `epc` commands.

Each repo's pin moves only through its own PR: `epc update`, the edits the release notes
name, the check, a PR. A branch runs the version it pins until it takes that PR's commit. A
change to the interface (a config field, a command, a block name, a
hook's or the guard's contract) is a `!` commit in the kit whose `BREAKING CHANGE:` footer
names the consumer edit; each task below states it on an **Interface** line.

## Guard and hooks

The target state; The kit at `v0.1.0` lists that release's rules.

| Holder | Rule |
|---|---|
| Shim, `.git/hooks/<name>` | runs `epc hook <name>`, which runs that hook of the version the checkout pins; refuses without `epc` on `PATH`, naming the install |
| `pre-commit` | verifies the checkout's marked blocks against its pinned version's `blocks/`, and the repo's shims, then runs `check.commit` |
| `commit-msg` | conventional commits, any well-formed scope |
| `pre-push` | refuses a remote ref deletion, a non-fast-forward update and every update of the remote's default branch; `git push --no-verify` is the user's override |
| Guard, every checkout | skipping the hooks (`commit -n`, `commit --no-verify`, `push --no-verify`); every `git stash` but `list` and `show`; `gh pr merge`; creating a branch whose name has no `/`; pushing a `task/*` branch |
| Guard, the primary checkout and feature worktrees, peers included | discarding uncommitted work (`reset --hard`, `checkout -f`, `switch -f`, `clean -f`); `commit`, `revert`, `cherry-pick`, `rebase`, `am`, `switch`; `merge` or `pull` without `--ff-only` |
| The remote | branch protection on `main`, admins included, where the plan offers it; merge commits only; head branches deleted on merge |

- The guard catches an agent's plausible mistakes; a false positive costs more than a miss.
  Deliberate workarounds are out of scope.
- The guard judges each command against the checkout it targets and tells that checkout's
  kind by the layout and the peer lock (Workspaces). It runs for a target inside a workspace.
  The harness calls it as `epc guard`.
- The shims sit in the repo's common hooks dir, which all its worktrees share: no worktree
  holds a copy, so nothing goes stale on a branch switch or a fast-forward. `epc clone`,
  `convert`, `repo add` and `install` write them.
- `epc hook` reads the checkout's own pin each time it runs. Outside a workspace it refuses,
  naming `epc convert`. In a checkout holding no `epicycle.json` it runs the Git LFS
  pass-through alone.
- A repo without its own `epicycle.json` keeps its own git hooks: the kit writes no shim
  there and leaves its `core.hooksPath` alone, deliver runs its check, and no commit-message
  check runs there.
- Codex runs the guard once the user approves its hook with `/hooks`; trust and approvals are
  keyed by path.

## Releases

| Release | When | Cut by |
|---|---|---|
| `v0.1.0` | done | |
| `v0.2.0` | after the stack of features 1–9 merges | the user: `scripts/release` (below 1.0 a breaking change bumps the minor), with the build venv on `PATH` |

No release comes between `v0.1.0` and `v0.2.0`. Consumers pin `v0.2.0` or later; `v1.0.0`
is the user's call. Each tag
publishes the `epicycle` package, the `epc` launcher, to PyPI.

## Features

Tasks group under features and land by the delivery model. Kit features stack in the order
below, each based on the one before it, the first on `main`. Each task is one implementer
pass. Each feature keeps the README short and accurate; task 9.2 rewrites it.

Distribution changes in feature 4. Feature 1 changes the config, the check and doctor alone,
all of which hold wherever the kit sits, and keeps today's copy in `.epicycle/` and
`core.hooksPath`. The version folders, the shims and the harness need
the workspace, so they land with it: tasks 4.2, 4.3, 4.6 and 4.7.

| # | Branch | Tasks | Delivers |
|---|---|---|---|
| 1 | `refactor/config` | 1.1 `epc`, the one command, and `epc doctor`; 1.2 `check` and `checkout`; 1.3 the whole kit, free scopes; 1.4 detected Git LFS, the default branch kept; 1.5 no Workflow section; 1.6 model tiers; 1.7 optional verify skill | `epicycle.json` as the pin, `check` and `checkout`; nothing else to configure |
| 2 | `feat/pr-status-board` | 2.1 PRs as the status board; 2.2 notifications research; 2.3 work tracking research; 2.4 tracking on the provider; 2.5 the plan in its repos; 2.6 watch while waiting on the user; 2.7 local notes; 2.8 milestone fixes | draft, ready and the `action-needed` label in deliver; a watcher while the user is awaited; tracking on the provider, the plan a design doc in the kit |
| 3 | `feat/role-agents` | 3.1 role agents; 3.2 Codex agents; 3.3 milestone fixes | agents carrying their whole role, on Claude Code and Codex |
| 4 | `feat/workspaces` | 4.1 layout and workspace config; 4.2 version folders, `epc` from anywhere; 4.3 hook shims; 4.4 clone; 4.5 convert; 4.6 the workspace as the agent harness; 4.7 no kit copy in a repo; 4.8 doctor in a workspace; 4.9 repo add; 4.10 milestone fixes; 4.11 one layout, remotes; 4.12 convert fixes; 4.13 milestone fixes | the layout function, the workspace config, `epc clone`, `convert`, `repo add`, `epc` the same from anywhere; distribution by version folders, hook shims and the harness at the workspace root |
| 5 | `feat/worktree-commands` | 5.1 worktree add; 5.2 worktree remove; 5.3 every repo in every folder; 5.4 sync; 5.5 worktree squash; 5.6 several repos per command; 5.7 convert places worktrees; 5.8 convert a bare repo; 5.9 milestone fixes; 5.10 worktree and sync fixes; 5.11 convert fixes; 5.12 final fixes | `epc worktree add`, `worktree remove`, peers, `sync` (unused version folders and moved workspaces too), `worktree squash`; `init`, and several repos, paths, branches or PRs per command; `convert --dry-run`, `--worktrees` and bare repos |
| 6 | `feat/worktree-list` | 6.1 worktree list; 6.2 final fixes; 6.3 last fixes | `epc worktree list` |
| 7 | `feat/guard-worktrees` | 7.1 guard for the layout; 7.2 final fixes | the guard's branch, primary-checkout and feature-worktree rules |
| 8 | `feat/deliver-essentials` | 8.1 deliver, the essentials; 8.2 agents and conventions on the delivery model | deliver rewritten on the delivery model, generic, at most 90 lines |
| 9 | `feat/install-scaffold` | 9.1 install scaffolding; 9.2 the README as essentials | a repo's first install; the README |
| 10 | `docs/close` | 10.1 close | the kit matching what the consumers use |

Consumers move after `v0.2.0`, each on its own feature in its own repo. Each starts in a
workspace the user converted and builds its feature and task folders with `epc worktree add`.
Its base predates the kit, so the workspace config holds the repo's `check` and `checkout`
entries until the repo's own `epicycle.json` merges. `epc install`, run in the task worktree,
writes the repo's pin, its marked blocks and its shims; the repo takes no kit copy, link or
guard entry. Each consumer feature commits its design into its repo, opens milestone
"01 Shared kit" and its feature issue there, closes that issue from its PR and links the
kit's milestone; order across consumers goes in `Blocked by <owner>/<repo>#n` lines.

## Tasks

### Feature 1, `refactor/config`

Feature 1 is PR #9. Its tasks, each an `!` change whose `BREAKING CHANGE:` footer names the
consumer edit, except 1.8 and 1.9:

- **1.1 `epc`, the one command, and `epc doctor`**: the package `epicycle` installs `epc`
  alone; `bin/epicycle` is `bin/epc`; `epc check` is `epc doctor`, so "the check" names the
  project's own check alone.
- **1.2 `check` and `checkout`**: `epicycle.json` holds the two closed groups (Config);
  `gate` goes; `pre-commit` verifies the marked blocks against the running kit's `blocks/`,
  then runs `check.commit`; `lib/epicycle/check.py` holds both; the kit's config is
  `"check": {"commit": "./check", "merge": "./check --full"}`.
- **1.3 The whole kit, free scopes**: `skills`, `agents` and `scopes` leave the config;
  `install` takes every kit skill and agent; `commit-msg` holds a scope to its characters
  alone.
- **1.4 Detected Git LFS, the default branch kept**: `lfs` and `protected` go; the LFS hooks
  pass through where a tracked `.gitattributes` sets `filter=lfs`; `pre-push` refuses every
  update of the remote's default branch.
- **1.5 No Workflow section**: `AGENTS.md` holds no `## Workflow` section and nothing cites a
  Workflow key; each value has its home (Config); doctor names a leftover section and where
  each key lives.
- **1.6 Model tiers**: no kit file names a model; deliver and the conventions block name
  worker and senior tiers.
- **1.7 Optional verify skill**: without one, a task's check and the base check are
  `check.commit`; `check.merge` runs before a PR is marked ready and at each milestone; the
  `verify` block names Base check, Check per change kind, User checks, Golden file at a
  revision and Review scratch folder.
- **1.8 Milestone fixes**: the milestone review's fixes: deliver's Checks paragraph,
  `scripts/release` running `./check --full`, Git LFS on a non-comment `filter=lfs` line, the
  LFS pass-through under removed fields, the package tests built without ignored build output.
- **1.9 Current wording**: tests and the kit's verify skill state the rules as 1.8 left them.

### 2.1 PRs as the status board

- **Feature**: 2, `feat/pr-status-board`.
- **Goal**: the user reads the state of all work from GitHub.
  - The states of Delivery model: a draft without the label has agents working; a draft with
    `action-needed` has an item of the user's pending; ready means merge now and never
    carries the label.
  - Deliver adds the label the moment it needs the user (a user check, a decision, a blocked
    task) and removes it once the user has answered.
  - An item due before the merge: the PR stays a draft, labelled, the item at the top of its
    body; the user marks it ready after doing it, or tells the agent.
  - Provider-agnostic by design: the board uses a PR or MR, its draft state (a GitHub draft;
    GitLab's and Forgejo's `Draft:` or `WIP:` title prefix), labels, issues and a CLI (`gh`,
    `glab`, `tea`). The kit code's provider calls (label creation here, the PR lookup in
    task 6.1) go through one small seam, `lib/epicycle/provider.py`; GitHub through `gh` is
    its one implementation, and the others are untested and unblocked. Deliver names the
    `gh` commands as the GitHub form of each step; the kit adds no wrapper command for them.
  - An item due after the merge (publishing, a release, a repository setting): deliver opens
    an issue labelled `action-needed` and names it in the PR body.
  - One PR per feature, in each repo it changes. Its title is the conventional commit header. Its body opens with
    "What's needed from you", or "Nothing: ready to merge"; then what it delivers,
    verification, and the review summary.
  - An epic keeps its plan doc; the user's pending items are found through the label.
  - Deliver reads the state of its PRs and issues at the start of each session and when the
    user says so: merged, commented, closed, labelled (`gh pr list`, `gh issue list`).
  - `epc install` creates the label on the repo through `gh`, and names the label when `gh`
    cannot. In a repo without its own `epicycle.json` that the user owns, deliver creates it
    at the first PR there (`gh label create --force`).
  - The README names two saved GitHub searches to watch: `is:pr is:open draft:false` and
    `is:open label:action-needed`.
- **Repo**: kit. Files: `skills/deliver/SKILL.md` (§0, §3, §6, §7, Resuming), `bin/epc`,
  `lib/epicycle/provider.py`, `README.md`, `tests/`.
- **Acceptance tests**:
  - The skill marks a PR ready only when check.merge passes, its reviews are settled, its
    body is final and no item of the user's is due before the merge.
  - The skill removes the action-needed label before it marks a PR ready.
  - The label is created through the provider seam, which names GitHub as its one provider.
  - The skill adds the action-needed label with each user check, decision and blocked task
    and removes it once the user answers.
  - The skill opens a labelled issue for an item due after the merge.
  - The skill opens a PR body with what is needed from the user, or with nothing needed.
  - The skill's Resuming reads the labelled PRs and issues before the worktrees (task 2.4
    puts the milestone's issues and PRs first).
  - epc install creates the action-needed label through a stub gh and names it without gh.
- **Check**: `./check`.
- **Verified by**: agent.

### 2.2 Notifications research

- **Feature**: 2, `feat/pr-status-board`.
- **Goal**: a recommendation on how an agent learns that a PR merged, a comment landed or an
  issue closed, beyond task 2.1's baseline of reading state at session start. It covers a
  background watcher: `gh event listen` (in preview), Claude Code background commands and
  scheduled wakeups, a polling loop over `gh pr list`; for each, what it catches, its latency,
  its token and API cost, its CPU and memory as a background process, its impact on the agent
  session, and how it fails. It names the equivalent on GitLab (`glab`) and Forgejo (`tea`).
- **Outcome**: Binding decisions, Notifications; task 2.6.
- **Repo**: none; each option was tried against a scratch repository. The kit takes no change.
- **Check**: none; the outcome is prose.
- **Verified by**: user: the recommendation is the user's decision.

### 2.3 Work tracking research

- **Feature**: 2, `feat/pr-status-board`.
- **Goal**: the details of tracking work on the provider in place of plan-doc statuses: what
  lives in issues and what in the design doc; an issue per feature or per task, and
  sub-issues where the provider has them; a milestone per epic; how a PR closes its issue
  ("Closes #n"); how a PR links a design doc another repo holds; and where the tracking of
  work that names private repos lives. The design uses the core GitHub, GitLab and Forgejo
  share: issues, labels, milestones, task lists, closing keywords.
- **Outcome**: Binding decisions, Plans; tasks 2.4 and 2.5.
- **Repo**: none; the design was tried on a scratch repository's issues and milestones. The
  kit takes no change.
- **Check**: none; the outcome is prose.
- **Verified by**: user: the recommendation is the user's decision.

### 2.4 Tracking on the provider

- **Feature**: 2, `feat/pr-status-board`.
- **Goal**: deliver tracks an epic on the provider (Binding decisions, Plans); the plan doc
  becomes a design doc with no statuses.
  - The design doc, committed in the epic's lead repo, holds scope, features, task specs,
    acceptance tests, binding decisions and milestone reviews: no Status, User checks or
    Open items.
  - One milestone per epic, the same title in each repo the epic changes; its description
    links the design doc. GitHub: `gh api repos/{owner}/{repo}/milestones`.
  - One issue per feature in the lead repo, titled "`<branch>`: <summary>", its body the lines
    `Design:` (a commit permalink), `Branch:` (with its base), `PR:`, `Repos:` (a feature
    across repos), then `## Tasks`, a task list of `- [ ] <n> <title>: <status>`, the status
    Planned, In progress, Review n or Blocked by #m; a done task is checked and ends in its
    commit. Deliver rewrites the line at each status change. No issue per task, no
    sub-issues, no project boards.
  - Each open question is an issue in the milestone, labelled `action-needed` while it waits
    on the user. A ruling goes in the PR's review summary, and into the design doc when it
    binds later tasks.
  - The feature PR's body says `Closes #<feature issue>`; task commits carry no closing
    keyword. A feature across repos: each PR says `Part of <owner>/<lead>#n`, the last to
    merge `Closes <owner>/<lead>#n`; deliver closes an issue a provider left open at the next
    session after the merge.
  - A design doc in another repo is linked by commit permalink.
  - References run from private repos to public ones only: no public item names a private
    repo.
  - Resuming reads, before the worktrees: `gh issue list --milestone "<epic>" --state all`
    and `gh pr list --state all --search 'milestone:"<epic>"'` in each repo, then the
    `action-needed` items across repos (`gh search issues --label action-needed --include-prs`).
    Per-repo lists are the source of truth; search lags writes.
- **Repo**: kit. Files: `skills/deliver/SKILL.md` (§0, §2, §3, §7, Resuming), `README.md`,
  `tests/`.
- **Acceptance tests**:
  - The skill names a milestone per epic and an issue per feature with a task list.
  - The skill's design doc holds no Status section.
  - The skill rewrites the feature issue's task line at each task status change.
  - The skill opens each feature PR with a closing keyword for its feature issue.
  - The skill links a design doc in another repo by commit permalink.
  - The skill's Resuming reads the milestone's issues and PRs before the worktrees.
- **Check**: `./check`.
- **Verified by**: agent.

### 2.5 The plan in its repos

- **Feature**: 2, `feat/pr-status-board`.
- **Goal**: the epic's plan becomes a design doc in its repo, tracked as task 2.4 describes.
  - The kit's part becomes this design doc, `plans/01-shared-kit.md` in the kit, naming no
    private repo: without the consumers' repos, features and tasks, and the user checks
    naming consumers.
  - Milestone "01 Shared kit" on `astralarium/epicycle`: an issue per kit feature 2–10 with
    its tasks' current statuses (feature 2's issue names its PR and branch), and an issue per
    open item. Feature 1 is PR #9.
  - What names private repos (the consumers' sections, their user checks) stays in
    `<ws>/.plans/`, untracked, until each consumer feature commits its part as that repo's
    design doc.
- **Repo**: kit. Files: `plans/01-shared-kit.md`.
- **Acceptance checks**:
  - The name check finds nothing in the kit's design doc or its commit.
  - Every task status matches a task line on a feature issue or a `.plans/` note.
  - The kit's milestone lists every kit feature issue 2–10 and every open item.
- **Check**: `./check`, and the name check over `origin/main..HEAD`.
- **Verified by**: user: reads the design doc and the milestone.

### 2.6 Watch while waiting on the user

- **Feature**: 2, `feat/pr-status-board`.
- **Goal**: an agent waiting on the user hears of a merge, comment, label change or closed
  issue within a minute, at no token cost while idle (Binding decisions, Notifications).
  - `epc watch --pr <n> [--since <time>]`, in `lib/epicycle/watch.py` behind the provider
    seam: polls `GET /repos/{owner}/{repo}/issues?state=all&since=<start>` with
    `If-None-Match`, scoped to the feature's PRs and the `action-needed` issues; among the
    items the host stamped after the window's start, compares content; prints one line per changed item and exits 0. It has no time limit: it runs until
    a change or the session's end. Its interval starts at 30 s and backs off while nothing
    changes, to 5 min after an hour. It retries on network errors. Python standard library; the token from
    `GH_TOKEN` or `gh auth token`.
  - Deliver runs it as a background command only while every open task waits on the user (a
    labelled draft, or a ready PR). On its exit deliver reads the changed items and goes on:
    sync after a merge, answer a comment, drop the label; it re-arms while the user is still
    awaited. It never runs while agents work; the baseline covers that.
  - The seam names GitHub as its one implementation; on GitLab and Forgejo, and in Codex,
    deliver keeps the baseline.
- **Repo**: kit. Files: `lib/epicycle/watch.py`, `lib/epicycle/provider.py`, `bin/epc`,
  `skills/deliver/SKILL.md`, `tests/`.
- **Acceptance tests**:
  - The watcher exits 0 and names the item when a stub API's issue list changes.
  - The watcher sends the stored ETag and keeps polling on a 304.
  - The watcher reports a label change to an item stamped after its window's start whose
    updated_at is unchanged.
  - The watcher keeps polling through a network error and reports a change made during it.
  - The watcher lengthens its interval while nothing changes, to its ceiling, and has no
    time limit.
  - The watcher ignores items outside the feature's PRs and labelled issues.
  - The skill starts the watcher only when every open task waits on the user.
- **Check**: `./check`.
- **Verified by**: agent; the user confirms one wake on a real merge after the watcher has
  run for hours.

### 2.7 Local notes

- **Feature**: 2, `feat/pr-status-board`.
- **Goal**: the workflow keeps local and private notes in the workspace, out of every repo.
  - The conventions block gains a short rule: the workspace folder is local; private and
    local notes (names kept out of a repo, checklists, briefs, scratch) go in `<ws>/.plans/`,
    untracked; committed docs, issues and PRs never reference a workspace's own paths or
    files; the layout's `<ws>/…` placeholders describe the kit.
  - Deliver's tracking (§2) points private notes at `<ws>/.plans/` beside its
    private-to-public rule.
  - A repo's design docs default to `plans/<nn>-<slug>.md`, mirroring the workspace's
    `.plans/` (deliver §2 and the `Plan` line of `bin/epc`'s removed Workflow keys).
  - The layout reserves `.plans` in a workspace: no repo or feature folder takes the name,
    and the kit's commands leave it alone (task 4.1 holds it in the layout function).
- **Repo**: kit. Files: `blocks/conventions.md`, `AGENTS.md` (its marked block),
  `skills/deliver/SKILL.md` (§2), `bin/epc` (the `Plan` line), `README.md` (a line, under
  Status board until task 4.1 adds Workspaces), `tests/`.
- **Acceptance tests**:
  - The conventions block names `<ws>/.plans/` as the home of local notes.
  - The conventions block keeps the workspace folder out of committed docs, issues and PRs.
  - The skill points private notes at `<ws>/.plans/`.
  - The skill's design doc defaults to plans/<nn>-<slug>.md.
- **Check**: `./check`.
- **Verified by**: agent.

### 2.8 Milestone fixes

- **Feature**: 2, `feat/pr-status-board`.
- **Goal**: the fixes of feature 2's milestone review.
  - A change between a watcher's exit and its re-arm is reported: `epc watch --since <time>`
    (ISO 8601) counts an in-scope item whose `updated_at` is at or after `<time>` as changed
    on the first poll that returns it; the window reaches back to `<time>`. Without
    `--since` it keeps its start-state rules.
  - Deliver §6, before each arm and re-arm: note the time, then read the feature's PRs and
    labelled issues (Resuming's reads); anything new, act and start over. After a read
    showing nothing new, arm with `--since` the last noted time, so a change made during the
    act wakes the watcher. When
    `epc watch` exits 1 (a refused token, an unknown repo, an unsupported host), deliver keeps
    Resuming's reads, at session start and when the user says so.
  - After a retried label-list start read, the watcher reads the labelled issues again before
    its first poll and narrows its scope to them once that poll succeeds.
  - The module header and the content-compare test state what the `since` window gives: the
    poll sees the items the host stamped after the window's start.
  - The provider classifies an API error as final or passing (`GitHub.refused`: its statuses,
    `X-RateLimit-Remaining`, `Retry-After`); `provider.TIMEOUT` bounds every `gh` call.
  - Deliver §2 fills the feature issue's `PR:` line when the PR opens.
  - This doc names `epc watch` in 2.6, the Workspaces command table and the binding decisions,
    and the Milestones row for feature 2 covers 2.1–2.8.
- **Repo**: kit. Files: `lib/epicycle/watch.py`, `lib/epicycle/provider.py`, `bin/epc`,
  `skills/deliver/SKILL.md` (§2, §6), `plans/01-shared-kit.md`, `tests/`.
- **Acceptance tests**:
  - The watcher reports an item updated after its --since though its start read holds the
    change.
  - The skill reads the board and passes --since at each arm.
  - The watcher narrows its scope to the labelled issues once a poll succeeds after a retried
    start read.
  - The watcher reports a label change to an item stamped after its window's start whose
    updated_at is unchanged.
- **Check**: `./check`.
- **Verified by**: agent.

### 3.1 Role agents

- **Feature**: 3, `feat/role-agents`.
- **Goal**: `implementer` and `reviewer` carry their whole role; the brief carries the task.
  Both read the verify skill, if any, and drop rules the conventions block holds. Each
  instruction reads for a project with no spec, verify skill or UI driver.
  - The implementer's duties: work in the brief's worktree on its branch; stay inside the
    task's files, and stop and report a needed change elsewhere; follow binding decisions,
    the architecture doc, if `AGENTS.md` names one, and accepted designs; use the UI workflow
    skill for UI work, if the project holds one; write the acceptance tests with the code,
    named by their sentences; commit each checked step with the brief's trailer, if it gives
    one, staging files by path; run the check before returning; stop and report a spec gap or
    contradiction that decides an acceptance test; merge only as the brief directs; answer a
    blocking finding *fixed* or *disputed* with spec text, a test or a measurement, an
    advisory one *fixed* or *declined* with a reason; return Summary, Commits, Check,
    Findings, Open.
  - The reviewer's duties: review the range given against its goal, never the implementer's
    summary; explore alone and trust only what it verifies; never edit tracked files or
    commit; classify findings blocking or advisory, each with evidence; in later rounds raise
    only unresolved blocking findings and regressions from the fixes; confirm a fix range
    once. It takes the conventions block's Reviews lines it lacks: group findings by root
    cause; one structural fix beats per-finding patches; consider whether a simpler fix is
    better.
  - The brief carries: the task number and goal; the branch and its worktree; the trailer,
    for an epic task; the files in scope; the acceptance tests; the check; binding decisions;
    spec sections and acceptance entries, if `AGENTS.md` names them; for a review, the range
    and the round; for fixes, the findings by ID.
- **Repo**: kit. Files: `agents/`, `skills/deliver/SKILL.md` (§3 steps 1, 3, 4 and 5;
  Briefs), `tests/test_deliver.py`, `tests/test_agents.py`.
- **Acceptance tests**:
  - The implementer agent states each implementer duty.
  - The reviewer agent states each reviewer duty and the Reviews lines.
  - The skill's briefs carry the task alone: no duty an agent file states.
  - Neither agent restates a rule of the conventions block.
- **Check**: `./check`.
- **Verified by**: agent.

### 3.2 Codex agents

- **Feature**: 3, `feat/role-agents`.
- **Goal**: `epc install` and `update` write `.codex/agents/<name>.toml` for each kit
  agent: `name`, `description`, and the Markdown body as `developer_instructions`;
  `epc doctor` compares them with the agent files. Codex agents a project owns stay
  project files. One function writes them, given the folder holding `.codex/`: the checkout,
  beside today's agent links, until task 4.6 makes it the workspace root. The kit's own
  checkout, which install refuses, gets its Codex agents from task 4.6, written at the
  workspace root.
  - Install refuses a project's own file under a kit agent's name.
  - Install and update remove a Codex agent epc wrote for an agent the kit dropped.
  - A kit agent's `name` and `description` are plain one-line values.
- **Repo**: kit. Files: `bin/epc`, `README.md`, `tests/`.
- **Acceptance tests**:
  - epc install writes a Codex agent for each kit agent.
  - epc doctor names a missing or edited Codex agent.
  - epc update rewrites the Codex agents and keeps a project's own.
- **Check**: `./check`.
- **Verified by**: agent. A Codex run waits on #28.

### 3.3 Milestone fixes

- **Feature**: 3, `feat/role-agents`.
- **Goal**: the fixes of feature 3's milestone review.
  - The implementer follows the architecture doc, if `AGENTS.md` names one, as the reviewer
    blocks on it.
  - A test runs the kit's own agents through the Codex converter, parsing the result where
    `tomllib` exists.
  - The reviewer reviews in the brief's worktree. The Implementer brief carries the trailer
    for an epic task; the implementer commits with the brief's trailer, if it gives one.
    Deliver's plan and stop rules name a task's files.
  - This doc's 3.1 names the §3 steps it changed and the brief's spec sections and acceptance
    entries; 3.2's goal states install's refusal, the removal of a dropped agent's Codex
    agent and the plain one-line front matter values.
- **Repo**: kit. Files: `agents/`, `skills/deliver/SKILL.md` (§2, §3, §4, Briefs),
  `plans/01-shared-kit.md`, `tests/test_agents.py`.
- **Acceptance tests**:
  - The implementer agent states each implementer duty.
  - The reviewer agent states each reviewer duty and the Reviews lines.
  - The Codex converter turns each kit agent into a Codex agent.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.1 Layout and workspace config

- **Feature**: 4, `feat/workspaces`.
- **Goal**: one module, `lib/epicycle/layout.py`, answers every question about where
  checkouts sit, and the config module reads the workspace's `epicycle.json`.
  - A workspace is the folder holding an `epicycle.json` with `repos`. Its fields, a closed
    set: `repos`, name to an object holding `origin`, the URL (the ad hoc epic adds
    `upstream`), and `check` and `checkout` in task 1.2's shape for a repo without its own
    `epicycle.json`; `version` and `commit`, the workspace's pin (task 4.2).
  - The path function: from a workspace, a repo, a branch and an optional task to the
    checkout's path (Workspaces): one level with one repo, `<repo>` appended with
    several. The branch folder is the branch with `/` as `-`. The primary folder is `main`,
    each primary checkout on its repo's default branch.
  - The reverse: from a directory to its workspace, found by walking up as git finds
    `.git`, and its repo, branch folder and kind: primary, feature, task or peer. It reads
    the filesystem alone and runs no git. The kind follows Workspaces: a `.git` directory
    makes the primary; a linked worktree's `.git` file names its gitdir (a relative path is
    relative to the worktree), and a `locked` file there holding the reason `epicycle peer`
    makes a peer (task 5.3 adds the lock); any other path under `.tasks/` is a task, and any
    other linked worktree a feature. A checkout outside a workspace has no kind.
  - A checkout's commands: its own `epicycle.json`, else the workspace's entry for its repo.
    A repo with no `check` in either serves as a peer alone.
  - `.plans` is reserved (task 2.7): no repo or branch folder takes the name, and the layout
    treats it as no checkout.
- **Repo**: kit. Files: `lib/epicycle/layout.py`, `lib/epicycle/config.py`, `bin/epc`
  (header), `tests/`.
- **Acceptance tests**:
  - The layout puts a one-repo workspace's feature at the branch folder and its task under
    .tasks.
  - The layout refuses a repo or branch folder named .plans.
  - The layout puts a several-repo workspace's checkouts one level down, under the repo's
    name.
  - The layout names the workspace, repo, kind and branch folder of a directory in each kind
    of checkout.
  - The layout tells a peer in a task folder from the task's own worktree by its lock.
  - The layout names a worktree locked for another reason by its place.
  - The layout names a feature worktree with a detached HEAD a feature.
  - The layout follows a relative gitdir path in a worktree's .git file.
  - The layout names a checkout's kind while git is absent from PATH.
  - A checkout holding epicycle.json takes its own commands; one without takes the
    workspace's entry for its repo.
  - A workspace config with an unknown field or an unknown check or checkout key is refused,
    naming it.
  - A repos entry without origin is refused, naming the repo.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.2 Version folders, `epc` from anywhere

- **Feature**: 4, `feat/workspaces`.
- **Goal**: the installed `epc` is a thin launcher: it finds the workspace, picks the kit
  version a command runs, fetches that version once into the workspace and runs its
  `bin/epc`. It acts the same wherever it is called, and reads no kit copy inside a checkout.
  - The workspace is found by walking up from the current directory (task 4.1). Path
    arguments are relative to the current directory.
  - The version: `epc hook` runs the version pinned by the `epicycle.json` of the checkout
    holding the current directory, else the workspace's; every other command runs the version
    `<ws>/epicycle.json` pins. `clone` and `convert`, and every command outside a workspace,
    run the newest release from the launcher's own cache (`EPICYCLE_CACHE`).
  - A version folder, `<ws>/.epicycle/<version>/`, holds the release's whole tree. The
    launcher fetches a missing one: it resolves the release, refuses a commit other than the
    pin's `commit`, writes the tree under a temporary name and renames it into place. A folder
    in place is never rewritten, and a later run needs no network.
  - The kit's own workspace pins `"version": "main"` with no `commit`: the launcher runs the
    primary checkout's working tree in place and fetches nothing, for every command, `clone`
    and `convert` included. A checkout of the kit itself (it holds `bin/epc`, and its
    `epicycle.json` no pin) runs its own working tree for `epc hook` and, outside a
    workspace, for every command.
  - Workspace-scoped, the same from anywhere: `repo add`, `worktree add`, `worktree remove`,
    `worktree list`, `sync`, `doctor`.
  - `install` and `update` act on the checkout holding the current directory, from any
    subfolder; outside any checkout, on the workspace (tasks 4.6 and 4.7).
  - The `check` commands, `setup` and `teardown` run from their checkout's root and `prune`
    from the primary checkout's root, wherever they were triggered.
- **Interface**: `!`. Consumer edit: upgrade the launcher (`pipx upgrade epicycle`); `epc`
  runs a checkout's pinned version only inside a workspace (`epc convert`).
- **Repo**: kit. Files: `packaging/epicycle_bootstrap.py`, `bin/epc`, `lib/epicycle/`,
  `tests/test_bootstrap.py`, `tests/`.
- **Acceptance tests**:
  - The epc command in a subfolder of a task worktree runs the version the workspace pins.
  - The epc command fetches a pinned version missing from the workspace into its version
    folder, and runs it again without the network.
  - The epc command refuses a release whose commit differs from the pin's commit.
  - A fetch that fails midway leaves no version folder.
  - epc hook in a checkout pinned at another version than the workspace runs the checkout's
    version.
  - epc hook in a checkout holding no epicycle.json runs the workspace's version.
  - The epc command in a workspace pinned to main runs the primary checkout's working tree
    for every command, convert included.
  - epc hook in a checkout of the kit runs that checkout's working tree.
  - The epc command outside a workspace runs the newest release.
  - A path argument given in a subfolder resolves against that subfolder.
- **Check**: `./check`; the feature's merge check runs the package tests.
- **Verified by**: agent.

### 4.3 Hook shims

- **Feature**: 4, `feat/workspaces`.
- **Goal**: a repo's git hooks are shims in its common hooks dir, so one set serves every
  worktree of the repo and each checkout runs the hooks of the version it pins.
  - The shim, `.git/hooks/<name>` for each of `pre-commit`, `commit-msg`, `pre-push`,
    `post-checkout`, `post-commit` and `post-merge`: a POSIX shell script that runs
    `epc hook <name>` with git's arguments and standard input. Without `epc` on `PATH` it
    exits non-zero, naming `pipx install epicycle`.
  - `epc hook <name>` runs `hooks/<name>` of the version the launcher picked (task 4.2), in
    the checkout holding the current directory. In a checkout holding no `epicycle.json` it
    runs the Git LFS pass-through alone. Outside a workspace it refuses, naming
    `epc convert`.
  - One function writes the shims; `clone`, `convert`, `repo add` and `install` call it
    (tasks 4.4, 4.5, 4.7 and 4.9) where the checkout they act on holds `epicycle.json`. It
    finds the hooks dir with `git rev-parse --git-common-dir`, unsets the repo's
    `core.hooksPath` and prints the value it held, replaces Git LFS's own hook files, and
    stops at any other file under a shim's name, naming it. A rerun changes no file.
  - `pre-commit`'s verification (task 1.2) gains the shims: each one present with the
    pinned version's text, and no `core.hooksPath` set.
  - `post-checkout`'s hand-off to a new worktree's own copy goes.
- **Interface**: `!`. Consumer edit: none in files; every developer installs `epc`, and a
  clone's `core.hooksPath` goes at its next `epc convert` or `epc install`.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/` (`hooks.py`, `check.py`), `hooks/`,
  `tests/`.
- **Acceptance tests**:
  - A commit in a workspace checkout runs the pre-commit of the version that checkout pins.
  - Two worktrees of one repo pinned at different versions each run their own version's
    hooks through the same shims.
  - A worktree made with git worktree add runs the hooks with no further step.
  - A shim without epc on PATH refuses, naming the install.
  - epc hook outside a workspace refuses, naming epc convert.
  - epc hook in a checkout holding no epicycle.json runs the Git LFS pass-through and no
    check.
  - Writing the shims unsets core.hooksPath and prints the value it held.
  - Writing the shims replaces Git LFS's hook files and stops at another hook file, naming
    it.
  - Writing the shims a second time changes no file.
  - pre-commit refuses a commit in a repo with a missing or edited shim.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.4 Clone

- **Feature**: 4, `feat/workspaces`.
- **Goal**: `epc clone <url> [<path>]`, run outside a workspace, builds a workspace of one
  repo: it creates `<path>` (default: the repo's name, as `git clone` names it), clones into
  `<path>/main`, writes `<path>/epicycle.json` with the repo under `repos` and the
  workspace's pin (the repo's pin where it has one, else the newest release), places that
  version's folder and runs `setup`. It writes the shims in a repo holding its own
  `epicycle.json`; any other keeps its own git hooks, the workspace config serving its
  commands. A rerun keeps the checkout and the workspace config.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc clone builds a workspace from a bare remote with the primary checkout at main and
    the repo in the workspace config.
  - epc clone pins the workspace at the repo's version and leaves that version's folder in
    place.
  - epc clone of a repo holding no epicycle.json pins the workspace at the newest release.
  - epc clone runs the repo's setup in the primary checkout and writes the shims.
  - epc clone of a repo holding no epicycle.json writes no shim and leaves its
    core.hooksPath alone.
  - epc clone inside a workspace refuses, naming epc repo add.
  - A second clone changes no file.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.5 Convert

- **Feature**: 4, `feat/workspaces`.
- **Goal**: `epc convert [<path>]` turns the checkout holding `<path>` (default: the current
  directory) into a workspace in place, from anywhere inside it.
  - The checkout's folder becomes the workspace and the checkout moves to its `main`,
    carrying all it holds (uncommitted and git-ignored files, stashes, local branches, local
    config). It runs `git worktree repair`, lists the linked worktrees, which stay where they
    are, writes the workspace config, pins the workspace and places its version's folder as
    `clone` does, writes the shims in a repo holding its own `epicycle.json` and runs
    `setup`.
  - The kit's own checkout converts into a workspace pinned to `main` (task 4.2).
  - A folder of checkouts converts into a workspace, each at `<path>/main/<repo>`.
  - A repo without `epicycle.json` converts the same way, its git hooks left alone.
  - A fresh clone converts with `epc convert .`: a cloud environment's setup script runs it,
    and sessions opened at that path find the workspace.
  - It refuses a checkout mid-rebase or mid-merge or with a locked worktree, warns of
    processes holding the folder, and prints what moved and what the user updates by hand:
    absolute paths in scripts and aliases, editor settings naming the old repo root.
    Sessions opened at the workspace keep their path, so their Claude Code memory folder
    stays valid.
  - A rerun keeps the checkouts and the workspace config.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc convert called from a subfolder converts the checkout holding it.
  - epc convert moves a checkout into its workspace keeping uncommitted, ignored and
    stashed work and its local branches.
  - epc convert repairs and lists the linked worktrees, leaving them in place.
  - epc convert turns a folder of checkouts into a several-repo workspace.
  - epc convert refuses a checkout in the middle of a rebase.
  - epc convert of the kit's own checkout pins the workspace to main and fetches nothing.
  - epc convert of a repo holding epicycle.json writes the shims and unsets its
    core.hooksPath.
  - epc convert builds a workspace from a repo holding no epicycle.json and leaves its
    git hooks alone.
  - A second convert changes no file.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.6 The workspace as the agent harness

- **Feature**: 4, `feat/workspaces`.
- **Goal**: sessions opened at a workspace load the kit and each repo's knowledge from the
  workspace root. `clone`, `convert`, `repo add`, and `install` and `update` at the workspace
  write, and a rerun refreshes:
  - `AGENTS.md`, a kit `workspace` block stating the layout and importing each primary
    checkout's `AGENTS.md`, the user's text kept outside it; `CLAUDE.md` importing
    `AGENTS.md`;
  - `.claude/settings.json` and `.codex/hooks.json` with the guard hook, its command
    `epc guard`, and the deny and ask entries, the user's own entries kept;
  - links from `.claude/skills`, `.agents/skills` and `.claude/agents` to the skills and
    agents of the workspace's pinned version folder, and to each repo's own, as the same
    folders of its primary checkout hold them, a name two repos share left out;
    `.codex/agents/<name>.toml` for each kit agent (task 3.2), and a link to each Codex agent
    a repo owns;
  - `.ignore` and `.gitignore` hiding `.tasks/`; `.vscode/settings.json` making Source
    Control find the primary checkouts and feature worktrees and skip `.tasks/`.

  `epc guard` reads a hook payload on standard input, or `--cwd <dir> -- <command>`, as
  `bin/guard-git-command` does. Its rules apply to a target inside a workspace, found by the
  layout's reverse function, in place of a checkout holding `.epicycle/`.
  `epc update` at the workspace root moves the workspace's pin, fetches that version's folder
  and repoints the links; it leaves each repo's pin. In a workspace pinned to `main` the
  links point into the primary checkout.
- **Interface**: `!`. Consumer edit: sessions open at the workspace folder; an agent hook
  calling `guard-git-command` calls `epc guard`.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/` (`guard.py` among them),
  `blocks/workspace.md`, `tests/`.
- **Acceptance tests**:
  - The workspace's guard hook judges a command targeting a feature worktree from a session
    in the workspace.
  - epc guard given --cwd and a command judges it as it judges the same hook payload.
  - epc guard passes every command whose target sits outside a workspace.
  - The workspace links the kit's skills and agents from its pinned version folder and a
    repo's own skill from its primary checkout.
  - A skill name two repos share is left out of the workspace's links.
  - epc update at the workspace root moves the workspace's pin, repoints the links and
    leaves each repo's pin.
  - The links of a workspace pinned to main point into its primary checkout.
  - A second install keeps the user's text in the workspace AGENTS.md and the user's entries
    in its settings.
  - The workspace holds a Codex agent for each kit agent and a link to a repo's own.
  - The workspace's ignore files hide .tasks.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.7 No kit copy in a repo

- **Feature**: 4, `feat/workspaces`.
- **Goal**: a repo holds `epicycle.json`, the conventions block in `AGENTS.md` and a
  `CLAUDE.md` importing it, and nothing else of the kit (Config). `install` and `update` act
  on the checkout holding the current directory, inside a workspace; outside one they
  refuse, naming `epc convert`.
  - `epc install [<version>]` writes the pin (the given version, else the pinned one, else
    the workspace's), fills the marked blocks from that version folder's `blocks/`, adds the
    conventions block to `AGENTS.md` and writes the shims (task 4.3). It copies nothing,
    links nothing, and writes no agent settings and no `core.hooksPath`.
  - `epc update [<version>]` moves the pin to the newest release, or the given one, fetching
    its version folder, refills the blocks and prints the release notes since the old pin.
  - `--from <kit checkout>` goes: a workspace pinned to `main` runs a working tree, and the
    tests name their releases with `EPICYCLE_REMOTE` and `EPICYCLE_ARCHIVE`.
  - The kit's own repo drops its `.epicycle` link, its links to kit skills and agents, the
    guard hook and the deny and ask entries of `.claude/settings.json`, and
    `.codex/hooks.json`. The link to its own verify skill stays.
  - `tests/test-distribution` builds its fixture consumers as workspaces.
- **Interface**: `!`. Consumer edit: delete `.epicycle/`, the links to kit skills and
  agents, the guard entries in `.claude/settings.json` and `.codex/hooks.json`, and the
  formatter ignore for `.epicycle/`; a script reading `.epicycle/lib/` or `.epicycle/bin/`
  calls an `epc` command instead (`epc hook <name>`, `epc guard`, `epc doctor`); the
  checkout joins a workspace (`epc convert`).
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `.epicycle`, `.claude/`, `.agents/`,
  `.codex/`, `README.md`, `DEVELOPMENT.md`, `tests/` (`tests/test-distribution` among them).
- **Acceptance tests**:
  - epc install in a workspace checkout writes the pin, the conventions block and the shims.
  - epc install leaves no .epicycle folder, kit link, agent setting or core.hooksPath in
    the checkout.
  - epc install without a version pins the workspace's version in a checkout holding no
    pin.
  - epc update moves a checkout's pin, refills its blocks from the new version's folder and
    prints the release notes since the old pin.
  - epc update fetches the new version's folder and leaves the old one in place.
  - epc install outside a workspace refuses, naming epc convert.
  - The kit's own checkout holds no .epicycle link and no link to a kit skill or agent.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.8 Doctor in a workspace

- **Feature**: 4, `feat/workspaces`.
- **Goal**: `epc doctor` has one scope, the workspace, from anywhere in it; outside a
  workspace it refuses, naming `epc convert`. It covers:
  - the workspace's config, its pin and that version's folder, and its harness files (task
    4.6);
  - each repo's primary checkout: its config and pin, its marked blocks against its pinned
    version's `blocks/`, its `CLAUDE.md` import, and its shims where it holds
    `epicycle.json`;
  - each repo pinned at another version than the workspace;
  - each version folder no pin names, counting the pin of every checkout in the workspace
    (primaries, feature and task worktrees and peers, of every repo) and the workspace's
    own;
  - each leftover of the copy in a primary checkout, with its new home: `.epicycle/`, a
    link to a kit skill or agent, a guard entry in its agent settings, `core.hooksPath`.

  It leaves feature and task worktrees to their own `pre-commit` verification (tasks 1.2
  and 4.3).
- **Interface**: `!`. Consumer edit: none in files; `epc doctor` runs inside a workspace.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc doctor passes in a workspace epc clone just built.
  - epc doctor in a workspace names a missing link and an edited settings entry.
  - epc doctor names a repo pinned at another version than the workspace.
  - epc doctor names a version folder no checkout and not the workspace pins, and none
    that a task worktree alone pins.
  - epc doctor names a missing shim in a repo holding epicycle.json.
  - epc doctor names a leftover .epicycle folder, kit link, guard entry and core.hooksPath
    in a primary checkout, each with its new home.
  - epc doctor called in a task worktree reports what it reports at the workspace root.
  - epc doctor passes while a task worktree's marked block differs from its pinned
    version's.
  - epc doctor passes in a workspace pinned to main.
  - epc doctor outside a workspace refuses, naming epc convert.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.9 Repo add

- **Feature**: 4, `feat/workspaces`.
- **Goal**: `epc repo add <url> [<name>]` adds a repo to a workspace: it clones into the
  primary folder, adds the repo to `repos`, writes the shims where the repo holds its own
  `epicycle.json`, runs `setup` and refreshes the workspace files. Adding a second repo
  migrates the one-repo layout first: the primary checkout moves to `<ws>/main/<repo>` and
  each feature and task worktree one level down, by renames that roll back on any failure,
  then `git worktree repair`. The new repo is cloned and its config and hooks checked before
  anything moves. When checkouts move, it refuses beforehand a checkout holding a rebase or
  merge in progress, a locked worktree or a moving worktree with checked-out submodules; a
  repo joining a several-repo workspace moves none.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc repo add to a one-repo workspace moves the primary checkout and its feature and
    task worktrees one level down, each keeping its uncommitted work.
  - epc repo add clones the new repo beside the first and lists it in the workspace
    config.
  - epc repo add writes the shims in a new repo holding epicycle.json.
  - epc repo add to a several-repo workspace moves no checkout.
  - epc repo add refuses a workspace with a rebase in progress.
  - git worktree list resolves every moved worktree after the migration.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.11 One layout, remotes

- **Feature**: 4, `feat/workspaces`.
- **Goal**: every workspace takes one layout, and a repo's entry holds its remotes (Workspaces,
  Config).
  - The layout puts each checkout under the repo's name, one repo or several:
    `<ws>/main/<repo>`, `<ws>/<branch folder>/<repo>`,
    `<ws>/.tasks/<branch folder>/<task>/<repo>`. The path function, its reverse, `clone`,
    `convert`, `repo add`, the harness (`AGENTS.md` importing `main/<repo>/AGENTS.md`, the
    links, the editor settings), `doctor` and the guard follow it. `repo add` moves no
    checkout: the one-repo migration goes, with its refusals.
  - A workspace is a folder, itself no checkout, whose `epicycle.json` holds `repos`; `repos`
    may be empty, and a listed primary checkout may be absent. Inside another git checkout it
    holds a listed primary checkout, so a committed fixture is no workspace.
  - A repos entry holds `remotes`, remote name to URL, `origin` required, in place of
    `origin`. `clone` and `repo add` write `origin`; `convert` writes each remote of the
    checkout.
  - Repo names follow Config: the character set, and the refusals of names equal ignoring
    case, a repeated name and a shared `origin`.
  - The launcher ships the layout module (task 4.2), so all of this lands before `v0.2.0`.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `packaging/`, `blocks/workspace.md`,
  `README.md`, `DEVELOPMENT.md`, `AGENTS.md`, `tests/`.
- **Acceptance tests**:
  - The layout puts a one-repo workspace's checkouts under the repo's name.
  - The layout finds a workspace whose repos are empty or whose primary checkouts are absent.
  - A repos entry without remotes.origin is refused, naming the repo.
  - A repo name holding a character outside letters, digits, dot, underscore and hyphen is
    refused.
  - Two repo names equal ignoring case are refused.
  - A workspace config repeating a repo name is refused.
  - Two repos with one origin are refused.
  - epc clone puts the primary checkout at main under the repo's name and records its origin
    under remotes.
  - epc convert records each remote of the checkout.
  - epc repo add to a one-repo workspace moves no checkout.
  - The workspace AGENTS.md imports each repo's AGENTS.md under main.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.12 Convert fixes

- **Feature**: 4, `feat/workspaces`.
- **Goal**: `convert` refuses a bare repo and names a linked worktree's branch folder under
  the reftable ref format.
  - A repo whose `core.bare` is true is refused before anything moves, named a bare repo:
    a bare repo at `<proj>/.git` holding linked worktrees, a bare clone, and a `.git` file
    naming a bare repo, converted alone or held in a folder of checkouts. Git reads
    `core.bare`, so a `config.worktree` under `extensions.worktreeConfig` counts.
  - Under reftable each worktree's `HEAD` file is the stub `ref: refs/heads/.invalid`. The
    layout reads files alone and takes the stub for no branch; `convert` and the refusal of
    `epc hook` outside a workspace read the branch with git, so the `git worktree move` they
    name reaches the branch folder.
- **Repo**: kit. Files: `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc convert refuses a repo whose core.bare is true in its config or its config.worktree,
    naming it a bare repo before anything moves.
  - epc convert refuses a bare clone and a checkout whose .git file names a bare repo, alone
    or in a folder of checkouts, naming each a bare repo.
  - epc convert names the branch folder of a linked worktree outside the workspace under the
    reftable ref format.
  - The layout reads no branch from the HEAD file of a reftable worktree.
  - epc hook in a linked worktree outside its primary's workspace refuses naming the move
    under the reftable ref format.
- **Check**: `./check`.
- **Verified by**: agent.

### 4.13 Milestone fixes

- **Feature**: 4, `feat/workspaces`.
- **Goal**: the fixes of feature 4's milestone review.
  - The `git worktree move` that `convert` and the refusal of `epc hook` name runs as
    printed: it makes the branch folder first and runs through the primary checkout,
    `mkdir -p <ws>/<branch folder> && git -C <primary> worktree move <checkout> <ws>/<branch folder>/<repo>`.
  - Deliver's worktree commands, run in the primary checkout, follow the layout: features at
    `../../<branch folder>/<repo>`, tasks at `../../.tasks/<branch folder>/<task>/<repo>`.
  - `doctor` names the `epc repo add <origin> <repo>` that restores a listed repo's missing
    primary checkout.
  - `convert` names, among the hand-updates, each remote whose URL is a relative path, with
    the path it named before the move.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `skills/deliver/SKILL.md`, `tests/`.
- **Acceptance tests**:
  - The printed move of a linked worktree outside its workspace places it as a feature.
  - epc doctor names the epc repo add that restores a missing primary checkout.
  - epc convert names each relative remote URL with the path it named before the move.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.1 Worktree add

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: `epc worktree add` builds feature and task worktrees at the layout's paths (task
  4.1) and runs each checkout's `setup`.
  - `epc worktree add <branch> [--base <ref>] [--repo <name>]… [--plan <doc>]`: a
    feature worktree in each named repo; without `--repo`, the repo holding the current
    directory, and at the root of a workspace of several repos `--repo` is required. After a fetch, a
    new branch is created explicitly from its base,
    `git worktree add --no-track -b <branch> <path> <base>`, the base `origin/<default
    branch>` unless given; a name already on that repo's remote is refused. An existing local
    branch is taken as it is. A later call adds another repo to the feature's folder.
  - `epc worktree add --task <task> <feature branch> [--repo <name>]`: a task worktree on
    the new branch `task/<feature branch>/<task>`, created from the feature branch's head.
  - A feature's `worktree add` writes, with `git config`, `branch.<branch>.epicycleBase`,
    the base's branch name (the default branch, or the parent feature's branch),
    `branch.<branch>.epicycleStart`, the commit the new branch was created from, and
    `branch.<branch>.epicyclePlan`, the `--plan` path (Workspaces). The kit writes no
    per-worktree config.
  - Each runs `setup` and prints the path. Git's own worktree name is the branch folder; a
    task's adds the task.
  - Outside a workspace it refuses, naming `epc convert`.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc worktree add puts a feature worktree under the branch folder, on a branch created
    from origin's default branch.
  - epc worktree add in a several-repo workspace puts each named repo's worktree under
    the branch folder.
  - epc worktree add refuses a new branch whose name the remote already holds.
  - epc worktree add takes an existing local branch as it is.
  - epc worktree add --task creates the task branch from the feature head under .tasks.
  - epc worktree add writes the feature's base, start commit and plan doc to its branch config.
  - A feature's base and plan survive git branch -m and go with git branch -D.
  - epc worktree add runs setup in the new worktree, from the repo's own config or the
    workspace's entry.
  - epc worktree add names git's worktree after the branch folder.
  - A failing setup leaves the worktree in place and exits non-zero.
  - epc worktree add without --repo takes the repo holding the current directory, and
    refuses at the root of a workspace of several repos.
  - epc worktree add outside a workspace refuses, naming epc convert.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.2 Worktree remove

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: `epc worktree remove <branch>` removes a feature folder, and `--task <task>
  <feature branch>` a task folder, each named by branch. It refuses a worktree with
  uncommitted changes; a feature branch holding commits outside `origin/<default branch>` and
  its base (`branch.<name>.epicycleBase`); a task worktree whose `HEAD` sits outside its
  feature branch (the task has yet to land). It runs `teardown` in each checkout, a non-zero exit keeping the
  folder and reporting it, then removes each worktree, its branch (a landed task branch by
  `git branch -D`: a squash leaves it unmerged) and the folders left empty. A feature's branch
  config goes with its branch. Outside a workspace it refuses, naming `epc convert`.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc worktree remove runs teardown, then removes a feature worktree and its merged
    branch.
  - epc worktree remove removes a landed task worktree, its task branch and its empty
    parent folders.
  - epc worktree remove keeps a worktree whose teardown fails.
  - epc worktree remove refuses a worktree with uncommitted changes.
  - epc worktree remove refuses a feature branch holding unmerged commits.
  - epc worktree remove removes a feature whose commits its stacked base holds.
  - epc worktree remove leaves no epicycle key of the feature's branch in git config.
  - epc worktree remove refuses a task that has yet to land.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.3 Every repo in every folder

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: `worktree add` and `repo add` fill every feature and task folder with every repo
  of the workspace, as peers (Workspaces), so `../<repo>` resolves.
  - `worktree add <branch>` fills the feature folder: the named repos on the branch, every
    other repo as a peer at `origin/<default branch>`, added with `git worktree add --detach
    --lock --reason "epicycle peer" <path> <rev>`, with its `setup` run.
  - `--peers <name>,…` limits the peers to a subset, and `--peers none` leaves them out; the
    agent uses it at its judgement, where a feature's check reads no other repo.
    `branch.<branch>.epicyclePeers` holds the choice, and its task folders follow it.
  - A later `worktree add <branch> --repo <name>` unlocks the clean peer of that repo and
    puts it on the feature's branch.
  - `worktree add --task` fills the task folder: the task's repo on the task branch, each
    other repo of the feature folder as a peer detached at the feature folder's `HEAD` for
    it, with its `setup` run.
  - `repo add` gives each feature and task folder made with the default a peer of the new
    repo, and leaves a folder made with `--peers` as it is.
  - `worktree remove` runs each peer's `teardown`, unlocks it (`git worktree unlock`) and
    removes it with its folder; a peer with uncommitted changes is refused as any worktree.
  - A repo with no `check` in its own config or the workspace's serves as a peer alone:
    `--repo` refuses it.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc worktree add in a several-repo workspace puts each unnamed repo in the feature
    folder, detached at origin's default branch, locked with the reason epicycle peer, and
    runs its setup.
  - epc worktree add --task fills the task folder with the feature folder's other repos
    at the feature folder's heads, locked as peers.
  - A sibling path from a task worktree resolves to the task folder's own checkout.
  - epc worktree add puts a clean peer on the feature's branch and unlocks it.
  - epc worktree add --peers fills the folder with the named peers alone, writes the choice
    to the branch config, and its task folders follow.
  - epc repo add gives each open folder made with the default a peer of the new repo and
    leaves a folder made with --peers none as it is.
  - epc worktree remove unlocks and removes a feature folder's peers after their teardown.
  - epc worktree add --repo refuses a repo without a check.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.4 Sync

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: `epc sync`, which deliver runs at the start of each session and after the user
  merges a PR, and the user at will. For each repo it
  fetches and fast-forwards the primary checkout to its upstream. It moves each clean peer of
  an open feature to `origin/<default branch>`. It removes each feature folder whose branches
  all merged, into `origin/<default branch>` or into the base `branch.<name>.epicycleBase`
  names as the remote holds it, with its peers and its landed task folders (`remove`'s
  refusals, `teardown` and the peer unlock apply). A fresh feature, its branch still at
  `branch.<name>.epicycleStart`, stays, and so does a feature branch without `epicycleStart`.
  It then deletes each version folder no pin names,
  counting the pin of every checkout left in the workspace (primaries, feature and task
  worktrees and peers, of every repo) and the workspace's own. It ends by running each repo's
  `prune` once, from its primary checkout's root. Folders the layout leaves unnamed and worktrees with
  uncommitted changes stay. A fetch or fast-forward that fails (no remote, no upstream, a
  conflict with uncommitted changes) is reported, and the removals still run against the local
  refs.
  - `sync` opens with `git worktree repair` in each primary checkout, naming every linked
    worktree at its layout path, so a workspace moved with `mv` works again after `epc sync`.
  - `doctor` names a moved workspace: a primary's linked worktree whose admin dir names a path
    outside the workspace while the layout's folder for it holds its checkout, with the fix
    `epc sync`.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc sync fast-forwards the primary checkout and removes the folders of merged
    features.
  - epc sync keeps the folder of an unmerged feature stacked on a merged one.
  - epc sync keeps a fresh feature whose branch has no commits.
  - epc sync keeps a merged feature whose branch has no start commit.
  - epc sync keeps a several-repo feature while one of its branches is unmerged.
  - epc sync removes a merged feature's locked peers.
  - epc sync removes a stacked feature merged into its base's branch.
  - epc sync keeps a worktree outside the layout, merged branch included.
  - epc sync keeps a merged worktree with uncommitted changes.
  - epc sync keeps the primary checkout's uncommitted changes and reports a conflicting
    fast-forward.
  - epc sync moves a clean peer to origin's default branch.
  - epc sync without a remote removes worktrees merged into the local branch.
  - epc sync deletes a version folder no checkout and not the workspace pins.
  - epc sync keeps a version folder a task worktree or a peer alone pins, and the one the
    workspace pins.
  - epc sync runs each repo's prune in its primary checkout after the removals.
  - epc sync repairs every worktree of a workspace moved to another folder.
  - epc doctor in a moved workspace names epc sync.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.5 Worktree squash

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: `epc worktree squash <task>` lands a reviewed task on its feature branch as one commit, the
  sequence deliver spelled out in plain git. In the task worktree it detaches at the feature
  branch's head, squashes the task branch with `git merge --squash`, and commits with the
  task's summary and the trailer `Task: <n>` (pre-commit runs `check.commit`). It then
  fast-forwards the feature worktree to that commit, pushes the feature branch, and removes
  the task folder, its peers unlocked, and the task branch (`epc worktree remove`). The
  detached task worktree stays a task by its path. It prints each git command that changes a
  ref, the index or a worktree. When the feature branch moved under the task (a rebased
  GitHub stack), it reapplies the task's net diff onto the new head with
  `git apply --3way --index`. On either path it refuses unless the landed diff matches the
  task's. A conflict or a failed check leaves the
  feature branch unchanged and names the next step: merge the feature branch into the task
  branch, fix it there, land again.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `README.md`, `tests/`.
- **Acceptance tests**:
  - epc worktree squash makes a task one commit on its feature branch with its Task trailer.
  - epc worktree squash pushes the feature branch and removes the task worktree and its branch.
  - epc worktree squash removes the task folder's locked peers.
  - epc worktree squash prints each git command that changes a ref, the index or a worktree.
  - epc worktree squash reapplies a task onto a feature branch rebased under it.
  - epc worktree squash refuses a reapplied task whose diff differs from the task's.
  - epc worktree squash leaves the feature branch unchanged when the squash conflicts.
  - epc worktree squash leaves the feature branch unchanged when the check fails.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.6 Several repos per command

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: commands take several repos, paths, branches or PRs at once, and `sync` brings
  the disk to the workspace config (Workspaces, Config).
  - `epc init [<dir>]` writes an empty workspace at `<dir>` (default: the current
    directory): `epicycle.json` with empty `repos` and the newest release's pin, its version
    folder and the harness. It refuses inside a workspace or a checkout.
  - `epc repo add [<name>=]<url>...` clones every repo and checks its config and hooks before
    listing any; one failure removes the clones and lists none. Each takes its name (Config),
    `remotes.origin`, its shims, its `setup` and its peers (task 5.3); the harness is
    refreshed once.
  - `epc clone [<name>=]<url>... [--dir <dir>]` runs `init` at `<dir>`, then `repo add`. `<dir>`
    defaults to the repo's name with one URL and is required with several. Inside a workspace
    it refuses, naming `epc repo add`. A rerun keeps the checkouts and the config.
  - `epc convert [[<name>=]<path>...] [--dir <dir>] [--dry-run]`: one path converts as task
    4.5 states. Several join one workspace at `<dir>`, defaulting to their common parent when
    each checkout sits directly in it; the parent's other checkouts stay. A `<dir>` holding a
    workspace adds the checkouts to it. Every refusal, a move across filesystems among them,
    comes before anything moves, and a failed move puts every checkout back.
  - The convert is a plan built first: every rename with its final path, every refusal with
    its fix, the by-hand updates. `--dry-run` prints the whole plan, changes nothing, fetches
    nothing, and exits 1 where a refusal stands; a real run prints it, then executes it.
  - `-t` becomes `--dir` on `clone` and `convert`.
  - `epc sync` clones each repo the config lists and the disk lacks, with its `setup`,
    shims and peers, and adds each remote the config lists and a primary lacks. It reports a
    remote whose URL differs and a remote or checkout the config omits, and changes neither.
  - `epc worktree remove <branch>...` checks every branch against task 5.2's refusals before
    removing any.
  - `--repo <name>,…` beside the repeated `--repo` on `worktree add`.
  - `epc watch --pr [<repo>#]<n>...` watches PRs of several repos; a bare number names the
    checkout's repo.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `packaging/`, `README.md`, `tests/`.
- **Acceptance tests**:
  - epc init builds an empty workspace with its pin and harness.
  - epc init inside a workspace refuses.
  - epc repo add clones several repos and lists each in the workspace config.
  - epc repo add takes the name before an equals sign.
  - epc repo add refuses a name the workspace holds, suggesting the owner-prefixed name.
  - epc repo add with one failing repo lists none and leaves no clone.
  - epc clone of several URLs builds one workspace holding each.
  - epc clone of several URLs without --dir refuses.
  - epc convert of several checkouts in one folder makes it a workspace holding them and
    leaves its other checkouts in place.
  - epc convert --dir at an existing workspace adds the checkouts to it.
  - epc convert --dry-run prints each move, each refusal with its fix and the by-hand updates,
    and changes no file.
  - epc sync clones a repo the config lists and the disk lacks.
  - epc sync adds a remote the config lists and reports one whose URL differs.
  - epc sync reports a checkout the config omits and leaves it in place.
  - epc worktree remove of several branches removes none when one is refused.
  - epc worktree add takes a comma-separated --repo.
  - epc watch wakes on a PR of another repo of the workspace.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.7 Convert places worktrees

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: `epc convert --worktrees` moves every linked worktree into the layout, so any setup
  with one working primary converts whole. It builds on 5.6's plan and rollback.
  - Every linked worktree outside its layout place is a feature, at
    `<ws>/<branch folder>/<repo>`; convert detects no tasks. A worktree at its layout place
    stays, a peer included. A worktree inside the primary's tree travels with the primary, then
    moves out to its place.
  - Without `--worktrees`, a setup holding a linked worktree outside its layout place, or a bare
    repo, is refused: the refusal warns that the worktrees move and prints the plan
    `epc convert --worktrees` would run.
  - A worktree that cannot move refuses the whole convert before anything moves, each reason
    named with its fix: detached (`git -C <path> switch -c <branch>`), locked, mid-rebase,
    merge, bisect, cherry-pick or revert, holding checked-out submodules, missing on disk
    (prunable), on another filesystem, its place taken (an existing path, a kept folder such as
    `main`, two branches sharing one folder, compared ignoring case). Convert prunes, unlocks
    and switches nothing itself.
  - The moves are renames, journaled with the primaries' and rolled back together; then one
    `git worktree repair <every linked worktree's path>` in each primary, and a check that
    `git worktree list --porcelain` names each moved worktree at its place, none prunable.
    Folders the moves emptied are removed. `checkout.setup` runs in each moved worktree.
  - Convert writes no base. It prints, per feature, a suggested `epicycleBase` with its
    `git config branch.<branch>.epicycleBase <base>` command: the default branch, or the
    other feature whose head is the nearest ancestor of the feature's; and the matching
    `epicycleStart`, the merge base of the branch and that base. An unset base reads as the
    default branch; without `epicycleStart` `sync` keeps the feature.
  - Inside a workspace, convert makes no new checkouts and prints that the folder is already
    the workspace; with `--worktrees` it adopts the strays, its repos' linked worktrees outside
    the layout. A folder inside a workspace that is no checkout of it, or a folder holding one,
    is refused, named. `--dir <ws>` adds checkouts from outside, their worktrees with
    `--worktrees`.
  - The README gains "Converting an existing setup" with an agent prompt: start from
    `epc convert --dry-run`, change nothing until the user agrees to the plan, set the bases
    the user confirms, end with `epc doctor`.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/`, `README.md`, `tests/`.
- **Acceptance tests**:
  - epc convert without --worktrees refuses a checkout with a linked worktree outside the
    layout, printing the plan and naming --worktrees.
  - epc convert --worktrees moves a sibling worktree to its branch folder, keeping
    uncommitted and ignored files.
  - epc convert --worktrees moves a worktree inside the primary's tree to its branch folder.
  - epc convert --worktrees places a worktree on a task branch as a feature.
  - epc convert --worktrees refuses a detached worktree, naming git switch -c.
  - epc convert --worktrees refuses a locked, a mid-rebase and a missing worktree, each with
    its fix, before anything moves.
  - epc convert --worktrees refuses two worktrees whose branches share a folder.
  - epc convert --worktrees keeps each worktree working where the repo links worktrees by
    relative paths.
  - epc convert --worktrees runs setup in each moved worktree.
  - epc convert --worktrees prints a suggested base for each feature with its git config
    command and writes none.
  - A failed worktree move puts every checkout and worktree back.
  - epc convert removes a folder its moves emptied.
  - epc convert in a workspace prints that it is already the workspace and changes nothing.
  - epc convert --worktrees in a workspace moves a worktree outside it to its place and leaves
    peers where they are.
  - epc convert of a folder inside a workspace that is no checkout of it refuses, naming it.
  - epc convert --dir at a workspace with --worktrees brings a checkout's worktrees with it.
  - epc convert --dry-run --worktrees prints each worktree move and suggested base and changes
    no file.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.8 Convert a bare repo

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: `epc convert --worktrees` turns a bare repo into a primary at `<ws>/main/<repo>`,
  replacing task 4.12's refusal. A milestone of its own: a senior-tier review of this task
  alone at its landing.
  - A bare repo holding linked worktrees (a bare `<proj>/.git`, or `.bare` with a `.git`
    pointer file): the worktree on the default branch (`origin/HEAD`, else the bare `HEAD`'s
    branch) folds into the primary, keeping staged, unstaged and untracked work: its folder
    moves to `main/<repo>`, its admin dir's index becomes the repo's, the common dir moves to
    `main/<repo>/.git`, `core.bare` goes false (in `config.worktree` where
    `extensions.worktreeConfig` puts it there), `HEAD` takes the worktree's branch, the other
    worktrees are repaired, and the folded worktree's admin dir goes last. Every step before
    the last reverses.
  - Where no worktree holds the default branch, a fresh primary: the common dir moves to an
    empty `main/<repo>`, `core.bare` goes false and `git reset --hard` fills the tree. Where a
    worktree holds that branch but cannot fold, the fresh primary is refused, since the branch
    would be checked out twice. An unknown or unborn default branch is refused.
  - A fold is refused where the worktree's admin dir holds `config.worktree`,
    `info/sparse-checkout`, `modules/`, an operation in progress, or refs under
    `refs/worktree`, `refs/bisect` or `refs/rewritten`.
  - A plain bare clone (`repo.git`) converts in place, `repo.git/main/repo`; `--dir` puts
    the workspace elsewhere.
  - A bare clone lacks `remote.origin.fetch`: convert sets
    `+refs/heads/*:refs/remotes/origin/*`, fetches and runs `git remote set-head origin -a`;
    offline it warns and leaves them to `epc sync`.
  - A mirror clone and a repo with `core.worktree` set are refused.
  - The other worktrees then move as task 5.7 states.
- **Repo**: kit. Files: `lib/epicycle/`, `README.md`, `tests/`.
- **Acceptance tests**:
  - epc convert refuses a bare repo without --worktrees, naming the flag.
  - epc convert --worktrees folds the worktree on the default branch into the primary,
    keeping staged, unstaged and untracked work.
  - epc convert --worktrees builds a fresh primary where no worktree holds the default branch.
  - epc convert --worktrees refuses a fresh primary where a worktree that cannot fold holds
    the default branch.
  - epc convert --worktrees folds a bare repo under the reftable format and under
    extensions.worktreeConfig.
  - epc convert --worktrees refuses a fold of a worktree holding sparse-checkout or
    per-worktree config.
  - epc convert --worktrees converts a plain bare clone in place and sets its origin fetch
    refspec.
  - epc convert refuses a mirror clone.
  - A failed fold leaves the bare repo and its worktrees as they were.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.9 Milestone fixes

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: the fixes of task 5.8's milestone review.
  - Convert parks every bare repo's common dir before any worktree moves, so no move lands
    inside a repo that moves after it: a plain bare clone with a linked worktree converts in
    place, and a fold's target inside a moving worktree converts. The journal's steps each
    carry their undo and a label, and rollback is one loop. The check that git lists each
    moved worktree at its place runs inside the journal, so a failure there rolls back.
  - A fold takes a worktree's admin dir only where it holds known-inert entries (`HEAD`,
    `ORIG_HEAD`, `FETCH_HEAD`, `AUTO_MERGE`, `COMMIT_EDITMSG`, `index`, `logs`, `commondir`,
    `gitdir`, empty refs); anything else, `sequencer/` and a split index's `sharedindex.*` among
    them, refuses the fold before anything moves, naming its fix.
  - An origin fetch refspec whose destination can match `refs/heads/*` (`refs/*`,
    `refs/heads/<x>`) is refused like a mirror clone.
  - Every git call on a bare repo runs through `--git-dir=<common>`, so
    `safe.bareRepository=explicit` converts.
  - SIGTERM and SIGHUP roll the journal back as an interrupt does.
  - Under reftable the plan states that the folded worktree's HEAD reflog goes.
- **Repo**: kit. Files: `lib/epicycle/`, `tests/`.
- **Acceptance tests**:
  - epc convert --worktrees converts a plain bare clone in place with a linked worktree.
  - epc convert --worktrees folds a worktree into a primary place inside a moving worktree.
  - epc convert --worktrees refuses a fold of a worktree mid cherry-pick sequence.
  - epc convert --worktrees refuses a fold of a worktree with a split index, naming its fix.
  - epc convert refuses an origin fetch refspec of refs/* into refs/*.
  - epc convert --worktrees converts a bare repo under safe.bareRepository=explicit.
  - A SIGTERM during a fold leaves the bare repo and its worktrees as they were.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.10 Worktree and sync fixes

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: the worktree and sync fixes of feature 5's final review.
  - Squash feeds `git apply` and `git patch-id` the patch text as git wrote it, so a diff
    ending on a blank context line reapplies.
  - Squash checks the commit message only in a repo holding its own `epicycle.json`.
  - A checkout whose `epicycle.json` the kit refuses fails its setup or teardown as a step
    naming the checkout: `add`, `remove` and `sync` report it, exit 1 and run the rest.
  - `epc sync` gives every open feature and task folder made with the default peers the
    peers it lacks, so a `repo add` or a convert whose setup failed, and a peer removed by
    hand, are filled at the next sync.
  - Sync keeps a feature branch that tracks no upstream: a fresh feature fast-forwarded to
    its base stays.
  - `worktree remove` skips the fetch without an origin and reports a failed one, testing
    against the local refs; a folder deleted by hand goes by `git worktree remove`, leaving
    the repo's other missing worktrees registered.
  - A clash of git's worktree names between a task and a feature names the other branch;
    `add` compares branch folders ignoring case, as convert does.
  - Squash into a detached feature worktree names `git -C <path> switch <branch>`.
  - The docs state the git floor: 2.38.
- **Repo**: kit. Files: `lib/epicycle/worktree.py`, `lib/epicycle/sync.py`,
  `lib/epicycle/workspace.py` (checkout setup and teardown, `repo add`), `DEVELOPMENT.md`,
  `tests/`.
- **Acceptance tests**:
  - epc worktree squash reapplies a task whose diff ends on a blank context line.
  - epc worktree squash lands any message in a repo without its own epicycle.json.
  - epc sync reports a checkout whose epicycle.json the kit refuses and runs the rest.
  - epc sync adds the default peers a feature folder lacks.
  - epc sync keeps a fresh feature fast-forwarded to its base.
  - epc worktree remove of a feature deleted by hand keeps the other missing worktrees.
  - epc worktree squash prints each git command that changes a ref, the index or a worktree.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.11 Convert fixes

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: the convert fixes of feature 5's final review.
  - Convert refuses a worktree whose branch folder is, or sits inside, a checkout outside the
    plan, naming it, before anything moves.
  - A primary made from a bare repo tracks origin's default branch; the plan lists the step.
  - A signal held when convert's journal ends is raised, so the run stops there.
- **Repo**: kit. Files: `lib/epicycle/workspace.py` (convert), `tests/test_convert.py`.
- **Acceptance tests**:
  - epc convert --worktrees refuses a branch folder that is another checkout.
  - epc sync fast-forwards a primary that convert made from a bare clone.
  - A signal held to the end of convert's moves stops the run.
- **Check**: `./check`.
- **Verified by**: agent.

### 5.12 Final fixes

- **Feature**: 5, `feat/worktree-commands`.
- **Goal**: the fixes of feature 5's second final review.
  - The layout of new repos writes every hook shim and the harness first, then runs every
    setup, reporting the failures together: a failing setup leaves no repo without its shims.
  - `epc sync` refills a peer whose folder was deleted by hand: a peer-locked worktree
    registered at the missing target is unlocked and removed first.
  - Convert refuses a worktree whose branch folder is a checkout inside a bare repo's home
    folder converted in place; a branch folder that is the home itself converts.
  - A bare repo's default branch tracks origin's offline too, written as
    `branch.<b>.remote` and `branch.<b>.merge`.
  - The failure after convert's moves names the rerun, `epc convert`, and the setups to run
    by hand.
  - Branch folders compare ignoring case only where the disk folds case.
  - Sync reports a kept folder once.
  - A worktree-name clash reads the other branch from `git worktree list`.
- **Repo**: kit. Files: `lib/epicycle/workspace.py`, `lib/epicycle/worktree.py`,
  `lib/epicycle/sync.py`, `tests/`.
- **Acceptance tests**:
  - epc repo add writes the shims of every new repo when a setup fails.
  - epc sync refills a peer whose folder was deleted by hand.
  - epc convert --worktrees refuses a branch folder that is a checkout inside a bare repo's home.
  - epc sync fast-forwards a primary that convert made from a bare clone offline.
- **Check**: `./check`.
- **Verified by**: agent.

### 6.1 Worktree list

- **Feature**: 6, `feat/worktree-list`.
- **Goal**: the user monitors an epic from one command; the workspace's Source Control (task
  4.6) shows the same worktrees in the editor.
  - `epc worktree list` prints the primary checkouts, then each feature folder, grouped
    by the plan doc `branch.<name>.epicyclePlan` names: its branch, and per repo the path,
    the last landed task (the newest `Task:` trailer and that commit's summary), the commits
    ahead of its base (`branch.<name>.epicycleBase`) and the PR (number, draft or ready,
    base) through the provider seam (`gh`); then its peers, told by their lock, and its open
    task folders. Without `gh` or a remote, the PR column is empty.
- **Repo**: kit. Files: `bin/epc`, `lib/epicycle/` (`provider.py` among them), `README.md`,
  `tests/`.
- **Acceptance tests**:
  - epc worktree list shows a feature's last landed task and its commits ahead of the base
    its branch config names.
  - epc worktree list groups the features by the plan doc their branch config names.
  - epc worktree list shows a feature's PR from a stub gh and leaves it empty without gh.
  - epc worktree list shows each repo of a several-repo feature and marks its peers.
  - epc worktree list lists a feature's open task folders and leaves out worktrees
    outside the layout.
- **Check**: `./check`.
- **Verified by**: agent.

### 6.2 Final fixes

- **Feature**: 6, `feat/worktree-list`.
- **Goal**: the fixes of feature 6's final review.
  - The last landed task reads git's log without signature lines (`--no-show-signature`).
  - A worktree whose place names no layout folder (one repo's worktree under another repo's
    name) is left out: `sync.feature_folders` skips it, so the list and `epc sync` run.
  - Where `epicycleBase` names no branch (a stacked feature whose parent merged and went),
    the row counts against the landing branch, as `worktree remove` does.
  - An open task folder at its layout place is listed under its feature branch even where
    the feature has no folder of its own, and under the folder listed apart where its folder
    is in trouble.
  - A task worktree holding a branch other than its task branch is listed apart with its
    reason; a detached feature worktree is marked detached.
  - `layout.checkouts` skips a top-level entry that resolves outside the workspace.
  - Tasks sort by their numeric parts; the field column aligns across sections; the main
    heading reads `layout.PRIMARY`; the provider header describes the seam.
- **Repo**: kit. Files: `lib/epicycle/listing.py`, `lib/epicycle/provider.py`,
  `lib/epicycle/sync.py`, `lib/epicycle/layout.py`, `tests/`.
- **Acceptance tests**:
  - epc worktree list shows no task for a signed commit under log.showSignature.
  - epc worktree list and epc sync leave out a worktree under another repo's name.
  - epc worktree list counts a feature against the landing branch once its base is gone.
  - epc worktree list lists an open task folder whose feature has no folder.
  - epc worktree list and epc sync skip a top-level link to a folder outside the workspace.
- **Check**: `./check --full` (layout.py changes).
- **Verified by**: agent.

### 6.3 Last fixes

- **Feature**: 6, `feat/worktree-list`.
- **Goal**: the fixes of feature 6's second final review.
  - Tasks sort by their decimal parts; any other task name sorts as text, so no name stops
    the list.
  - A folder that a task worktree's task branch names is in the layout: once no local
    branch takes it (a renamed or deleted feature branch), it and its open task folders are
    listed under "checkouts in trouble" with sync's reason.
  - A feature heading with no rows is left out.
  - The usage text of `worktree list` names "checkouts in trouble" and what it holds.
- **Repo**: kit. Files: `lib/epicycle/listing.py`, `bin/epc`, `tests/`.
- **Acceptance tests**:
  - epc worktree list lists a task named by a superscript digit.
  - epc worktree list lists a task folder whose feature branch is gone under checkouts in trouble.
- **Check**: `./check`.
- **Verified by**: agent.

### 7.1 Guard for the layout

- **Feature**: 7, `feat/guard-worktrees`.
- **Goal**: the guard's rule table holds the delivery model's rules.
  - `git worktree add -b <type>/<slug>` passes from every checkout, the primary included:
    it changes no checkout's branch.
  - Everywhere: creating a branch whose name has no `/`, through `branch <x>`,
    `switch -c`/`--orphan`, `checkout -b`/`--orphan`, `worktree add -b`, `worktree add <path>`
    alone, `branch -m` or `git branch -c`/`-C`; pushing a `task/*` branch. A name holding `$`
    or a backtick is unknown and passes.
  - The primary checkout and feature worktrees: `commit`, `revert`, `cherry-pick`, `rebase`,
    `am`, `switch`, and `merge` or `pull` without `--ff-only`, beside today's discard rules;
    resuming an operation (`--abort`, `--continue`, …, `am --resolved`) and a dry run pass.
  - The layout's reverse function (task 4.1) names a checkout's kind from its place and, for
    a peer, from its lock: the `.git` file and the gitdir's `locked` file read as files, no
    git command. A peer, in a feature or a task folder, is judged as a feature worktree; its
    lock blocks no commit, so the guard's rule does. A task worktree and a worktree outside a
    workspace take the everywhere rules alone; a target the guard cannot resolve takes them
    but for the branch-name rules.
  - The guard runs for a target inside a workspace (task 4.6).
  - Accepted misses: `reset` without `--hard`, `checkout <branch>`; a target set by `cd -`,
    `$PWD`, a variable or a `pushd` rotating the stack (`pushd +1`) stays unresolved; a
    `task/*` push spelled as a refspec's right side; a push naming no task branch (`git push`,
    `HEAD`, `--all`, `--mirror`, `--branches`); a branch made by a force form (`branch -f`,
    `switch -C`, `checkout -B`, `worktree add -B`); a slashless branch where the target is
    unresolved (a scratch repo, `cd "$(mktemp -d)"`).
  - The conventions block's Git part names these rules.
- **Interface**: `!`. Consumer edit: none in files; agents commit in task worktrees alone, so
  each checkout becomes a workspace first (`epc convert`).
- **Repo**: kit. Files: `lib/epicycle/guard.py`, `blocks/`, `AGENTS.md`, `README.md`,
  `tests/test_guard.py`, `tests/test_harness.py`.
- **Acceptance tests**:
  - git switch -c, git checkout -b, git branch and git worktree add -b with a name lacking a
    slash are blocked in every checkout.
  - git branch, git checkout -b and git worktree add -b with a slashed name pass in every
    checkout, the primary included.
  - git switch -c with a slashed name passes in a task worktree.
  - git branch -m to a name lacking a slash is blocked.
  - git push of a task branch is blocked in every checkout; git push of a feature branch
    passes.
  - git commit, git revert, git cherry-pick, git rebase and git am are blocked in the primary
    checkout and in a feature worktree, and pass in a task worktree.
  - git switch, with -c and a slashed name too, is blocked in the primary checkout and in a
    feature worktree.
  - git merge --ff-only and git pull --ff-only pass in the primary checkout and in a feature
    worktree; git merge and git pull without --ff-only are blocked there.
  - git merge --abort, git rebase --continue and git cherry-pick --quit pass in the primary
    checkout.
  - git reset --hard is blocked in a feature worktree and passes in a task worktree.
  - git commit is blocked in a peer of a feature folder and of a task folder, and passes in
    the task worktree beside that peer.
  - The guard tells a peer by its lock in a task folder.
  - git commit is blocked in a feature worktree an agent detached, which stays a feature.
  - git commit passes in a linked worktree outside a workspace.
  - git -C a feature worktree merge --ff-only passes from a session in a task worktree.
  - The rules hold in a several-repo workspace's checkouts.
- **Acceptance checks**: each rule is one table row; the guard's rules run no git command,
  the `.git` file and the `locked` file being read as files.
- **Check**: `./check`.
- **Verified by**: agent.

### 7.2 Final fixes

- **Feature**: 7, `feat/guard-worktrees`.
- **Goal**: the fixes of feature 7's final review.
  - A branch name holding `$` or a backtick (`"$branch"`, `${BRANCH}`, a substitution) is
    unknown and passes the branch-name rules, as `resolve()` treats a target.
  - `pushd <dir>` moves the target as `cd` does and `popd` restores it from a stack, scoped
    like a subshell's; an unresolvable `pushd` argument leaves the target unresolved, and so
    does any other form of `pushd` or `popd`. A `popd` on an empty stack stays.
  - `git worktree add <path>` with one path and none of `-b`, `-B`, `--detach` names its new
    branch after the path's last folder, `--orphan` included: blocked everywhere, naming
    `-b <type>/<slug>`. `checkout --orphan` and `switch --orphan` take the branch-name rule.
  - The branch-name rows apply where the target resolves; an unresolved target passes them
    and takes the other everywhere rules.
  - `git am --resolved`, `-r`, `--allow-empty` and `--retry` resume; `git push --dry-run`,
    `git commit --dry-run` and `git pull --dry-run` pass.
  - `git push --all`, `--mirror` and `--branches` pass, an accepted miss.
  - The conventions block, the README and task 7.1 name the passing force forms and the
    resuming options as they are.
- **Repo**: kit. Files: `lib/epicycle/guard.py`, `tests/test_guard.py`, `blocks/conventions.md`,
  `AGENTS.md`, `README.md`, `plans/01-shared-kit.md`.
- **Acceptance tests**:
  - A branch name given through a variable or a substitution passes.
  - Pushd into a task worktree from the primary checkout passes a commit.
  - Git worktree add of a bare path is blocked in each checkout kind.
  - A slashless branch in an unresolved scratch repo passes.
  - Git am --resolved passes in a feature worktree.
  - Git push --dry-run of a task branch passes.
- **Check**: `./check`.
- **Verified by**: agent.

### 8.1 Deliver, the essentials

- **Feature**: 8, `feat/deliver-essentials`.
- **Goal**: deliver is rewritten on the delivery model, boiled down to its essentials and
  generic: at most 90 lines, against 232 today. It names no model, no project and no raw
  `git worktree` command. Its sections:
  - **Sizing**: an epic is a plan of features; a feature is one PR per repo it changes; a
    task is one squashed, reviewed commit. A change is a feature of one task, and its PR is
    its plan.
  - **Plan**: a senior-tier subagent writes the plan doc (the doc the user names, else
    `plans/<nn>-<slug>.md`): scope; features, each with its branch, its repos and its base;
    tasks, each naming its one repo, its goal, files, acceptance tests named as sentences,
    check and Verified by; binding decisions. It follows the spec, increments and accepted
    designs the project's `AGENTS.md` names, if any. The doc is committed in its repo; for
    features across repos, in the repo leading them, the other repos' PRs linking it.
  - **Task loop**: implement, check, review, settle, land.
    - Start of each session: `epc sync`. A feature: `epc worktree add <branch> --repo
      <name>…`, on `origin/<default branch>` or its parent feature's branch. A task:
      `epc worktree add --task <n> <branch>`.
    - The implementer commits each checked step on the task branch. A fresh reviewer reviews
      the task branch's range and returns blocking and advisory findings. Every change and
      every task is reviewed.
    - Settle: the implementer answers each blocking finding *fixed* or *disputed* with
      evidence; the reviewer confirms; advisory findings get one pass.
    - Land: `epc worktree squash <task>` (task 5.5). A squash that conflicts or fails its check leaves
      the feature branch unchanged: the implementer merges the feature branch into the task
      branch and fixes it there, the reviewer confirms once, and `epc worktree squash` reruns.
    - A repo without its own `epicycle.json` runs no pre-commit check: deliver runs its
      `check.commit`, from the workspace config, before each commit lands.
  - **Stop rules**: late fix, dispute (a senior-tier ruling), stuck check (a senior-tier
    pass), re-plan; each once per task, then Blocked: the task keeps its folder and branch,
    and its PR takes `action-needed`.
  - **Milestone reviews**: at each feature's end, `check.merge` in each repo and a
    senior-tier review of `<base>..<branch>`; blocking findings land as fix tasks.
  - **The user's items**: task 2.1's states, label, issues and body order.
  - **Close**: `check.merge`; the PR body made final; `gh pr ready`; the user merges with a
    merge commit; then `epc sync`. A PR's base is its branch's `epicycleBase`.
  - **Resuming**: the labelled PRs and issues, the plan's statuses, `epc worktree list`,
    `git log --grep 'Task: '`.
  - A feature across repos: one branch name, one PR per repo, each body linking the others
    and stating its place in the plan's merge order. Stacked features follow GitHub's rebases
    of the stack through `epc sync`.
  - Two tiers, as task 1.6 states them.
- **Interface**: `!`. Consumer edit: none in files; deliver works in a workspace, so each
  checkout is converted (`epc convert`) before its next change.
- **Repo**: kit. Files: `skills/deliver/SKILL.md`, `tests/test_deliver.py`.
- **Acceptance tests**:
  - The skill holds its eight sections in at most 90 lines.
  - The skill names no model and no raw git worktree command.
  - The skill lands a task as one squashed commit carrying its Task trailer, fast-forwards
    the feature worktree and removes the task folder.
  - A squash whose check fails leaves the feature branch and its worktree unchanged.
  - A fast-forward refused after another task landed re-squashes onto the new head.
  - The skill opens one PR per repo of a several-repo feature and records the merge order.
  - Each stop rule runs once per task and ends in Blocked.
  - The skill runs check.merge at each milestone and before it marks a PR ready.
- **Acceptance checks**: every commit on a feature branch is built in a task worktree; each
  mechanic the old skill spelled out is an `epc` command, a line of the task loop, or gone.
- **Check**: `./check`.
- **Verified by**: agent.

### 8.2 Agents and conventions on the delivery model

- **Feature**: 8, `feat/deliver-essentials`.
- **Goal**: the implementer, the reviewer and the conventions block's Git part agree with
  task 8.1's skill: an epic's features and tasks; agents edit in task worktrees; the primary
  checkout and feature worktrees only fast-forward; task branches stay local; the epic branch
  goes. The block's Git part names the guard's rules of task 7.1 and the status board's
  states of task 2.1 in a line each. The kit's `AGENTS.md` takes the block.
  - The conventions block's Local notes section goes; Prose gains the line "Do not include
    local paths or private notes in committed docs, issues, or PRs." The rule holds in every
    repo, a workspace or none.
  - The workspace block's `.plans/` line says what local notes hold: "`.plans/` holds private
    and local notes (names kept out of a repo, checklists, briefs, scratch), untracked."
- **Interface**: `!`. Consumer edit: none; the conventions and workspace blocks change with
  the update.
- **Repo**: kit. Files: `agents/implementer.md`, `agents/reviewer.md`,
  `blocks/conventions.md`, `blocks/workspace.md`, `AGENTS.md`, `tests/`.
- **Acceptance tests**:
  - The conventions block names no epic branch and states that agents edit in task
    worktrees.
  - The implementer agent commits on the task branch and leaves the landing to the
    orchestrator.
  - The kit's AGENTS.md matches the conventions block.
  - The conventions block keeps local paths and private notes out of committed docs, issues
    and PRs, and the workspace block names what .plans holds.
- **Acceptance checks**: the skill, the agents and the conventions block agree on the flow.
- **Check**: `./check`.
- **Verified by**: agent.

### 9.1 Install scaffolding

- **Feature**: 9, `feat/install-scaffold`.
- **Goal**: `epc install`, in a checkout that has yet to adopt the kit, writes what a repo
  holds for it (Config), keeping what is there:
  - a starter `epicycle.json` where the repo has none: the pin, and `check` left for the
    user, install stopping to name it;
  - the conventions block in `AGENTS.md`, creating the file;
  - `@AGENTS.md` in `CLAUDE.md`, creating the file;
  - the shims (task 4.3) and the `action-needed` label (task 2.1).
- **Repo**: kit. Files: `bin/epc`, `README.md`, `tests/`.
- **Acceptance tests**:
  - epc install in a repo without epicycle.json writes a starter config and names
    check as the field to fill in.
  - epc install into a primary checkout holding only epicycle.json leaves epc doctor
    passing.
  - epc install adds the AGENTS.md import to an existing CLAUDE.md and keeps its text.
  - epc install writes nothing but epicycle.json, AGENTS.md and CLAUDE.md in the checkout.
  - A second epc install changes no file.
- **Check**: `./check`.
- **Verified by**: agent.

### 9.2 The README as essentials

- **Feature**: 9, `feat/install-scaffold`.
- **Goal**: the README holds what a user needs and no mechanism:
  - what epicycle is: the tagline and the delivery model in a paragraph, named as GitHub
    Flow with stacked PRs;
  - install: `pipx install epicycle`, giving `epc`; `pipx upgrade epicycle` keeps it current;
  - start: `epc clone <url>`, or `epc convert` in a checkout, and open sessions at the
    workspace folder; a repo new to the kit runs `epc install` and declares `check`; a cloud
    environment's setup script runs `pipx install epicycle && epc convert .`;
  - daily use: ask an agent to deliver; read the PR list through the two saved searches;
  - what agents may and may not do;
  - a pointer to `epc <command> -h` and each command's header.
  Each `epc` command answers `-h` with its usage. `DEVELOPMENT.md` keeps what kit contributors
  need. The config fields, the layout and the hook and guard rules live in the headers.
- **Repo**: kit. Files: `README.md`, `DEVELOPMENT.md`, `bin/epc` (help), `tests/`.
- **Acceptance tests**:
  - Each epc command prints its usage for -h and exits zero.
- **Acceptance checks**: each README section is one of the six above; every fact the old
  README held and a user needs is in a command's help or header; a new user reaches a first
  PR by following the README alone.
- **Check**: `./check`.
- **Verified by**: agent. User check: read the README as a new user.

### 10.1 Close

- **Goal**: every consumer and its workspace on one kit version, and a kit that matches what
  they use.
- **Feature**: 10, `docs/close`.
- **Repo**: kit. Files: `README.md`, `bin/epc` (help), and this design doc.
- **Acceptance checks**: `epc doctor` passes in each workspace, every repo at the same pin;
  the conventions block is identical across the consumers by `epc doctor`'s block comparison;
  a workspace's repo entries hold `check` and `checkout` only for repos without an
  `epicycle.json`; each interface item a consumer needed is in the README or a command's
  help; the milestone's open issues are current.
- **Check**: the kit's `check.merge`, and each consumer's at its PR head.
- **Verified by**: agent.

## Milestones

A senior-tier review runs at the end of each feature, before its PR is marked ready:
`check.merge`, then the range `<base>..<feature branch>`.

| Feature | Review covers |
|---|---|
| 1 `refactor/config` | the one command; the config's closed schema; each removed field and Workflow key with its new home; no model names; deliver and the agents without a verify skill; a release that still copies the kit into a checkout |
| 2 `feat/pr-status-board` | tasks 2.1–2.8: draft, ready and `action-needed` in deliver; the label from install; tracking on the provider; the watcher and its re-arm; local notes |
| 3 `feat/role-agents` | the agents on both CLIs |
| 4 `feat/workspaces` | the one layout, the workspace config and its remotes, `clone`, `convert`, `repo add`, `epc` from anywhere; the version folders, the shims and the harness; no kit copy, link, guard entry or `core.hooksPath` left in a repo, the kit's own included |
| 5 `feat/worktree-commands` | `add`, `remove`, every repo in every folder and `sync`, over one repo and several; `sync` keeping every pinned version folder, filling the disk from the config and repairing a moved workspace; several repos per command; convert's plan, `--dry-run` and `--worktrees`; task 5.8's bare-repo fold, reviewed alone at its landing |
| 6 `feat/worktree-list` | the list |
| 7 `feat/guard-worktrees` | the guard's rules against the layout |
| 8 `feat/deliver-essentials` | deliver, the agents and the conventions block on the delivery model |
| 9 `feat/install-scaffold` | a repo's first install and the README, a new developer's setup included, before consumers pin `v0.2.0` |
| 10 `docs/close` | the epic: the kit's range and each consumer PR |

## Binding decisions

Config:

- A repo's `epicycle.json` holds the pin (`version`, `commit`, written by `epc install` and
  `epc update`), `check` and `checkout`. The kit refuses any other field.
- `check` and `checkout` are closed groups of shell strings; an unknown key is refused.
  `check.commit` is required; `checkout` and its keys `setup`, `teardown` and `prune` are
  optional.
- `check.commit` is the project's check: `pre-commit` runs it, and deliver runs it at each
  task landing. A project with a subfolder writes `cd code && …`.
- `check.merge` is what must pass before a PR is marked ready and at each milestone; it
  defaults to `check.commit`, and `"check": "<command>"` names both.
- The kit's own config is `"check": {"commit": "./check", "merge": "./check --full"}`;
  `./check --full` runs the package tests and fails without the build tools.
- `gate.skip` goes: every commit runs the whole check; a project's check may skip by staged
  paths itself.
- `setup` runs in a checkout after its creation, peers included, and is safe to rerun.
- `teardown` runs in a checkout before its removal, best effort: a folder deleted by hand
  skips it. A failing `teardown` keeps its checkout and reports it.
- `prune` runs in the primary checkout at the end of `sync` and reconciles the leftovers of
  checkouts that no longer exist.
- The commands get no kit environment variables: `setup` and `teardown` read `$PWD` and git;
  `prune` finds stale resources itself.
- The `check` commands, `setup` and `teardown` run from their checkout's root and `prune` from
  the primary checkout's root, wherever they were triggered.
- A project takes the whole kit: every skill and agent, linked at its workspace's root.
- Commit scopes are free-form; a project describes its scopes in `AGENTS.md`.
- Git LFS is on where a tracked `.gitattributes` holds `filter=lfs`.
- `pre-push` refuses every update of the remote's default branch; `git push --no-verify` is
  the user's override.
- `epc` is the only command. The kit's name stays epicycle: the PyPI package,
  `<ws>/.epicycle/`, `epicycle.json`; a version folder's command is `bin/epc`; every doc and
  example uses `epc`.
- `epc doctor` is the kit's check of a consumer; "the check" names the project's
  `check.commit`.
- `pre-commit` verifies its checkout's marked blocks against its pinned version's `blocks/`,
  and the repo's shims, before `check.commit`. `epc doctor` checks the workspace: its config,
  its harness files, its version folders and each repo's primary checkout; it leaves feature
  and task worktrees to their `pre-commit`.
- Each repo's pin moves only through its own PR: `epc update`, the release notes' edits, the
  check, a PR. A branch runs the version it pins. `update` at the workspace leaves the repos'
  pins; `doctor` reports differing versions.
- `AGENTS.md` holds no `## Workflow` section. Doctor names a leftover section or a removed
  config field with where each value lives.
- The kit names no model. Two tiers: worker, the session's default model; senior, the most
  capable model available. The orchestrator picks the real models at launch; kit agents name
  none.
- Plan docs: the doc the user names, else `plans/<nn>-<slug>.md`, numbered from 01 per repo;
  existing plan files keep their names.
- Branches: `<type>/<slug>`, the type the conventional commit type (Git Flow's `feature/`
  is not used); a feature is a unit of work of any type. The workflow is GitHub Flow with
  stacked PRs: `main` always releasable, short-lived branches merged through PRs, releases as
  tags. Task branches: `task/<feature branch>/<task>`.
- The commit format lives in the conventions block.
- The verify skill is optional. Without one, a task's check and the base check are
  `check.commit`; a project adds the skill to describe its checks per change kind or list its
  user checks. Milestone and Close are `check.merge` in every project.
- Every change and every task is reviewed.
- A UI driver is found by its block markers.
- Spec, increments, epic preconditions, accepted designs, architecture and the design phase
  are the project's own prose in `AGENTS.md` and its own skills; deliver follows what
  `AGENTS.md` names, if any.

Delivery model:

- Three levels. An epic is a plan doc whose work lands as a stack of feature PRs; it has no
  branch. A feature is a branch and a long-lived folder, landing as one PR per repo sized for
  a human to read, against `main` or its parent feature's branch. A task is a short-lived
  branch and folder, landing on its feature branch as one squashed, reviewed, checked commit
  with a `Task: <n>` trailer.
- A task lands by a squash built and checked in its task worktree, then
  `git merge --ff-only` in the feature worktree; a failed fast-forward re-squashes onto the
  new head.
- The primary checkout stays on its default branch and only fast-forwards. Agents edit in
  task worktrees; a feature worktree, which the user watches, moves forward only by
  fast-forward.
- Task branches stay local; a feature branch is pushed after each landed task.
- A milestone review runs at the end of each feature, before its PRs are marked ready.
- A change is a feature of one task.
- Stacked features use GitHub's stacked PRs; GitHub's rebases of a stack are accepted, and
  agents never rewrite pushed history themselves.
- The workflow uses plain git where git does the job; `epc` commands exist for what git
  lacks: the layout, `setup` and `teardown`, `sync`, landing a task, install and doctor.
  `epc worktree squash` prints each git command that changes a ref, the index or a worktree.
- Deliver holds the essentials alone and is generic: sizing, plan, task loop, stop rules,
  milestone reviews, the user's items, close, resuming.
- Stop rules: late fix, dispute, stuck check, re-plan; each once per task, then Blocked.
- Deliver runs `epc sync` at the start of each session and after the user merges a PR; the
  user may run it too.

Status board:

- PRs are the status board: the states and their meanings live in Delivery model.
- `action-needed` goes on draft PRs and on issues alone. A draft with it has an item of the
  user's pending; a draft without it has agents working; a ready PR means merge now and never
  carries it.
- Agents add the label when they need the user and remove it once answered.
- An item due before the merge sits at the top of its draft PR's body; the user marks the PR
  ready after doing it, or tells the agent.
- The status board is provider-agnostic by design: a PR or MR, its draft state, labels,
  issues and a CLI, which GitHub, GitLab and Codeberg/Forgejo share. GitHub through `gh` is
  the first implementation, behind one small provider seam; the others are untested.
- An item due after the merge (publishing, a release, a repository setting) waits in a GitHub
  issue labelled `action-needed`.
- A PR body opens with "What's needed from you", or "Nothing: ready to merge", then what it
  delivers, verification and the review summary. Its title is the conventional commit header.
- An epic keeps its plan doc; the user's pending items are found through the label.
- The README tells users to watch two saved GitHub searches: `is:pr is:open draft:false` and
  `is:open label:action-needed`, the second covering issues and PRs.
- `epc install` creates the label on the repo. In a repo without its own `epicycle.json` that
  the user owns, deliver creates it at the first PR there.

Workspaces:

- A workspace is a collection of repos; a single-repo project is a collection of one. The
  user opens the editor and agent sessions in the workspace folder.
- The workspace folder holds plain files; it is no git repository.
- Layout, one repo or several: `<ws>/main/<repo>` the primary checkout,
  `<ws>/<branch folder>/<repo>` a feature worktree, `<ws>/.tasks/<branch folder>/<task>/<repo>`
  a task worktree. The branch folder is the branch with `/` as `-`. Adding a repo moves no
  checkout.
- The primary folder is `main` in every workspace, whatever each repo's default branch.
- One function computes every checkout path; the guard and the worktree commands use it. The
  kit fixes the paths: no config field holds them.
- `<ws>/epicycle.json` holds `repos` (name to an object with `remotes`, remote name to URL,
  `origin` required, and `check` and `checkout` for a repo without its own `epicycle.json`;
  the ad hoc epic gives `upstream` its role) and the workspace's kit pin. It is the record of
  the workspace's repos; `repo add` writes it and `sync` brings the disk to it, adding only.
- A repo name is the repo's folder: letters, digits, `.`, `_`, `-`, opening with neither `.`
  nor `-`; names equal ignoring case, a repeated name and a shared `origin` are refused.
  `<name>=<url>` names a repo on the command line.
- The workspace root is the agent harness: sessions open there; its `.claude/`, `.agents/`
  and `.codex/` link the skills and agents of the workspace's pinned version folder and each
  repo's own; its guard entries call `epc guard`; its `AGENTS.md` states the layout and
  imports each repo's `AGENTS.md`, and its `CLAUDE.md` imports that.
- `<ws>/.epicycle/<version>/` holds each kit release a checkout or the workspace pins, whole
  and immutable once written. `epc` fetches a missing one at first use, the network needed
  once per version. The workspace root is no git repository, so nothing there needs ignoring.
- `epc sync` deletes the version folders no pin names, counting every checkout in the
  workspace (primaries, feature and task worktrees and peers, of every repo) and the
  workspace itself; `epc doctor` reports them. A branch without a worktree keeps no folder.
- `epc hook` runs the version its checkout pins; every other command runs the version the
  workspace pins; `clone`, `convert` and every command outside a workspace run the newest
  release.
- `epc` works the same from anywhere in a workspace: it finds the workspace root by walking
  up, as git finds `.git`. Path arguments are relative to the current directory.
- A repo opened outside any workspace (a cloud agent, a bare clone) gives its conventions
  block alone. A cloud environment's setup script runs `pipx install epicycle && epc
  convert .`.
- Workspace-scoped, the same anywhere: `repo add`, `worktree add` (`--repo`, else the repo
  holding the current directory; required at the root of a workspace of several repos),
  `worktree remove <branch>...`, `worktree list`, `sync`, `doctor`. `init` and `clone` run
  outside a workspace; `convert` converts the checkouts holding its paths. `install` and `update` act on the checkout holding the current
  directory, and outside any checkout on the workspace: its pin and its harness. `install`,
  `update` and `doctor` refuse outside a workspace, naming `epc convert`. `watch --pr <n>
  [--since <time>]` acts on the checkout holding the current directory.
- `epc init` builds an empty workspace; `epc clone <url>...` is `init`, then `repo add`;
  `epc convert` turns existing checkouts or a folder of checkouts into one in place, or adds
  them to a workspace; `epc repo add <url>...` adds repos, all or none. Commands taking repos,
  paths, branches or PRs take several; a target folder is an option, `--dir <dir>`, since git
  takes a local path as a URL.
- `epc convert` asks nothing: its flags are the consent. `--dry-run` prints the plan and
  changes nothing; linked worktrees and bare repos move only under `--worktrees`, and every
  existing worktree becomes a feature. A worktree that cannot move refuses the whole convert,
  naming its fix.
- An unset `branch.<name>.epicycleBase` reads as the default branch; convert writes no base and
  prints a suggested one per feature.
- `sync` tells a fresh feature by `branch.<name>.epicycleStart`, the commit `worktree add`
  created the branch from: a branch still there is fresh and stays; a branch without the key
  stays.
- Every feature and task folder holds every repo in the workspace by default. `epc worktree
  add --peers` limits the peers to a subset, used at the agent's judgement. No config declares
  peers.
- A peer is always detached, with no branch, and read-only; Workspaces states where it sits.
- A checkout's kind comes from its `.git` and the peer lock: a `.git` directory at a listed
  repo's primary path is the primary; a linked worktree of a listed repo locked with the reason
  `epicycle peer` a peer, any other one a task under `.tasks/` and a feature elsewhere, wherever
  it sits; any other `.git` directory or file no kind. It is read as files, running no git.
- A feature's base, start commit, plan doc and `--peers` choice live in git's branch config:
  `branch.<name>.epicycleBase`, `epicycleStart`, `epicyclePlan` and `epicyclePeers`.
- The kit writes no per-worktree config: `extensions.worktreeConfig` changes the repo format.
- The kit's own checkout and workspace run the kit's working tree for every command: the
  workspace pins `"version": "main"` with no `commit`, and a checkout of the kit runs its own
  working tree's hooks.
- A feature across repos: one branch name in each repo it changes, one PR per repo, the PRs
  linked, the merge order recorded in the plan. A task changes one repo and lands there as one
  squashed, reviewed commit.
- The kit creates every branch explicitly from its base (`-b`). Creating a feature refuses a
  name already on that repo's remote, checked after a fetch.
- Branch names keep `<type>/<slug>`: the guard refuses a branch name without `/`.
- `epc worktree list` shows each feature with its last landed task, how far it is ahead and
  its PRs.
- `epc sync` removes only the layout's feature folders whose branches moved past their bases
  and merged; worktrees outside the layout and worktrees with uncommitted changes stay.
- A feature folder goes at the `sync` after its PRs merge, a task folder at its landing; each
  removal runs `teardown`.
- The kit never touches package managers: installs, and links from one repo's package into
  another, belong to a repo's `setup` or a project skill. Sibling repos are no kit concept
  beyond peers.
- A repo without its own `epicycle.json` keeps its own git hooks: the kit writes no shim
  there and leaves its `core.hooksPath` alone, and deliver runs its check. The commit-message
  check runs only in repos with their own `epicycle.json`. The kit chains no hooks.
- Ad hoc workspaces, for repos that keep their own conventions, use this same mechanism and
  are a later epic; this epic builds what they rest on: the workspace config, its per-repo
  `check` and `checkout`, the harness at the workspace root and repos keeping their own
  hooks.
- The kit's checkout is `<ws>/main/epicycle`; `epc convert` writes the kit's workspace files
  once feature 4 merges.

Guard and hooks:

- The guard's scope is agent mistakes; deliberate workarounds are out of scope.
- The guard and hooks catch an agent's plausible mistakes; a false positive costs more than a
  miss, and a check of git state beats a parse of command text.
- The guard serves Claude Code and Codex through their `PreToolUse` hooks, which call
  `epc guard`, and any other agent with a pre-command hook through
  `epc guard --cwd <dir> -- <command>`. Codex has no ask entries, so its edits to the hooks
  and settings go unasked.
- Git hooks are shims: `.git/hooks/<name>`, in the repo's common hooks dir that all its
  worktrees share, runs `epc hook <name>`, and `epc` reads the checkout's own pin at run time
  and runs that version folder's hook. No worktree holds a copy, so nothing goes stale on a
  branch switch or a fast-forward.
- A shim refuses without `epc` on `PATH`, naming the install; `epc hook` refuses outside a
  workspace, naming `epc convert`. `epc clone`, `convert`, `repo add` and `install` write the
  shims, in repos holding their own `epicycle.json`.
- Writing the shims unsets the repo's `core.hooksPath`, replaces Git LFS's own hook files and
  stops at any other hook file under a shim's name.
- The Codex `PreToolUse` payload is recorded: `session_id`, `turn_id`, `transcript_path` (a
  path string), `cwd`, `hook_event_name`, `model`, `permission_mode`, `tool_name` (`Bash`),
  `tool_input.command`, `tool_use_id`.
- The guard judges each command against the checkout it targets.
- The guard blocks an agent creating a branch whose name has no `/`, through `branch <x>`,
  `switch -c`/`--orphan`, `checkout -b`/`--orphan`, `worktree add -b`, `worktree add <path>`
  alone, `branch -m` or `branch -c`/`-C`, where the target resolves, and pushing a `task/*`
  branch. The force forms `branch -f`, `switch -C`, `checkout -B` and `worktree add -B` pass;
  a name holding `$` or a backtick is unknown and passes.
- In the primary checkout and in feature worktrees, peers included, the guard blocks
  `commit`, `revert`, `cherry-pick`, `rebase`, `am`, `switch`, and `merge` or `pull` without
  `--ff-only`; resuming an operation (`--abort`, `--continue`, …) and a dry run pass. It tells
  a checkout's kind by the layout and the peer lock.
- The guard blocks every `git stash` but `list` and `show` in every checkout: the worktrees
  share one stash list; agents commit work in progress on their branch.
- GitHub deletes a PR's head branch on merge, on the kit and every consumer repo.
- No guard smoke test.
- Checks run only static verification: `pre-commit`'s check of the blocks and shims, and
  `epc doctor`.
- The remote keeps `main` where it offers protection: branch protection or a ruleset, admins
  included, on for the kit. Where the host's plan offers neither (private org repos on
  GitHub's free plan), `pre-push` keeps the default branch, as it does in every repo.
- A checkout whose branch predates its repo's `epicycle.json` runs the Git LFS pass-through
  alone until the branch merges `main`; agents work only in new worktrees.

Kit:

- The kit's name is epicycle: the PyPI package and the repo `astralarium/epicycle`.
- The kit lives in `astralarium/epicycle`: public, MIT-licensed, released as annotated
  semantic-version tags.
- The next release is `v0.2.0` (`scripts/release`), cut by the user after the stack
  of features 1–9 merges; none comes before it.
- Dependabot keeps the release workflow's pinned actions current.
- Nothing in the kit names another repository: files, fixtures, comments, commit messages,
  PR bodies and review comments.
- Distribution: developers install `epc`, the thin launcher of the PyPI package `epicycle`,
  and keep it current (`pipx upgrade epicycle`). Setting up a development environment for a
  repo that uses the kit is installing `epc` and running `epc clone` or `epc convert`.
- No repo holds a kit copy. A repo holds `epicycle.json` (the pin, `check`, `checkout`), the
  conventions block in `AGENTS.md` and a `CLAUDE.md` importing `AGENTS.md`: no `.epicycle/`,
  no link to a kit skill or agent, no guard entry in `.claude/settings.json` or
  `.codex/hooks.json`, no formatter ignore, no `core.hooksPath`, no `post-checkout` hand-off.
- Project-owned files take the kit's text as marked blocks; consumer scripts call `epc`
  commands. No submodule, subtree, `skills` CLI or template tool; a Claude Code plugin
  follows only if sharing hooks or settings needs it.
- Distribution changes in feature 4, with the workspace it needs; features 1–3 keep the copy
  in a checkout.
- `epc install` scaffolds a starter `epicycle.json`, the conventions block in `AGENTS.md`,
  `@AGENTS.md` in `CLAUDE.md`, the shims and the `action-needed` label; a new consumer writes
  its `check`.
- The README holds essentials only: what epicycle is, install, start, daily use, what agents
  may and may not do, and a pointer to `epc <command> -h` and each command's header. Mechanism
  stays in code; `DEVELOPMENT.md` keeps what kit contributors need. The rewrite lands in
  feature 9; earlier features keep the README short and accurate.
- Context in three layers. Every agent: the conventions block in `AGENTS.md`, which Claude Code
  and Codex load for the main agent and subagents alike. Each role: its agent file. Each project
  fact: one home, among `epicycle.json`, the project's own `AGENTS.md` sections and its verify
  skill.
- The main agent implements some changes itself, so the Writing rules stay in the conventions
  block.
- Kit agents are Markdown definitions; the kit generates their Codex `.toml`, at the
  workspace root from feature 4. Codex agents a project owns stay project files.

Plans:

- A design doc is a committed artifact in its repo. For features across repos, the repo
  leading them holds it and the other repos' PRs link it.
- Status tracking lives on the provider: a milestone per epic, an issue per feature with its
  tasks as a task list, an issue per open question, labels and PRs (task 2.4). No issue per
  task, no sub-issues, no project boards: the core GitHub, GitLab and Forgejo share.
- References run from private repos to public ones only. The kit's design doc and issues
  cover kit features; each consumer's design, milestone and feature issue live in its repo.
- The workspace folder is local: committed docs, issues and PRs never reference a
  workspace's own paths or files; the layout's `<ws>/…` placeholders describe the kit. Private and local notes, which name things kept out of a repo, go in
  `<ws>/.plans/`: untracked files. The kit's commands leave `.plans/` alone.
- A repo's design docs live in `plans/<nn>-<slug>.md`, mirroring the workspace's `.plans/`;
  this doc is the kit's part of the epic.

Notifications:

- Deliver reads PR and issue state at session start, with `sync`, and when the user says so.
- While every open task waits on the user, a background poll with ETags wakes the session on
  a change (task 2.6). It runs until a change or the session's end, with no timed wakes, its
  interval backing off from 30 s to 5 min. Measured: 8–13 s latency at a 5 s interval, 0 tokens while idle, a
  `304` free of the rate limit, 30 MB. `gh event listen` covers PR events alone and is off for
  this account; `/loop` costs a turn every interval; the notifications API omits the
  account's own actions.
- Before each arm and re-arm, deliver notes the time, then reads the board, acting and
  starting over while it shows anything new; it arms with `--since` the last noted time
  (task 2.8).

Consumers:

- Each consumer moves onto the commit policy: agents work on branches, land and push each
  checked task and open PRs; the user merges with merge commits. Each gets conventional
  commits, the git hooks, the agent guard and a workspace; its `check.commit` runs its format
  check, lint, type check and, where it has tests, its tests; a verify skill holds a ladder
  longer than its two checks.
- The reference project the kit was extracted from switches to consuming the kit first,
  before the other consumers start.
- The kit and every consumer allow merge commits only; squash and rebase merges are off.
- Shared state across worktrees: developer config by read-through to the primary checkout;
  generated per-checkout state (ports, certificates, auth secret, database) stays per
  worktree; deploy secrets stay in the primary checkout.
- A consumer's specifics (its config values, peers, scopes, settings) live in its own design
  doc, in its repo.

Rulings:

- A red check on a task's landing takes the conflict route: the task branch alone can't
  reproduce a failure that needs the commits it lands on. Held today by
  `test_the_skill_aborts_a_merge_the_check_fails_leaving_the_epic_branch_unchanged`
  (`tests/test_deliver.py`); task 8.1 carries the rule to the squash.
