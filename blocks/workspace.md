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
- The pinned kit's `core` block follows while no repo that uses the kit
  holds it in its `AGENTS.md`.
- Each repo's own `AGENTS.md`, else its `CLAUDE.md`, follows, imported from its primary checkout.
- The conventions note of a repo without `epicycle.json`, `.notes/conventions/<repo>.md`,
  follows its guidelines.
