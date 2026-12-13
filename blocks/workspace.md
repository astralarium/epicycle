
## Workspace

This folder is a workspace: plain files holding a collection of repos, itself no git
repository. Sessions open here; run git and the project's commands inside a checkout
(`cd <folder> && …` or `git -C <folder> …`).

| Checkout | Path |
|---|---|
| primary | `main/<repo>` |
| feature worktree | `<branch folder>/<repo>` |
| task worktree | `.tasks/<branch folder>/<repo>-<n>.<k>/<repo>` |

- The branch folder is the branch name with `/` as `-`.
- The primary checkout stays on its default branch and only fast-forwards.
- `.epicycle/` holds the kit's version folders; `.notes/` holds local notes, untracked.
- `epc` works the same from anywhere here; `epc guard` judges each command an agent runs.
- The pinned kit's conventions follow while no repo's `AGENTS.md` holds them.
- Each repo's own `AGENTS.md` follows, imported from its primary checkout.
- A repo whose default branch holds no `epicycle.json` is unmanaged; its conventions note,
  `.notes/unmanaged/<repo>.md`, written by the deliver skill, follows its `AGENTS.md`.
