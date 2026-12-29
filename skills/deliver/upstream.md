# A repo with an upstream

A feature of a repo whose workspace entry lists an `upstream` remote has no PR in the fork:
the user sends it upstream as one commit.
The section A feature's end of `SKILL.md` differs in steps 4 and 6:

- Write the commit's message in the first fenced block of a section `## Upstream`,
  above `## Tasks` of the feature issue, with `epc issue edit`.
  Follow upstream's commit style, and mark a breaking change where that style does:
  `epc` checks neither.
- Run `epc feature ready <branch>` in place of `epc pr ready`.

An epic's review covers no feature sent upstream.

The message under `## Upstream` names upstream's issues as they read there, such as `Closes #7`,
and no issue, PR or task of the fork: upstream, that number is another issue.
A task's commit message names no issue or PR of upstream.
Elsewhere in the fork, write a reference to one in code marks:
GitHub posts a plain reference to that issue or PR.
Draft each reply to a maintainer as an item for the user, who posts it.
Rework that a maintainer asks for is new tasks, then a new message and `epc feature ready` again.
If a maintainer commits to the send branch, `epc feature ready` names the merge to run first.
Once upstream merges the PR, `epc sync` names the issue to close.
