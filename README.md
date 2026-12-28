# epicycle

Agentic development with the human outside the loop.

- epicycle is a workflow for Claude Code on GitHub repos.
- Agents plan in issues, work each task in its own worktree and review it.
- Hooks check each commit, and a guard blocks risky git and GitHub commands.
- The issues are the status board.
- You answer questions, and approve and merge the pull requests.

## Install

Requirements: git 2.54+, Python 3.11+, pipx, gh, openssl.
Commit and push with the git that `epc` uses:
another git older than 2.54, or a client without git, runs none of the hooks.

Run in a terminal:

```sh
pipx install epicycle
gh auth login
epc agent setup
```

If the shell does not find `epc`, run `pipx ensurepath` and open a new terminal.

`epc agent setup` opens your browser and creates a GitHub App on your account, `<user>-epicycle`.
Agents write to GitHub as the app's bot,
so you see what they wrote and can approve their pull requests.
Install the app on the repos the agents work in.
Its key stays on your machine.

Then open a Claude Code session in a repo's clone, a folder of clones or an empty folder,
and prompt:

```
Use `epc setup` to set up this folder
```

The agent takes the steps and tells you each one that is yours.

The folder becomes a workspace.
Its `epicycle.json` names you, as `"user": "<your GitHub login>"`:
`epc` assigns you what needs you and requests your review.
Ask the agent to adopt epicycle in the repos you choose:
each takes it through a pull request that you merge.
Then run `epc doctor --fix` in a terminal.
It asks before it changes a GitHub setting, such as the approval a merge needs.
From then on, the pull request titles and the commits of finished tasks follow Conventional Commits.

To join a project that uses epicycle, install as above, once a machine,
and have the owner of its repos install your app on them.
A repo of a personal account takes one person's app; an organization's repo takes several.
Then run `epc clone <url>`.
It makes a workspace and runs the setup command the repo names.

## Usage

Open Claude Code in the workspace's folder and ask for work:

```
Plan a CSV export of the monthly report
Deliver #12
Fix the typo on the login page
```

- A plan becomes issues, each a feature with its decisions and tasks.
- Agents implement, check and review one task at a time, on a draft pull request.
- The issues assigned to you are what needs you,
  and the ready pull requests are what you can merge.
- A question for you stands under Needs attention, at the top of the issue.
  Answer in the session, or there in a comment, which a running session picks up.
- A pull request marked ready has passed its reviews and the check on the agents' machine.
  Once GitHub's checks pass, read it, then approve and merge it, or comment on what to change.
- In a repo that you added with `epc repo add --fork`, a finished feature has no pull request.
  Its issue has an item `Send`, which links the change to read;
  edit the message of its commit under Upstream there.
  Run `epc feature send <branch>` in a terminal: it shows the feature as one commit
  with your sign-off, pushes it once you agree
  and opens the form for the pull request upstream.
  GitHub's checks run on that pull request.
  After a review there, the item comes back with the rework:
  the same command adds it to the pull request as one more commit.

`epc sync` brings the workspace up to date and removes the worktrees of merged features.
`epc doctor` names what is wrong and how to fix it.
To take a new release, run `pipx install --force epicycle`,
then `epc sync` in each workspace.
Where a repo should have the release's new blocks,
ask an agent to run `epc install` there, through a pull request.
A repo's `epicycle.json` may name a `minimum_version`:
an older `epc` refuses to work in the repo and names the upgrade.
`epc repo add <url>` adds a repo, with `--fork` your fork of it.
Add only repos you trust: their setup, hooks and agent instructions run on this machine.
To bring in the branches of another clone of a repo, run in `main/<repo>` for each branch,
`<folder>` being the clone's full path and `<type>/<slug>` a name the repo does not have:

```sh
git fetch <folder> <branch>:<type>/<slug>
git push origin <type>/<slug>
epc feature take <type>/<slug> --title <title>
```

Stashes and uncommitted files stay in the clone: look there before you delete it.
To keep another remote of the clone, list it under the repo's `remotes`
in the workspace's `epicycle.json`; `epc sync` adds it.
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
To run xl-size agents on another model, add this field to the workspace's `epicycle.json`,
with an alias that Claude Code takes:

```json
"models": {"claude": {"xl": "<alias>"}}
```

The field takes effect in the next session.

To keep names out of your repos, list them in the workspace's `.epicycle/private-terms`,
one term a line; `#` opens a comment at the start of a line or after a space.
A line matches exactly what it says, as a whole word, ignoring capitals.
A push from any clone of the workspace is refused for a term in a commit,
a new branch or tag name, or a tag's message;
the names and emails of author, committer and tagger count.
Binary and UTF-16 files are not read.
A title, body or comment given to `epc` or an agent's `gh`, in an argument or in a file it names,
is refused for a term;
`epc issue edit` and `epc pr edit` pass one that the replaced text holds.

## Codex

The kit installs its skills, agents and guard hook for Codex too, untested in a Codex session.
Approve the hook with `/hooks`, again after each change to it.
Codex sessions have these limits:

- The repos' rules do not load:
  [#28](https://github.com/astralarium/epicycle/issues/28).
- The agents' own `gh` commands write to GitHub as you; `epc` writes as the app's bot.
  The guard blocks `gh pr merge`; a merge or approval through `gh api` passes with your rights.
- Codex does not ask you before `epc repo add`.
- Sizes have no effect: each agent runs on the session's model.
- Agents have no tool limits: a reviewer can edit files.

## Contribute

To work on epicycle itself, read
[DEVELOPMENT.md](https://github.com/astralarium/epicycle/blob/main/DEVELOPMENT.md).
