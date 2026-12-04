
## Workspace

This folder is a workspace: plain files holding a collection of repos, itself no git
repository. Sessions open here; run git and the project's commands inside a checkout
(`cd <folder> && …` or `git -C <folder> …`).

| Checkout | One repo | Several repos |
|---|---|---|
| primary | `main` | `main/<repo>` |
| feature worktree | `<branch folder>` | `<branch folder>/<repo>` |
| task worktree | `.tasks/<branch folder>/<task>` | `.tasks/<branch folder>/<task>/<repo>` |

- The branch folder is the branch name with `/` as `-`.
- The primary checkout stays on its default branch and only fast-forwards.
- `.epicycle/` holds the kit's version folders; `.plans/` holds local notes, untracked.
- `epc` works the same from anywhere here; `epc guard` judges each command an agent runs.
- Each repo's own `AGENTS.md` follows, imported from its primary checkout.
