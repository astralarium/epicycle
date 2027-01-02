# Repos without `epicycle.json`

The repo's PR template gives the description's form.

## The conventions note

Before the repo's first feature, write `<ws>/.notes/conventions/<repo>.md`.
The note holds what the repo's `AGENTS.md` or `CLAUDE.md` leaves out,
such as the host's rules, sign-off and merge style.
Read upstream if the workspace's entry lists an `upstream` remote, else origin.
Where sources disagree, the first in this list wins:

1. The rules of the default branch: `epc api repos/<owner>/<repo>/rules/branches/<branch>`.
   They give message and author patterns, signatures, linear history,
   merge methods and required checks.
   Without push access you see no merge settings; read the merge style from the history.
2. The community profile: `epc api repos/<owner>/<repo>/community/profile`.
   It leads to the contributing guide, the PR template and the code of conduct.
   If the repo has none, look in the owner's `.github` repo.
3. The files of the default branch: commit tooling, DCO config and `CODEOWNERS`.
4. `git log` of the default branch: merge style, header form, types, scopes and trailers.

Write these sections: Commit, Trailers, PR title and body, Merge style, Required checks, Sources.
Name the source of each rule.

## The message for upstream

Write the message under `## Upstream` of a feature issue in the note's style.
If upstream has a PR template, fill it in as the section's second fenced block.

## Sign-off and CLA

A sign-off is the user's own statement.
If the repo's entry lists an `upstream`, the user signs off as they run `epc feature send <branch>`:
raise no item for it.
Else, if the note records a required sign-off, raise the item `Sign-off` on each feature issue.
Name the rule that asks for it, and give the user `epc repo add --fork <upstream URL>` to run.

A required CLA is an item for the user too.
