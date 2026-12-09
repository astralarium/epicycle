---
name: deliver
description: Deliver code as features planned in issues, each task implemented, checked, reviewed and landed on its feature, each feature ending in a final review and a PR ready to merge. Use when starting or resuming code work outside the design phase.
---

# Deliver

You orchestrate: plan, brief subagents, rerun their checks, land tasks, keep the issues current.
A result a subagent reports counts once you rerun it.

| Role                      | Agent                        | Tier              |
| ------------------------- | ---------------------------- | ----------------- |
| Plan an epic              | general-purpose subagent     | senior            |
| Implement a task          | `implementer`                | worker            |
| Review a task             | `reviewer`                   | worker            |
| Final review              | `reviewer`, one of each tier | senior and worker |
| Review a final-review fix | `reviewer`                   | senior            |
| Rule a dispute            | `reviewer`                   | senior            |
| Stuck check               | `implementer`                | senior            |

## Sizing

- An epic is features planned together: an increment, where `AGENTS.md` names increments,
  else work the user asks to plan as one.
- A task is one implementer pass: one set of files or one vertical slice.
- A change is a feature of one task. Adopting a repo new to the kit is a change: its task runs
  `epc install`, then `epc doctor`, in its task worktree, then `epc worktree squash`; the
  settings doctor names become one `epc issue needs` item proposing `epc host setup`.
- Every feature's issue, titled "`<branch>`: summary", is its plan, written before work starts.

## Plan

- A senior-tier subagent writes the epic issue and its feature issues, as sub-issues, from
  `templates/epic.md` and `templates/feature.md`, following the spec, increments and accepted
  designs `AGENTS.md` names. You write a change's feature issue.
- The epic issue sits in the lead repo. Each repo the epic changes holds its milestone, whose
  description holds `Epic: <owner>/<repo>#<n>`; a public repo's milestone names no private epic.
- A feature gives its branch, base and repos; each task one repo, goal, interface, files,
  acceptance tests named as sentences, check and Verified by, and the spec sections and
  acceptance entries, where `AGENTS.md` names them.
- A feature across repos keeps its issue in the lead repo, naming the repos in merge order;
  it has one branch name and a PR per repo.
- Issue types Epic and Feature where the host offers them; else the epic's title opens with
  `Epic <nn>:`.
- An open question is an issue in the milestone, from `templates/question.md`.
- A decision lives in the narrowest issue it governs. A plan change during a task is a re-plan.

## Stacking

A feature waiting on review or merge blocks nothing: the next feature stacks on its branch
(`epc worktree add <branch> --base <parent>`). It takes the parent's new landings through
`epc worktree merge <branch>`; a moved `main` reaches it through its parent:
`epc worktree merge <parent>` first. Wait only when all planned work is the user's.

## Task loop

Run `epc sync` at the start of each session. Before a feature's first task, the base check
passes in its worktree and the epic preconditions `AGENTS.md` names hold. Each screen the
feature needs is accepted, where `AGENTS.md` names accepted designs; else the design skill
proposes it and its acceptance goes to the user as an item. `epc` warns at each checkout it adds
where a repo holds no `check.commit`; on it, raise one `epc pr needs` item per repo once the
first squash opens the draft PR, proposing a `check.commit`: the verify skill's check, where it
gives one. Where neither gives a check, skip the base check; each task's check and `check.merge`
are the tasks' tests. Independent tasks with disjoint files run at once; the rest in plan order.
Worktrees: a feature's `epc worktree add <branch> [--base <ref>] [--repo <name>]`; a task's
`epc worktree add --task <n> <branch> [--title <title>]`, the title for a fix task.

1. **Implement.** A worker-tier `implementer` commits each checked step on the task branch.
2. **Check.** Rerun the task's check on the branch head. Red: the same implementer gets the
   failure verbatim.
3. **Review.** A fresh worker-tier `reviewer` reviews the task branch's range against the
   current feature issue.
4. **Settle.** The implementer answers each blocking finding; the same reviewer confirms,
   up to three rounds. Advisory findings get one pass. A disputed finding closes only on
   spec text, a test or a measurement.
5. **Land.** `epc worktree squash <task> <branch> -m <message>`. A failed squash leaves the
   feature branch unchanged: the implementer merges the feature branch into the task branch
   and fixes it there, the reviewer confirms once, and the squash reruns.

Briefs name the feature issue and the task, and point at files; a fix brief adds the
findings by ID. A review brief sets goal and scope and lets the reviewer explore.

## Stop rules

Each route runs once per task:

- **Late fix**: round 3 ends with blocking findings, or their count stops falling, and the
  implementer accepts them. It fixes them; the reviewer confirms once.
- **Dispute**: at the Late fix trigger the implementer disputes a finding; or a finding reopens;
  or a fix undoes an earlier one. A fresh senior-tier `reviewer` rules on the goal, the spec
  text and both positions; the implementer fixes what it upholds; that reviewer confirms once.
- **Stuck check**: a repeated failure or a third red check. One senior-tier `implementer` pass.
- **Re-plan**: the implementer needs files outside the task. Re-scope or split the task in
  the feature issue and restart it.

A task open after its route keeps its folder, branch and In progress line; `epc issue needs`
on the feature issue puts the open finding to the user. Tasks independent of it go on.

## Final review

At each feature's end, after `check.merge`, before the PR is marked ready. Each iteration runs
a senior-tier and a worker-tier `reviewer` in parallel at high effort. Merge their blocking
findings by root cause into fix tasks; advisory findings get one pass. Each fix task, the
advisory pass's included, runs the task loop with a senior-tier `reviewer` given the finding and
the feature's Decisions. The first iteration reviews `<base>..<branch>`; each later one the
previous iteration's fix range and what it touches. The review ends at an iteration with no
blocking findings. Once their count stops falling, a finding reopens, a fix undoes an earlier
one, or a fifth iteration ends with one, those left go to the user as an item in the PR.

## The user's items

- `epc pr needs <n> <item>` puts an item due before the merge to the user; `epc issue needs`
  one due after it (publishing, a release, a repository setting) or a blocked task's.
  `epc pr needs <n> --done` and `epc issue needs <n> --done` check an item once answered.
- A task verified by the user is implemented, checked and reviewed like any other; its check
  goes to the user as an item: what to try, where, and what passes.
- While a PR or issue is the user's, `epc watch` runs in the background, whatever else runs:
  armed right after `epc pr needs`, `epc issue needs` or `epc pr ready` with the command each
  prints last. At each exit, act on the changed items and re-arm from the watch's last line,
  `since <time>`, until the item is done. Your own writes it reports need no action.
- A harness without background commands, or a watch exiting 1, keeps the reads of Resuming.

## The host

Read issues and PRs through `epc issue view` and `epc pr view`; everything else is plain `gh`.
Work on the repo's own branches. Leave the bookkeeping the conventions block lists to `epc`.

## Close

1. `check.merge`, then the final review; after its last fix task, `check.merge` on the head.
2. Make the PR body final from `templates/pr.md`: read it (`epc pr view <n>`) right before
   the write (`gh pr edit <n> --body-file -`), keeping its Feature line and its checked
   boxes. Its Review section holds each ruling with its evidence.
3. `epc pr ready <n>`; where it refuses on a pending check, `epc watch --pr <n>`, then
   `epc pr ready <n>` again. Once it marks the PR ready, arm the command it prints last.
4. The user merges; then `epc sync`.

The epic's close checks its standing note is empty, then deletes it.

## Resuming

At the start of each session and when the user says so, note the time
(`date -u +%Y-%m-%dT%H:%M:%SZ`), then read the PRs and issues assigned to the user, the feature
issues' task lists, `epc worktree list`, `git log --grep 'Task: '` and the standing note;
while an item is the user's, arm `epc watch --since <time>`.

## Notes

The standing note is `<ws>/.notes/<epic>.md`, `<epic>` the milestone's title in lower case
with `-` for each space. The conventions block gives each kind of note its home.
