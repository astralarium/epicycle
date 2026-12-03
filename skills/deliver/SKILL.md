---
name: deliver
description: Deliver code on a branch through implementation, gates and review rounds, ending in a PR, as a single change (bugfix, small feature, chore) or an epic (an increment of the spec; without increments, work the user asks to plan as one; with a plan doc and senior-model milestone reviews). Use when starting or resuming code work outside the design phase.
---

# Deliver

Project values come from the `## Workflow` section of `AGENTS.md`, one entry per key; a
citation names the key: (Workflow: Plan) is the Plan entry. A key left out takes its default
below; a key with no default is then absent, and what cites it "if any" falls away.
Design work uses the design-phase skill, if any (Workflow: Design phase).

| Key             | Left out                                                                                   |
| --------------- | ------------------------------------------------------------------------------------------ |
| Models          | worker = Opus, senior = Fable                                                              |
| Plan            | `plan/<nn>-<slug>.md`                                                                      |
| Commit format   | the Git section of `AGENTS.md`                                                             |
| Branches        | `<type>/<slug>` for a change, `epic/<nn>-<slug>` for an epic                               |
| Worktree        | `git worktree add` in `../<repo>.worktrees/`, one folder per branch; `git worktree remove` |
| Base check      | level 0 of the `verify` ladder                                                             |
| Gates           | the `verify` skill: Gate per change kind, Milestone, Close                                 |
| Always reviewed | `.epicycle/`, `epicycle.json`, `.claude/`, `.codex/`                                       |
| User checks     | the `verify` ladder's user levels                                                          |

| Role                       | Agent                                                     | Model (Workflow: Models) |
| -------------------------- | --------------------------------------------------------- | ------------------------ |
| Plan an epic               | general-purpose subagent writing the plan doc             | senior                   |
| Implement a task           | `implementer` (a change: the main agent may implement it) | worker                   |
| Review a task              | `reviewer`                                                | worker                   |
| Milestone and final review | `reviewer` on the senior model                            | senior                   |
| Escalation: dispute        | `reviewer` on the senior model                            | senior                   |
| Escalation: stuck gate     | `implementer` on the senior model                         | senior                   |

Agents work on branches, commit and push each step once its gate passes and open the PRs;
the user merges each PR with a merge commit. This holds in every project. An epic's task
branches stay local; the epic branch is pushed after each task merge.
In an epic the orchestrator (the main agent) writes no feature code. It briefs subagents,
runs gates, merges reviewed task branches, rules on disputes and keeps the plan doc current.

## 0. Size the work

- **Change**: a bugfix, small feature or chore; one task. Its PR, opened as a draft at the
  first push, is its plan: goal, acceptance tests (from the user's request), gate per change
  kind (Workflow: Gates), status, review round, rulings, user checks, open items.
  Runs §1, §3, §4, §6, §7.
- **Epic**: an increment (Workflow: Increments); without Increments, work the user asks to
  plan as an epic. It has a plan doc and runs every section. Before starting:
  - The base check (Workflow: Base check) passes on the base, run in the epic's new
    worktree (§1) before its first commit, and every earlier increment, if any, is merged or
    its branch is the base.
  - The epic preconditions, if any, hold (Workflow: Epic preconditions).
  - With acceptance entries (Workflow: Acceptance): every screen listed for the epic is
    accepted; otherwise stop and report. UI the epic needs that has no listed screen gets a
    proposed design, if any (Workflow: Design phase), and a user check, and the epic
    continues.

Work beyond one task outside an increment (without Increments: outside an epic the user
asks for) is a series of changes, stacked when one builds on another.

## 1. Branch

- Name: (Workflow: Branches).
- Base: `origin/main` after `git fetch`, or the parent branch when the work builds on
  unmerged work (stacked).
- Worktree: every change and every epic works in a new worktree on its branch, made here
  from the base (Workflow: Worktree), by default
  `git worktree add --no-track -b <branch> <main>/../<repo>.worktrees/<folder> <base>`,
  where `<main>` is the main checkout (the first entry of `git worktree list`), `<repo>` its
  folder name and `<folder>` the branch name with `-` for `/`; every worktree, a stacked
  child's included, sits in that one folder beside the main checkout.
  Every agent runs in its branch's worktree: the epic's own agents in the epic's, a task's
  in its task worktree (§3). The branch's worktree is removed after the merge (§7); a
  task's, in §3 step 6.
- The PR targets the base branch: `main`, or the parent branch. Once a parent's PR merges,
  retarget each child PR to the merged parent's own base (`gh pr edit <n> --base <branch>`).
  The user merges each PR with a merge commit, never a squash: merge commits keep the
  child's history valid without a rebase.

## 2. Plan (epic)

The plan doc holds scope, sequencing and binding decisions: what implementers and reviewers
need, current state only, one line per changed decision (the outcome, not the deliberation),
and no execution or review logs. Every edit to it keeps to this.

1. Brief a senior-model subagent to write the plan doc (Workflow: Plan) from the
   increment's entry (Workflow: Increments) and every spec section it cites, or, without
   Increments, from the user's request; add the epic's acceptance entries, if any
   (Workflow: Acceptance). Its sections:
   - **Scope**: what the epic delivers, by spec section if any; what it leaves to later work.
   - **Tasks**: ordered, numbered. Each has a goal; spec sections, if any (Workflow: Spec);
     acceptance entries for UI work, if any; modules; acceptance tests named as sentences:
     spec sentences, if any (Workflow: Spec); its gate per change kind (Workflow: Gates);
     and **Verified by**: agent, or user (Workflow: User checks).
     Size: one implementer pass, one module or one vertical slice.
   - **Milestones**: tasks after which a senior review runs: points later tasks build on
     (a schema, a merge function, a protocol), and always the last planned task.
     Fix tasks from a milestone review are never milestones.
   - **Status** per task: Planned, In progress, Review n, Done, Blocked (current state only).
   - **Binding decisions**, **Rulings**, **User checks**, **Open items**: empty to start.
2. Commit the plan (Workflow: Plan) and push; set the increment, if any, to In progress
   (Workflow: Increments) in the same commit.

## 3. Task loop

A change runs in its branch's worktree (§1). In an epic, each task, fix tasks included,
runs on its own task branch, named as a change (Workflow: Branches) and cut from the epic
branch's head when it starts, in its own worktree (Workflow: Worktree). The task's
implementer, gate runs and reviewers work there, with its own build directory and running
app for the UI driver, if any (Workflow: UI driver). While open, the task's plan status
names its branch; commit that status on the epic branch before cutting the task branch. The
epic branch receives each task as one merge once its review passes (step 6). Tasks may run
at once when they touch disjoint modules and neither depends on the other; otherwise they
run in plan order.
Open items (a spec gap or contradiction, out-of-scope work), reported by any agent or found
yourself, go to the plan's Open items, or the PR of a change.

1. **Implement.** Brief the `implementer` (template below), or make a change yourself. The
   implementer (or you, for a change you make) commits each step whose gate passes, staging
   the task's files by path; a change pushes each commit (`git push -u origin HEAD`), an
   epic's task branch stays local. Messages follow (Workflow: Commit format). Every commit of
   an epic task, fix and advisory rounds included, carries the trailer `Task: <n>`. A change
   opens its draft PR at its first push (`gh pr create --draft --base <base branch>`).
2. **Gate.** Run the task's gate yourself on the branch head. Red: back to the same
   implementer (`SendMessage`) with the verbatim failure.
   Record `<review-base>`: the commit the task's branch was cut from.
3. **Review, round 1.** A fresh `reviewer` gets the goal, spec sections and acceptance
   entries, if any, the acceptance tests and the range `<review-base>..<branch>`, with
   `<branch>` the task's branch, never the implementer's summary. Findings are **blocking**
   or **advisory** (`reviewer` agent). A change limited to prose docs, or a one-line fix,
   skips review, unless it touches a path in (Workflow: Always reviewed). Epic tasks are
   always reviewed.
4. **Settle.**
   - No blocking findings: the same implementer (or you, for a change you make) makes one
     pass on the advisory findings worth taking, gates and commits. Advisory fixes get no
     further review.
   - Blocking findings: the same implementer answers each: _fixed_, or _disputed_ with
     evidence. It gates and commits the fixes.
   - **Rulings.** You may close a disputed blocking finding only with a citation: spec text,
     a test, or a measurement. Record each with that citation: in the plan's Rulings, or in
     the PR of a change. A ruling that shapes later tasks is also a binding decision. A
     dispute over work you implemented yourself goes to the Dispute route (§4).
5. **Review, rounds 2–3.** The same reviewer (`SendMessage`) gets the range of the fix
   commits and the answers. It raises only unresolved blocking findings and regressions from
   the fixes. Resolved and ruled findings stay closed.
6. **Done** when the gate is green and nothing blocking remains. A change updates its
   status in its PR. An epic task merges in the epic's worktree:
   - `git merge --no-ff --no-commit -m "Merge branch '<branch>'" -m "Task: <n>" <branch>`,
     then the task's gate on the result. Green: `git commit --no-edit` and push. Right after
     the push, set the task to Done in the plan doc.
   - A conflict or a red gate: `git merge --abort`, leaving the epic branch unchanged. The
     same implementer merges the epic branch into the task branch,
     `git merge -m "Merge branch '<epic branch>'" -m "Task: <n>" <epic branch>`, fixes the
     conflicts or the failure there and gates. The same reviewer (`SendMessage`) confirms
     that fix range once; then the merge into the epic reruns.
   - Remove the task's worktree (Workflow: Worktree) and its branch
     (`git branch -d <branch>`).

## 4. Stop rules

| Trigger | Route |
|---|---|
| Round 3 ends with blocking findings, or the blocking count stops falling between rounds, and the implementer accepts each open finding | **Late fix**: the implementer fixes the accepted findings. |
| Round 3 ends with, or the count stops falling on, a blocking finding the implementer disputes; a finding reopened after it closed; a fix undoing an earlier fix | **Dispute**: a fresh senior-model `reviewer` gets the goal, spec text if any, the open findings and both positions with evidence, and rules. Binding; recorded with the rulings. |
| The same gate failure twice in a row, or a third red gate on one task | **Stuck gate**: one senior-model `implementer` pass with the failure, the task and the attempts so far. |
| The implementer needs modules outside the task | **Re-plan**: split or re-scope the task in the plan doc (a change: into stacked changes), then restart it. |

Each route runs once per task:

- **Late fix**: the same implementer makes one pass on the accepted findings, gate, commit;
  the same reviewer confirms once (`SendMessage`).
- **Dispute**: the same implementer makes one pass on the upheld findings, gate, commit;
  the ruling reviewer confirms once (`SendMessage`).
- **Stuck gate**: the senior-model pass, then the gate.
- **Re-plan**: the re-scoped task keeps its branch and restarts at round 1; each task split
  from it gets a new task branch cut from the epic head. Tasks split from it share its spent
  routes: a second Re-plan in that lineage sets them Blocked.

Still unsettled after its route: an epic leaves the task branch unmerged in its worktree
and a change reverts the task's commits (`git revert`); set the task to Blocked with an open
item (plan doc, or the change's PR), and continue with tasks that do not depend on it. Stop
and report only when every remaining task depends on blocked work.

## 5. Milestone review (epic)

After each milestone task: the Milestone gate (Workflow: Gates), then a fresh senior-model
`reviewer` briefed with the epic's goal, its spec sections if any, the range since the
previous milestone, and the Rulings so far to audit. Its blocking findings become numbered
fix tasks in the plan and run through the task loop with worker-model reviewers. The senior
model re-reviews only a finding disputed against it.

## 6. Work only the user can do

Tasks verified by the user still get implemented, gated and reviewed. Their checks go to the
**User checks** list (the plan's, or the PR's for a change): what to try, on which device,
OS or account, and what passes. Continue with other tasks; never mark a user check passed
yourself.

## 7. Close

1. Gate: the Close gate (Workflow: Gates); for an epic, after the last milestone's review and
   its fix tasks.
2. Open the PR into the base branch (`gh pr create --base <base branch>`; a change marks its
   draft ready with `gh pr ready`). Its body holds:
   - what it delivers (for an epic, by spec section if any);
   - verification: commands run and results;
   - user checks, rulings, open items and any spec commits;
   - for an epic, each Blocked task's branch and worktree;
   - the request to merge with a merge commit, never a squash, so stacked branches stay valid.
3. An epic's increment, if any, stays In progress until the user has cleared every user
   check. The commit setting it to Done (Workflow: Increments) goes on the epic branch, or
   on the current epic's branch once the PR is merged.
4. The user merges. Then retarget its child PRs (§1) and remove the branch's worktree
   (Workflow: Worktree), by default `git worktree remove <main>/../<repo>.worktrees/<folder>`.

## Resuming

Read the plan doc's statuses, `git log --grep 'Task: '`, the open PRs (`gh pr list`) and
the worktrees (`git worktree list`): work resumes in its branch's worktree, an open task's
status names its branch, a merged task branch that still has a worktree needs only step 6's
cleanup, an epic's worktree with a merge in progress resumes at step 6 (its gate, or the
conflict route when `git status` shows unmerged paths), draft PRs of changes hold their
state, and a PR whose base branch has merged needs retargeting (§1).
A task in Review with an unknown round count resumes at its last round.

## Briefs

| Brief | Contents |
|---|---|
| Implementer | Task number and goal; the branch, its worktree and the commit trailer; spec sections and acceptance entries, if any; modules in scope; acceptance tests; gate; binding decisions; for fixes, the findings by ID |
| Reviewer | Goal; the branch and its worktree; spec sections and acceptance entries, if any, and where their references were at `<review-base>`; acceptance tests; commit range; round number and what it may raise |

Point at files rather than pasting them. Reviewers get no hypothesis to confirm.
