# epicycle

Shared agent workflow: skills, subagents, the agents' rules,
git hooks and the agent git guard.
Releases are tags `vMAJOR.MINOR.PATCH` of `main`.
A repo states the oldest release that works in it, as `minimum_version` of its `epicycle.json`.

- What a user needs: `README.md`; commands and config fields: bare `epc` and `epc -h`.
- Setup, layout, the consumer interface, the hooks and releases: `DEVELOPMENT.md`.
- An editable install of the primary checkout runs every command and hook of the kit's workspace.

## Checks

`./check -h` says what each check runs.

- A commit runs `./check --changed`, which runs no test: run the quick runs first.
- A finish runs `./check --task`: the test modules that the change adds or edits,
  and `test_<name>` of each `lib/epicycle/<name>.py` it changes.
  Run its tests in other modules as quick runs.
- GitHub runs `./check --full` on each PR; do not run it yourself.

A missing lint tool, or one at another version, is the user's to install.
`tests/lint --fix` writes the formatters' and ruff's fixes.

### Quick runs

Run the tests of what changed with
`KIT_TEST_JOBS=4 tests/run-tests <module | module.Class | module.Class.test>...`,
and `tests/lint <path>...` on the changed files.

### Check per change kind

| Change | Check |
| -- | -- |
| any change | `epc check` |
| `pyproject.toml`, `lib/epicycle/environment.py`, `lib/epicycle/launcher.py`, `lib/epicycle/layout.py`, `lib/epicycle/lock.py`, `.github/release.py` | `epc check`, and the package tests |

The package tests need the build venv (`DEVELOPMENT.md`, Tests):
`PATH="<build venv>/bin:$PATH" KIT_PACKAGE_TESTS=1 tests/run-tests test_bootstrap`.

### User checks

A release: run the `release` workflow on `main` (`gh workflow run release`).
The run builds a trial wheel and waits: try it, then approve the run
(`DEVELOPMENT.md`, Try the wheel).

## Writing

### Prose

State what is, and negate where the negative is the fact.
Leave out a denial that the statement before it implies:
"Raise an item once the user can do it" needs no "and never earlier".
Keep a denial that adds a fact, or without which the reader would likely do the wrong thing.
Cut words that add nothing.
Write the plain way.
Models: "List commands with `epc`; print usage with `epc <command> -h`." for an instruction,
"decisions with reasons, evidence, and alternatives" for a list.
Keep a clause, a parenthetical or the words after a colon only where the reader needs the fact.
Be clear and direct.
Give each list item one condition and a plain verb.
Repeat the noun where "it" or "one" leaves the reader guessing.
Guides and skills say what to do and where to look;
how a mechanism works lives in its code.
Docs and plans give the essentials for use.
Text and names describe the current state; history lives in git.
Use no draft number, review round or label such as "old" or "candidate".
Never address the reviewer: no edit justifications, no debugging history.
In host text, put a reference in a list item, as `- #7`: GitHub shows its title and status there.

Write committed prose in semantic lines: each sentence starts a line.
A sentence past 100 columns, its indentation included, breaks after a clause.
An edit rebreaks only its own sentence.
Front matter, between its opening `---` lines,
keeps each field on one line: the harness reads a field from its one line.
The rule covers Markdown outside fenced blocks and tables, and doc comments.

### Messages and help

These rules hold for every text that `epc`, the guard, the hooks and this repo's scripts print.
Write it as you would say it to a colleague:

- "has no" and "is not a", not "holds no" or "is no"; "has", not "holds";
- "cannot read", not "went unread"; "does not name", not "names no";
- no "yet" and no "by hand".

A process holds a lock: "holds" is right there.
A text that a program or a skill reads back changes together with its reader,
and may keep its words.

Say what happened, then the next step if the reader would not know it:
"`<folder>` is not empty; choose another folder with `--dir`" does not say to empty the folder.
If the step is obvious, or there is none, stop after the fact: "`<folder>` already exists".
Say who acts only if it must be the user: "ask the user to run `<command>`".
Leave out why `epc` does something, and how or where to run a command.
Keep either where the reader would do the wrong thing without it.
Write "the guard failed" and "run `<command>`",
not "blocked, since the guard failed" and "run `<command>` in a terminal".
Say "the branch", "the folder" or "the repo"; say "checkout" only where the folder itself matters.
An error is one line; a list of separate problems may take a line each.
For one command, write: run `<command>`; for several: run `a`, then `b`;
for a rerun: run `<command>` again.
The help of a command says what it does, what it changes and what the reader must give it,
in about ten lines.
It explains no mechanism and lists no refusals: a refusal says its own reason.
In a review, a message or help text that breaks one of these rules is a defect.

### Comments

Most functions need no doc comment: the name, the signature and the body are enough.
Write one where a careful reader would still guess wrong.
Say first what the thing is for, as a full thought that stands without the code.
Then add only what the code leaves open: what an argument or a result holds,
a side effect, an odd value, a reason.
Leave out a refusal whose message says the same.
Name the parts of a result in the code where the language allows, else in the comment.
Rewrite a comment that a reader must read twice: use more words, or simpler code.
Drop any other fact the code states.

A file opens with one line on what it is for.
A script run as a command adds its usage and environment,
or names the command that prints one the code generates.

Comments follow the prose rules.
Be concrete.
Comment only the code it's attached to.

## Names

Nothing in the kit names another repository or project: files,
fixtures, comments, commit messages, PR bodies and review comments.
Fixtures and examples use generic names.

## Code and tests

Commands need git, coreutils and python3's standard library,
Python 3.11 and later; with the agents' app configured, also `openssl`.
The workflow uses plain git where git does the job; kit commands exist for what git lacks.
A part belongs in the kit if the flow from a plan to a PR the user can merge,
with several agents at once, breaks without it and no common tool does it.
Private terms and sending a feature upstream belong in the kit, and so do:

- the check turn's three ways to know a request from inside it:
  build tools defeat each one in some case, and the check would then wait for itself;
- `epc convert`: the same steps in plain git do not roll back;
- a feature's peers: the checks of some projects read them;
- the second read after a write of a body: an edit in the browser takes no lock.

The settings that `epc doctor --recommended` names are the exception to this rule:
`epc` makes them easy to adopt, and the repo's owner decides.

A setting of a workspace or a repo is a field of its `epicycle.json`:
a file shows what is set, and every session reads it.
A command does its one task, and changes nothing else to get past a refusal: commands stay simple.
Agents judge, and an `epc` command makes each change of state after it checks the conditions:
a status that an agent edits can skip a gate.
So `epc pr ready` trusts only what `epc` recorded and GitHub's checks.
`cancel` ends work for good, with a reason; after a `remove` of its folder, work can start again.
`epc` writes no list into an epic: GitHub shows its sub-issues and their PRs.
Code for GitHub's API goes in `lib/epicycle/provider.py`,
and code for the agents' app in `lib/epicycle/agent.py`.
Where a gate, a removal, a finish or a write to the host depends on a thing that `epc` cannot read,
the thing is never taken as absent:
the command refuses, or the gate holds and names it.
The guard catches an agent's plausible mistakes;
a false positive costs more than a miss, and deliberate evasion is out of scope.
Security-sensitive code: the guard, the hooks,
and the code handling the agents' tokens and keys.
The kit gives projects a rule in three cases:
`epc` needs it; work, an approval or a secret can be lost without it;
or the user and the agents need one answer for the workflow itself.
Such a rule goes in `lib/epicycle/rules.md` where every agent needs it,
and in the agent files for a role.
Any other rule is this repo's, and goes in this file.
The rules of one kind of work go into the Markdown file
beside the module of the command that prints them.
Rules that tooling enforces stay out of `lib/epicycle/rules.md` and the section Writing.
A rule passes the bar once its failure recurs and costs more than the rule;
where a check can hold the rule, the check does.
Test names state the behaviour, briefly; a test name is no copy of the doc sentence.
A test fails only when behaviour breaks; none pins the wording of prose.
Acceptance lines that share a setup and a run share a test,
and what an existing test shows takes no new one.
A change that removes a flag, command, output line or write
removes its tests and adds none for its absence, except for user data a command now keeps.
Structural guarantees of behaviour are better than tests, which are better than Markdown.
A test of a message checks the values its reader acts on: an issue, a path, the command to run.
Loosen a test that fails only on other words of the message.
Unit tests call functions of `lib/epicycle` and hold the cases of each rule in one table test;
end-to-end tests run `bin/epc`, a hook or git
where the exit status, output, hooks, environment or git are the behaviour,
one test for each path.
Tests go through `epc`'s commands and each module's public functions.
A test reads kit prose in two cases:
a program parses the prose (an agent's front matter, a template);
the test checks the prose against the program
(each `epc` command and option a skill names, the role table's sizes).
A review reads every other sentence of kit prose.
A test that needs a repository builds a throwaway one.

## Commits

- Commit messages and PR titles follow Conventional Commits, `type(scope): summary`.
  CI checks each PR's title (`.github/commit_message.py`).
- Scopes: `epicycle` (the `epc` command), `guard`, `hooks`,
  `rules`, `skills`, `agents`, `release`.
  Omit for kit-wide changes.
- `!` marks a change after which a consumer edits something,
  such as a config field or a hook's contract.
  The PR's description names that edit.
  Text that `epc sync` writes, such as the rules, takes no `!`.
- No attribution lines in commits or PRs.

Pre-authorized, no confirmation needed: running `./check`, `epc check`
and `bin/epc doctor`; deleting the temporary directories the tests leave.
