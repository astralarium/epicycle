## Workspace

This folder is a workspace: plain files holding a collection of repos, itself no git repository.
Sessions open here;
run git and the project's commands inside a checkout (`cd <folder> && …` or `git -C <folder> …`).

| Checkout | Path |
| -- | -- |
| primary | `main/<repo>` |
| feature worktree | `<branch>/<repo>` |
| task worktree | `.tasks/<branch>/<repo>-<n>.<k>/<repo>` |

- The primary checkout stays on its default branch and only fast-forwards.
- `.epicycle/` holds the kit's version folders; `.notes/` holds local notes, untracked.
- `.epicycle/private-terms` lists the names no repo may hold, one a line; the user keeps it.
- `epc` works the same from anywhere here.
- The pinned kit's `core` block follows while no repo's `AGENTS.md` holds it.
- Each repo's own `AGENTS.md` follows, imported from its primary checkout.
- An unmanaged repo's conventions note, `.notes/unmanaged/<repo>.md`, follows its `AGENTS.md`.
