# What a project may tell the agents

A project speaks to the agents in three places: its `AGENTS.md`, its verify skill
and the checks of its `epicycle.json`.
Everything here is optional.

## `AGENTS.md`

Every agent of the workspace reads the whole file.
Name these in it, each with its path, skill or rule:

| Name | What follows | Without it |
| -- | -- | -- |
| Commit style: the form, the scopes, the mark of a breaking change | Commit messages and PR titles follow it; `epc` checks no commit style. A feature or patch that breaks an interface carries the mark, and two reviewers of the largest sizes read it. | the style of the repo's last commits |
| Attribution | Commits and PRs carry the attribution lines it asks for, or none. | the harness decides |
| Pre-authorized actions | Agents take these actions without asking the user. The guard still refuses what it blocks. | agents ask as usual |
| Rules on tests | The implementer writes tests by them. A test that breaks one is a defect in review. | no rule on the form of tests |
| Spec | Plans follow it and tasks cite its sections. Code that contradicts it is a defect. | the issue alone says what to build |
| Increments | An epic is planned as one increment. | an epic is any features planned together |
| Preconditions | They hold before the first task of a feature starts. | only the repo's check has to pass |
| Accepted designs | The user accepts each screen before a feature builds it. UI that departs from its design without a recorded decision is a defect. | no design is asked for |
| Design skill | It proposes a screen that the accepted designs lack. | no skill proposes one |
| UI skill | The implementer uses it for UI work. | no skill for UI work |
| Architecture doc | The implementer follows it. Code that breaks one of its rules is a defect. | no such review |
| Security-sensitive code | Two reviewers of the largest sizes read a feature or patch that changes it. | code that handles credentials, keys or permissions, or runs unattended |

## The verify skill

The skill is the file `.claude/skills/verify/SKILL.md`.
Agents that plan, implement or review read it, and look for these sections:

| Section | What follows | Without it |
| -- | -- | -- |
| Check per change kind | A task's plan takes its check from here. | `check.task`, else the tests that the change touches |
| Quick runs | The implementer runs them before each commit for what the step changed. A reviewer runs only the one test or command that proves a finding. | the tests of what changed, by name |
| User checks | The implementer lists those that the change needs, and claims none. | the implementer judges which checks only the user can make |
| Golden file at a revision | A reviewer views accepted screens this way, to compare new ones with them. | `git show <revision>:<path>` |
| Review scratch folder | Reviewers put their scratch files there. | a folder from `mktemp -d` |

## The checks of `epicycle.json`

Under `check`, name up to three shell commands. Each runs from the checkout's root.
`check.task`, `check.feature` and `checkout.setup` get an empty stdin.
Without any, `epc` warns and goes on;
`epc feature check` refuses where GitHub's checks are a feature's full check
and the repo names no `check.task` or `check.feature`.

| Check | Covers | Runs at |
| -- | -- | -- |
| `check.commit` | the change alone, fast | each commit |
| `check.task` | the change and the tests it can break | `epc task finish`, `epc feature merge --continue`, `epc check` |
| `check.feature`, by default `check.task` | the whole project | `epc feature check`, `epc check --feature` |

- `"check": "<command>"` names `check.task`.
- A feature's full check is `check.feature`, run on this machine.
  Where a repo names none, it is GitHub's checks,
  or `check.task` in a repo that has no workflow file or has an upstream.
- Name a `check.feature` if GitHub's checks leave out part of the project,
  or do not run on draft pull requests.
  `epc doctor` warns where GitHub's checks are the full check and none ran on the last merged PR.
  Where the default branch requires none, `epc doctor` warns with the page to require them on.
  If `epc` can require checks that passed on the merged PRs,
  `epc doctor --recommended` names them to an admin of the repo in place of that warning.
- Where `check.task` would be the full check,
  name a `check.feature` if `check.task` runs only some of the tests or reads `EPICYCLE_CHECK_KIND`:
  where both are one command, a finish's pass counts for the feature too.
- `check.task` and `check.feature` run one at a time on a machine; `check.commit` never waits.
- `check.task` and `check.feature` leave no uncommitted file, and neither does `checkout.setup`:
  `epc task finish`, `epc feature merge --continue` and `epc feature check` fail
  where `HEAD`, the index or a file changed during the check.
  Have git ignore what they write.

A check can read these variables:

- `EPICYCLE_CHECK_KIND`: `commit`, `task` or `feature`.
- `EPICYCLE_CHECK_BASE`: the merge base of `HEAD` and the branch the work joins,
  unset where git names none.
  A task joins its feature, a feature its base, any other checkout the default branch.
  `git diff --name-only "$EPICYCLE_CHECK_BASE"` lists the changed files.
- `EPICYCLE_CHECK_INDEX`: for `check.commit`, the absolute path of the commit's index.
  `GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git diff --cached --name-only`
  lists the files of the commit.
  Set `GIT_INDEX_FILE` for that one command only:
  a git command in another repository would write into the index.
