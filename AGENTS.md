# epicycle

Shared agent workflow: skills, subagents, convention blocks, git hooks, the commit-message
checker and the agent git guard. Projects pin a release of it; their workspace holds it in
`.epicycle/<version>/`.

- Layout, the consumer interface, consuming and updating: `README.md`.
- Setup, the hooks and releases: `DEVELOPMENT.md`.
- The kit's workspace pins `main`: every command and each checkout's hooks run a working tree
  of the kit.
- Skills: the kit's in `skills/`; its own `verify` skill in `docs/skills/verify/`.
- Check: `./check` on every commit; `./check --full` before a merge.

<!-- epicycle:conventions -->

## Writing

### Prose

State ground truth positively: what IS, in fewest words.
Avoid convoluted language. Be clear and direct.
Condense information down to the essentials.
Avoid negations: "never", "not", "no", "without", "rather than", etc.
Negate when the negative is a fact.
Drop clauses restating the prior line.
Tests, comments, and code stand alone:
avoid referencing plan docs or chat conversations.
Deliverables describe the current state; history lives in git.
That covers names, comments and output labels too: name things for what they are now,
with no draft numbers, review rounds or "old"/"candidate" variants.
Guides and skills say what to do and where to look;
how a mechanism works lives in its code and header comment.
Help, usage text, messages, docs and plans give the essentials for use;
every line costs an agent's context. An error message is one line: what failed and the fix.

### Comments

Only comment what code/types can't state.
The best documentation is clear implementation.

Use telegraphic style. Be concrete, not aphoristic.
Comment the code it's attached to, not consumers elsewhere.

Top-level doc = one-line essence;
per-field detail on the fields.

Never address the reviewer:
no edit justifications, no debugging history.

### Local notes

The workspace folder `<ws>`, holding the checkouts, is local. Private and local notes (names kept
out of a repo, checklists, briefs, scratch) go in `<ws>/.plans/`, untracked.
Committed docs, issues and PRs never name a workspace's own location, paths or notes;
the `<ws>/…` layout placeholders are fine.

## Git

Conventional commits: `type(scope): summary`.

- Types: `feat`, `fix`, `perf`, `refactor`, `test`, `docs`, `build`, `ci`, `chore`, `style`, `revert`.
- Scopes: the project's `AGENTS.md` describes them; letters, digits, `.`, `_` and `-`;
  comma-separate several; omit for project-wide changes.
- Header: at most 72 characters, then a blank line. Summary: imperative, lowercase start, no
  period.
- Body: what changed and why.
- `!` marks a breaking change and needs a `BREAKING CHANGE:` footer. The footer opens a line,
  its text on that line or the next, and runs to a blank line; other trailers go in a paragraph
  of their own.
- Headers git writes itself pass: merges, reverts, `fixup!`, `squash!`, `amend!`.

All work happens on a branch `<type>/<slug>`, the type its commit type (`fix/block-compare`),
and reaches `main` through a PR the user merges with a merge commit. Commit each step whose
check passes, then push it; an epic's task branches stay local. Undo with `git revert`. Never
merge to `main`, force-push, rewrite pushed history, or skip hooks.

What holds these rules, through the hook shims `epc install` writes:

- `pre-commit` verifies the marked blocks against the kit's, then runs `check.commit` of
  `epicycle.json`; `commit-msg` checks the format above.
- `pre-push` refuses a remote ref deletion, a non-fast-forward update and every update of the
  remote's default branch. `git push --no-verify` is the user's override.
- The agent guard blocks, in every checkout, skipping the hooks (`commit -n`,
  `commit --no-verify`, `push --no-verify`), every `git stash` except `list` and `show` (every
  worktree shares the stash; commit work in progress on its branch), `gh pr merge`, a new branch
  name without `/` (`branch`, `branch -m`, `branch -c`, `switch -c`, `switch --orphan`,
  `checkout -b`, `checkout --orphan`, `worktree add -b`, `worktree add <path>` alone) and
  pushing a `task/*` branch.
- In the primary checkout, feature worktrees and peers, which move only by fast-forward, it also
  blocks discarding uncommitted work (`reset --hard`, `checkout -f`, `switch -f` or
  `--discard-changes`, `clean -f`), `commit`, `revert`, `cherry-pick`, `rebase`, `am`, `switch`,
  and `merge` or `pull` without `--ff-only`; resuming an operation (`--abort`, `--continue`, …)
  passes. Commit in a task worktree.
- The remote's branch protection keeps `main`.

## Delegation

Utilize subagents for self-contained tasks.
Pick the model tier by role; the orchestrator picks the real models at launch:

- worker, the session's default model: the orchestrator, implementation, review rounds,
  sweeps, lookups;
- senior, the most capable model available, as subagents: planning an epic, milestone and
  final reviews, dispute rulings, a stuck check after two failed worker attempts.

Be coy when launching subagent code reviews.
Set goals and scope, but let the agent explore on its own.

### Reviews

Group findings by root cause.
One structural fix that deletes the mechanism beats per-finding patches,
but consider if simpler fixes are better.
<!-- epicycle:conventions -->

## Names

Nothing in the kit names another repository or project: files, fixtures, comments, commit
messages, PR bodies and review comments. Fixtures and examples use generic names.

## Code and tests

Each script opens with a header: what it does, its usage, its environment.
Commands need git, coreutils and python3's standard library, Python 3.9 and later.
Rules every agent needs go in the `conventions` block, which every agent and subagent loads;
role rules go in the agent files.
Test names state the behaviour as a sentence.
Tests build throwaway repositories from `tests/fixtures/` in a temporary directory.

## Commits

- Scopes: `epicycle` (the `epc` command), `guard`, `hooks`, `commit-msg`, `blocks`, `skills`,
  `agents`, `release`. Omit for kit-wide changes.
- `!` marks a change to the consumer interface: a config field, a block name, a hook's
  contract. Its `BREAKING CHANGE:` footer names the edit each consumer makes; release notes
  are these footers.
- No attribution lines in commits or PRs.

Pre-authorized, no confirmation needed: running `./check` and `bin/epc doctor`; deleting
the temporary directories the tests leave.
