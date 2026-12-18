# epicycle

Agentic development with the human outside the loop.

## What it is

epicycle is a workflow for coding agents (Claude Code and Codex) on GitHub repos.
It holds skills and subagents that plan, implement, review and land work,
git hooks that check each commit,
a guard that blocks an agent's risky git and GitHub commands,
and the `epc` command that keeps the bookkeeping.

## Problems it solves

- Agents work from a plan that lives in issues, so a session can stop and another resume.
- Each task gets its own worktree and its own review before it lands,
  so parallel work stays apart and each change meets a reviewer.
- Every commit runs the repo's check, one at a time per machine, so agents never pile up load.
- The hooks and the guard keep agents from skipping hooks, force-pushing or merging;
  you alone merge.
- Agents act on GitHub as your app, so their issues, PRs and commits show who wrote them.

## What working with it looks like

You open a session at the workspace folder and prompt the agent as normal.
It plans epics, divides them into features,
and develops each in cycles of implementation and review.
The pull requests are the status board:

- Draft PR, unassigned: agents are working;
  its Needs attention lists the questions they hold, each with the default they work on.
- PR or issue assigned to you: something needs your answer.
- Ready PR, your review requested: ready to merge.

You answer questions, approve, and merge each ready PR with a merge commit,
through the merge box's bypass where branch protection asks.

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

Watch each repo on Participating and @mentions,
so GitHub notifies you of assignments and review requests.

## Where to look next

- Run bare `epc` for the commands; `epc <command> -h` prints a command's usage.
- `DEVELOPMENT.md` serves contributors to the kit.
- The code is open: skills in `skills/`, agents in `agents/`, the `epc` command in `bin/epc`.
