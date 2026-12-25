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
- `.epicycle/` holds the kit's version folders and `private-terms`;
  `.notes/` holds local notes, untracked.
- `epc` works the same from anywhere here.
- The pinned kit's `core` block follows while no managed repo's `AGENTS.md` holds it.
- Each managed repo's own `AGENTS.md` follows, imported from its primary checkout.
- For an unmanaged repo, whose entry in `epicycle.json` lacks `"managed": true`,
  its conventions note follows instead: `.notes/unmanaged/<repo>.md`.
