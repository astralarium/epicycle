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
