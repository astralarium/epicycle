# agent-kit

Shared agent workflow: skills, subagents, convention blocks, git hooks, the commit-message
checker and the agent git guard. Projects take a plain copy of it in `.agent-kit/`.

- Layout, the consumer interface, consuming and updating: `README.md`.
- Setup, the hooks and releases: `DEVELOPMENT.md`.
- The kit consumes its own working tree: `.agent-kit` links to `.`.
- Skills: the kit's in `skills/`; its own `verify` skill in `docs/skills/verify/`.
- Gate: `./check`.

## Workflow

This project's values for the workflow skills and agents, cited as (Workflow: *key*).
A key left out takes the kit's default.

- **Models**: worker = Opus, senior = Fable; per role in `CLAUDE.md` (Models).
- **Plan**: the plan doc the user names; plans live outside this repository.
- **Commit format**: the Git section.
- **Branches**: `<type>/<slug>` for a change (the commit type: `fix/block-compare`),
  `epic/<nn>-<slug>` for an epic.
- **Base check**: `./check` passes on the base.
- **Gates**: `./check` for every change, milestone and close.
- **Always reviewed**: changes touching `bin/`, `hooks/`, `lib/`, `blocks/`, `skills/`,
  `agents/`, `scripts/`, `check`, `agent-kit.json`, `.claude/` or `.codex/`; every consumer
  runs the kit's paths.
- **User checks**: releases (`scripts/release`); `bin/agent-kit check --live` after a change
  to the guard, the hooks or the agent settings.

<!-- agent-kit:subagents -->

## Subagents

Utilize subagents for self-contained tasks.
Pick the right model based on task complexity.

Be coy when launching subagent code reviews.
Set goals and scope, but let the agent explore on its own.
<!-- agent-kit:subagents -->

<!-- agent-kit:prose -->

## Prose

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
<!-- agent-kit:prose -->

<!-- agent-kit:comments -->

## Comments

Only comment what code/types can't state.
The best documentation is clear implementation.

Use telegraphic style. Be concrete, not aphoristic.
Comment the code it's attached to, not consumers elsewhere.

Top-level doc = one-line essence;
per-field detail on the fields.

Never address the reviewer:
no edit justifications, no debugging history.
<!-- agent-kit:comments -->

<!-- agent-kit:reviews -->

## Reviews

Group findings by root cause.
One structural fix that deletes the mechanism beats per-finding patches,
but consider if simpler fixes are better.
<!-- agent-kit:reviews -->

## Names

Nothing in the kit names another repository or project: files, fixtures, comments, commit
messages, PR bodies and review comments. Fixtures and examples use generic names.

## Code and tests

Each script opens with a header: what it does, its usage, its environment.
Commands need git, coreutils and python3's standard library, Python 3.9 and later.
Test names state the behaviour as a sentence.
Tests build throwaway repositories from `tests/fixtures/` in a temporary directory.

## Git

Conventional commits: `type(scope): summary`.
No attribution lines in commits or PRs.

- Types: `feat`, `fix`, `perf`, `refactor`, `test`, `docs`, `build`, `ci`, `chore`, `style`, `revert`.
- Scopes: `agent-kit.json` lists them: `agent-kit` (the command), `guard`, `hooks`,
  `commit-msg`, `blocks`, `skills`, `agents`, `release`. Comma-separate several; omit for
  kit-wide changes.
- Summary: imperative, lowercase start, no period, header ≤ 72 characters.
- Body: what changed and why.
- `!` plus a `BREAKING CHANGE:` footer for a change to the consumer interface: a Workflow
  key, a config field, a block name, a hook's contract. The footer names the edit each
  consumer makes; release notes are these footers. It opens a line, its text on that line or
  the next, and runs to a blank line; other trailers go in a paragraph of their own.

All work happens on a branch and reaches `main` through a PR the user merges with a merge
commit. Push after each commit; an epic's task branches stay local. Undo with `git revert`.
Never merge to `main`, force-push, rewrite pushed history, or skip hooks.
The kit's own hooks and guard enforce all but the first once `core.hooksPath` is set
(`DEVELOPMENT.md`); the remote's ruleset keeps `main`.

Pre-authorized, no confirmation needed: running `./check` and `bin/agent-kit check`; deleting
the temporary directories the tests leave.
