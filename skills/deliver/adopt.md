# Adopt the workflow

An adoption is a patch: the task `<repo>#0.1` on the branch `chore/epicycle`.
Start it once the user agrees to adopt the repo.
Its pull request is the adoption's record, and the user's merge approves it.

## Steps

1. Run `epc worktree add chore/epicycle --repo <repo>,...` for the repos to adopt.
   Then, for each repo, run `epc task start <repo>#0.1 chore/epicycle`
   and `epc install` in its task worktree.
2. Propose `check.feature` and `checkout.setup` in the repo's `epicycle.json`,
   from its CI, scripts and docs, and run both in the task worktree before the finish.
   A new checkout lacks ignored files such as `.env`, so the setup installs what the check needs.
3. Go on as with any patch.
   After the merge, run `epc setup` again.

## An adoption that stopped midway

Run `epc worktree list`.
Until the task is finished, the first steps can run again.
After the finish, the pull request goes on.

## How an adoption ends

1. The user closes the pull request.
2. Run `epc task cancel <repo>#0.1 chore/epicycle --reason <text>` to drop the local work.
   Before a pull request exists, run that command, then `epc worktree remove chore/epicycle`.
   Where other repos are adopting on the branch,
   run `epc worktree remove` once their adoptions have merged or ended.
   Until then, the ended repo's worktree stays.
3. Run `epc sync`, which removes the kit's hooks,
   then the repo's own hook install where it has one.

Reopening the pull request takes a closed adoption up again, in any workspace.
