# epicycle

Agentic development with the human outside the loop.

## Install

Requirements: git 2.39+, Python 3.9+, pipx, gh, openssl.

```sh
pipx install epicycle
```

Then open an agent session in a repo's clone, a folder of clones or an empty folder, and prompt:

```
Use `epc setup` to set up this folder
```

Setup makes that folder the workspace by default,
adds the repos you name and adopts the epicycle workflow in those you pick.

For a repo you contribute to through a fork, work in your fork:
`epc clone --fork <url>` builds a workspace from your fork of the repo at `<url>`,
and `epc repo add --fork <url>` adds it to a workspace.
Each makes the fork where you hold none and lists `<url>` as its upstream.
Run them yourself: they write to GitHub with your token, and the guard blocks agents.

## Usage

Open sessions at the workspace folder and prompt the agent as normal.
It uses the epicycle skills to plan epics, divide work into features,
and develop them in cycles of implementation and review.
Plans and progress are recorded as issues on the repo.

Commits take the machine's check turn: a commit's check runs one at a time per user and machine,
across workspaces, and a commit waiting for its turn prints the check it waits for.
A lock that cannot be taken refuses the commit in one line naming the fix:
allow writes to the lock folder, or set `EPICYCLE_CACHE` to a local folder.
The lock folder is `lock/` of `$EPICYCLE_CACHE`, else of `${XDG_CACHE_HOME:-~/.cache}/epicycle`.
The workspace lets the agents' sandboxes write it:
its `.claude/settings.json` holds the folder under `sandbox.filesystem.allowWrite`,
and its `.codex/config.toml` under `sandbox_workspace_write.writable_roots`.
`epc doctor` reports a missing entry and a lock that refuses.

Pull requests show the state of work:

- Draft PR, unassigned: agents are working;
  its Needs attention lists the questions they hold, each with the default they work on;
- Ready PR, your review requested: ready to merge;
- PR or issue assigned to you: something needs attention.

Watch each repo on Participating and @mentions:
GitHub then notifies you of each assignment and review request.

Agents act on GitHub as your app, which `epc agent setup` creates:
its bot authors their commits, issues, PRs and comments, you the commits' committer.
Each other place running agents takes its own app:

- a second workspace: run `epc agent setup <name>` and follow what it prints;
- a cloud environment:
  run `epc agent setup <name>` on your machine and give the environment the secrets `EPICYCLE_APP`,
  the app's ID, and `EPICYCLE_APP_KEY`, its key's text.

A feature belongs to the place whose agent starts it.
Where several places share an epic, tell the agents at each place
which one leads it: the lead plans it.
To move a feature, ask the agent at the new place to take it over;
the agent at the first place then stops.

Workspace folder structure:

```
<workspace>/
  epicycle.json                            workspace config
  main/<repo>/                             each repo's main checkout
  <feature>/<repo>/                        feature branch worktrees
  .tasks/<feature>/<repo>-<n>.<k>/<repo>/  task worktrees
  .notes/                                  local notes, untracked
```

Under the repository settings `epc doctor --fix` applies, approve and merge each PR your app opened.
Approve a stacked PR once its base merged and the PR took the default branch.
Merge your own PRs through the merge box's bypass or `gh pr merge --merge`.

## Commands

`epc <command> -h` prints a command's usage.

| Command                           | Does                                             |
| --------------------------------- | ------------------------------------------------ |
| `epc setup`                       | Set up a folder as an epicycle workspace         |
| `epc init`                        | Initialize an empty workspace                    |
| `epc clone [--fork] <url>…`       | Clone git repos into a new workspace             |
| `epc convert`                     | Convert a checkout, or several, into a workspace |
| `epc repo add [--fork] <url>…`    | Add repos to the workspace                       |
| `epc sync`                        | Sync the workspace                               |
| `epc install`                     | Install the epicycle workflow                    |
| `epc update`                      | Update the epicycle workflow                     |
| `epc doctor`                      | Check the setup; --fix applies the host settings |
| `epc worktree add`                | Start a feature worktree                         |
| `epc worktree merge`              | Merge the base into the worktree                 |
| `epc worktree check`              | Run the merge check and record its head          |
| `epc worktree remove`             | Remove a worktree                                |
| `epc worktree list`               | List features and their state                    |
| `epc task add`                    | Add a task to a feature issue                    |
| `epc task edit`                   | Edit a task's title and section                  |
| `epc task block`                  | Block a task on an issue                         |
| `epc task unblock`                | Unblock a task                                   |
| `epc task start`                  | Start a task worktree                            |
| `epc task finish`                 | Land a task onto the feature                     |
| `epc task cancel`                 | Cancel a task                                    |
| `epc task view`                   | View a task's context                            |
| `epc watch`                       | Wait for changes on the git host                 |
| `epc pr view`, `epc issue view`   | View PRs or issues                               |
| `epc pr needs`, `epc issue needs` | Raise an item for the user                       |
| `epc issue decide`                | Record a Decision                                |
| `epc pr body`                     | Write a PR's sections                            |
| `epc pr ready`                    | Mark a PR ready to merge                         |
| `epc review record`               | Record a review round                            |
| `epc review view`                 | View a review's context                          |
| `epc plan add`                    | Post a plan's feature issues                     |
| `epc plan move`                   | Move a feature to an epic or the backlog         |
| `epc plan cancel`                 | Cancel a feature                                 |
| `epc epic refresh`                | Update epic status                               |
| `epc agent setup`                 | Set up the agents' app on GitHub                 |
| `epc agent token`                 | Print the token of the agents' app               |
| `epc agent env`                   | Print the agent session's environment            |
| `epc check`                       | Run the checkout's check in the check turn       |
| `epc lock`                        | Run a command in the machine's check turn        |
| `epc hook`, `epc guard`           | Run git hooks and agent guard                    |
