---
name: plan
description: "Plan scope as Decisions, tasks, features or an epic in issues: size it, research it, brief the planner, bring the plan's decisions to the user, post the issues and run their review. Use when scope arrives that no open issue plans, or to research a question."
---

# Plan

You orchestrate planning; a `planner` researches and writes the plan and its issue files.
The deliver skill's table gives the size and effort of each planner and reviewer.
Plans follow the spec, increments and accepted designs `AGENTS.md` names.

## Sizing

Scope takes the smallest form that fits:

- a Decision only;
- a task in an open feature;
- a patch: one task outside every open feature;
- a new feature;
- an epic: features planned together, as an increment where `AGENTS.md` names increments.

A patch started right away gets its issue from `epc feature start <branch> --title <title>`.
A patch planned for later gets an issue of one task, in the epic or the backlog:
an epic's features merge in the order of their issues.

A task is one implementer pass: one set of files or one vertical slice.

You write a Decision, and a task or a patch whose rule is settled.
The planner takes a new feature, an epic, a task that introduces a rule with conditions,
and a task whose fix review leaves a defect on a design question.

## Outlines

A feature gets its tasks when it is next to start.
Until then, in an epic or in the backlog, its issue is an outline:

- its title and Base;
- its goal with the evidence, below the Base line;
- the Decisions the user settled;
- its open questions;
- whether it changes the consumer interface;
- one task section with only a Goal, and a Waits for line where the work waits for a task.

When the feature is next:

1. Brief a `planner` to write its tasks against the code as it is,
   and name a folder for the section files.
   The outline's open questions go to the user first, as User decisions says.
2. Rewrite the outline's task with `epc task edit` and add each other task with `epc task add`.
   Drop the open questions and the interface line with `epc issue edit`.
3. Run the Plan review, then start the first task.

## Research

Research is planning's first step and also runs on its own.
Brief the planner with the question and a research report file.
The report and the plan file of an open issue go to `<ws>/.notes/<repo>-<n>/`,
else to the session scratchpad.
Open research is a question issue.

## Brief

The planner's brief names:

- the scope, the epic, its open features and each repo's base branch;
- the research report, where one exists;
- the plan file, placed as Research says;
- the folder of this skill: the planner reads Outlines, Issues and `templates/`.

## User decisions

Before any issue opens, bring the user the plan's foundational changes and open questions,
each decision in the form of the deliver skill's User items.
Adopt a low-stakes recommendation yourself and say so.
Then resume the planner with the answers, or brief a fresh one with them and the plan file,
to write the issue files to a folder in the session scratchpad.

## Issues

- **Epic**, from `templates/epic.md.tmpl`: one issue in one repo.
  Each repo the epic changes holds its milestone,
  whose description holds `Epic: <owner>/<repo>#<n>`.
- **Feature**, from `templates/feature.md.tmpl`: one repo, one branch, one PR.
  Work across repos is an epic.
  Its title is "`<branch>`: summary".
- **Question**, from `templates/question.md.tmpl`, in the milestone of its epic.
- **Decision**: in the narrowest issue it governs.

A feature's Base is its repo's base branch,
or the feature of its repo whose unmerged work it builds on.
Where it builds on two unmerged stacks, base one stack on the other.

A task section holds the template's fields:

- **Waits for** lists each task whose work this one uses or would redo, in any feature.
  A task of another repo reads `<owner>/<repo>#<n>.<k>`.
  A shared file is no reason for this line.
  A task that waits for none has no such line.
  A wait for a merge, or for a PR without an issue, is `epc task block`, once the task is posted.
- **Interface** marks a breaking change `!`.
  It and the epic's Releases name a release where `AGENTS.md` names the project's:
  a `!` change comes before the next release, any other change after that release.
- **Spec** gives the spec sections and acceptance entries, where `AGENTS.md` names them.
- **Acceptance tests** are one line for each path a user runs, one for each boundary
  and one for each rule, naming the function that holds the rule.
  A boundary is a refusal that protects work, an approval or a token,
  and the data a refused or failed run leaves untouched.
  Prose and the absence of something removed take no test;
  user data a command now keeps does.
  Prefer a structural guarantee, such as a type, to a test.
- **Verified by** is `agent` or `user`.

## Posting

1. Make a new epic's issue and its milestones with `gh`.
   The issue's type is Epic; where the host offers no types, its title opens with `Epic <nn>:`.
   At the user's word, run `epc epic refresh <epic> --take`: you lead the epic.
   Post each question with `gh issue create`.
2. Post the features in merge order with `epc plan add`,
   which collapses each issue's Decisions and task sections.
   Outside a checkout of the feature's repo, in a workspace of several repos,
   open its tasks with `## <owner>/<repo>#N.<k> <title>`.
3. `epc plan move` re-places a feature and `epc plan cancel` ends one.
   If you lead the epic, edit its prose that names the feature, with `epc issue edit`.
4. If you lead the epic, check the order of its open features
   when one is added, dropped or planned again.
   What makes later work cheaper comes first.
   Give the reason for a new order in the epic's Decision on its order.

## Plan review

`reviewer`s review the posted issues in plan mode, in parallel:

- a new epic, for its order and its Decisions;
- a feature whose tasks are written, trying its risky parts too;
- a plan's edits: an epic's rest planned again,
  or a changed Decision that another open feature relies on.
  One review covers the changes made together.

A patch, an outline and a task added to an open feature take no review of their own.

The brief names the epic, the feature issues, any changed Decisions,
the open features that rely on them, and a checkout of each repo at its base branch.
It names a file in your scratchpad for each reviewer's output.

One pass: merge the findings by root cause,
write the fixes into the issues and record your rulings as Decisions.
A finding that turns on the user's choice goes to the user.

## Open features

New work folds into an open task where it fits, else `epc task add` adds a task.
`epc task edit` re-plans a task,
and `epc task cancel` ends a Planned task that a later one covers.
