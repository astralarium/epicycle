---
name: deliver
description: Deliver code as features planned in issues, each task implemented, checked, reviewed and finished on its feature, each feature ending in a feature review and a PR ready to merge. Use when starting or resuming code work outside the design phase.
---

# Deliver

You orchestrate: you brief subagents, finish tasks and keep the issues current.
Trust a result only after you, or `epc task finish`, ran its check again.
Where `epc` refuses, do what the refusal says.

| Role | Agent | Size | Effort |
| -- | -- | -- | -- |
| Look up, keep the books, edit mechanically | any, or inline | sm | low |
| Plan an epic | `planner` | xl | high |
| Plan a feature or a change | `planner` | lg | high |
| Review a new epic's plan | two `reviewer`s | xl and lg | high |
| Review a feature's tasks before it starts | two `reviewer`s | lg and md | high |
| Review a plan's edits | `reviewer` | lg | medium |
| Implement a task | `implementer` | md; lg after two failed attempts | medium |
| Review a task or a fix task | `reviewer` | md | medium |
| Review a patch | `reviewer` | md | medium |
| Review a `!` or security-sensitive patch | two `reviewer`s | xl and lg | high |
| Feature review | two `reviewer`s | lg and md; xl and lg for a `!` change or security-sensitive code | high |
| Epic review | two `reviewer`s | xl and lg | high |
| Fix review | `reviewer` | the review's strongest size | medium |
| Resolution review | `reviewer` | lg | medium |

Use this table for every launch; the text below names only the role.
Pass the Effort as the launch's effort, where the harness takes one.
For a plan review, run the smaller reviewer on another model family where the harness has one.
Security-sensitive code is what `AGENTS.md` names so.
Where it names none, it is code that handles credentials, keys or permissions, or runs unattended.

## Start

Each session:

1. Run `epc sync`, then the fix each line names.
   If a line offers a choice, ask the user.
2. Note the time: `date -u +%Y-%m-%dT%H:%M:%SZ`.
3. Read the epic's Decisions and open items, your features' task lists and items,
   and `epc worktree list`.
   Read each open PR of your features with `epc pr view`:
   the autopilot shows nothing the user wrote before the time of step 2.
4. Run the first step `epc next` prints, and repeat until it prints no command.
5. Run `epc autopilot --since <time>` in the background, and keep it running.

The autopilot exits when it needs you.
Act on its lines, run `epc next` until it prints no command,
then start it again with the time on its last line.
If another session of the workspace already runs it, run `epc watch` instead.
If the harness has no background commands, run `epc next` after each change,
and the steps it prints.

## Choose the work

The plan skill plans, and sizes each piece of work.
If the next feature is an outline, first have its tasks written, as the plan skill's Outlines says.

If you lead an epic, run `epc epic refresh <epic>`.
If `epc next` names a failed check of a default branch, the epic's lead repairs that first;
where no epic has a lead, you do.
If another orchestrator leads, name the failure to the user once and go on.
Finish what is closest to a merge first: a PR's checks, reviews and fixes come before a new task.
Then start tasks of the next few features, in the epic's order,
also while you wait for the user, an agent or a check: `epc next` names one that can start.
Start a task of a later feature only if no earlier draft changes the same files
and no check is waiting for its turn.

- Start a feature: `epc feature start <issue>`, then run the first step `epc next` prints,
  and repeat until it prints no command.
- Start a patch without an issue: `epc feature start <branch> --title <title>`,
  with `--epic <epic>` in an epic and `--file <section>` for the task's goal and acceptance tests.
  It opens the issue, and the patch is its task `#<n>.1`.
- If `epc feature start` refuses a name in use, take another name at once and say so.
  For a feature with an issue, put that name in the issue's title first.
  Take a branch over or remove it only with the user's word.
- Before the first task, the repo's check passes on the base,
  and the preconditions `AGENTS.md` names hold.
- If `AGENTS.md` names accepted designs, the user first accepts each screen the feature needs.
  The design skill `AGENTS.md` names proposes a missing one.
- If `epc` warns that a repo has no check, raise the item `check` and propose a `check.feature`.
  Until then, a task's check is its own tests.

A feature starts from the default branch,
or from another feature's branch if it builds on that work.

A draft takes another PR's commits in two cases:

- It builds on that PR.
- That PR is ready and the two conflict.

Take a base's new commits only when a task needs them: `epc feature merge <branch>`.
PRs merge by squash, and only that command merges a base past a squash-merged PR:
use neither `git merge` nor the host's Update branch button.
Resolve a conflict `epc next` names at once, in the merge's task worktree,
and run the tests it touches.

## Do a task

1. **Implement.** Run `epc task start <task>`, then brief an implementer.
2. **Check.** Run any check that `epc task finish` does not run.
   Give the implementer a failure word for word.
3. **Review.** Brief a fresh reviewer, the range in shas.
   Record its file: `epc review record <task> --commit <sha> --md <output>`.
   `<sha>` is the end of the range in the brief.
   If the task's Verified by is `user`, also raise an item that says what to test.
4. **Settle.** The implementer answers each finding.
   Record a ruling for each defect and each suggestion you take:
   `epc review record <task> --round <n> --file <rulings>`.
   Rule after the last commit of the fix.
5. **Finish.** Run `epc task finish <task> -m <message>`.
   A commit past the one the reviewer read takes a ruling that names the change,
   `fixed`, `confirmed` or `documented`, or another round first.

A brief names the task, `<repo>#<n>.<k>`; `epc task view` prints the rest.
A fix brief gives the round's numbers of the findings to fix; `epc task view` prints them.
A review brief gives the goal and the scope, never your own opinion of the code.
It names a file in your scratchpad for the reviewer's output.
Resume an agent only while its context is small; otherwise brief a fresh one.

If a finish says to merge the feature into the task,
the implementer merges and fixes the failure there.
A resolution review covers the merge; then finish again.
A clean base merge ran no `check.feature`:
`epc check` in the feature worktree shows whether the failure is the feature's.

### A patch

Review a patch once, as the table says, and settle it before its finish.
After the finish, record its review, rulings and fix review on the PR, in order,
each naming the finished commit.
For the rest, a patch with an issue is delivered as a feature.

A patch without an issue is the task `<repo>#0.1`, and its commands also take its branch.
Its brief carries its goal and acceptance tests,
and a fix brief names the reviewer's file.
The first finish also writes the PR, with sections in the order of `templates/pr.md.tmpl`:
`epc task finish <repo>#0.1 <branch> -m <message> --file <sections> --epic <epic>`,
without the last option for a patch outside an epic.
It documents its lasting Decisions itself.
Then follow steps 2, 6 and 7 of Finish a feature.
A second task needs an issue first: `epc plan add <epic> --pr <pr>`,
or `epc plan add --backlog --pr <pr>` for a patch outside an epic.

## Settle findings

A review has two rounds: the review, then one fix review by a fresh reviewer.
A review without defects ends after round one.

- Fix a suggestion that changes behaviour or makes the code clearer.
- A fix that a test or a command confirms is `confirmed` and needs no fix review.
- Every other fix of a defect goes to the fix review.
- The implementer may contest a finding with spec text, a test or a measurement.
  If that evidence holds, rule the finding `refuted`; without it, the defect is fixed.
  If the answer is a choice, ask the user.
- A defect left after the fix review is `documented` if the docs can state it.
  Otherwise, ask the user.
- The implementer fixes a slip in the code.
  A defect in the design goes back to the planner.

A resolution review reads only how conflicts were resolved.
Record it as a round of its own, after the fix review.
Its defects are fixed and take a fix review too.

In its own round a finding reads `finding 3`.
Anywhere else it reads `<reference> R<n>F<n>`, `<reference>` the reviewed item:
`#193 R1F3` in its own repo, `<owner>/<repo>#193 R1F3` in the text of another,
and `#70.11 R1F2` for a task's review.

## When a task is stuck

Take each of these steps once per task:

- The check fails again after two attempts: give the task to an lg-size implementer.
- The task needs files outside its plan: change it with `epc task edit`,
  or split it with `epc task add`.
  A test that fails only on a message's wording is no reason to re-plan.
- The task is no longer wanted: `epc task cancel <task> --reason <text>`.

If the task is still open after that, raise the finding with `epc issue needs`,
and go on with other tasks.

Once a wait set with `epc task block` is over, run `epc task unblock <task>`.

## Finish a feature

1. Move each Decision that outlives the feature into the repo's docs, through a task.
   If the docs do not fit, move the Decision to the epic,
   or where another leads, an issue in its milestone: `epc issue decide`.
2. Run `epc feature check <branch>`.
3. Run the feature review: two reviewers, in parallel,
   briefed with the range `epc review view <pr>` prints.
   Record both files, each under its size:
   `epc review record <pr> --commit <sha> --lg <output> --md <output>`.
4. Merge the findings you fix by root cause into fix tasks, and do each as a task with its own review.
5. After a fix, run `epc feature check <branch>` again.
   One fix review covers every fix that Settle findings sends to it.
6. Write the PR's title, `gh pr edit <n> -R <owner>/<repo> --title <title>`,
   and its sections, `epc pr body <pr> --file <sections>`.
   The PR's commit is the title, with ` (#<n>)` added, and the description:
   write the title as a commit header.
   A breaking change takes `!` in the title and a `BREAKING CHANGE:` footer at the end of Delivers.
   Write no close, fix or resolve ahead of a task or an issue:
   the PR closes an issue only by its Closes line.
7. Run `epc pr ready <pr>` at once: the merge waits for the host's checks, you do not.

A PR that holds another open PR's commits stays a draft.
Its Needs attention says `Ready once #<n> merges`.
The autopilot marks it ready after that merge, and names one it cannot mark.
If its files changed, run `epc feature check <branch>`, then `epc pr ready <pr>` again.

A ready PR takes no commits.
To change one, run `epc pr draft <pr>` first, then the steps from 2 that the change needs.
If merges brought conflicts since the last review, one resolution review covers them all.

The epic's features have merged once each is done or dropped, one of them merged,
and no patch of it is open.
The lead then runs the epic review, before any release: one round, and one fix review.
Brief it with the ranges `epc review view <epic>` prints, one for each repo.
Record it: `epc review record <epic> --commit <sha> [--commit <sha>...] --xl <output> --lg <output>`,
with the end of each range.
Its defects become patches or features.
`epc epic refresh` closes the epic once its features have merged,
its milestones hold no other open issue and its Needs attention holds no unchecked item.
Close the milestone after the epic.

## User items

Every question for the user is an item, even while the user is in the session.
Before a feature's issue exists, the plan skill's User decisions applies.

- Before the merge: `epc pr needs <pr> --ask <name> <text>`.
- After the merge, such as a release or a repository setting:
  `epc issue needs <issue> --ask <name> <text>` on the epic, if you lead it.
  If another leads, open a question issue in the epic's milestone and raise the item there.
  If no epic holds the work, open a question issue without a milestone.
- For a task that is stuck, or before the PR exists: the same on the feature issue.

Where a sensible default exists, take it, and ask the user to confirm.
Keep working on what does not depend on the answer, also where `epc next` skips the item's feature.
A task that waits takes a task id in `Waits for`, or `epc task block <task> <issue or PR>`.
Once nothing else can move, ask your questions in chat together,
and assign the user everywhere you hold an open item:
`epc pr needs <pr> --assign` and `epc issue needs <issue> --assign`.

- Write an item as one short line, with details as sub-bullets.
- To ask for a decision, give a short table of options with your recommendation first,
  and explain each unfamiliar term in one line.
- To ask the user to test something, say what to try, where, and what should happen.
- Record each answer, one given in chat too, with `epc pr needs <pr> --done <name> <answer>`
  or `epc issue needs <issue> --done <name> <answer>`.
  A decision no item asked for takes `epc issue decide <issue> <name> --file <file>`.
- Answer a question in a review comment where it was asked:
  `epc pr reply <pr> <comment-id> <text>`.
- If the user requests changes on a ready PR, run `epc pr draft <pr>` before the fix.
- Call the user's step before a merge an approval; a review is an agent's.

A Decision sits on the narrowest issue it governs, states what holds now, and gives its reason.
If another open feature relies on a Decision you changed, run the plan skill's Plan review.

## Ownership

One orchestrator owns a feature; its issue's Owner line names the owner.
`epc worktree list` opens with your workspace's name
and ends with the issues other orchestrators own.
Tell the user your orchestrator's name once it has one.

- Take a feature over only when the user asks: `epc feature take <branch>`,
  then `epc sync`, then `epc task start <task> --take` for each task in progress.
- If your feature's Owner line names another orchestrator, stop work on the feature,
  and tell the user what your workspace alone holds.
- If all your remaining work waits on another orchestrator's feature,
  tell the user the feature, its owner and its last change.
- If a branch has diverged from origin's, ask the user.

One orchestrator leads an epic; the epic's Owner line names it.
Only the lead writes the epic's text.
Without the agents' app no Owner line is written, and you lead each epic.

- Take the lead only at the user's word: `epc epic refresh <epic> --take`.
  If an epic has no lead, ask the user which orchestrator leads it.
- The lead is an orchestrator that keeps running, on a person's machine where one exists.
  Its workspace lists each repo of the epic.
- The lead plans the epic, keeps its text and order, and runs its review.
  It removes an epic's Decision once its work has merged.
- The other orchestrators put a Decision or an item for the epic on an issue in its milestone,
  and reach the lead through the user.
- An epic's Needs attention names a quiet feature:
  its orchestrator wrote nothing for a day and has nothing to wait for.
  The user says who takes it over; its owner, if it still runs, goes on with it.

## Where follow-ups go

| Follow-up | Home |
| -- | -- |
| Your open feature needs it | a task there |
| It belongs to the epic, and you lead | a feature in the epic |
| It belongs to the epic, and another leads | a feature in the backlog, and a question issue in the epic's milestone |
| Anything else | a feature in the backlog |

## The host

Edit an issue's text with `epc issue edit` and a PR's with `epc pr body`.
Use plain `gh` for everything `epc` does not cover.
For a repo without `epicycle.json`, read `conventions.md` beside this file before each feature.
To adopt the workflow in a repo, the patch `chore/epicycle`, read `adopt.md` beside this file.
