# epicycle

Agentic development with the human outside the loop.

- epicycle is a workflow for Claude Code on GitHub repos.
- Agents plan in issues, work each task in its own worktree and review it.
- Hooks check each commit, and a guard blocks risky git and GitHub commands.
- The issues are the status board.
- You answer questions, and approve and merge the pull requests.

## Install

Requirements: git 2.54+, Python 3.11+, pipx, gh 2.40+, openssl, Claude Code 2.1.172+.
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
A machine account, a second GitHub login for agents, can take the app's place
([Agents' login](https://github.com/astralarium/epicycle/blob/main/DEVELOPMENT.md#agents-login)).

Then open a Claude Code session in a repo's clone, a folder of clones or an empty folder,
and prompt:

```
Use `epc setup` to set up this folder
```

The agent asks which repos to add, or for clones whether they may move to `main/<repo>`,
and which of them adopt epicycle.
It takes the steps and tells you each one that is yours:

1. Open a new session in the folder and paste the prompt that the agent gives you.
2. Merge the pull request of each adoption.
3. Run `epc doctor --fix --recommended` in a terminal, in the workspace's folder.
   It sets on GitHub what keeps agents from merging and what the kit recommends, and asks first.

The folder becomes a workspace.
Its `epicycle.json` names you, as `"user": "<your GitHub login>"`, with the login that `gh` has:
`epc` assigns you what needs you and requests your review, unless GitHub asks a team for it.
Commit messages and pull request titles follow each repo's own style.
The workspace's `.claude/settings.json` is `epc`'s:
put your own settings in `.claude/settings.local.json`.

To join a project that uses epicycle, install as above, once a machine,
and have the owner of its repos install your app on them.
A repo of a personal account takes one person's app; an organization's repo takes several.
Then run `epc clone <url>`.
It makes a workspace and prints the setup command the repo names.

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
  `epc status` shows both in a terminal, with what is ready next and how far each epic is.
- A question for you stands under Needs attention, at the top of the issue.
  Answer in the session, or there in a comment, which a running session picks up.
- A pull request marked ready has passed its reviews,
  and the full check where that runs on the agents' machine.
  GitHub's checks may still run:
  require them on the default branch, and GitHub allows the merge only once they pass.
  Where GitHub's checks are the full check, `epc doctor --fix --recommended` does that;
  elsewhere require them on GitHub's page.
  Read it, then approve and merge it, or comment on what to change.
- A session keeps the autopilot, `epc autopilot`, running.
  It brings the default branch, or the branch a feature builds on, into a waiting draft
  that needs those commits before it is marked ready, where no conflict arises.
  It marks a waiting draft ready once its wait is over,
  and returns a ready pull request to draft where it no longer passes.
- In a repo that you added with `epc repo add --fork`, a finished feature has no pull request.
  Its issue has an item `Send`, which links the change to read;
  edit the message of its commit under Upstream there.
  Run `epc feature send <branch>` in a terminal: it shows the feature as one commit
  with your sign-off, pushes it once you agree
  and opens the form for the pull request upstream.
  GitHub's checks run on that pull request.
  After a review there, the item comes back with the rework:
  the same command adds it to the pull request as one more commit.
  If a maintainer rebased the pull request and edited your lines,
  `epc sync` may keep the merged feature and a merge may conflict in those lines:
  resolve the conflict with upstream's lines, and put work you still want on a new branch.

`epc sync` brings the workspace up to date and removes the worktrees of merged features.
`epc doctor` names what is wrong and how to fix it.
`epc doctor --recommended` prints what it recommends for your repos, such as GitHub settings;
`epc doctor --fix --recommended` also sets those settings, after it asks.
To take a new release, run `pipx install --force epicycle`,
then `epc sync` in each workspace.
The [releases page](https://github.com/astralarium/epicycle/releases)
lists each release's pull requests; one with `!` in its title says what to edit.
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

## Cloud sessions

An agent in a [cloud session](https://code.claude.com/docs/en/claude-code-on-the-web) of Claude Code
works as a machine account, a second GitHub login for agents.
Then you are the one who can approve its pull requests.
Below, `<account>` is that account's login and `<login>` yours.

1. Connect the machine account.
   Give it the role Write on the repos of the workspace, and access to no other private repo.
   In a repo of a personal account the machine account replaces the app:
   take the app off the repo,
   and add `"agent": {"account": "<account>"}` to the workspace's `epicycle.json`.
   An organization's repo takes both.
   Then run in a terminal, logging in as the account in the browser:

   ```sh
   gh auth login -s workflow
   ```

   In Claude Code on your machine, send `/web-setup`.
   It connects your cloud sessions as the account and prints `Connected as <account>`.
   Then let `gh` act as you again, and check the account's roles in the workspace's folder:

   ```sh
   gh auth switch --user <login>
   epc doctor --account <account>
   ```

   Put no token into a file, a variable or a message: cloud sessions need none from you.

2. At [claude.ai/code](https://claude.ai/code), add an environment
   with the default network access and this setup script:

   ```sh
   #!/bin/bash
   set -e
   curl -fsS 'https://keyserver.ubuntu.com/pks/lookup?op=get&search=0xF911AB184317630C59970973E363C90F8F1B6217' \
     -o /etc/apt/keyrings/git-core.asc
   echo 'deb [signed-by=/etc/apt/keyrings/git-core.asc] http://ppa.launchpad.net/git-core/ppa/ubuntu noble main' \
     > /etc/apt/sources.list.d/git-core.list
   apt-get update
   apt-get install -y git
   UV_TOOL_BIN_DIR=/usr/local/bin uv tool install epicycle
   mkdir -p ~/.config/epicycle ~/.claude
   echo '{"account": "<account>"}' > ~/.config/epicycle/agent.json
   epc agent settings > ~/.claude/settings.json
   ```

   The last line sets up the kit's hooks before a session starts.
   Once step 4 has made the workspace, they stop the agent from merging a pull request by mistake.

3. Give the environment these variables;
   `gh api users/<account> --jq .id` prints the account's `<number>`:

   ```
   GIT_AUTHOR_NAME=<account>
   GIT_AUTHOR_EMAIL=<number>+<account>@users.noreply.github.com
   GIT_COMMITTER_NAME=<account>
   GIT_COMMITTER_EMAIL=<number>+<account>@users.noreply.github.com
   ```

4. Start a session in that environment with every repo of the workspace,
   and with the `upstream` of each repo that has one. Then send:

   ```
   Switch each checkout to its default branch.
   Then go back to the folder this session started in and run `epc convert .` there.
   Add "user": "<login>" to the workspace's `epicycle.json`.
   ```

   For each fork, put these lines at the top of that message, `<url>` being the upstream's URL:

   ```
   In the clone of <fork>, run `git remote add upstream <url>`.
   Then delete the clone of <url>.
   ```

   `epc convert .` then lists the upstream under the fork;
   it would list a clone of the upstream as one more repo that agents write to.

   If you keep a list of private terms ([Configure](#configure)),
   paste its lines below that message and ask the agent to write them to `.epicycle/private-terms`:
   the list is a file on your machine, which the session does not have.

5. Send `/clear`, which loads the workspace's rules and skills
   and gives the session its variables.
   Then ask for work, and open that message with this line,
   since Claude Code starts the session on a branch of its own:

   ```
   Work on the branches that `epc` makes, not on the session's own `claude/` branch.
   ```

Several sessions can run at once: each owns the features it starts.
A session's machine can end while the session waits.
The session may then lose only its one open task: finished tasks are on GitHub.
Send the messages of steps 4 and 5 again, and the agent takes its feature back.
In a cloud session `epc` trusts only the people with write access and the machine account.
So an agent there cannot work on an issue that an app wrote: have it done on your own machine.
After you merge a pull request or check a box while the session waits, send the agent a message:
it may not see that itself.
In a cloud session `epc` cannot tell who edited a description or checked a box,
so it follows the edits of everyone with write access.
`epc doctor` there fails where agents could merge, as on your machine.
It gives a note for each setting that it cannot read there,
such as the team that approves pull requests: run it on your own machine for those.

## Configure

Each agent has a size, `sm`, `md`, `lg` or `xl`,
from the fastest, lowest-cost model to the most capable.
In a Claude Code session, `epc agent env` prints the model each size launches on.
Where Claude Code refuses the `xl` model or runs another in its place,
the work goes to an lg-size agent.

The `xl` model may bill as usage credits.
Accounts under zero data retention lack the model,
and a cloud provider needs its own setting for the model.
To run xl-size agents on another model, name an alias that Claude Code takes
in the workspace's `epicycle.json`, under `models`.
Under `agents`, set the effort of a kind of agent: `implementer`, `planner` or `reviewer`,
at `low`, `medium`, `high`, `xhigh` or `max`:

```json
"harness": {
  "claude": {
    "models": {"xl": "<alias>"},
    "agents": {"reviewer": {"effort": "medium"}}
  }
}
```

Run `epc sync` after a change; the field takes effect in the next session.

A project may tell the agents its commit style, its spec, its checks and more:
[project.md](https://github.com/astralarium/epicycle/blob/main/skills/deliver/project.md)
lists what they look for, and what follows from each.

In VS Code, put these lines into the workspace's `.vscode/settings.json`,
and its source control view shows only the repos and feature worktrees:

```json
"git.autoRepositoryDetection": "subFolders",
"git.repositoryScanMaxDepth": 3,
"git.repositoryScanIgnoredFolders": ["node_modules", ".tasks"]
```

To keep names out of your repos, list them in the workspace's `.epicycle/private-terms`,
one term a line; `#` opens a comment at the start of a line or after a space.
A line matches what it says, as a whole word, ignoring capitals;
white space in it matches any white space with at most one line break,
and then also what opens the next line, such as `//` or `>`.
A push from any clone of the workspace is refused for a term in a commit,
a new branch or tag name, a tag's message, or a tagged file or folder;
the names and emails of author, committer and tagger count.
Binary and UTF-16 files are not read.
A file in Git LFS is judged by its pointer: its content, which the push uploads, is not read.
A submodule's own pushes are not read.
A title, body or comment given to `epc`,
or by an agent to `gh issue`, `gh pr`, `gh release` or `gh discussion`,
in an argument or in a file it names, is refused for a term;
so is the value of a field, or a string in a JSON file, of an agent's `gh api` write,
and the name of a branch whose issue `epc feature start --title` opens;
`epc issue edit` and `epc pr edit` pass one that the replaced text holds.

## Contribute

To work on epicycle itself, read
[DEVELOPMENT.md](https://github.com/astralarium/epicycle/blob/main/DEVELOPMENT.md).
