## Contract

- A change is verified when the check its kind runs passes on this machine.
  A commit runs `check.commit` where the repo names that check.
- Checks come from this skill, `epicycle.json` and the workspace's entry for the repo.
  `check.pr` runs at each feature's end, before its PR is marked ready.
- Never re-record a golden file (snapshot reference, fixture output)
  to silence an unexplained failure.
- List user checks for the user; never claim them.

The project part below provides, under these names:

- **Base check**: what passes on the base before work starts;
- **Check per change kind**: the check each kind of change runs;
- **Quick runs**: tests scoped to the code a change touches;
- **User checks**: what only the user can verify, and what passes;
- **Golden file at a revision**: how to view a golden file as of a commit;
- **Review scratch folder**: where reviewers write scratch files.

A part left out falls back:

- quick runs: the tests a change touches
- the check: `check.feature` of the repo's `epicycle.json`,
  or, in a repo without its own `epicycle.json`, of the workspace's entry for the repo
- a golden file: `git show <revision>:<path>`
- scratch files: a `mktemp -d` folder

Where neither this skill's Check per change kind nor that `check.feature` gives a check,
the check is the tests a change touches.
Where the repo names no check, the user gets an item proposing a `check.feature`.
