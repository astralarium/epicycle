# epicycle

Agentic development with the human outside the loop.

## Install

Requirements: git 2.39+, Python 3.9+, pipx, gh.

```sh
pipx install epicycle
```

Then, open an agent session in a repo with the following prompt:

```
Use `epc setup` to set up this repo
```

## Usage

Open sessions at the workspace folder and prompt the agent as normal. It uses the epicycle
skills to plan epics, divide work into features, and develop them in cycles of implementation
and review. Plans and progress are recorded as issues on the repo.

Pull requests show the state of work:

- Draft PR, unassigned: agents are working;
- Ready PR: ready to merge;
- PR or issue assigned to you: something needs attention.

Workspace folder structure:

```
<workspace>/
  epicycle.json                    workspace config
  main/<repo>/                     each repo's main checkout
  <feature>/<repo>/                feature branch worktrees
  .tasks/<feature>/<task>/<repo>/  task worktrees
  .notes/                          local notes, untracked
```

## Commands

`epc <command> -h` prints a command's usage.

| Command | Does |
|---|---|
| `epc setup` | Walks a folder to a working workspace, step by step |
| `epc init` | Builds an empty workspace |
| `epc clone <url>…` | Builds a workspace holding the repos |
| `epc convert` | Turns a checkout, or several, into a workspace |
| `epc repo add <url>…` | Adds repos to the workspace |
| `epc sync` | Brings the workspace up to date with its config and the host |
| `epc install` | Installs the workflow in a checkout, or pins the workspace |
| `epc update` | Moves the pin to a newer release and prints its notes |
| `epc doctor` | Names what is missing or stale; writes nothing |
| `epc host setup` | Applies the repository settings the kit expects (yours to run) |
| `epc worktree add` | Starts a feature or task worktree |
| `epc worktree squash` | Lands a task on its feature as one commit |
| `epc worktree merge` | Merges a feature's base into it |
| `epc worktree remove` | Removes a feature or task worktree |
| `epc worktree list` | Lists the features and their state |
| `epc watch` | Waits for a change by you or CI |
| `epc pr view`, `epc issue view` | Prints an item with its comments |
| `epc pr needs`, `epc issue needs` | Raises an item for you |
| `epc pr ready` | Marks a PR ready to merge |
| `epc epic refresh` | Rewrites an epic's lists |
| `epc hook`, `epc guard` | The git hooks and the agent guard; called for you |
