# epicycle

Agentic development with the human outside the loop.

## What it is

epicycle is a shared agent workflow on GitHub Flow with stacked PRs. Agents plan each piece of
work as an epic issue with a feature issue per branch, implement each feature in tasks that land
on its branch as reviewed, checked commits, and open one PR per feature, stacked on its parent
feature where it builds on one. You read the PR list, do the items marked for you and merge. Each
project pins a release of the kit: its skills, subagents, convention blocks, git hooks and agent
guard.

## Install

```sh
pipx install epicycle    # gives the epc command
pipx upgrade epicycle    # keeps it current
```

## Start

```sh
epc clone <url>          # builds a workspace holding the repo
epc convert              # or, in an existing checkout: turns it into a workspace in place
```

`epc convert --dry-run` prints the plan first. Open editor and agent sessions at the workspace
folder: it links the kit's skills and agents and runs the guard. Codex runs the guard once you
approve its hook with `/hooks`.

A repo new to the kit: ask an agent to adopt it. It adds the kit's files through a task and
opens the PR; where its repository settings differ from the kit's, it asks you to run
`epc host setup`.

A cloud environment's setup script:

```sh
pipx install epicycle && epc convert .
```

## Daily use

Ask an agent to deliver a change or an epic. It plans, implements, checks, reviews and opens
the PRs; `epc update` moves a repo to the newest release.

The PRs and their assignees show the state of all work:

- a draft PR assigned to no one has agents working;
- a draft PR with an assignee has an item of yours pending, under "Needs you" in its body;
- a ready PR, assigned to no one, means merge now;
- an issue assigned to you holds an item due after a merge.

On a host without draft PRs, a ready PR whose title opens with `Draft: ` is a draft. Watch two
saved GitHub searches:

- `is:pr is:open draft:false`: PRs to merge;
- `is:open assignee:@me`: PRs and issues waiting on you.

An epic's plan is its epic issue and the feature issues under it, in the epic's milestone.

## What agents may do

Agents may plan, edit and commit in task worktrees, take a base's new commits into a feature
with `epc worktree merge`, run the checks, push feature branches, open and update PRs and issues,
and assign you items.

Agents may not merge a PR, push to `main`, force-push, rewrite pushed history, skip the hooks,
use the shared stash, discard uncommitted work or run `epc host setup`. The git hooks and the
agent guard hold these rules; protect `main` with a ruleset whose bypass list is empty.
`git push --no-verify` is your override.

## Commands

`epc -h` lists the commands; `epc <command> -h` prints a command's usage and essentials.
