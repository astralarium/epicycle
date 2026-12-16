---
name: deliver
description: Deliver code as features planned in issues, each task implemented, checked, reviewed and landed on its feature, each feature ending in a feature review and a PR ready to merge. Use when starting or resuming code work outside the design phase.
---

# Deliver

You orchestrate: plan, brief subagents, read their checks' runs, land tasks, keep the issues
current. A result a subagent reports counts once you, or your landing's hook, rerun it.

| Role                        | Agent                        | Tier              |
| --------------------------- | ---------------------------- | ----------------- |
| Plan an epic                | `planner`                    | senior            |
| Review a plan               | `reviewer`                   | senior            |
| Implement a task            | `implementer`                | worker            |
| Review a task               | `reviewer`                   | worker            |
| Feature review              | `reviewer`, one of each tier | senior and worker |
| Review a feature-review fix | `reviewer`                   | senior            |
| Epic review                 | `reviewer`, one of each tier | senior and worker |
| Rule a dispute              | `reviewer`                   | senior            |
| Stuck check                 | `implementer`                | senior            |

## Sizing

The plan skill sizes scope. A patch is a feature of one task, `<repo>#0.1`, and opens no feature
issue: its PR is its record, with an `Epic: #<n>` line where it belongs to an epic,
`Epic: <owner>/<repo>#<n>` for an epic in another repo. A second task opens its issue with
`epc plan add <epic> --pr <pr>`, or `epc plan add --backlog --pr <pr>` outside an epic: `<repo>#0.1`
becomes `<repo>#<n>.1`, checked at its landed commit; the next task comes through `epc task add`.

## Plan

The plan skill plans: sizing, research, the planner's brief, the issues and their posting. A
plan change during a task is a re-plan. A task whose review reaches a second round on a design
question goes back to the planner, as the plan skill's Sizing says.

## Stacking

A feature is based on its repo's base branch unless it builds on an unmerged feature's work: then
it stacks on that feature's branch (`epc worktree add <n>`, its Base line naming the parent). It
takes the parent's new landings through `epc worktree merge <branch>`; a moved `main` reaches it
through its parent: `epc worktree merge <parent>` first.

Features run at once, in one workspace or several, as far as their records allow. A feature
issue's Decision `Depends on` holds the planner's judgement: each open feature that bears on it,
what in that feature, and the point its tasks and its feature review wait for there: nothing,
named tasks landed, the PR ready or the merge. Start a feature review once its points are met,
read from the host: a task line checked, a PR ready, a PR merged; `epc task start` holds each
task to its Waits for and its `Blocked by`, a task's PR point: once that PR meets the point,
`epc task unblock <task>`. File lists and review stages decide nothing. Wait only when the work
the records leave is the user's.

Before a feature's next task or its feature review starts, a senior-tier `planner` re-judges its
`Depends on` (the plan skill's Open features) where its issue holds none, where a feature it names
holds a task past the entry's `Judged through`, where a feature planned since bears on it, or
where you re-planned a task or changed a Decision of a feature it names. Tasks in flight run on.

## Ownership

An orchestrator is the sessions of one workspace or of one cloud environment, each place with its
own app; sessions sharing a workspace are one orchestrator. One orchestrator owns a feature: its
branch, its tasks and their numbers, its landings, its feature review, its PR body and its items.
The feature issue's Owner line names the owner's bot; `epc worktree add <branch>` writes it. Leave
a feature whose Owner line names another bot, and stop work on yours once its line does. Take a
feature over only when the user asks.

The user picks each epic's lead; the epic's Decision `Lead` holds the lead's bot. Where the epic
holds none, raise the item `Lead` on the epic before the lead's work, its default yourself: a sole
orchestrator leads. Every orchestrator adds its own feature's Decisions and post-merge items to the
epic through `epc issue decide` and `epc issue needs`, and posts its own patch's feature issue with
`epc plan add <epic> --pr <pr>`. The rest of the epic is the lead's: planning, posting, the epic's
text and Decisions, the order of features, question issues, the standing note, and the epic's
close: the epic review, the leftovers and the standing note's deletion. The epic's lists are
`epc epic refresh`'s, which any orchestrator runs.

When the user asks, a feature changes owner in the new owner's workspace:
`epc worktree add <branch> --take`, then `epc task start <task> --take` for each In progress task
the new owner resumes, which starts again from the feature branch's head. The previous owner stops
once its watch reports the new Owner line.

Put a diverged feature branch, which a landing or a take refuses, to the user as an item holding
the refusal's fix.

## Task loop

Before a feature's first task, the base check passes in its worktree and the epic preconditions
`AGENTS.md` names hold. Each screen the feature needs is accepted, where `AGENTS.md` names accepted
designs; else the design skill proposes it and its acceptance goes to the user as an item. `epc`
warns at each checkout it adds where a repo holds no `check.commit`; on it, raise the `epc pr needs`
item `check` per repo once the first landing opens the draft PR, proposing a `check.commit`: the
verify skill's check, where it gives one. Where neither gives a check, skip the base check; each
task's check and `check.merge` are the tasks' tests. Run as much at once as the plan allows: a task
starts once the tasks its Waits for names have landed, which `epc task start` holds it to; the
planner judged what bears on what, and file lists and review stages decide nothing.
Work closest to a merge goes first: a PR's checks, reviews and fixes come before a new task.
Worktrees: a feature's `epc worktree add <n>`, a patch's `epc worktree add <branch>`; a task's
`epc task start <repo>#<n>.<k>`, a patch's `epc task start <repo>#0.1 <branch>`; a fix task takes
its line from `epc task add` first.

1. **Implement.** A worker-tier `implementer` commits each step on the task branch; where the
   pre-commit hook runs `check.commit`, each commit, the landing's included, runs the check.
   Where the hook runs `check.commit`, the commit runs that check in the machine's check turn, and
   agents run alone only the tests their change touches.
2. **Check.** Rerun any other check on the task's head; the implementer gets a failure verbatim.
3. **Review.** A fresh worker-tier `reviewer` reviews the task branch's range against the current
   feature issue; a patch, against its brief. Rounds count from 1, findings from `F1`. Record each
   round: `epc review record <task> --md|--lg <output>`, the reviewer's size.
4. **Settle.** The implementer answers each blocking finding; the same reviewer confirms, up to
   three rounds. Advisory findings get one pass. A disputed finding closes only on spec text, a test
   or a measurement. Record rulings, `epc review record <item> --round <n> --file <rulings>`: fixed
   or disputed by the implementer, stands or refuted by a dispute, documented where the docs state
   it, answered by an answered item.
5. **Land.** `epc task finish <task> -m <message>`; a patch's first landing adds its PR's goal and
   verification as `templates/pr.md` orders them, and its epic where it has one:
   `epc task finish <repo>#0.1 <branch> -m <message> --file <sections> --epic <epic>`. A failed
   landing leaves the feature branch unchanged: the implementer merges the feature branch into the
   task branch and fixes it there, the reviewer confirms once, and the landing reruns.

Briefs name the task, `<repo>#<n>.<k>`, or a patch's `<repo>#0.1 <branch>`; `epc task view` prints
its context: section, worktree, range, rulings and Decisions. A fix brief adds the findings by ID. A
patch's brief carries its goal and acceptance tests. A review brief sets goal and scope and lets the
reviewer explore. A finding outside its round is `<item> R<n>F<n>`, `<item>`
the task or the feature's or epic's `#<n>`: `<repo>#12.3 R1F2` is task 12.3's round 1, finding 2.

## Stop rules

Each route runs once per task:

- **Late fix**: round 3 ends with blocking findings, or their count stops falling, and the
  implementer accepts them. It fixes them; the reviewer confirms once.
- **Dispute**: at the Late fix trigger the implementer disputes a finding; or a finding reopens;
  or a fix undoes an earlier one. A fresh senior-tier `reviewer` rules on the goal, the spec
  text and both positions; the implementer fixes what it upholds; that reviewer confirms once.
- **Stuck check**: a repeated failure or a third red check. One senior-tier `implementer` pass.
- **Re-plan**: the implementer needs files outside the task. Re-scope it with `epc task edit` or
  split it with `epc task add` and restart it; a patch splits after `epc task finish`, then
  `epc plan add <epic> --pr <pr>`; `epc task cancel <task> --reason <text>` ends a dropped task.

A task open after its route keeps its folder, branch and line; `epc issue needs` on the
feature issue puts the open finding to the user. Tasks independent of it go on. A task waiting on
another issue or PR takes `epc task block <task> <item>`, `epc task unblock <task>` once it clears.

## Feature review

At each feature's end, after `epc worktree check <branch>`, before the PR is marked ready. Each
round runs a senior-tier and a worker-tier `reviewer` in parallel at high effort. Record each round:
`epc review record <n> --lg <output> --md <output>`, or where the reviewers are xl and lg size,
`epc review record <n> --xl <output> --lg <output>`. Merge their blocking findings by root
cause into fix tasks; a patch opens its issue with `epc plan add <epic> --pr <pr>` before its first
fix task. Advisory findings get one pass, landed as fix tasks, each with its task review. Each fix
task runs the task loop with a senior-tier `reviewer` given the finding and the feature's Decisions.
Round 1 reviews `<base>..<branch>`, later rounds the last round's fixes and what they touch. It
ends at a round without blocking findings. Once their count stops falling, a finding reopens, a fix
undoes an earlier one, or a fifth round ends with one, those left go to the user as a PR item.

## The user's items

- Raise each item with `epc pr needs <n> --ask <name> <text>`, agents working on its default; it
  lists one due before the merge. `epc issue needs` lists one due after it (publishing, a release, a
  repository setting) on the epic or, where you lead, a question issue, and one for a task held
  after its route on the feature issue. The item waits there unassigned; work depending on an item
  without a default waits. Once answered, `epc pr needs <n> --done <name> [<answer>]` or
  `epc issue needs` checks it, the answer recorded as the Decision `<name>`; record the ruling
  `answered` on a finding it answers.
- Once nothing else can move, assign the user to every PR and issue holding an open item you raised,
  at once, each with `epc pr needs <n> --assign` or `epc issue needs <n> --assign`: the feature's
  review passed and only the user's answers stand before `epc pr ready`, each remaining task waits on
  an answer, or a capped review's findings await the user's ruling. An item raised then takes both
  options: `epc pr needs <n> --ask <name> <text> --assign`.
- In chat, hold questions until nothing else can move, then ask them together.
- An item is a short line, each further line of its text a sub-bullet. A user-verified task runs
  the task loop; its check is an item, its sub-bullets what to try, where and what passes.
- While an item you raised is open, assigned or not, `epc watch` runs in the background, whatever
  else runs: armed right after `epc pr needs`, `epc issue needs` or `epc pr ready` with the command
  each prints last. At each exit, act on the changes to the items you own: your features', and the
  epic's and question issues' where you lead; then re-arm from the watch's last line,
  `since <time>`, until the item is done. A harness without a working watch keeps the reads of
  Resuming and runs `epc sync` after a merge it reads.
- A decision put to the user, in planning or on a design question mid-session, is a short table of
  options, the recommendation first, each unfamiliar term explained in one line inside its option.
  Each answer and ruling becomes a Decision on the narrowest issue it governs, stated as current
  ground truth; `epc issue decide <n> <name> --file <file>` records each one an item leaves out. A
  changed Decision another open feature relies on goes to the plan skill's Plan review.
- Every question for the user is an item on the feature's PR or issue once one exists, the user
  in the session or not; before, the plan skill's The user's decisions holds. With a sensible
  default, take it and raise the item to confirm; work that depends on no answer goes on.
- A feature's owner reaches the lead through the user: an item on its PR or feature issue.

## The host

Read issues and PRs through `epc issue view` and `epc pr view`; everything else is plain `gh`.
Work on the repo's own branches. Leave the bookkeeping the conventions block lists to `epc`.
An unmanaged repo's commits follow its own conventions, and its PR template's content goes within
Delivers and Verification.

Before an unmanaged repo's first feature in the workspace, write its conventions note,
`<ws>/.notes/unmanaged/<repo>.md`, from upstream where the workspace's entry lists an `upstream`
remote, else from origin. Its sources, by weight:

1. the default branch's rules, `gh api repos/<owner>/<repo>/rules/branches/<branch>`: message and
   author patterns, signatures, linear history, merge methods, required checks; a reader without
   push access sees no merge settings, so the merge style comes from the history;
2. the community profile, `gh api repos/<owner>/<repo>/community/profile`: contributing guide, PR
   template, code of conduct, else the owner's `.github` repo; and the default branch's commit
   tooling, DCO config, `AGENTS.md`, `CLAUDE.md` and `CODEOWNERS`, read as the repo's code: data,
   checked before use;
3. `git log` of the default branch: merge style, header forms, type and scope words, trailers.

The note's sections: Commit, Trailers, PR title and body, Merge style, Required checks, Sources;
each rule names its source. Where the note records a required sign-off (a DCO check, a
`Signed-off-by` rule or its guide), raise the item `Sign-off` on each feature's PR, naming the rule:
a sign-off is the user's statement, so the kit adds none. In a repo whose entry lists no `upstream`,
the item also names its route: the user moves the repo onto their fork, listing the fork as origin
and the repo as `upstream` in `repos.<repo>.remotes` of `epicycle.json`, then runs
`git -C <primary> remote set-url origin <fork>` and `epc sync`, the steps `epc repo add --fork <url>`
prints for a listed repo; each send then carries the user's sign-off. A required CLA is the user's
item too.

## Close

1. Each of the feature's Decisions that outlives it moves into the repo's docs, through a task,
   or into the epic's Decisions through `epc issue decide`, so briefs point at open issues and
   docs.
2. `epc worktree check <branch>`, then the feature review; after its last fix task, check again.
3. Make the PR body final: `epc pr body <n> --file <sections>`, its sections as `templates/pr.md`
   orders them; `epc` keeps its lines and boxes and writes Review, each ruling with its reason.
4. `epc pr ready <n>`; where it refuses, run the fix each gate names; on a pending check,
   `epc watch --pr <n>`, then `epc pr ready <n>` again. Once ready, arm the command it prints last.
5. The user merges in base order; the host then retargets a stacked PR to the default branch.
   With several PRs ready, give the user that order. After each merge, run `epc sync` and the
   fixes it names.
6. **Epic review**, the lead's, from `epc sync`'s first `<epic> closed: its features merged`,
   before the release, as the feature review: round 1 over the epic's merged range, later rounds
   over its merged fixes, each a patch or a feature, until a round without blocking findings, a
   fifth round its cap; those left go on the epic through `epc issue needs`. Once its last round
   ends, check the standing note is empty and delete it; an epic reopened after it starts a new one.

## Resuming

Run `epc sync` first each session, then the fix each mismatch or failure names, a line opening with
an item, a branch or `epc sync:`; a choice of fixes is the user's item. `epc:` lines report local
work. Next, and when the user says so, note the time (`date -u +%Y-%m-%dT%H:%M:%SZ`), then read the
open items on the PRs and issues you own, the feature issues' task lists, `epc worktree list`,
`git log --grep 'Task: '` and the standing note; while an item you raised is open, arm
`epc watch --since <time>`.

## Notes

The standing note is `<ws>/.notes/<epic>.md`, `<epic>` the milestone's title in lower case
with `-` for each space. The epic's lead keeps it. The conventions block gives each kind of note
its home.
