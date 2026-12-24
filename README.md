# epicycle

Agentic development with the human outside the loop.

- epicycle is a workflow for coding agents (Claude Code and Codex) on GitHub repos.
- Agents plan in issues, work each task in its own worktree and review it.
- Hooks check each commit, and a guard blocks risky git and GitHub commands.
- The pull requests are the status board.
- You answer questions, approve and merge.

## Install

Requirements: git 2.39+, Python 3.9+, pipx, gh, openssl.

```sh
pipx install epicycle
```

Then open an agent session in a repo's clone, a folder of clones or an empty folder, and prompt:

```
Use `epc setup` to set up this folder
```

## Usage

List commands with `epc`; print usage with `epc <command> -h`.

A workspace holds a project once.
To bring a second clone of a repo into it, run `epc repo combine <path of the clone>` there.
The run brings the clone's branches and tags
and names what stays only in the clone, such as uncommitted files and stashes.
Do what each line says and run it again, until it names the folders to delete.

To bring your fork's clone into a repo of its upstream,
run `epc repo combine <path of the clone> --remote origin`:
the fork becomes `origin` and the upstream stays as `upstream`.
From then on `epc` reads the fork's issues and PRs, and the open ones stay on the upstream,
so add the fork before a feature opens.
Turn on the fork's Issues on GitHub.
Without a clone of the fork, run `epc repo add --fork <upstream URL>`.
To bring the upstream's clone into a repo of your fork,
run `epc repo combine <path of the clone> --remote upstream`.

## Configure

Each agent has a size, `sm`, `md`, `lg` or `xl`,
from the fastest, lowest-cost model to the most capable.
In a Claude Code session, `epc agent env` prints the model each size launches on.
Where Claude Code refuses the `xl` model or runs another in its place,
the work goes to an lg-size agent.

The `xl` model may bill as usage credits.
Accounts under zero data retention lack the model,
and a cloud provider needs its own setting for the model.
To run xl-size agents on another model, add this field to `epicycle.json` in your workspace,
the folder `epc setup` sets up, with an alias that Claude Code takes:

```json
"models": {"claude": {"xl": "<alias>"}}
```

The `models` field takes effect in the next session.

The kit's rules for writing prose and comments are opt-in.
To adopt them, ask an agent to put two `<!-- epicycle:style -->` lines, one below the other,
in a repo's `AGENTS.md` and run `epc install`.

To keep names out of your repos, list them in your workspace's `.epicycle/private-terms`,
one term a line; `#` opens a comment at the start of a line or after a space.
A term matches in any case as whole words: `acme-portal` matches `AcmePortal` and `acme_portal`,
`acme` leaves `acmes`, and a push that holds a term is refused.

## Codex

The kit installs its skills, agents and guard hook for Codex too, untested in a Codex session.
Approve the hook with `/hooks`, again after each change to it.
Codex sessions have these limits:

- The agents' own `gh` commands write to GitHub as you.
  With a GitHub app set up for the agents, `epc` writes as the app's bot.
  The guard blocks `gh pr merge`; a merge or approval through `gh api` passes with your rights.
- Sizes have no effect: each agent runs on the session's model.
- Agents have no tool limits: a reviewer can edit files.
