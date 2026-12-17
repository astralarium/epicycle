
## Contract

- A change is verified when the check its kind runs passes on this machine.
  Where that check is `check.commit` and the pre-commit hook runs it, a commit runs it.
- This skill, `epicycle.json` and the workspace's entry for the repo are the sources for checks:
  `check.merge` runs at each feature's end, before its PR is marked ready.
- Never re-record a golden file (snapshot reference,
  fixture output) to silence an unexplained failure.
- User checks are listed for the user, never claimed.

The project part below provides, under these names:

- **Base check**: what passes on the base before work starts;
- **Check per change kind**: the check each kind of change runs;
- **Quick runs**: the test runs scoped to the code a change touches;
- **User checks**: what only the user can verify, and what passes;
- **Golden file at a revision**: how to view a golden file as of a commit;
- **Review scratch folder**: where reviewers write scratch files.

A part left out falls back: quick runs are the tests a change touches,
the check is `check.commit` of the repo's `epicycle.json`, or,
in a repo without its own `epicycle.json`, of the workspace's entry for the repo,
a golden file comes from `git show <revision>:<path>`, scratch files go in a `mktemp -d` folder.
Where neither this skill's Check per change kind nor that `check.commit` gives a check,
the repo has none, and the user gets an item proposing one.
