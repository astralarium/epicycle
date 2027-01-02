# Adopt the workflow

An adoption is a patch on the branch `chore/epicycle`, with an issue in each repo.
Start it once the user agrees to adopt the repo.
Its pull request is the adoption's record, and the user's merge approves it.

## Steps

1. Run `epc feature start chore/epicycle --title <title> --repo <repo>,...` for the repos to adopt.
   Then, for each repo, run `epc task start <repo>#<n>.1`.

2. Write `epicycle.json` at the root of the task worktree, in one edit:

   - `minimum_version`: the version that `epc --version` prints, whole and with a `v` before it, as `v0.2.0`.
     Leave the field out where it prints no version.
   - `check` and `checkout`: those of the workspace's entry for the repo.
     Where the entry lacks one, propose `check.task` and `checkout.setup`
     from the repo's CI, scripts and docs.
     Add `check.commit` where the repo has a source for it.
     Name a `check.feature` where no workflow runs on pull requests, or where the repo needs one:
     `project.md` beside this file says what each covers and when to name a `check.feature`.

   The pull request carries the check:
   raise no item `check`, and write no check into the workspace's entry.
   Run each command in the task worktree before the finish.
   The setup runs in each worktree that `epc` adds, which lacks ignored files such as `.env`,
   and before `epc feature check` runs `check.feature`,
   so it installs what the check needs and is cheap to repeat.
   Write it so that a setup keeps each file that exists.

3. Of the names in the `AGENTS.md` table of `project.md`,
   add to the `AGENTS.md` in the task worktree exactly those the repo has a source for,
   such as a contributing guide or a design folder.

4. Go on as with any patch.
   After the merge, run `epc setup` again, take its steps
   and give the user what it prints for them.

## An adoption that stopped midway

Run `epc worktree list`.
Until the task is finished, the first steps can run again.
After the finish, the pull request goes on.

## How an adoption ends

1. The user closes the pull request.
2. Run `epc plan cancel <issue> --reason <text>`, which drops the local work
   and closes the issue.

A closed adoption is taken up again, in any workspace, in this order:
`epc issue edit <issue> --reopen`, `epc feature take <issue>`, `epc pr edit <pr> --reopen`.
