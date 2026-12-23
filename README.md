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

## Codex

The kit installs its skills, agents and guard hook for Codex too, untested in a Codex session.
Approve the hook with `/hooks`, again after each change to it.
Codex sessions have these limits:

- The agents' own `gh` commands write to GitHub as you.
  With a GitHub app set up for the agents, `epc` writes as the app's bot.
  The guard blocks `gh pr merge`; a merge or approval through `gh api` passes with your rights.
- Sizes have no effect: each agent runs on the session's model.
- Agents have no tool limits: a reviewer can edit files.
