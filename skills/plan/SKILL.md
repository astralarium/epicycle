---
name: plan
description: "Plan scope as Decisions, tasks, features or an epic in issues: size it, research it, brief the planner, bring the plan's decisions to the user, post the issues and run their review. Use when scope arrives that no open issue plans, or to research a question."
---

# Plan

You orchestrate planning; a `planner` researches and writes the plan and its issue files.
The deliver skill's table gives the size of each planner and reviewer.
Plans follow the spec, increments and accepted designs `AGENTS.md` names.

## Sizing

Scope takes the smallest form that fits:

- a Decision only;
- a task in an open feature: fold the work into an open task where it fits, else `epc task add`;
  a Planned task that a later one covers ends with `epc task cancel <task> --reason <text>`;
- a patch: one task outside every open feature;
- a new feature;
- an epic: features planned together, as an increment where `AGENTS.md` names increments.

A task is one implementer pass: one set of files or one vertical slice.
Work across repos is an epic.
A patch planned for later gets an issue of one task, in the epic or the backlog.

You write a Decision, and a task or a patch whose rule is settled.
The planner takes a new feature, an epic, a task that introduces a rule with conditions,
and a task whose fix review leaves a defect on a design question.

Write each task's section from `templates/feature.md.tmpl`, which says what each field holds.
Do so also for a task, a patch or a fix task you write yourself: no plan review reads it.

## Research and brief

Research is planning's first step and also runs on its own; open research is a question issue.
The planner's brief names:

- the question, or the scope, the epic, its open features and each repo's base branch;
- the research report, where one exists;
- the file to write: in `<ws>/.notes/<repo>-<n>/` for an open issue, else in the session scratchpad;
- the folder of this skill: the planner reads `templates/`.

## An outline that is next

A feature gets its tasks when it is next to start.
Until then, its issue is an outline, as `templates/outline.md.tmpl` shows.
When the feature is next:

1. Bring the outline's open questions to the user, as User decisions says.
2. Brief a `planner` to write its tasks against the code as it is,
   and name a folder for the section files.
3. Rewrite the outline's task with `epc task edit` and add each other task with `epc task add`.
   Drop the open questions and the interface line with `epc issue edit`.
4. Run the Plan review, then start the first task.

## User decisions

Before any issue opens, bring the user the plan's foundational changes and open questions,
each decision in the form the deliver skill gives an item.
Adopt a low-stakes recommendation yourself and say so.
Then resume the planner with the answers, or brief a fresh one with them and the plan file,
to write the issue files to a folder in the session scratchpad.

## Posting

In a cloud session, `gh issue` and `gh pr` fail:
use `epc`, else `gh api repos/<owner>/<repo>/…`, never the session's own GitHub tools.

1. Make a new epic's issue with `gh issue create`, one issue in one repo of the workspace,
   from `templates/epic.md.tmpl`, of type Epic where the host offers types.
2. Post the features in merge order with `epc plan add --epic <epic>`.
   They become the epic's sub-issues, from any repo of the workspace.
   Post a feature outside every epic with `epc plan add --backlog`.
3. Post each question with `gh issue create --parent <epic>`, which needs gh 2.94,
   from `templates/question.md.tmpl`; leave out `--parent` where no epic holds it.
   Raise what the user can answer now with `epc issue needs`.
4. Check the order of an epic's open features
   when you add one, drop one or plan one again.
   What makes later work cheaper comes first.
   Give the reason for a new order in the epic's Decision on its order,
   and edit the epic's prose that names the feature, with `epc issue edit`.

## A full epic

A host limits the sub-issues of an epic, the closed ones included.
Once `epc` says that an epic has no room, new features go into the next epic,
and the full one closes after its last feature.

1. If the full epic names no next epic, open one by step 1 of Posting,
   and name each of the two in the other's text.
2. Give the next epic each Decision that its features need:
   an agent reads only the Decisions of its feature's own epic.
3. Move the full epic's open sub-issues that are no features, such as a question,
   to the next epic with `gh issue edit <n> --parent <next epic>`:
   they would keep the full epic open.
4. Leave the open features where they are.
   Move one with `epc plan move` only if it belongs in the order of the next epic,
   and correct the Epic line of its open PR with `epc pr edit`.

## Plan review

`reviewer`s review the posted issues, in parallel:

- a new epic, for its order and its Decisions;
- a feature whose tasks are written;
- a plan's edits: an epic's rest planned again,
  or a changed Decision that another open feature relies on.
  One review covers the changes made together.

A patch, an outline and a task added to an open feature take no review of their own.

The brief says that it is a plan review.
It names the epic, the feature issues, any changed Decisions,
the open features that rely on them, and a checkout of each repo at its base branch.
It names a file in your scratchpad for each reviewer's output.

One pass: merge the findings by root cause,
write the fixes into the issues and record your rulings as Decisions.
A finding that turns on the user's choice goes to the user.
