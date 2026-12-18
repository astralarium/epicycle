- Epic: #<n>, or <owner>/<repo>#<n> for an epic in another repo
- Base: #<n> or <branch>

## Needs attention

Nothing: agents are working.

## Tasks

- [ ] <repo>#N.1 <title>: Planned

## Decisions

- **<decision>.** <outcome>
  - Reason: <why this outcome>
  - Evidence: <the measurement or source that settled it, linked>
  - Alternatives: <each option set aside and why, in one line>
- **Depends on.** <`No open feature.`, else an entry for each open feature that bears on this one:>
  - <branch> (#<n>): <what of that feature this one builds on, or would redo if it changed>. Tasks wait for <point>; the feature review waits for <point>. Judged through its task <k>.

## <repo>#N.1 <title>

- **Goal**: <what the task achieves>
- **Waits for**: <the tasks that land before it starts; omit the line where the task waits for nothing>
- **Interface**: <what consumers see change>; <a foundational change: before or after the next release>
- **Files**: <paths>
- **Spec**: <spec sections and acceptance entries>
- **Acceptance tests**: <omit the field in a task of prose alone>
  - <a sentence naming one behaviour>
- **Check**: `<command>`. **Verified by**: <agent; agent, its reviewer reading a text against the goal; `check: <command>`, where the command checks the change completely; user>.
