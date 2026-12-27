## Workspace

This folder is a workspace: plain files holding a collection of repos, itself no git repository.
Open sessions in this folder: one opened in a checkout may lack these rules.
Run git and the project's commands inside a checkout (`cd <folder> && …` or `git -C <folder> …`).

| Checkout | Path |
| -- | -- |
| primary | `main/<repo>` |
| feature worktree | `<branch>/<repo>` |
| task worktree | `.tasks/<branch>/<repo>-<n>.<k>/<repo>` |

- The primary checkout stays on its default branch and only fast-forwards.
- `.epicycle/` holds the kit's skills and `private-terms`;
  `.notes/` holds local notes, untracked.
- `epc` works the same from anywhere here.
- `epc sync` rewrites the text between the two `epicycle:workspace` lines;
  write your own above or below them.
- The instructions of each repo follow, from its primary checkout; they hold in all its checkouts.
