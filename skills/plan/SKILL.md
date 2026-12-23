---
name: plan
description: "Plan scope as Decisions, tasks, features or an epic in issues: size it, research it, brief the planner, bring the plan's decisions to the user, post the issues and run their review. Use when scope arrives that no open issue plans, or to research a question."
---

# Plan

You orchestrate planning; a `planner` researches and writes the plan and its issue files:
an xl-size one at high effort for an epic, an lg-size one at high effort for a feature or a change.
Plans follow the spec, increments and accepted designs `AGENTS.md` names.

## Sizing

Each piece of scope is one of:

- a Decision only;
- a task in an open feature;
- a new feature;
- an epic.

An epic is features planned together: an increment,
where `AGENTS.md` names increments, else work the user asks to plan together.
A task is one implementer pass: one set of files or one vertical slice.

You write a Decision, a task in an open feature and a patch where the task's rule is settled.
The planner takes a task that introduces a rule with conditions, however small,
a new feature, an epic,
and a task whose fix review leaves a defect on a design question;
the implementer fixes a code slip.

## Research

Research is planning's first step and also runs on its own.
Brief the planner with the question and a research report file in the session scratchpad.
The report's summary reaches the record as the Decisions the user settles,
or as a question issue while the research is open.

## Brief

The planner's brief names:

- the scope, the epic, its Decisions and each repo's base branch;
- the epic's open features;
- the spec sections, increments and accepted designs `AGENTS.md` names;
- the research report, where one exists;
- the plan file, in the session scratchpad.

## User decisions

Before any issue opens, bring the user the plan's foundational changes and open questions,
each decision in the form of the deliver skill's User items.
Adopt a low-stakes recommendation yourself and say so.
Then resume the planner with the answers, or brief a fresh one with them and the plan file,
to write the issue files to a folder in the session scratchpad.
That brief gives the path of this skill's `templates/` folder and the rules of Issues:
each title's form and a feature's fields.

## Issues

- The epic issue, from `templates/epic.md.tmpl`, sits in one repo.
  Each repo the epic changes holds its milestone,
  whose description holds `Epic: <owner>/<repo>#<n>`.

- A feature issue, from `templates/feature.md.tmpl`, is its plan, written before work starts.
  It is titled "`<branch>`: summary" and gives its Base:
  a feature of its repo, else its repo's base branch.
  Its `Epic:` line reads `#<n>`, or `<owner>/<repo>#<n>` for an epic in another repo.
  Each task has a goal, interface, files, acceptance tests named as sentences,
  check and Verified by, and the spec sections and acceptance entries where `AGENTS.md` names them.
  Prose changes need no acceptance tests.
  A task's Verified by reads `agent`, `check: <command>` or `user`:
  `check: <command>` where a command checks the change completely,
  such as a formatter's output or a rename its tests confirm.
  A task that waits for nothing omits its Waits for line.
  A Spec line is omitted where `AGENTS.md` names no spec.
  A task's release mark and the epic template's Releases section apply
  where `AGENTS.md` names the project's releases, and are left out elsewhere.
  A task's release mark is "before the next release" for a `!` change
  and "after" for any other.

- A feature issue's Decision `Depends on` holds one entry for each open feature that bears on it:

  ```
  <branch> (#<n>): <what this one builds on or would redo>.
  Tasks wait for <point>; the feature review waits for <point>. Judged through its task <k>.
  ```

  A point is one of: nothing; its tasks `<k>`, named, finished; its PR ready; its merge.
  A wait for a whole feature is its PR ready: a ready PR counts as merged for the work after it.
  Its merge is the point only where the work needs the merged commit itself,
  as a release cut from the default branch or work that reads the feature from another repo does,
  and the entry says why.
  A feature nothing bears on holds `No open feature.`

- A feature is one repo: one branch, one issue, one PR.
  Work across repos is an epic of single-repo features;
  a branch name may serve in several repos, each its own feature.

- Issue types Epic and Feature where the host offers them;
  else the epic's title opens with `Epic <nn>:`.

- An open question is an issue from `templates/question.md.tmpl`,
  in the milestone of its epic where it has one.

- A decision lives in the narrowest issue it governs.
  It holds its outcome, reason, evidence and alternatives.
  Alternatives is a sublist.

## Posting

1. Make a new epic's issue from the planner's epic file,
   and its milestone in each repo the epic changes, with `gh`.
   Post each question file with `gh issue create`,
   in its repo's milestone of the epic where the question belongs to one.
2. `epc plan add <epic> <file>...` posts the feature files in merge order,
   each in the repo its task ids name, in that repo's milestone of the epic,
   as its sub-issues; `--before <issue>` places them ahead of a sub-issue.
   `epc plan add --backlog <file>...` posts features outside an epic.
3. `epc plan move <issue> (--epic <epic> [--before <issue>] | --backlog)`
   re-places a posted feature;
   `epc plan cancel <issue> --reason <text>` ends one, closed as not planned.
   The epic's prose naming the feature stays yours to edit.

Once `epc plan add` posts the features,
replace each `` `<branch>` task <k> `` with the sibling's task id
through `epc task edit <task> --file <section>`.
A task whose point in `Depends on` is a PR ready or a merge
takes `epc task block <task> (<issue> | <pr>)`:
the named feature's PR, else its feature issue while it has no PR.

## Plan review

Before implementation, `reviewer`s review the posted feature issues in plan mode,
each review at its size and effort:

- a new epic's plan: one xl-size and one lg-size reviewer in parallel at high effort,
  the lg-size one on another model family where the harness offers one;
- a feature added to an epic: one lg-size and one md-size reviewer in parallel at high effort,
  the md-size one on another model family where the harness offers one;
- an epic's rest re-planned,
  or a changed Decision of an open feature another open feature relies on:
  one lg-size reviewer at medium effort; one review covers the changes made together.

A patch and a task added to an open feature take no plan review.
Each brief names the epic, its feature issues,
any changed Decisions and the open features relying on them,
and a checkout of each repo the epic changes, at its base branch.

One pass: merge the findings by root cause,
write the fixes into the issues and record your rulings as Decisions.
A finding that turns on the user's choice goes to the user as a decision.

## Task ids

Issue `<n>` of `<repo>` holds tasks `<repo>#<n>.1`, `<repo>#<n>.2` and on;
a patch's task is `<repo>#0.1`, `<repo>#<n>.1` once its issue opens.
A stack of features merges in the epic's sub-issue order, so inserting a feature renumbers nothing.

## Open features

A task added to an open feature is a new numbered task section and a Planned task line in its issue:
`epc task add <issue> --title <title> --file <section>` writes both and prints the task.
`epc task edit <task> [--title <title>] [--file <section>]` re-plans a task.
Work folds into an open task where it fits;
a Planned task a later one covers ends with `epc task cancel <task> --reason <text>`.

The deliver skill's Stacking asks for a re-judgement:
an lg-size `planner` at high effort, briefed with the feature,
its record, the change and an answer file in the session scratchpad.
`epc issue decide <issue> "Depends on" --file <file>` writes the Decision's text from that file,
and `epc task edit` re-plans each task its return names wrong.
