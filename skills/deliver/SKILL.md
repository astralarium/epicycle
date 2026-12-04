---
name: deliver
description: Deliver code on a branch through implementation, checks and review rounds, ending in a PR, as a single change (bugfix, small feature, chore) or an epic (an increment of the spec; without increments, work the user asks to plan as one; with a design doc, tracking on the provider and senior-tier milestone reviews). Use when starting or resuming code work outside the design phase.
---

# Deliver

The project's own prose in `AGENTS.md` names its spec, increments, epic preconditions,
accepted designs, architecture doc and design skill, each if it has one; a step given "if
`AGENTS.md` names" one falls away where it names none. Design work uses the design skill, if
`AGENTS.md` names one.

Checks: the repo's verify skill, `.claude/skills/verify/SKILL.md`, if it holds one, gives the
check per change kind, the base check and the user checks. Without one, a task's check and the
base check are `check.commit` of `epicycle.json`. In every project, `check.merge` of
`epicycle.json` runs at each milestone and before a PR is marked ready; a string `check` names
both checks, and a missing `check.merge` is `check.commit`.

Tiers: worker, the session's default model; senior, the most capable model available. The
orchestrator picks the real models at launch and names the tier at each subagent launch.

| Role                       | Agent                                                     | Tier   |
| -------------------------- | --------------------------------------------------------- | ------ |
| Plan an epic               | general-purpose subagent writing the design doc           | senior |
| Implement a task           | `implementer` (a change: the main agent may implement it) | worker |
| Review a task              | `reviewer`                                                | worker |
| Milestone and final review | `reviewer`                                                | senior |
| Escalation: dispute        | `reviewer`                                                | senior |
| Escalation: stuck check    | `implementer`                                             | senior |

Agents work on branches, commit and push each step once its check passes and open the PRs;
the user merges each PR with a merge commit. This holds in every project. An epic's task
branches stay local; the epic branch is pushed after each task merge.
In an epic the orchestrator (the main agent) writes no feature code. It briefs subagents,
runs checks, merges reviewed task branches, rules on disputes and keeps the tracking current.

## 0. Size the work

- **Change**: a bugfix, small feature or chore; one task. Its PR, opened as a draft at the
  first push, is its plan: goal, acceptance tests (from the user's request), its check
  (Checks above), status, review round, rulings, user
  checks, open items.
  Runs §1, §3, §4, §6, §7.
- **Epic**: an increment, if `AGENTS.md` names increments; without them, work the user asks
  to plan as an epic. It has a design doc and a milestone (§2) and runs every section.
  Before starting:
  - The base check (the verify skill's Base check, else `check.commit` of `epicycle.json`)
    passes on the base, run in the epic's new worktree (§1) before its first commit, and
    if `AGENTS.md` names increments, every earlier increment is merged or its branch is the base.
  - The epic preconditions, if `AGENTS.md` names any, hold.
  - With accepted designs, if `AGENTS.md` names them: every screen listed for the epic is
    accepted; otherwise stop and report. UI the epic needs that has no listed screen gets a
    proposed design from the design skill, if `AGENTS.md` names one, and a user check, and
    the epic continues.

Work beyond one task outside an increment (without increments: outside an epic the user
asks for) is a series of changes, stacked when one builds on another.

**Status board.** The PRs show the user all work: a draft without the `action-needed` label
has agents working; a draft with it has an item of the user's pending; a ready PR means
merge now and never carries the label. One PR per feature in each repo it changes, titled
with its conventional commit header. An epic's statuses live in its milestone's issues (§2);
the user's pending items are found through the label. The commands here are GitHub's `gh`;
another host takes its own CLI (`glab`, `tea`) and marks a draft with a `Draft:` title prefix.

## 1. Branch

- Name: `<type>/<slug>` for a change, the type its conventional commit type
  (`fix/block-compare`); `epic/<nn>-<slug>` for an epic.
- Base: `origin/main` after `git fetch`, or the parent branch when the work builds on
  unmerged work (stacked).
- Worktree: every change and every epic works in a new worktree on its branch, made here
  from the base, run in the main checkout (the first entry of `git worktree list`):
  `git worktree add --no-track -b <branch> ../<folder> <base>`, where `<folder>` is the
  branch name with `-` for `/`; every worktree, a stacked child's included, sits beside the
  main checkout.
  Every agent runs in its branch's worktree: the epic's own agents in the epic's, a task's
  in its task worktree (§3). The branch's worktree is removed after the merge (§7); a
  task's, in §3 step 6.
- The PR targets the base branch: `main`, or the parent branch. Once a parent's PR merges,
  retarget each child PR to the merged parent's own base (`gh pr edit <n> --base <branch>`).
  The user merges each PR with a merge commit, never a squash: merge commits keep the
  child's history valid without a rebase.

## 2. Plan (epic)

The design doc holds scope, sequencing and binding decisions: what implementers and reviewers
need, current state only, one line per changed decision (the outcome, not the deliberation).
It changes only when the design does. Statuses, the user's items and open questions live on
the provider (step 3).

1. Brief a senior-tier subagent to write the design doc (the plan doc the user names, else
   `plans/<nn>-<slug>.md`), committed in the epic's lead repo, from the increment's entry, if
   `AGENTS.md` names increments, and every spec section it cites, or, without increments, from
   the user's request; add the epic's acceptance entries, if `AGENTS.md` names accepted
   designs. Its sections:
   - **Scope**: what the epic delivers, by spec section if `AGENTS.md` names a spec; what it
     leaves to later work.
   - **Features**: each feature's branch, base and repos.
   - **Tasks**: ordered, numbered. Each has a goal; spec sections, if `AGENTS.md` names a
     spec; acceptance entries for UI work, if `AGENTS.md` names accepted designs; modules;
     acceptance tests named as sentences: spec sentences, if `AGENTS.md` names a spec; its
     check (Checks above); and **Verified by**: agent, or user (the verify skill's user
     checks, §6).
     Size: one implementer pass, one module or one vertical slice.
   - **Milestones**: tasks after which a senior review runs: points later tasks build on
     (a schema, a merge function, a protocol), and always the last planned task.
     Fix tasks from a milestone review are never milestones.
   - **Binding decisions**: empty to start.
2. Commit the design doc and push; set the increment, if `AGENTS.md` names increments, to In
   progress in the same commit.
3. Track the epic on the provider:
   - **Milestone**: one per epic, the same title in each repo the epic changes, its
     description linking the design doc
     (`gh api repos/{owner}/{repo}/milestones -f title="<epic>" -f description=<link>`).
   - **Feature issue**: one per feature (a branch the epic delivers), in the lead repo and the
     milestone (`gh issue create --milestone "<epic>"`), titled "`<branch>`: <summary>". Its
     body: the lines `Design:` (a commit permalink), `Branch:` (with its base), `PR:`,
     `Repos:` (a feature across repos), then `## Tasks`, a task list of
     `- [ ] <n> <title>: <status>`, the status Planned, In progress (`<branch>`),
     Review <n> or Blocked by #<m>; a done task is checked and ends in its commit. Rewrite
     the task's line at each status change (`gh issue view <n> --json body`, then
     `gh issue edit <n> --body-file -`). No issue per task, no sub-issues, no project boards.
   - **Open question**: an issue in the milestone, labelled `action-needed` while it waits on
     the user.
   - A design doc in another repo is linked by commit permalink
     (`https://github.com/<owner>/<repo>/blob/<commit>/<path>`).
   - References run from private repos to public ones only: no public item names a private
     repo. Private notes go in `<ws>/.plans/`, untracked.
   - **PR**: open the epic's draft PR at the epic branch's first push holding a commit, step
     2's or else the first task's landing
     (`gh pr create --draft --base <base branch> --milestone "<epic>"`), then fill the feature
     issue's `PR:` line. Its body says `Closes #<feature issue>`; task commits carry no closing keyword. A feature across
     repos: each PR says `Part of <owner>/<lead>#<n>`, the last to merge
     `Closes <owner>/<lead>#<n>`.

## 3. Task loop

A change runs in its branch's worktree (§1). In an epic, each task, fix tasks included,
runs on its own task branch, named as a change (§1) and cut from the epic branch's head when
it starts, in its own worktree, run in the main checkout:
`git worktree add --no-track -b <branch> ../.tasks/<epic folder>/<task> <epic branch>`,
`<epic folder>` the epic branch's folder (§1). The task's implementer, check runs and
reviewers work there, with its own build directory and running app for the UI driver, if the
project has one (the skill holding the `ui-workflow` block and the agent holding the
`ui-driver` block). Set its line on the feature issue to In progress (`<branch>`) before
cutting the task branch. The epic branch receives each task as one
merge once its review passes (step 6). Tasks may run at once when they touch disjoint
modules and neither depends on the other; otherwise they run in plan order.
Open items (a spec gap or contradiction, out-of-scope work), reported by any agent or found
yourself, become open-question issues (§2), or open items in the PR of a change.

1. **Implement.** Brief a worker-tier `implementer` (template below), or make a change
   yourself. The implementer (or you, for a change you make) commits each step whose check
   passes, staging the task's files by path; a change pushes each commit
   (`git push -u origin HEAD`), an epic's task branch stays local. Messages follow the Git
   section of `AGENTS.md`. Every commit of an epic task, fix and advisory rounds included,
   carries the trailer `Task: <n>`. A change opens its draft PR at its first push
   (`gh pr create --draft --base <base branch>`). In a repo without its own
   `epicycle.json` that the user owns, create the label at the first PR there
   (`gh label create action-needed --force`).
2. **Check.** Run the task's check yourself on the branch head. Red: back to the same
   implementer (`SendMessage`) with the verbatim failure.
   Record `<review-base>`: the commit the task's branch was cut from.
3. **Review, round 1.** A fresh worker-tier `reviewer` gets the goal, the spec sections, if
   `AGENTS.md` names a spec, the acceptance entries, if it names accepted designs, the
   acceptance tests and the range `<review-base>..<branch>`, with `<branch>` the task's
   branch, never the implementer's summary. Findings are **blocking** or **advisory**
   (`reviewer` agent). Every change and every task is reviewed. At each round, here and in
   step 5, set the task's line to Review <n>.
4. **Settle.**
   - No blocking findings: the same implementer (or you, for a change you make) makes one
     pass on the advisory findings worth taking, checks and commits. Advisory fixes get no
     further review.
   - Blocking findings: the same implementer answers each: _fixed_, or _disputed_ with
     evidence. It checks and commits the fixes.
   - **Rulings.** You may close a disputed blocking finding only with a citation: spec text,
     a test, or a measurement. Record each with that citation in the PR's review summary; a
     ruling that shapes later tasks also goes to the design doc's binding decisions. A
     dispute over work you implemented yourself goes to the Dispute route (§4).
5. **Review, rounds 2–3.** The same reviewer (`SendMessage`) gets the range of the fix
   commits and the answers. It raises only unresolved blocking findings and regressions from
   the fixes. Resolved and ruled findings stay closed.
6. **Done** when the check is green and nothing blocking remains. A change updates its
   status in its PR. An epic task merges in the epic's worktree:
   - `git merge --no-ff --no-commit -m "Merge branch '<branch>'" -m "Task: <n>" <branch>`,
     then the task's check on the result. Green: `git commit --no-edit` and push. Right after
     the push, check the task's line on the feature issue, ending it in the merge commit.
   - A conflict or a red check: `git merge --abort`, leaving the epic branch unchanged. The
     same implementer merges the epic branch into the task branch,
     `git merge -m "Merge branch '<epic branch>'" -m "Task: <n>" <epic branch>`, fixes the
     conflicts or the failure there and checks. The same reviewer (`SendMessage`) confirms
     that fix range once; then the merge into the epic reruns.
   - Remove the task's worktree, run in the main checkout
     (`git worktree remove ../.tasks/<epic folder>/<task>`), and its branch
     (`git branch -d <branch>`).

## 4. Stop rules

| Trigger | Route |
|---|---|
| Round 3 ends with blocking findings, or the blocking count stops falling between rounds, and the implementer accepts each open finding | **Late fix**: the implementer fixes the accepted findings. |
| Round 3 ends with, or the count stops falling on, a blocking finding the implementer disputes; a finding reopened after it closed; a fix undoing an earlier fix | **Dispute**: a fresh senior-tier `reviewer` gets the goal, spec text, if `AGENTS.md` names a spec, the open findings and both positions with evidence, and rules. Binding; recorded with the rulings. |
| The same check failure twice in a row, or a third red check on one task | **Stuck check**: one senior-tier `implementer` pass with the failure, the task and the attempts so far. |
| The implementer needs modules outside the task | **Re-plan**: split or re-scope the task in the design doc and on the feature issue (a change: into stacked changes), then restart it. |

Each route runs once per task:

- **Late fix**: the same implementer makes one pass on the accepted findings, check, commit;
  the same reviewer confirms once (`SendMessage`).
- **Dispute**: the same implementer makes one pass on the upheld findings, check, commit;
  the ruling reviewer confirms once (`SendMessage`).
- **Stuck check**: the senior-tier pass, then the check.
- **Re-plan**: the re-scoped task keeps its branch and restarts at round 1; each task split
  from it gets a new task branch cut from the epic head. Tasks split from it share its spent
  routes: a second Re-plan in that lineage sets them Blocked.

Still unsettled after its route: an epic leaves the task branch unmerged in its worktree and a
change reverts the task's commits (`git revert`); set the task to Blocked by its open-question
issue (a change: an open item in its PR) and label the PR (§6), and continue with tasks that do
not depend on it. Stop and report only when every remaining task depends on blocked work.

## 5. Milestone review (epic)

After each milestone task: `check.merge` of `epicycle.json`, then a fresh senior-tier
`reviewer` briefed with the epic's goal, its spec sections, if `AGENTS.md` names a spec, the
range since the previous milestone, and the rulings so far to audit. Its blocking findings
become numbered fix tasks in the design doc and on the feature issue and run through the task
loop with worker-tier reviewers. The senior tier re-reviews only a finding disputed against it.

## 6. Work only the user can do

Tasks verified by the user still get implemented, checked and reviewed. Their checks go to the
user, as below: what to try, on which device, OS or account, and what passes. Continue with
other tasks; never mark a user check passed yourself.

The moment you need the user (a user check, a decision, a blocked task), add the label to the
draft PR (`gh pr edit <n> --add-label action-needed`) and put the item at the top of its
body under "What's needed from you"; remove the label once the user answers
(`gh pr edit <n> --remove-label action-needed`). An item due before the merge keeps the PR a
labelled draft; the user marks it ready after doing it, or tells you. An item due after the
merge (publishing, a release, a repository setting) gets an issue
(`gh issue create --label action-needed`), named in the PR body.

Watch only when every open task waits on the user (a labelled draft or a ready PR), in Claude
Code on GitHub. Before each arm: note the time (`date -u +%Y-%m-%dT%H:%M:%SZ`), then read the
board (Resuming's reads); if it shows anything new, act and start over. After a read showing
nothing new, run `epc watch --pr <n> … --since <the last noted time>` (each open PR of the
feature) in each repo's checkout as a background command. It costs no tokens while it waits and exits on a
change, one line per changed item. On its exit read those items and act: §7 step 4 after a
merge, answer a comment, drop the label; re-arm it while the user is still awaited. Stop it
once agents work. When it exits 1 (a refused token, an unknown repo, an unsupported host), keep
the reads of Resuming.
Codex, GitLab and Forgejo keep the reads of Resuming.

## 7. Close

1. Check: `check.merge` of `epicycle.json`; for an epic, after the last milestone's review
   and its fix tasks.
2. Finish the body of the draft PR opened at the first push (a change: §3; an epic: §2).
   Its body opens with "What's needed from you", the user's items, or "Nothing: ready to
   merge"; then:
   - what it delivers (for an epic, by spec section, if `AGENTS.md` names a spec);
   - verification: commands run and results;
   - the review summary: user checks, rulings, open items and any spec commits;
   - for an epic, each Blocked task's branch and worktree;
   - the request to merge with a merge commit, never a squash, so stacked branches stay valid.

   Mark it ready (`gh pr ready`) only when `check.merge` passes, its reviews are settled, its
   body is final and no item of the user's is due before the merge; remove the label first.
3. An epic's increment, if `AGENTS.md` names increments, stays In progress until the user
   has cleared every user check. The commit setting it to Done goes on the epic branch, or
   on the current epic's branch once the PR is merged.
4. The user merges. Then retarget its child PRs (§1), close a feature issue the merge left
   open (`gh issue close <n>`), and remove the branch's worktree, run in the main checkout:
   `git worktree remove ../<folder>`.

## Resuming

At the start of each session and when the user says so, read first, in each repo the epic
changes, the milestone's issues and PRs (`gh issue list --milestone "<epic>" --state all`,
`gh pr list --state all --search 'milestone:"<epic>"'`; a change: its PR): what merged, was
commented, closed or labelled, and the feature issues' task lines. Then the labelled PRs and
issues across repos
(`gh search issues --label action-needed --include-prs --state open --repo <owner>/<repo> …`);
per-repo lists are the source of truth, search lags writes; a merged PR runs §7 step 4. Then
`git log --grep 'Task: '`, the open PRs (`gh pr list`) and the worktrees
(`git worktree list`): work resumes in its branch's worktree, an open task's status names its
branch, a merged task branch that still has a worktree needs only step 6's cleanup, an epic's
worktree with a merge in progress resumes at step 6 (its check, or the conflict route when
`git status` shows unmerged paths), draft PRs hold their state, and a PR whose base branch has
merged needs retargeting (§1).
A task in Review with an unknown round count resumes at its last round.

## Briefs

| Brief | Contents |
|---|---|
| Implementer | Task number and goal; the branch, its worktree and the commit trailer; spec sections, if `AGENTS.md` names a spec; acceptance entries, if it names accepted designs; modules in scope; acceptance tests; check; binding decisions; for fixes, the findings by ID |
| Reviewer | Goal; the branch and its worktree; spec sections, if `AGENTS.md` names a spec, and acceptance entries, if it names accepted designs, with where their references were at `<review-base>`; acceptance tests; commit range; round number and what it may raise |

Point at files rather than pasting them. Reviewers get no hypothesis to confirm.
