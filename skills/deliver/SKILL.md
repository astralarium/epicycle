---
name: deliver
description: Deliver code as features planned in issues, each task implemented, checked, reviewed and finished on its feature, each feature ending in a feature review and a PR ready to merge. Use when starting or resuming code work outside the design phase.
---

# Deliver

You orchestrate: plan, brief subagents,
read their checks' runs, finish tasks, keep the issues current.
A result a subagent reports counts once you, or the finishing hook, rerun it.

| Role                                                           | Agent           | Size                                                                                                                  | Effort |
| -------------------------------------------------------------- | --------------- | --------------------------------------------------------------------------------------------------------------------- | ------ |
| Look up, keep the books, edit mechanically                     | any, or inline  | sm                                                                                                                    | low    |
| Plan an epic                                                   | `planner`       | xl                                                                                                                    | high   |
| Plan a feature or a change, re-judge a `Depends on`            | `planner`       | lg                                                                                                                    | high   |
| Review a new epic's plan                                       | two `reviewer`s | xl and lg, the lg-size one on another model family where the harness offers one                                       | high   |
| Review a new feature's plan                                    | two `reviewer`s | lg and md, the md-size one on another model family where the harness offers one                                       | high   |
| Review a plan's edits: its rest re-planned, a changed Decision | `reviewer`      | lg                                                                                                                    | medium |
| Implement a task                                               | `implementer`   | md; lg after two failed attempts                                                                                      | medium |
| Review a task, a fix task included                             | `reviewer`      | md                                                                                                                    | medium |
| Feature review                                                 | two `reviewer`s | lg and md; xl and lg for a feature whose plan marks a `!` change or that touches the guard, the hooks, tokens or keys | high   |
| Epic review, before a release                                  | two `reviewer`s | xl and lg                                                                                                             | high   |
| Fix review                                                     | `reviewer`      | the review's strongest size                                                                                           | medium |
| Resolution review                                              | `reviewer`      | lg                                                                                                                    | medium |
| Rule a dispute                                                 | `reviewer`      | xl                                                                                                                    | high   |

## Sizing

The plan skill sizes scope.
A patch is a feature of one task, `<repo>#0.1`, and opens no feature issue:
its PR is its record, with an `Epic: #<n>` line where it belongs to an epic,
`Epic: <owner>/<repo>#<n>` for an epic in another repo.
A second task opens its issue with `epc plan add <epic> --pr <pr>`,
or `epc plan add --backlog --pr <pr>` outside an epic: `<repo>#0.1` becomes `<repo>#<n>.1`,
checked at its task commit; the next task comes through `epc task add`.

## Plan

The plan skill plans: sizing, research, the planner's brief, the issues and their posting.
An xl-size `planner` at high effort plans an epic, an lg-size one a feature or a change.
A plan change during a task is a re-plan.
A task whose fix review leaves a defect on a design question goes back to the planner,
as the plan skill's Sizing says.

## Stacking

A feature is based on its repo's base branch unless it builds on an unmerged feature's work:
then it stacks on that feature's branch (`epc worktree add <n>`, its Base line naming the parent).
It takes the parent's new commits through `epc worktree merge <branch>`
once a task needs them, and at once where `epc next` names their conflict;
a moved `main` reaches it through its parent: `epc worktree merge <parent>` first.

A feature issue's Decision `Depends on` holds the planner's judgement:
each open feature that bears on it, what in that feature,
and the point its tasks and its feature review wait for there:
nothing, named tasks finished, the PR ready, or the merge where the work needs the merged commit.
Start a feature review once its points are met, read from the host: a task line checked,
a PR ready, a PR merged.
`epc task start` holds each task to its Waits for and `Blocked by`;
once a task's PR meets the point, run `epc task unblock <task>`.
File lists and review stages decide nothing about what bears on what.

Before a feature's next task or its feature review starts,
an lg-size `planner` at high effort re-judges its `Depends on` (the plan skill's Open features)
where its issue holds none, where a feature it names holds a task past the entry's `Judged through`,
where a feature planned since bears on it,
or where you re-planned a task or changed a Decision of a feature it names.
Tasks in flight run on.

**Starting work.** Start work for the next few open features in the epic's sub-issue order;
later features stay unstarted.
Tasks start across the started features alone, in the epic's merge order:
the next merge's tasks once their own waits are met;
a later merge's task only where it merges without a conflict,
its files clear of every file the open work of the merges ahead of it changes,
and only while no check waits for the check turn.
Check both at each task finish and each merge.
Wait only when the records leave work only the user can do.

**Deferred checks.** A ready PR counts as merged for the work after it.
The PR next to merge is the first draft of its repo in the epic's Merge next list.
The autopilot takes that PR's clean moves, with the check each merge runs:
its base's new commits and the head of each ready PR ahead of it.
A new feature takes its clean moves at its start:
after `epc worktree add <n>`,
run the first step `epc next` prints, then `epc next` again, until it prints none,
before the first `epc task start`,
so new work starts on its base and the head of each ready PR ahead of it.
Once its first task starts it waits as a draft does.
A conflict of any feature you own whose PR is a draft or unopened, with its base
or with the head of a ready PR ahead of it, is yours at once:
the `epc worktree merge` that `epc next` names,
its conflict resolved in the merge's task worktree,
with a quick run of the touched tests beside the merge's check.
A ready PR is up to date with its base, so once it merges main's content equals its head:
taking main then changes no file, and a check holds for every head whose content it checked.
A ready PR that changes returns to draft through `epc pr draft <n>`,
and the work after it takes the change as a base move.
Before its PR is next, a draft takes a clean move only where a task needs the base,
through `epc worktree merge <branch>`.
Once the PR is next and its content changed since its check:
one `epc worktree check <branch>` and one resolution review over every resolution since the last,
recorded as a round after the fix review, then `epc pr ready <n>` again.

## Ownership

An orchestrator is the sessions of one workspace or of one cloud environment,
each place with its own app; sessions sharing a workspace are one orchestrator.
One orchestrator owns a feature: its branch, its tasks and their numbers,
its task finishes, its feature review, its PR body and its items.
The feature issue's Owner line names the owner's bot; `epc worktree add <branch>` writes it.
Leave a feature whose Owner line names another bot, and stop work on yours once its line does.
Take a feature over only when the user asks.

The user picks each epic's lead; the epic's Decision `Lead` holds the lead's bot.
Where the epic holds none, raise the item `Lead` on the epic before the lead's work,
its default yourself: a sole orchestrator leads.
Every orchestrator adds its own feature's Decisions
and post-merge items to the epic through `epc issue decide` and `epc issue needs`,
and posts its own patch's feature issue with `epc plan add <epic> --pr <pr>`.
The lead does the rest of the epic: planning, posting, the epic's text and Decisions,
the order of features, question issues, the standing note, and the epic's close:
the epic review, the leftovers and the standing note's deletion.
`epc epic refresh` writes the epic's lists; any orchestrator runs it.

When the user asks, a feature changes owner in the new owner's workspace:
`epc worktree add <branch> --take`,
then `epc task start <task> --take` for each In progress task the new owner resumes,
which starts again from the feature branch's head.
The previous owner stops once the autopilot reports the new Owner line.

Put a diverged feature branch, which `epc task finish` or a take refuses,
to the user as an item holding the refusal's fix.

## Task loop

Before a feature's first task,
the base check passes in its worktree and the epic preconditions `AGENTS.md` names hold.
Each screen the feature needs is accepted, where `AGENTS.md` names accepted designs;
else the design skill proposes it and its acceptance goes to the user as an item.
`epc` warns at each checkout it adds where a repo holds no `check.commit`; on it,
raise the `epc pr needs` item `check` per repo once the first task finish opens the draft PR,
proposing a `check.commit`: the verify skill's check, where it gives one.
Where neither gives a check, skip the base check;
each task's check and `check.merge` are the tasks' tests.
A task starts once the tasks its Waits for names have finished, which `epc task start` holds it to;
the planner judged what bears on what, and Starting work adds its file clearance for later merges.
Work closest to a merge goes first: a PR's checks, reviews and fixes come before a new task.
A fix task on a ready PR starts after `epc pr draft <n>`:
`epc task finish` and `epc worktree merge` refuse a ready PR.
Worktrees: a feature's `epc worktree add <n>`, a patch's `epc worktree add <branch>`;
a task's `epc task start <repo>#<n>.<k>`, a patch's `epc task start <repo>#0.1 <branch>`;
a fix task takes its line from `epc task add` first.

1. **Implement.** An md-size `implementer` at medium effort commits each step on the task branch;
   where the pre-commit hook runs `check.commit`,
   each commit, the task commit included, runs the check.
   Agents run the verify skill's Quick runs direct, else the tests their change touches.
   Prose changes are verified by review.
   Tasks verified by `check: <command>` need no review round:
   run the command, then record the run with `epc review record <task> --check <file>`.
2. **Check.** Rerun any other check on the task's head; the implementer gets a failure verbatim.
3. **Review.** A fresh md-size `reviewer` at medium effort reviews the task
   branch's range against the current feature issue; a patch, against its brief.
   A review is two rounds, each by a fresh agent: round 1 the review,
   round 2 the fix review; a review with no defects ends at round 1.
   Findings count from `F1`.
   Record the review: `epc review record <task> --md <output>`.
4. **Settle.** The implementer answers each finding, fixing or disputing it.
   Suggestions that change behaviour or clarity get fixed; nits drop.
   A disputed defect goes to Stop rules' Dispute before the fix review.
   Fixes confirmed by a test or command are ruled `confirmed`.
   Other fixes need a fix review:
   a fresh `reviewer` at the review's strongest size and medium effort, round 2;
   the reviewer agent holds its duty.
   Each defect left is ruled `documented` where the docs can state it as an edge case,
   else goes to the user as an item;
   a defect on a design question goes back to the planner first.
   A disputed suggestion closes `disputed`.
   Record rulings with `epc review record <item> --round <n> --file <rulings>`:
   - `fixed` or `disputed`: the implementer
   - `stands` or `refuted`: a dispute
   - `documented`: the docs state it
   - `answered`: an answered item
   - `confirmed`: a test or command confirms the fix
5. **Finish.** `epc task finish <task> -m <message>`;
   a patch's first finish adds its PR's goal and verification as `templates/pr.md.tmpl` orders them,
   and its epic where it has one:
   `epc task finish <repo>#0.1 <branch> -m <message> --file <sections> --epic <epic>`.
   A failed finish leaves the feature branch unchanged:
   the implementer merges the feature branch into the task branch and fixes the failure there,
   a resolution review covers that merge, the implementer fixes its defects on the task branch,
   an lg-size fix review follows, and `epc task finish` runs again.

Briefs name the task, `<repo>#<n>.<k>`, or a patch's `<repo>#0.1 <branch>`;
`epc task view` prints the task's context: section, worktree, range, rulings and Decisions.
A fix brief adds the findings by ID.
A patch's brief carries its goal and acceptance tests.
A review brief sets goal and scope and lets the reviewer explore.
A finding outside its round is `<item> R<n>F<n>`,
`<item>` the task or the feature's or epic's `#<n>`:
`<repo>#12.3 R1F2` is task 12.3's round 1, finding 2.

## Stop rules

Each route runs once per task:

- **Dispute**: the implementer disputes a defect.
  A fresh xl-size `reviewer` at high effort rules on the goal,
  the spec text and both positions, `stands` or `refuted`; the implementer fixes a `stands`.
- **Stuck check**: a repeated failure or a third red check, after two failed attempts.
  An lg-size `implementer` takes the task.
- **Re-plan**: the implementer needs files outside the task.
  Updating a test that fails on a message's wording alone needs no re-plan.
  Re-scope it with `epc task edit` or split it with `epc task add` and restart it;
  a patch splits after `epc task finish`, then `epc plan add <epic> --pr <pr>`;
  `epc task cancel <task> --reason <text>` ends a dropped task.

A task open after its route keeps its folder, branch and line;
`epc issue needs` on the feature issue puts the open finding to the user.
Tasks independent of it go on.
A task waiting on another issue or PR takes `epc task block <task> <item>`,
`epc task unblock <task>` once it clears.

## Feature review

At each feature's end, after `epc worktree check <branch>`, before the PR is marked ready.
Round 1 runs an lg-size and an md-size `reviewer` in parallel at high effort;
an xl-size and an lg-size one for a feature whose plan marks a `!` change or that touches the guard,
the hooks, tokens or keys.
Record it: `epc review record <n> --lg <output> --md <output>`,
or where the reviewers are xl and lg size, `epc review record <n> --xl <output> --lg <output>`.
Merge their defects by root cause into fix tasks;
a patch opens its issue with `epc plan add <epic> --pr <pr>` before its first fix task.
Suggestions that change behaviour or clarity become fix tasks too, and nits drop.
Each fix task runs the task loop with its own md-size task review,
given the finding and the feature's Decisions;
a ready PR returns to draft by `epc pr draft <n>` before the first fix task starts.
Round 1 reviews `<base>..<branch>`.
Round 2 is the fix review, run for defects ruled `fixed`:
one `reviewer` at round 1's strongest size and medium effort over the fix tasks together,
recorded under its size.
Settle rules the other defects: `documented`, else a PR item.
Each fix review suggestion is dropped as a nit, disputed with a reason,
or fixed in a fix task that runs the task loop;
its md-size task review is recorded before `epc task finish`.
A resolution review's defects take fix tasks too,
then a fix review by an lg-size `reviewer` at medium effort.

## User items

- Raise items with `epc pr needs <n> --ask <name> <text>`: items due before the merge,
  agents working on each default.
  It refuses a ready PR; run `epc pr draft <n>` first.
  `epc issue needs` raises items due after the merge (publishing, a release,
  a repository setting) on the epic or, where you lead, a question issue,
  and a task held after its route on the feature issue.
  An item waits there unassigned; work depending on an item without a default waits.
  Check an answered item with `epc pr needs <n> --done <name> [<answer>]` or `epc issue needs`;
  the answer is recorded as the Decision `<name>`.
- Once nothing else can move, assign the user to every PR and issue holding an open item you raised,
  at once, each with `epc pr needs <n> --assign` or `epc issue needs <n> --assign`:
  the feature's review passed and only the user's answers stand before `epc pr ready`,
  each remaining task waits on an answer, or a fix review's defects left await the user's ruling.
  An item raised then takes both options: `epc pr needs <n> --ask <name> <text> --assign`.
- In chat, hold questions until nothing else can move, then ask them together.
- Answer each question among a PR's review comments where the user asked it,
  with `epc pr reply <n> <comment-id> <text>`; `epc pr view <n>` prints the ids.
- A ready PR whose review requests changes returns to draft through `epc pr draft <n>`
  before the fix work.
- An item is a short line, each further line of its text a sub-bullet.
  A user-verified task runs the task loop; its check is an item,
  its sub-bullets what to try, where and what passes.
- Watching: `epc autopilot` runs in the background at all times, whatever else runs.
  It syncs the workspace after a merge, keeps each epic's Merge next list,
  returns a ready PR to draft once work starts on its feature,
  a gate stops passing or its base conflicts with it,
  names each conflict of a feature you own whose PR is a draft or unopened,
  with its base or with a ready PR ahead of it,
  and takes the clean moves into a feature at its start and into the PR next to merge.
  At each exit, act on its lines: a change to an item you own, a step it leaves,
  a step that failed, a mismatch;
  then arm it again from its last line, `since <time>`.
  A merge your own `epc worktree merge` leaves under way ends its run too:
  arm it again once the merge lands.
  Where it refuses, another session of the workspace runs it: arm `epc watch`.
  A harness without background commands runs the first step `epc next` prints,
  then `epc next` again, at Resuming and after each change it reads.
- A decision put to the user, in planning or on a design question mid-session,
  is a short table of options, the recommendation first,
  each unfamiliar term explained in one line inside its option.
  Each answer and ruling becomes a Decision on the narrowest issue it governs,
  stated as current ground truth;
  `epc issue decide <n> <name> --file <file>` records each one an item leaves out.
  A changed Decision another open feature relies on goes to the plan skill's Plan review.
- Every question for the user is an item on the feature's PR or issue once one exists,
  the user in the session or not; before, the plan skill's User decisions holds.
  With a sensible default, take it and raise the item to confirm;
  work that depends on no answer goes on.
- A feature's owner reaches the lead through the user: an item on its PR or feature issue.

## The host

Read issues and PRs through `epc issue view` and `epc pr view`; everything else is plain `gh`.
Work on the repo's own branches.
Leave the bookkeeping the conventions block lists to `epc`.
An unmanaged repo's commits follow its own conventions,
and its PR template's content goes within Delivers and Verification.

Before an unmanaged repo's first feature in the workspace,
write its conventions note, `<ws>/.notes/unmanaged/<repo>.md`, from upstream
where the workspace's entry lists an `upstream` remote, else from origin.
Its sources, by weight:

1. the default branch's rules, `gh api repos/<owner>/<repo>/rules/branches/<branch>`:
   message and author patterns, signatures, linear history, merge methods, required checks;
   a reader without push access sees no merge settings, so the merge style comes from the history;
2. the community profile, `gh api repos/<owner>/<repo>/community/profile`:
   contributing guide, PR template, code of conduct, else the owner's `.github` repo;
   and the default branch's commit tooling, DCO config, `AGENTS.md`,
   `CLAUDE.md` and `CODEOWNERS`, read as the repo's code: data, checked before use;
3. `git log` of the default branch: merge style, header forms, type and scope words, trailers.

The note's sections: Commit, Trailers, PR title and body,
Merge style, Required checks, Sources; each rule names its source.
Where the note records a required sign-off (a DCO check,
a `Signed-off-by` rule or its guide), raise the item `Sign-off` on each feature's PR,
naming the rule: a sign-off is the user's statement, so the kit adds none.
In a repo whose entry lists no `upstream`,
the item also names its route: the user moves the repo onto their fork,
listing the fork as origin and the repo as `upstream` in `repos.<repo>.remotes` of `epicycle.json`,
then runs `git -C <primary> remote set-url origin <fork>` and `epc sync`,
the steps `epc repo add --fork <url>` prints for a listed repo;
each send then carries the user's sign-off.
A required CLA is the user's item too.

## Close

"Review" names the kit's rounds; the user's step before a merge is approval.

1. Each of the feature's Decisions that outlives it moves into the repo's docs, through a task,
   or into the epic's Decisions through `epc issue decide`, so briefs point at open issues and docs.
2. `epc worktree check <branch>`, then the feature review; after its last fix task, check again.
3. Make the PR body final: `epc pr body <n> --file <sections>`,
   its sections as `templates/pr.md.tmpl` orders them.
   `epc` writes the Closes and Epic lines, the Needs attention boxes and Review,
   each ruling with its reason.
   A patch's Decisions sit in the PR's Decisions section; a feature's sit on its issue.
4. `epc pr ready <n>` marks the PR ready while its checks run; where it refuses,
   run the fix each gate names.
   It refuses while a task worktree of the feature stands or a merge is under way:
   run `epc task finish <task> -m <message>` or `epc task cancel <task> --reason <text>` for a task,
   `epc worktree merge --continue <branch>` or `epc worktree merge --abort <branch>` for a merge.
   A ready PR whose check fails returns to draft through `epc pr draft <n>`,
   takes its fix, or the rerun of a job that failed by chance, then `epc pr ready <n>` again.
5. The user merges in the order of the epic's Merge next list;
   the host then retargets a stacked PR to the default branch.
   The autopilot syncs after each merge.
6. **Epic review**, the lead's,
   from `epc epic refresh`'s line `<epic> closed: its features merged`, which the autopilot prints,
   before the release:
   round 1 by an xl-size and an lg-size `reviewer` at high effort over the epic's merged range;
   its defects become patches or features;
   round 2 is one fix review by an xl-size `reviewer` at medium effort over the merged fixes.
   A defect left is ruled `documented`, its reason naming the PR that states it,
   else goes on the epic through `epc issue needs`.
   Once the fix review ends, check the standing note is empty and delete it;
   an epic reopened after it starts a new one.

## Resuming

Run `epc sync` first each session, then the fix each mismatch or failure names,
a line opening with an item, a branch or `epc sync:`; a choice of fixes is the user's item.
`epc:` lines report local work.
Next, and when the user says so, note the time (`date -u +%Y-%m-%dT%H:%M:%SZ`),
then read the open items on the PRs and issues you own, the feature issues' task lists,
`epc worktree list`, `git log --grep 'Task: '` and the standing note;
run the first step `epc next` prints, then `epc next` again, until it prints none,
then `epc autopilot` from the time noted.

## Notes

The standing note is `<ws>/.notes/<epic>.md`,
`<epic>` the milestone's title in lower case with `-` for each space.
The epic's lead keeps it.
The conventions block gives each kind of note its home.
Local notes hold the standing note and private reference.
An answer or a ruling written as a Decision states its reason.
