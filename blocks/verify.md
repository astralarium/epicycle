
## Contract

- A change is verified when the check its kind runs passes on this machine.
- This skill and `epicycle.json` are the one source for checks: `check.merge` runs at each
  feature's end, before its PR is marked ready.
- Never re-record a golden file (snapshot reference, fixture output) to silence an
  unexplained failure.
- User checks are listed for the user, never claimed.

The project part below provides, under these names:

- **Base check**: what passes on the base before work starts;
- **Check per change kind**: the check each kind of change runs;
- **User checks**: what only the user can verify, and what passes;
- **Golden file at a revision**: how to view a golden file as of a commit;
- **Review scratch folder**: where reviewers write scratch files.

A part left out falls back: the check is `check.commit`, a golden file comes from
`git show <revision>:<path>`, scratch files go in a `mktemp -d` folder. With the check part
left out too, a repo holding no `check.commit` has no check: `epc` warns, and the user gets an
item proposing one.
