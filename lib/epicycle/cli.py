"""epc's commands: each one's help, arguments and function, and the run of one."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from textwrap import fill
from typing import Any
from typing import NoReturn
from typing import Optional

from . import config
from . import environment
from . import launcher
from . import layout
from . import lock
from . import style

import epicycle

TYPE_CHECKING = False
if TYPE_CHECKING:
    import epicycle.agent
    import epicycle.autopilot
    import epicycle.clone
    import epicycle.convert
    import epicycle.doctor
    import epicycle.feature
    import epicycle.harness
    import epicycle.items
    import epicycle.listing
    import epicycle.plan
    import epicycle.provider
    import epicycle.review
    import epicycle.send
    import epicycle.setup
    import epicycle.status
    import epicycle.steps
    import epicycle.sync
    import epicycle.tasks
    import epicycle.turn
    import epicycle.watch
    import epicycle.worktree

SETUP = """Print the state of this folder and the next steps, and who takes each.
Setup changes nothing: run it again after each step.
Ask the lines `ask the user:` together, before you change anything,
and show the user the lines above a question that refers to them.
Take the steps of `agent:`; give the user those of `user:`, with the lines above them.
In a workspace it reads GitHub and runs `epc doctor`'s checks."""
INIT = """Create an empty workspace."""
CLONE = """Create a workspace in --dir and clone each repo to `main/<name>` in it.
It prints the setup that a repo names, and runs none.
Add only repos you trust: their setup, hooks and agent instructions run on this machine."""
CONVERT = """Turn checkouts you already have into a workspace.
With one path (by default the current directory) and no --dir, the folder of that checkout
becomes the workspace, and the checkout moves to `main/<name>` inside it.
A folder of several checkouts becomes a workspace too, each checkout moving to `main/<name>`.
With several paths, or with --dir, the checkouts move into one workspace:
--dir, by default the folder that they are all in.
On a folder that is a workspace already, convert changes nothing:
it names `epc sync` and the steps left to you."""
REPO_ADD = """Clone each repo to `main/<name>` and list it in the workspace.
A clone of the URL that is at `main/<name>` already is listed as it is.
A listed repo keeps its checkout and its entry; a missing checkout is cloned again.
It prints the setup that a cloned repo names.
Add only repos you trust: their setup, hooks and agent instructions run on this machine.
With --fork, epc also does this, with the user's token:
it makes the user's fork if there is none, adds both remotes, also to a repo listed already,
waits up to five minutes for GitHub to serve each fork, and turns on the fork's issues.
A new fork starts with its Actions off: epc prints where to turn them on.
If the installation of the agents' app leaves a fork out, epc prints the app's install page.
Only the user can run --fork."""
SYNC = """Bring the workspace up to date: clone missing repos (in an agent's session, name them),
sync each fork's default branch with its upstream's on GitHub, fast-forward each primary checkout,
write the kit's git hooks and the harness, and remove the folders of merged features.
Move `<ws>/.notes/<repo>-<n>/` to `<ws>/.notes/.closed/` once `<n>` is closed,
and delete it 30 days later.
Where a branch's base has merged, record the base of the merged PR, in a feature's Base line too.
Give a core author's PR the base of its merged base, except a fork's or another orchestrator's PR.
Set a stale PR base again on a feature that this workspace owns.
Assign the user to a core author's issue that has an unchecked Needs attention item,
unless someone is assigned or another orchestrator owns the feature;
unassign the user once no item is unchecked.
Sync writes nothing else on GitHub: it names every other difference with its fix,
but for a feature that another orchestrator owns it prints only the owner."""
DOCTOR = """Check the workspace, the agents' login and the repos on GitHub,
and name what is missing, out of date or wrong.
It exits with status 1 where something is broken or the agents' login could merge its own PRs.
A failed read of whether that login could merge gives status 1 too.
It also says where GitHub's checks are the full check
and none ran on the last merged PR or the default branch requires none.
Without --fix, doctor writes nothing in the workspace or on GitHub.
--fix repairs the worktrees and writes the harness.
Then, for the user at a terminal, it lists what it would change on GitHub and asks once:
the ruleset `agent limits`, and that GitHub Actions cannot approve PRs.
In an organization it first asks which team approves the agents' PRs, one there or a new one,
and gives it the role Write.
--account also checks whether a machine account could merge.
--recommended prints only the recommendations: the GitHub settings each repo lacks,
the checks to require on its default branch, the command that sets both,
and a check.feature that GitHub's checks probably repeat.
Without it, doctor says how many there are.
With both, the one question also lists, in each repo you administer, the settings
and the ruleset `required checks`, and marks each change required or recommended."""
FEATURE_START = """Add the feature worktree `<branch>/<repo>`; other repos join as peers.
A new branch is named `<type>/<slug>`, <type> such as feat or fix, and starts at --base.
In a repo with an upstream, a new branch based on origin's default branch starts at upstream's.
A local branch that start or take created here is picked up again,
and one that is checked out in `<branch>/<repo>` already becomes a feature there.
For a branch with no feature issue, give --title: it opens the issue "`<branch>`: <title>"
with the task `#<n>.1`, in each repo named. If that stops part way, run it again.
With the agents' login, start writes this workspace's orchestrator
into an issue that has no Owner line.
For a feature that this workspace owns, start creates and fast-forwards the branch as take does."""
FEATURE_TAKE = """Take over the feature <branch>, which origin has, in the worktree `<branch>/<repo>`;
other repos join as peers.
Take creates the branch from origin's, or fast-forwards your local branch if origin's is ahead.
For a branch with no feature issue, give --title, as with `epc feature start`.
With the agents' login, take writes this workspace's orchestrator
into the feature issue's Owner line, replacing another orchestrator's."""
FEATURE_MERGE = """Merge <base> into the feature branch and push the result.
<base> defaults to the base of the feature's PR, or else to the feature's base.
In a repo with an upstream, a base of origin's default branch means upstream's default branch.
The base `send/<branch>` brings the commits that upstream's maintainers added to the send branch.
epc merges in a task folder and removes it after the merge.
If the merge conflicts, epc keeps the folder and names it:
commit the resolution there and run with --continue, or drop the merge with --abort.
check.task runs only on a resolved merge.
--clean-only changes nothing if the merge conflicts, and names the conflicting files.
Run it again to push a finished merge that origin does not have."""
FEATURE_CHECK = """Run check.feature, by default check.task, in each feature worktree of <branch>
that is clean and on that branch, and record the head that passed.
Where the repo names that check, `checkout.setup` runs first.
Where the repo's own epicycle.json names that check, epc only records a head
whose files already passed it, in this command, a finish or `epc feature merge --continue`.
Where the repo names no check.feature, has a workflow file and has no upstream,
only GitHub's checks and a pass of this command count,
and a PR needs this command only if `epc pr ready` names it."""
FEATURE_READY = """In a repo with an upstream, ask the user to send the feature upstream.
The feature has no PR in this repo.
epc adds the item `Send` to the issue, with a link to the change and the command to run,
assigns the user and sets the issue to In review.
Run it again after a new commit to replace the item.
The first fenced block under `## Upstream` in the issue is the message of the commit to send.
Its title must differ from that of each earlier send, and it must have no Task: trailer.
Ready fetches origin and upstream first.
If something is missing, epc names each thing to do; an issue that had the item then loses it
and the assignment, and goes back to In progress, exit 0."""
FEATURE_SEND = """For the user, in a terminal:
send the feature that the issue's item `Send` names.
Send makes one commit of the feature's files on upstream's default branch,
or for a later send on `send/<branch>`, with the message under `## Upstream` of the issue,
you as its author and your sign-off.
It signs the commit if commit.gpgSign is true, shows it, and if you say yes
pushes it to `send/<branch>` of origin, with the ref `refs/epicycle/sent/<commit>` as its record.
If `send/<branch>` has the files already, it pushes nothing.
Then it opens upstream's form for a new PR, or prints the page of the open one;
a second fenced block under `## Upstream` fills the description.
It writes nothing on the issue."""
WORKTREE_REMOVE = """Remove feature folders, or one task folder, with their peers and branch.
Give a task with its `#`: `<n>.<k>` alone is read as a branch name,
and so is the name of any branch that exists.
The line of an unfinished task goes back to Planned.
Uncommitted work and unmerged commits are never removed,
except the commits of a PR that closed unmerged."""
TASK_ADD = """Add a Planned task to a feature issue, after the --after task, or else last.
In the task's section, a `- **Waits for**:` line names each task that it waits for
as `#<n>.<k>`, and each whole feature or epic as `#<n>`,
with `<owner>/<repo>` before the `#` for another repo."""
TASK_EDIT = """Change the task's title, its section or both.
In the task's section, a `- **Waits for**:` line names each task that it waits for
as `#<n>.<k>`, and each whole feature or epic as `#<n>`,
with `<owner>/<repo>` before the `#` for another repo."""
TASK_BLOCK = """Mark the task as blocked by an issue or PR, in its `Blocked by` line."""
TASK_UNBLOCK = """Clear the task's `Blocked by` line."""
TASK_START = """Add the task worktree `.tasks/<branch>/<repo>-<n>.<k>/<repo>`
on the branch `task/<branch>/<repo>-<n>.<k>`, from the head of the feature branch,
which the issue's title names, and set the task's line to In progress.
A Planned task can start only once each task that its `- **Waits for**:` line names is finished
and each issue that it names is closed.
Where a branch of the feature branch's stack has the work of such a task,
the feature branch must have it too."""
TASK_FINISH = """Fast-forward the feature branch to origin's, then commit the task on it
as one checked commit with `Task: #<n>.<k>`.
Finish pushes the commit, writes it into the task's line, opens the feature's draft PR
if there is none, and removes the task folder and branch.
In a repo with an upstream it opens no PR: after the last task, run `epc feature ready`.
Where the task's checkout names check.task or check.feature,
finish holds the machine's check turn until it has pushed.
On a finished task it only does the steps left undone.
With the agents' login, the commit's author is that login.
In an agent session without that login, finish only commits locally and exits 1:
once the login is set up, run it again to push and do the rest."""
TASK_CANCEL = """Cancel a task: remove its task folder and branch, with the work in them,
strike its line in the issue with `Cancelled: <reason>` and remove its section.
Once the feature's PR has merged, cancel only removes the folder and branch, if they are here."""
TASK_VIEW = """Print the task's line, what it waits for, its section, base, worktree and branch,
the commits since its last review round, and the rulings and Decisions of its feature and epic.
For a finished task, print its commit."""
WORKTREE_LIST = """Print a line for each feature folder: its branch, last finished task,
commits ahead of its base, and its open PR by a core author, in the repo or its upstream.
Then list the checkouts that have problems.
With the agents' login, print first the name that this workspace has in Owner lines,
and last each open feature that another orchestrator owns,
with its owner and the date of its last change."""
STATUS = """Show what needs attention, what is ready to merge now or next, what is in progress
and how far each open epic is.
It covers the open features of all the workspace's repos, whichever orchestrator owns them.
Needs attention: the issues with open items for the workspace's user.
Ready to merge: the ready PRs without failed checks or a conflict.
Ready next: the finished features whose PR waits for another PR.
In progress: the other features that have started, and each ready PR,
or draft of a finished feature, that has failed checks or conflicts with its base.
It leaves out PRs from forks, and PRs and issues by people who cannot write to the repo.
It writes nothing."""
NEXT = """Print what to do next in the workspace, one step a line, in the order to do them:
`<issue, PR, branch or repo>: <state>; run `<command>``.
Fix a failed check of a default branch first; its line does not name a command.
Notes name an epic to review and close, a feature with no worktree here
and a feature of another orchestrator that has gone quiet.
`<repo>#<n>.<k>: can start` names the first task that can start of each feature,
the features of the epics in their order, then those outside any epic.
After ten such lines, one line counts the features left.
Under `In progress:` follows a line for each feature of this workspace: its tasks, reviews and PR.
A line below them names the open issues that are not planned.
The last line says if no autopilot runs in the workspace.
Next writes nothing."""
WATCH = """Wait for a change on the workspace's PRs and issues, made by the user, CI or others.
Print a line for each change, each author labelled with its trust level,
then `since <time>` to give the next watch as --since.
It reports checks that fail on a ready PR or on a draft of this workspace,
a PR whose checks cannot run because it conflicts with its base,
and what happens on a PR that sends a feature upstream.
It prints no line for checks that pass, for an approval without text,
or for the closing of an issue whose PR merged.
With the agents' login, it shows what others change on this workspace's issues and PRs,
every change on those that its features build on,
and of another orchestrator's only that a PR merged or closed.
`owner <name>` says that an Owner line no longer names this workspace,
`title edited` and `description edited` that a person of the core level edited the text.
Watch writes nothing."""
AUTOPILOT = """Do the routine steps of `epc next` and wait; end when something needs you.
It prints `ran <command>: <reason>`, `failed <command>: <error>` and the lines of `epc watch`,
and at its end what `epc next` prints.
It ends at a line of the watch, a PR that it returned to draft,
a step or failure that its last output did not show,
or a read that cannot succeed, which ends each run until it is fixed.
After each exit, do what it printed, then start it again: it goes on where the last run stopped.
A workspace has one at a time."""
VIEW = """Print each {noun} with its state{parts}.
Each author has a trust level: core can write to the repo,
team is the repo's other members and collaborators, and community is everyone else.
In a repo that the workspace does not list, core is only the agents and whom they work for.
Text that team or community wrote, or edited last, is fenced{but}.{more}
--body takes one {noun} and prints its description alone,
fenced also where GitHub does not say who edited it.
--json prints one JSON object a line for each {noun}, and fences nothing:
`trust` beside a text is its author's, and in `edits` that of its last editor.
`unread` names what GitHub did not give in full."""
LIST = """List a repo's {noun}s, newest first: the open ones, unless --state says otherwise.
A line has the reference, the state, the author with their trust level{head},
the milestone if it has one, and the title.
An item must meet each filter. --label and --search can stand more than once.
Logins, labels and the words of --search match in any case,
and each word is in the title or the description.
To search comments: `epc api 'search/issues?q=repo:<owner>/<repo>+in:comments+<word>'`.{more}
--json prints one JSON object a line, as `{view} --json` does,
without {left}.
`{view}` also names who edited a text."""
CHECKS = """Print each check of a PR, or of a commit that GitHub has, and the verdict on them:
for a PR, the checks and the verdict that `epc pr ready` goes by.
A check is pending, passed, failed, skipped or cancelled,
with GitHub's word where it differs, and its page.
A workflow run that failed without a check counts as one.
Checks of which something could not be read are never passed.
--log adds the log of each failed check of GitHub Actions, in a fence:
the failed step up to its error, in at most 300 lines.
--json fences nothing: `trust` is the level of the PR's author, null for a commit;
`unread` says what could not be read,
and of a failed check with --log, `log` is what its job printed and `note` is epc's line on it."""
API = """Print what GitHub's REST API answers to a GET of <path>,
such as `repos/<owner>/<repo>/releases`, read with the token of the agents' login.
--pages joins the pages of a list.
The output has no trust levels:
read what people wrote with `epc issue view` and `epc pr view`."""
RERUN = """Ask GitHub to run again the failed jobs of each workflow run of an open PR
that has a failed or a cancelled check.
The PR's author must be core, and the PR this orchestrator's to change."""
NEEDS = """Raise an item on an issue for the user, or check one off.
--ask <name> with <text> adds `- [ ] **<name>.** <text>` under Needs attention,
further lines of the text as sub-bullets, and assigns the user.
--done <name> checks the item off, and unassigns the user once no item is unchecked.
With an answer as <text>, --done first records it as the Decision <name>."""
DECIDE = """Write `- **<name>.** <file's text>` under the issue's Decisions,
in place of the Decision <name> if there is one, else last."""
READY = """Mark the PR ready to merge and ask for the user's review,
unless the PR asks a team for one or the user opened it.
Its issue turns In review. GitHub's checks may still run:
the checks that the branch requires hold the merge,
and `epc autopilot` returns the PR to draft if one fails.
A draft that builds on another open PR stays a draft:
its issue gets `Ready once #<n> merges`, and `epc autopilot` marks the PR ready after that merge.
If something is missing, such as a review or a finished task, or if a check failed,
the PR stays as it is and epc names each thing to do.
The user approves the PR on GitHub last, before the merge."""
DRAFT = """Turn an open PR back into a draft.
epc removes the request for the user's review, where GitHub allows it,
sets the feature issue to In progress and removes its `Ready once` lines."""
REPLY = """Post a reply to a review comment as the agents' login, and print the reply's URL.
Give the reply as <text> or with --file <file>.
`epc pr view` prints each comment's id.
A reply to a reply goes in the same thread, under its first comment."""
CREATE = """Open an issue with the title and the text of --file, and print `<issue> posted: <title>`.
--parent <epic> makes it a sub-issue of an open epic.
--type sets its type, where the repo has it.
Post a feature with `epc plan add`."""
COMMENT = """Post a comment on an issue or PR as the agents' login, and print the comment's URL.
Give the comment as <text> or with --file <file>.
Reply to a review comment with `epc pr reply`."""
EDIT = """Replace one passage of {text}: the text in the --old file
with the text in the --new file.
To get the text, run `{read}`
and copy the passage into the --old file.
The passage must appear exactly once.
An empty --old file fills an empty body with the --new text.
An empty --new file deletes the passage.
The final newline of each file is ignored."""
EDIT_ISSUE = """
One call changes one thing; instead of a passage:
--title <old> <new> replaces the title; <old> is the title as it is now.
--close closes the issue, --reopen opens it again, --parent <epic> puts it into an epic."""
EDIT_PULL = """
One call changes one thing; instead of a passage:
--title <old> <new> replaces the title; <old> is the title as it is now.
--close closes the PR, --reopen opens it again as a draft,
--base <branch> sets its base and the Base line of its issue.
A passage, a title and a base change only on a draft: run `epc pr draft` on a ready PR first."""
REVIEW_RECORD = """Record a review round in one comment on the feature or epic issue.
A task's round goes on its feature issue.
Give the reviewers' outputs (--xl, --lg, --md, each repeatable)
and --commit <sha>, the commit they read; for an epic, one for each repo that it spans.
A reviewer output is a numbered list of findings, each `<n>. defect <place> <text>`
or `<n>. suggestion <place> <text>`, and ends `Defects: n, suggestions: m`.
--round <n> --file <rulings> rules on a round with lines `<n>. <ruling>[: <reason>]`,
numbered as its findings. A ruling is {rulings}.
Each but fixed takes a reason: confirmed the test or command that confirms the fix,
answered the user's answer.
A ruling on a task says that you have read the task's change as it is now.
Each finding needs a ruling; a defect passes when ruled {passing}.
Review committed fixes in a new round on their commit.
A new round on the last round's commit needs a ruling on each finding,
and at least one defect ruled fixed."""
REVIEW_VIEW = """Print what a reviewer needs: the rules of the review,
then the commits since the last round, the rulings and the Decisions;
for a task, also what `epc task view` prints.
With --plan, print the rules of a plan review, then each issue's title and body,
an epic's open sub-issues in order, and the Decisions of the issues' epics.
With --code, print only the rules of a code review, without reading GitHub."""
PLAN_ADD = """Post each file as a feature issue: in an epic (--epic, before the --before sub-issue,
else last) or outside any epic with status Backlog (--backlog).
A file is a title line, "`<type>/<slug>`: <summary>", a blank line and a body.
The body has `- Base: <branch or item>`, its Decisions and a section `## #N.<k> <title>` per task.
To post the issue in another repo, head its task sections `## <owner>/<repo>#N.<k> <title>`;
without that, it goes to the repo that a bare issue number would name.
epc replaces the N of each #N.<k> with the new issue's number.
In a later file, a Base that names this file's branch in the same repo becomes that issue,
and `<branch>` task <k> becomes the id of that task.
epc adds Needs attention and the task lines.
If a post fails, run the command again to finish it."""
PLAN_MOVE = """Move a feature to an epic (--epic, before the --before sub-issue, else last)
or to the backlog (--backlog).
In an epic it gets status Todo and the repo's default branch as Base;
within its own epic it keeps its Base.
Where the Base does not change, a status of In progress or In review stays.
In the backlog it gets status Backlog and the default branch as Base,
leaves its epic and loses its Owner line."""
PLAN_CANCEL = """Cancel a feature: comment the reason on its issue, remove the feature's local worktrees
and branch with their commits, then close the issue as not planned.
The issue keeps its epic.
If another open issue names the same branch, epc keeps the branch and its worktrees,
and closes only this issue."""
AGENT_SETUP = """Create the agents' GitHub app on the user's account, in the browser:
<user>-epicycle, or <user>-epicycle-<name> for another workspace.
Its key goes to $XDG_CONFIG_HOME/epicycle/<slug>.pem, mode 600, in a folder of mode 700.
If there is no agent.json, setup writes one that names the app;
else setup prints the app's ID and key path for a workspace's agent field.
Last, setup opens the app's install page: install the app on the workspace's repos.
Only the user can run it."""
AGENT_ENV = """Print the shell exports of an agent session: EPICYCLE_AGENT and, in a workspace,
PATH with the folder of the gh shim first.
The shim runs gh with the token of the agents' login for the command's repo.
A Claude Code session also gets EPICYCLE_MODELS='<size>=<model> …', smallest size first:
the built-in table, with the workspace's `harness.claude.models` entries in place of its own.
Each model is a name or alias that Claude Code takes at launch.
If the models there are wrong, epc warns on stderr and uses the built-in table."""
AGENT_COMPACTED = """Print the reminder for a session whose context was compacted."""
AGENT_COMPACTING = """Print what the summary of a compaction is to leave out and to keep."""
AGENT_SETTINGS = """Print the Claude Code settings that a cloud session needs:
the kit's hooks, and no attribution lines in commits and PRs.
Save them in the setup script of the session's environment:
epc agent settings > ~/.claude/settings.json"""
CHECK = """Run check.task, or with --feature check.feature, of the checkout that you are in, from its root.
It waits for the machine's check turn.
The command comes from the checkout's own epicycle.json,
or else from the workspace's entry for its repo.
The check can read EPICYCLE_CHECK_KIND, task or feature, and EPICYCLE_CHECK_BASE,
the commit to measure its change from.
It exits 1 if the check fails or the lock refuses.
If the checkout has no check, or lacks the one asked for, epc says so and exits 0."""
HOOK = """Run one of the kit's git hooks."""
GUARD = """Judge a command that an agent is about to run:
exit 0 allows it, 2 blocks it and prints the reason on stderr.
The command comes from a PreToolUse payload on stdin.
A git command is judged by the checkout that it acts on,
and passes outside the workspace's repos.
The rules for gh apply in a workspace.
If the guard itself fails, it blocks the command."""


def field_label(field: config.Field) -> str:
    if field.name.startswith("<") or field.need == config.REQUIRED:
        return field.name
    return f"[{field.name}]"


def field_rows(fields: tuple[config.Field, ...], depth: int = 0) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for field in fields:
        label = field_label(field) + (f": {', '.join(field.names)}" if field.names else "")
        rows.append(("  " * (depth + 1) + label, field.help))
        rows += field_rows(field.fields, depth + 1)
    return rows


def row(head: str, text: str) -> str:
    """head, then text wrapped to 100 columns under the head's width, each `…` span on one line."""
    whole = re.sub(r"`[^`]*`", lambda span: span.group().replace(" ", "\0"), text)
    return fill(whole, 100, initial_indent=head, subsequent_indent=" " * len(head)).replace(
        "\0", " "
    )


def field_table(title: str, fields: tuple[config.Field, ...]) -> str:
    table = field_rows(fields)
    width = max(len(label) for label, _ in table)
    return "\n".join([title, *(row(f"{label:<{width}}  ", help) for label, help in table)])


def environment_table() -> str:
    listed = [variable for variable in environment.VARIABLES if variable.listed]
    width = max(len(variable.name) for variable in listed)
    return "\n".join(
        [
            "Environment:",
            *(
                row(
                    f"  {variable.name:<{width}}  ",
                    variable.help + (f"; default: {variable.default}" if variable.default else ""),
                )
                for variable in listed
            ),
        ]
    )


CLOSING = "\n\n".join(
    (
        """An <issue>, a <pr> or an <epic> is <n>, <owner>/<repo>#<n> or its URL, on GitHub,
or <repo>#<n>, <repo> the repo's folder in the workspace.
A <task> is `<repo>#<n>.<k>`: task `<k>` of the repo's feature issue `<n>`.
It also reads `<owner>/<repo>#<n>.<k>`, `#<n>.<k>` and `<n>.<k>`;
without a repo it is of the current checkout's repo, else of the workspace's only one.
Quote a `'#<n>.<k>'`.
In issues, PRs, comments and commit messages write `#<n>.<k>`, from another repo
`<owner>/<repo>#<n>.<k>`; `<repo>#<n>.<k>`, with the repo's folder, is for `epc` commands.
Commands that change a workspace need git @git@+.""",
        field_table(
            "A checkout's `epicycle.json`, at its root ([optional]; other fields are refused):",
            config.CHECKOUT_FIELDS,
        ),
        field_table("The workspace's `epicycle.json`, in its folder:", config.WORKSPACE_FIELDS),
        environment_table(),
    )
).replace("@git@", ".".join(map(str, config.GIT_FLOOR)))

USAGE = "Usage: epc <command> [<arguments>]\n       epc --version"
USAGE_NOTE = (
    "  Bare epc lists the commands; epc <command> -h, its usage and description;\n"
    "  --version prints the installed version."
)


class Formatter(argparse.RawDescriptionHelpFormatter):
    """Prints a description with its line breaks as written."""


class Parser(argparse.ArgumentParser):
    children: Optional[dict[str, Parser]] = None
    summary: str = ""
    # Each gives a part of the help at the help, so that no other command imports its module.
    usage_of: Optional[Callable[[], str]] = None
    description_of: Optional[Callable[[], str]] = None
    # The words being parsed.
    _words: Optional[list[str]] = None

    def __init__(self, **options: Any) -> None:
        """A shortened option is an unknown one."""
        super().__init__(allow_abbrev=False, **options)

    def format_help(self) -> str:
        if self.usage_of:
            self.usage = self.usage_of()
        if self.description_of:
            self.description = self.description_of()
        return super().format_help()

    def error(self, message: str) -> NoReturn:
        # argparse reports a missing argument ahead of the option that was meant to give it.
        if option := self.unknown_option():
            message = f"unrecognized arguments: {option}"
        self.refuse(f"{message}; run `{self.prog} -h` for its usage")

    def refuse(self, message: str) -> NoReturn:
        """Prints message as the one line of a usage error, and exits 2.
        style.error would print a usage error of `epc doctor` as a finding, with `failed:`."""
        style.emit(f"{self.prog}: {style.escaped(message)}", style.FAILED, sys.stderr)
        self.exit(2)

    def unknown_option(self) -> Optional[str]:
        """The first word being parsed that is an option this parser lacks.
        A group reads only the words ahead of its command."""
        for word in self._words or ():
            if word == "--" or self._subparsers is not None and not word.startswith("-"):
                break
            name = word.partition("=")[0] if word.startswith("--") else word[:2]
            # argparse reads a negative number and a word with a space as values.
            if not re.match(r"-[^0-9]", word) or " " in word:
                continue
            if name not in self._option_string_actions:
                return word
        return None

    def _check_value(self, action: argparse.Action, value: object) -> None:
        """Refuses an unknown command in a shorter line than argparse, which lists every command."""
        if not isinstance(action, argparse._SubParsersAction) or value in (action.choices or ()):
            return super()._check_value(action, value)
        listing = "epc" if self.prog == "epc" else f"{self.prog} -h"
        self.refuse(f"`{value}` is not a command; run `{listing}` for the list")

    def parse_known_args(
        self, args: Optional[Iterable[str]] = None, namespace: object = None
    ) -> tuple[Any, list[str]]:
        """Refuses left-over words here, so that the line names the command they were given to.
        Intermixed: an option may come between a command's positionals.
        A `--` keeps argparse's own parse, which ends the options there."""
        # parse_known_intermixed_args calls back into this method on some Pythons.
        if self._words is not None:
            return super().parse_known_args(args, namespace)
        args = None if args is None else list(args)
        self._words = sys.argv[1:] if args is None else args
        try:
            if self._subparsers is not None or "--" in self._words:
                parsed, left = super().parse_known_args(args, namespace)
            else:
                parsed, left = self.parse_known_intermixed_args(args, namespace)
            if left:
                self.error(f"unrecognized arguments: {' '.join(left)}")
        finally:
            self._words = None
        return parsed, left


class Root(Parser):
    def format_help(self) -> str:
        return "\n".join([USAGE, USAGE_NOTE, "", rows(self), "", CLOSING, ""])


def nonblank(text: str, what: str) -> str:
    if not text.strip():
        raise ValueError(f"{what} has no text")
    return text


class Exclusive:
    """A mutually exclusive group of a command, whose arguments are as the command's own."""

    def __init__(self, command: Command, group: argparse._MutuallyExclusiveGroup) -> None:
        self._command, self._group = command, group

    def argument(self, *names: str, help: str, **options: Any) -> None:
        self._command.argument(*names, help=help, group=self._group, **options)


class Command:
    """A command's parser, offering `argument` in place of argparse's `add_argument`."""

    def __init__(self, parser: Parser) -> None:
        self._parser = parser
        # The destinations of the arguments holding host text -> (name in a message, kind):
        # text, file as below, held for a file of text that the host has already,
        # titles for the title as it is and the one in its place,
        # branch for a branch, or an issue in its place, that a --title opens the issue of.
        self.given: dict[str, tuple[str, str]] = {}

    def argument(
        self,
        *names: str,
        help: str,
        given: str = "",
        group: argparse._MutuallyExclusiveGroup | None = None,
        **options: Any,
    ) -> None:
        nonblank(help, f"the help of {names[0]}")
        action = (group or self._parser).add_argument(*names, help=help, **options)
        if given:
            name = names[0] if action.option_strings else options["metavar"].split("|")[-1]
            self.given[action.dest] = (name, given)

    def text(self, *names: str, **options: Any) -> None:
        """An argument holding text for the host."""
        self.argument(*names, given="text", **options)

    def usage_of(self, usage: Callable[[], str]) -> None:
        self._parser.usage_of = usage

    def description_of(self, description: Callable[[], str]) -> None:
        self._parser.description_of = description

    def file(self, *names: str, **options: Any) -> None:
        """An argument naming a file of text for the host."""
        self.argument(*names, given="file", **options)

    def subcommands(self, **options: Any) -> argparse._SubParsersAction[Parser]:
        """Adds the command's own commands; the parser's `children` lists them."""
        inside = self._parser.add_subparsers(**options)
        self._parser.children = inside.choices
        return inside

    def exclusive(self, *, required: bool = False) -> Exclusive:
        return Exclusive(self, self._parser.add_mutually_exclusive_group(required=required))


def add_parser(
    parent: argparse._SubParsersAction[Parser],
    name: str,
    summary: str,
    description: str,
    **options: Any,
) -> Command:
    """options pass to argparse's parser."""
    options = {"formatter_class": Formatter, **options}
    parser = parent.add_parser(
        name,
        help=nonblank(summary, f"the summary of {name}"),
        description=nonblank(description, f"the description of {name}"),
        **options,
    )
    parser.summary = summary
    return Command(parser)


def add_command(
    parent: argparse._SubParsersAction[Parser],
    name: str,
    summary: str,
    description: str,
    *,
    run: Callable[[argparse.Namespace], int],
    writes: bool | str = True,
    **options: Any,
) -> Command:
    """A command that runs, as add_parser adds it.
    writes: whether it writes, to a git repository, the workspace or the host,
    or the option with which it does."""
    command = add_parser(parent, name, summary, description, **options)
    command._parser.set_defaults(run=run, writes=writes, given=command.given)
    return command


def add_group(
    parent: argparse._SubParsersAction[Parser], name: str, summary: str, **options: Any
) -> argparse._SubParsersAction[Parser]:
    """Returns the group's commands' parent."""
    group = add_parser(parent, name, summary, summary, **options)
    return group.subcommands(
        dest="action", required=True, metavar="<command>", title="commands", parser_class=Parser
    )


def since_time(text: str) -> str:
    from epicycle import watch

    try:
        return watch.stamp(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an ISO 8601 time") from None


# The forms of an issue, a PR or an epic that name its repo, as an argument's help gives them.
ITEM_FORMS = "`<repo>#<n>` or `<owner>/<repo>#<n>`"


def full_repo(name: str, tail: str = "") -> str:
    from epicycle import worktree
    from epicycle.git import Failure

    try:
        return worktree.folder_origin(name, Path.cwd(), tail)
    except Failure as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def item_name(text: str) -> str:
    """The type of an argument for an issue, a PR or an epic."""
    match = layout.FOLDER_ITEM.fullmatch(text)
    return full_repo(match[1], match[2]) + match[2] if match else text


def repo_name(text: str) -> str:
    """The type of -R."""
    return text if "/" in text else full_repo(text)


def repo_option(command: Command, help: str) -> None:
    command.argument(
        "-R",
        "--repo",
        type=repo_name,
        metavar="<repo>|<owner>/<repo>",
        help=f"{help}: its folder in the workspace, or `<owner>/<repo>`",
    )


def account_login(text: str) -> str:
    if not config.LOGIN.fullmatch(text):
        raise argparse.ArgumentTypeError(f"{text!r} is not a GitHub login")
    return text


def filter_login(text: str) -> str:
    if not config.LOGIN.fullmatch(text.removesuffix("[bot]")):
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a GitHub login; give <login>, or <name>[bot] for an app"
        )
    return text


class Once(argparse.Action):
    """Stores an option's value, and refuses a second one, which would drop the first."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest) is not None:
            parser.error(f"pass {option_string} once")
        setattr(namespace, self.dest, values)


def filter_value(text: str) -> str:
    if not text.strip():
        raise argparse.ArgumentTypeError("a filter takes a value")
    return text


def filter_branch(text: str) -> str:
    if ":" in text:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a branch; give <branch> alone, also for a fork's"
        )
    return filter_value(text)


def item_limit(text: str) -> int:
    if not (text.isascii() and text.isdigit()) or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of at least 1")
    return int(text)


def run_list(args: argparse.Namespace) -> int:
    from epicycle import items
    from epicycle import provider

    state = args.state or "open"
    if getattr(args, "draft", False):
        if state != "open":
            raise items.Failure(f"--draft lists open drafts; drop --draft or --state {state}")
        state = "draft"
    filters = provider.Filters(
        kind=args.command,
        state=state,
        labels=tuple(args.label or ()),
        author=args.author,
        assignee=args.assignee,
        words=tuple(word for given in args.search or () for word in given.split()),
        base=getattr(args, "base", None),
        head=getattr(args, "head", None),
    )
    return items.show_list(filters, args.limit or 30, args.json, args.repo)


def list_options(command: Command, noun: str, states: Sequence[str]) -> None:
    command.argument(
        "--state",
        action=Once,
        choices=states,
        help=f"which {noun}s; default: open",
    )
    for flag, metavar, help, action, kind in (
        ("--label", "<label>", "a label it has", "append", filter_value),
        ("--author", "<login>", "who opened it", Once, filter_login),
        ("--assignee", "<login>", "who it is assigned to", Once, filter_login),
        ("--search", "<words>", "words of its title or description", "append", filter_value),
    ):
        command.argument(flag, action=action, type=kind, metavar=metavar, help=help)
    command.argument(
        "--limit",
        action=Once,
        type=item_limit,
        metavar="<n>",
        help="the most to list; default: 30",
    )
    command.argument("--json", action="store_true", help="print JSON objects")
    repo_option(command, f"the repo of the {noun}s")


def edit_options(command: Command, noun: str) -> Exclusive:
    """The options that both edit commands have; a command takes one of its group,
    --new going with --old."""
    one = command.exclusive(required=True)
    # held: a file of text that the host has already; ahead of the file that takes its place,
    # which may keep its private terms.
    one.argument("--old", given="held", metavar="<file>", help="a file with the passage as it is")
    command.file("--new", metavar="<file>", help="with --old: a file with the text in its place")
    one.argument(
        "--title",
        nargs=2,
        metavar=("<old>", "<new>"),
        given="titles",
        help="the title as it is, and the title in its place",
    )
    one.argument("--close", action="store_true", help=f"close the {noun}")
    one.argument("--reopen", action="store_true", help=f"open the closed {noun} again")
    return one


def run_edit(kind: str, args: argparse.Namespace) -> int:
    items = epicycle.items
    if (args.old is None) != (args.new is None):
        raise items.Failure("pass --old <file> and --new <file> together")
    for option in items.CHANGES:
        value = getattr(args, option[2:], None)  # each command has its own options
        if value is None or value is False:
            continue
        values = [] if value is True else value if isinstance(value, list) else [value]
        return items.change(kind, args.item, [option, *values], args.repo)
    return items.edit(kind, args.item, args.old, args.new, args.repo)


def run_doctor(args: argparse.Namespace) -> int:
    doctor = epicycle.doctor
    if args.recommended and not args.fix:
        return doctor.recommended(Path.cwd())
    if args.account:
        doctor.check_account(args.account)
    if args.fix:
        return doctor.fix(Path.cwd(), args.account, args.recommended)
    return doctor.report(*doctor.doctor(Path.cwd(), account=args.account))


def served_ahead(args: argparse.Namespace) -> int:
    """For guard, hook and lock, which epicycle.serve runs before it reads the parser."""
    raise config.ConfigError("guard, hook and lock go first after epc; put the command first")


def parser() -> Root:
    root = Root(prog="epc")
    top = root.add_subparsers(
        dest="command", required=True, metavar="<command>", parser_class=Parser
    )
    root.children = top.choices
    add_command(
        top,
        "setup",
        "Print the next step in setting up a folder",
        SETUP,
        run=lambda a: epicycle.setup.main(),
    )
    add_command(
        top,
        "init",
        "Initialize an empty workspace",
        INIT,
        run=lambda a: epicycle.clone.init(a.dir),
    ).argument("dir", nargs="?", metavar="<dir>", help="the workspace's folder; default: here")
    command = add_command(
        top,
        "clone",
        "Clone git repos into a new workspace",
        CLONE,
        run=lambda a: epicycle.clone.clone(a.urls, a.dir, fork=a.fork),
    )
    command.argument(
        "urls",
        nargs="+",
        metavar="[<name>=]<url>",
        help="a repo's git URL, with its folder's name where that differs from the URL's",
    )
    command.argument(
        "--dir", metavar="<dir>", help="the workspace's folder; default for one URL: its name"
    )
    command.argument(
        "--fork",
        action="store_true",
        help="clone the user's fork of each URL, as `repo add --fork` does",
    )
    command = add_command(
        top,
        "convert",
        "Convert a checkout, or several, into a workspace",
        CONVERT,
        run=lambda a: epicycle.convert.convert(a.paths, a.dir, a.dry_run),
    )
    command.argument(
        "paths",
        nargs="*",
        metavar="[<name>=]<path>",
        help="a path in a checkout, with its repo's name; default: here",
    )
    command.argument("--dir", metavar="<dir>", help="the workspace's folder for several checkouts")
    command.argument(
        "--dry-run", action="store_true", help="print the plan, each refusal with its fix"
    )
    actions = add_group(top, "repo", "Add the workspace's repos")
    command = add_command(
        actions,
        "add",
        "Add repos to the workspace",
        REPO_ADD,
        run=lambda a: epicycle.clone.repo_add(a.urls, fork=a.fork),
    )
    command.argument(
        "urls",
        nargs="+",
        metavar="[<name>=]<url>",
        help="a repo's git URL, with its folder's name where that differs from the URL's",
    )
    command.argument(
        "--fork",
        action="store_true",
        help="clone the user's fork of each URL as origin and list the URL as upstream",
    )
    add_command(top, "sync", "Sync the workspace", SYNC, run=lambda a: epicycle.sync.sync())
    command = add_command(
        top,
        "doctor",
        "Check the setup; --fix fixes it",
        DOCTOR,
        run=run_doctor,
        writes="fix",
    )
    command.argument(
        "--fix",
        action="store_true",
        help="run the local fixes, set the limits on GitHub, then report",
    )
    command.argument(
        "--recommended",
        action="store_true",
        help="print the recommendations for the repos; with --fix, set the settings too",
    )
    command.argument(
        "--account",
        metavar="<login>",
        type=account_login,
        help="a machine account to check beside the workspace's identity",
    )
    actions = add_group(top, "feature", "Start, take, merge and check features")
    for verb, summary, description, take in (
        ("start", "Start a feature", FEATURE_START, False),
        ("take", "Take a feature over", FEATURE_TAKE, True),
    ):
        command = add_command(
            actions,
            verb,
            summary,
            description,
            run=lambda a, take=take: epicycle.feature.start(
                a.branch,
                a.repos,
                a.base,
                a.peers,
                take=take,
                title=a.title,
                epic=a.epic,
                section=a.file,
            ),
        )
        command.argument(
            "branch",
            metavar="<issue>|<branch>",
            type=item_name,
            given="branch",
            help="an open feature issue, its title naming the branch in its repo, or a branch; "
            f"an issue reads {ITEM_FORMS} too",
        )
        command.argument(
            "--base",
            metavar="<ref>",
            help=("the base the branch grew from; " if take else "where a new branch starts; ")
            + "default: the feature issue's Base line, else origin's default branch",
        )
        command.argument(
            "--repo",
            dest="repos",
            action="append",
            default=[],
            metavar="<name>",
            help="a repo for the feature worktree; repeat or comma-separate; "
            "default: the current directory's repo",
        )
        command.argument(
            "--peers", metavar="<name>,…|none", help="the repos joining as peers; default: all"
        )
        command.text(
            "--title", metavar="<title>", help="open the branch's feature issue, of one task"
        )
        command.argument(
            "--epic",
            metavar="<epic>",
            type=item_name,
            help=f"with --title: the epic the issue joins last, {ITEM_FORMS}; default: the backlog",
        )
        command.file(
            "--file", metavar="<section>", help="with --title: a file with the task's section"
        )
    command = add_command(
        actions,
        "merge",
        "Merge the base into the feature",
        FEATURE_MERGE,
        run=lambda a: epicycle.feature.merge(
            a.branch, a.base, a.repos, a.resume, abort=a.abort, clean_only=a.clean_only
        ),
    )
    mode = command.exclusive()
    mode.argument(
        "--continue",
        dest="resume",
        action="store_true",
        help="resume after committing the conflict's resolution",
    )
    mode.argument("--abort", action="store_true", help="drop the merge")
    command.argument(
        "--clean-only",
        action="store_true",
        help="refuse, changing nothing, a base whose merge conflicts with the branch",
    )
    command.argument("branch", metavar="<branch>", help="the feature branch")
    command.argument(
        "base",
        nargs="?",
        metavar="<base>",
        help="the branch to merge; default: the PR's base, else the feature's",
    )
    command.argument(
        "--repo",
        dest="repos",
        action="append",
        default=[],
        metavar="<name>",
        help="the repo to merge in; default: the current directory's repo",
    )
    command = add_command(
        actions,
        "check",
        "Run check.feature and record the head it passed on",
        FEATURE_CHECK,
        run=lambda a: epicycle.feature.check(a.branch, a.repos),
    )
    command.argument("branch", metavar="<branch>", help="the feature branch")
    command.argument(
        "--repo",
        dest="repos",
        action="append",
        default=[],
        metavar="<name>",
        help="a repo to check; repeat or comma-separate; default: each repo of the feature",
    )
    command = add_command(
        actions,
        "ready",
        "Ask the user to send the feature upstream",
        FEATURE_READY,
        run=lambda a: epicycle.send.ready(a.branch, a.repos),
    )
    command.argument("branch", metavar="<branch>", help="the feature branch")
    command.argument(
        "--repo",
        dest="repos",
        action="append",
        default=[],
        metavar="<name>",
        help="the feature's repo; default: the current directory's repo",
    )
    command = add_command(
        actions,
        "send",
        "Send the feature upstream, as the user",
        FEATURE_SEND,
        run=lambda a: epicycle.send.send(a.branch, a.repos),
    )
    command.argument("branch", metavar="<branch>", help="the feature branch")
    command.argument(
        "--repo",
        dest="repos",
        action="append",
        default=[],
        metavar="<name>",
        help="the feature's repo; default: the current directory's repo",
    )
    actions = add_group(top, "worktree", "Feature worktrees")
    add_command(
        actions,
        "remove",
        "Remove a worktree",
        WORKTREE_REMOVE,
        run=lambda a: epicycle.worktree.remove(a.names),
    ).argument(
        "names",
        nargs="+",
        metavar="<branch>|<task>",
        help="feature branches, or a task",
    )
    add_command(
        actions,
        "list",
        "List features and their state",
        WORKTREE_LIST,
        run=lambda a: epicycle.listing.list_worktrees(),
        writes=False,
    )
    actions = add_group(top, "task", "Tasks of a feature issue")
    task_help = "the task, `<repo>#<n>.<k>`"
    command = add_command(
        actions,
        "add",
        "Add a task to a feature issue",
        TASK_ADD,
        run=lambda a: epicycle.tasks.add(a.feature, a.title, a.file, a.after),
    )
    command.argument(
        "feature",
        metavar="<issue>|<branch>",
        type=item_name,
        help=f"the feature issue, {ITEM_FORMS}, or its branch",
    )
    command.argument("--after", metavar="<task>", help="the task the new one follows")
    command.text("--title", required=True, metavar="<title>", help="the task's title")
    command.file("--file", metavar="<section>", help="a file with the task's section")
    command = add_command(
        actions,
        "edit",
        "Edit a task's title and section",
        TASK_EDIT,
        run=lambda a: epicycle.tasks.edit(a.task, a.title, a.file),
    )
    command.argument("task", metavar="<task>", help=task_help)
    command.text("--title", metavar="<title>", help="the task's new title")
    command.file("--file", metavar="<section>", help="a file with the task's new section")
    command = add_command(
        actions,
        "block",
        "Block a task on an issue or PR",
        TASK_BLOCK,
        run=lambda a: epicycle.tasks.block(a.task, a.item),
    )
    command.argument("task", metavar="<task>", help=task_help)
    command.argument(
        "item",
        metavar="<issue>|<pr>",
        type=item_name,
        help=f"the issue or PR the task waits on, {ITEM_FORMS}",
    )
    add_command(
        actions,
        "unblock",
        "Unblock a task",
        TASK_UNBLOCK,
        run=lambda a: epicycle.tasks.unblock(a.task),
    ).argument("task", metavar="<task>", help=task_help)
    command = add_command(
        actions,
        "start",
        "Start a task worktree",
        TASK_START,
        run=lambda a: epicycle.tasks.start(a.task, a.branch, take=a.take),
    )
    command.argument("task", metavar="<task>", help=task_help)
    command.argument(
        "branch",
        nargs="?",
        metavar="<branch>",
        help="the feature branch, checked against the issue's title",
    )
    command.argument(
        "--take", action="store_true", help="start from the branch's head, leaving the task's line"
    )
    command = add_command(
        actions,
        "finish",
        "Commit a task to the feature",
        TASK_FINISH,
        run=lambda a: epicycle.tasks.finish(a.task, a.message, a.branch),
    )
    command.argument("task", metavar="<task>", help=task_help)
    command.argument(
        "branch",
        nargs="?",
        metavar="<branch>",
        help="the feature branch, for when the issue cannot be read",
    )
    command.argument("-m", "--message", metavar="<message>", help="the commit's message")
    command = add_command(
        actions,
        "cancel",
        "Cancel a task",
        TASK_CANCEL,
        run=lambda a: epicycle.tasks.cancel(a.task, a.reason),
    )
    command.argument("task", metavar="<task>", help=task_help)
    command.text("--reason", required=True, metavar="<text>", help="why the task is cancelled")
    command = add_command(
        actions,
        "view",
        "View a task's context",
        TASK_VIEW,
        run=lambda a: epicycle.tasks.view(a.task),
        writes=False,
    )
    command.argument("task", metavar="<task>", help=task_help)
    add_command(
        top,
        "status",
        "Show what needs attention and how far the work is",
        STATUS,
        run=lambda a: epicycle.status.main(),
        writes=False,
    )
    add_command(
        top,
        "next",
        "Name the workspace's due steps",
        NEXT,
        run=lambda a: epicycle.steps.main(),
        writes=False,
    )
    command = add_command(
        top,
        "watch",
        "Wait for changes on the git host",
        WATCH,
        run=lambda a: epicycle.watch.main(a.repo, a.since, Path.cwd()),
        writes=False,
    )
    repo_option(command, "the repo to watch")
    command.argument(
        "--since",
        type=since_time,
        metavar="<time>",
        help="count changes after this ISO 8601 time; default: the host's time at its first answer",
    )
    add_command(
        top,
        "autopilot",
        "Run the due steps and wait for the orchestrator's turn",
        AUTOPILOT,
        run=lambda a: epicycle.autopilot.main(),
    )
    command = add_command(
        top,
        "api",
        "Read any path of GitHub's REST API",
        API,
        run=lambda a: epicycle.items.show_api(a.path, a.pages),
        writes=False,
    )
    command.argument("path", metavar="<path>", help="a path of the API, with its query")
    command.argument("--pages", action="store_true", help="join the pages of a list")
    pr = add_group(top, "pr", "Pull requests on the git host")
    issue = add_group(top, "issue", "Issues on the git host")
    for actions, noun, kind in ((pr, "PR", "pr"), (issue, "issue", "issue")):
        command = add_command(
            actions,
            "view",
            f"View {noun}s",
            VIEW.format(
                noun=noun,
                parts=", comments and reviews" if kind == "pr" else ", sub-issues and comments",
                but="" if kind == "pr" else ";\na sub-issue's title follows its author instead",
                more="\nA line names who last edited the title or the description,"
                " if not the agents' login."
                + (
                    "\nEach review comment's heading has its id, for `epc pr reply`;"
                    "\nreplies follow the first comment of their thread."
                    if kind == "pr"
                    else ""
                ),
            ),
            run=lambda a: epicycle.items.view(
                a.command, a.items, a.repo, body_only=a.body, as_json=a.json
            ),
            writes=False,
        )
        command.usage_of(
            lambda kind=kind: (
                f"epc {kind} view <{kind}>... [--body | --json] [-R <repo>|<owner>/<repo>]"
            )
        )
        command.argument(
            "items",
            nargs="+",
            metavar=f"<{kind}>",
            type=item_name,
            help=f"the {noun}s, {ITEM_FORMS}",
        )
        command.argument("--body", action="store_true", help="print the description alone")
        command.argument("--json", action="store_true", help="print JSON objects")
        repo_option(command, f"the {noun}s' repo")
        command = add_command(
            actions,
            "list",
            f"List {noun}s",
            LIST.format(
                noun=noun,
                view=f"epc {kind} view",
                head=", its head branch" if kind == "pr" else "",
                more="\n--state closed leaves merged PRs out; --draft lists the open drafts."
                if kind == "pr"
                else "",
                left="comments, reviews, edits, files, size and conflicts"
                if kind == "pr"
                else "comments, edits and sub-issues",
            ),
            run=run_list,
            writes=False,
        )
        merged = ("merged",) if kind == "pr" else ()
        list_options(command, noun, ("open", "closed", *merged, "all"))
        if kind == "pr":
            command.argument("--draft", action="store_true", help="the open drafts alone")
            for flag, help in (("--base", "the branch it merges into"), ("--head", "its branch")):
                command.argument(
                    flag, action=Once, type=filter_branch, metavar="<branch>", help=help
                )
    command = add_command(
        pr,
        "checks",
        "View the checks of a PR or a commit",
        CHECKS,
        run=lambda a: epicycle.items.show_checks(a.item, a.commit, a.json, a.repo, log=a.log),
        writes=False,
    )
    command.usage_of(
        lambda: "epc pr checks (<pr> | --commit <sha>) [--log] [--json] [-R <repo>|<owner>/<repo>]"
    )
    command.argument(
        "item", nargs="?", metavar="<pr>", type=item_name, help=f"the PR, {ITEM_FORMS}"
    )
    command.argument("--commit", metavar="<sha>", help="a commit, whole or short, in place of a PR")
    command.argument("--log", action="store_true", help="add the log of each failed check")
    command.argument("--json", action="store_true", help="print one JSON object")
    repo_option(command, "the repo of the PR or the commit")
    command = add_command(
        pr,
        "rerun",
        "Run the failed checks of a PR again",
        RERUN,
        run=lambda a: epicycle.items.rerun(a.item, a.repo),
    )
    command.argument("item", metavar="<pr>", type=item_name, help=f"the PR, {ITEM_FORMS}")
    repo_option(command, "the PR's repo")
    command = add_command(
        issue,
        "create",
        "Open an issue",
        CREATE,
        run=lambda a: epicycle.items.create(a.title, a.file, a.parent, a.type, a.repo),
    )
    command.text("--title", required=True, metavar="<title>", help="the issue's title")
    command.file("--file", required=True, metavar="<file>", help="a file with the issue's text")
    command.argument(
        "--parent", metavar="<epic>", type=item_name, help=f"the epic it joins, {ITEM_FORMS}"
    )
    command.text("--type", metavar="<type>", help="its issue type, such as Epic")
    repo_option(command, "the issue's repo, and that of an epic that names none")
    command = add_command(
        issue,
        "comment",
        "Comment on an issue or PR",
        COMMENT,
        run=lambda a: epicycle.items.comment(a.item, a.text, a.file, a.repo),
    )
    command.argument(
        "item", metavar="<issue>|<pr>", type=item_name, help=f"the issue or PR, {ITEM_FORMS}"
    )
    command.text("text", nargs="?", metavar="<text>", help="the comment's text")
    command.file("--file", metavar="<file>", help="a file with the comment's text")
    repo_option(command, "the issue's or PR's repo")
    command = add_command(
        issue,
        "needs",
        "Raise an item for the user",
        NEEDS,
        run=lambda a: epicycle.items.needs(a.item, a.ask, a.done, a.text, a.repo),
    )
    command.argument("item", metavar="<issue>", type=item_name, help=f"the issue, {ITEM_FORMS}")
    command.text(
        "text", nargs="?", metavar="<text>", help="the item's text, or the answer of --done"
    )
    command.text("--ask", metavar="<name>", help="the item to list under Needs attention")
    command.argument("--done", metavar="<name>", help="the item to check")
    repo_option(command, "the issue's repo")
    command = add_command(
        issue,
        "decide",
        "Record a Decision",
        DECIDE,
        run=lambda a: epicycle.items.decide(a.item, a.name, a.file, a.repo),
    )
    command.argument("item", metavar="<issue>", type=item_name, help=f"the issue, {ITEM_FORMS}")
    command.text("name", metavar="<name>", help="the Decision's name")
    command.file("--file", required=True, metavar="<file>", help="a file with the Decision's text")
    repo_option(command, "the issue's repo")
    command = add_command(
        issue,
        "edit",
        "Change an issue's body, title, state or epic",
        EDIT.format(text="an issue's body", read="epc issue view <issue> --body") + EDIT_ISSUE,
        run=partial(run_edit, "issue"),
    )
    command.argument("item", metavar="<issue>", type=item_name, help=f"the issue, {ITEM_FORMS}")
    one = edit_options(command, "issue")
    one.argument(
        "--parent", metavar="<epic>", type=item_name, help=f"the epic it joins, {ITEM_FORMS}"
    )
    repo_option(command, "the repo of an issue or epic that names none")
    command = add_command(
        pr,
        "edit",
        "Change a PR's description, title, state or base",
        EDIT.format(text="a PR's description", read="epc pr view <pr> --body") + EDIT_PULL,
        run=partial(run_edit, "pr"),
    )
    command.argument("item", metavar="<pr>", type=item_name, help=f"the PR, {ITEM_FORMS}")
    one = edit_options(command, "PR")
    one.argument("--base", metavar="<branch>", help="the branch the PR is to merge into")
    repo_option(command, "the PR's repo")
    command = add_command(
        pr,
        "ready",
        "Mark a PR ready to merge",
        READY,
        run=lambda a: epicycle.items.ready(a.item, a.repo),
    )
    command.argument("item", metavar="<pr>", type=item_name, help=f"the PR, {ITEM_FORMS}")
    repo_option(command, "the PR's repo")
    command = add_command(
        pr,
        "reply",
        "Reply to a review comment",
        REPLY,
        run=lambda a: epicycle.items.reply(a.item, a.comment, a.text, a.file, a.repo),
    )
    command.argument("item", metavar="<pr>", type=item_name, help=f"the PR, {ITEM_FORMS}")
    command.argument("comment", type=int, metavar="<comment-id>", help="the review comment's id")
    command.text("text", nargs="?", metavar="<text>", help="the reply's text")
    command.file("--file", metavar="<file>", help="a file with the reply's text")
    repo_option(command, "the PR's repo")
    command = add_command(
        pr,
        "draft",
        "Return a PR to draft",
        DRAFT,
        run=lambda a: epicycle.items.draft(a.item, a.repo),
    )
    command.argument("item", metavar="<pr>", type=item_name, help=f"the PR, {ITEM_FORMS}")
    repo_option(command, "the PR's repo")
    actions = add_group(top, "review", "Review rounds")
    command = add_command(
        actions,
        "record",
        "Record a review round",
        REVIEW_RECORD,
        run=lambda a: epicycle.review.record(
            a.item, a.outputs, a.files, a.round, commits=a.commits
        ),
    )
    command.description_of(
        lambda: REVIEW_RECORD.format(
            rulings=epicycle.review.either(epicycle.review.RULINGS),
            passing=epicycle.review.either(epicycle.review.PASSING),
        )
    )
    command.argument(
        "item",
        metavar="<issue>|<epic>|<task>",
        type=item_name,
        help=f"the feature issue or the epic, {ITEM_FORMS}, or a task",
    )
    for size in ("xl", "lg", "md"):
        command.file(
            f"--{size}",
            dest="outputs",
            action="append",
            default=[],
            metavar="<file>",
            type=lambda path, size=size: (size, path),
            help=f"a file with the {size}-size reviewer's output",
        )
    command.argument(
        "--commit",
        dest="commits",
        action="append",
        default=[],
        metavar="<sha>",
        help="the commit the reviewers read",
    )
    command.file(
        "--file",
        dest="files",
        action="append",
        default=[],
        metavar="<rulings>",
        help="a file of rulings on the round",
    )
    command.argument("--round", type=int, metavar="<n>", help="the round the rulings rule on")
    command = add_command(
        actions,
        "view",
        "View a review's rules and context",
        REVIEW_VIEW,
        run=lambda a: epicycle.review.view(a.items, a.plan, a.code),
        writes=False,
    )
    command.argument(
        "items",
        nargs="*",
        metavar="<task>|<issue>|<epic>",
        type=item_name,
        help=f"a task, a feature issue or an epic, {ITEM_FORMS}; with --plan, one or more issues",
    )
    command.argument("--plan", action="store_true", help="review the issues as a plan")
    command.argument("--code", action="store_true", help="print the rules of a code review alone")
    actions = add_group(top, "plan", "Plan feature issues")
    command = add_command(
        actions,
        "add",
        "Post a plan's feature issues",
        PLAN_ADD,
        run=lambda a: epicycle.plan.main(a.epic, a.before, a.files, a.backlog, out=sys.stdout),
    )
    command.usage_of(lambda: epicycle.plan.USAGE)
    command.file("files", nargs="*", metavar="<file>", help="a file with a feature issue")
    mode = command.exclusive()
    mode.argument(
        "--epic",
        metavar="<epic>",
        type=item_name,
        help=f"the epic the features join, {ITEM_FORMS}",
    )
    mode.argument("--backlog", action="store_true", help="post to the backlog")
    command.argument(
        "--before",
        metavar="<issue>",
        type=item_name,
        help=f"the feature the new ones precede, {ITEM_FORMS}",
    )
    command = add_command(
        actions,
        "move",
        "Move a feature to an epic or the backlog",
        PLAN_MOVE,
        run=lambda a: epicycle.plan.move(a.item, a.epic, a.before, a.backlog, out=sys.stdout),
    )
    command.argument(
        "item", metavar="<issue>", type=item_name, help=f"the feature issue, {ITEM_FORMS}"
    )
    mode = command.exclusive(required=True)
    mode.argument(
        "--epic",
        metavar="<epic>",
        type=item_name,
        help=f"the epic to move the feature to, {ITEM_FORMS}",
    )
    mode.argument("--backlog", action="store_true", help="move the feature to the backlog")
    command.argument(
        "--before",
        metavar="<issue>",
        type=item_name,
        help=f"the feature the moved one precedes, {ITEM_FORMS}",
    )
    command = add_command(
        actions,
        "cancel",
        "Cancel a feature",
        PLAN_CANCEL,
        run=lambda a: epicycle.plan.cancel(a.item, a.reason, out=sys.stdout),
    )
    command.argument(
        "item", metavar="<issue>", type=item_name, help=f"the feature issue, {ITEM_FORMS}"
    )
    command.text("--reason", required=True, metavar="<text>", help="why the feature is cancelled")
    actions = add_group(top, "agent", "The agents' app")
    add_command(
        actions,
        "setup",
        "Set up the agents' app on GitHub",
        AGENT_SETUP,
        run=lambda a: epicycle.agent.setup(a.name),
    ).argument("name", nargs="?", metavar="<name>", help="another workspace")
    add_command(
        actions,
        "env",
        "Print the agent session's environment",
        AGENT_ENV,
        run=lambda a: epicycle.agent.env(Path.cwd()),
        writes=False,
    )
    add_command(
        actions,
        "compacted",
        "Remind a compacted session",
        AGENT_COMPACTED,
        run=lambda a: epicycle.harness.compacted(),
        writes=False,
    )
    add_command(
        actions,
        "compacting",
        "Instruct a compaction's summary",
        AGENT_COMPACTING,
        run=lambda a: epicycle.harness.compacting(),
        writes=False,
    )
    add_command(
        actions,
        "settings",
        "Print the Claude Code settings of a cloud session",
        AGENT_SETTINGS,
        run=lambda a: epicycle.harness.user_settings(),
        writes=False,
    )
    command = add_command(
        top,
        "check",
        "Run check.task or check.feature in the check turn",
        CHECK,
        run=lambda a: epicycle.turn.check_checkout(a.feature),
        writes=False,
    )
    command.argument(
        "--feature", action="store_true", help="run check.feature in place of check.task"
    )
    add_command(
        top,
        "lock",
        "Run a command in the machine's check turn",
        lock.DESCRIPTION,
        run=served_ahead,
        usage=lock.SYNOPSIS,
        add_help=False,
    ).argument("-h", action="help", help="print this usage and run no command")
    command = add_command(top, "hook", "Run a git hook", HOOK, run=served_ahead)
    command.argument("name", metavar="<name>", help="the hook's name")
    command.argument(
        "arguments",
        nargs="*",
        metavar="<git's arguments>",
        help="the arguments git passes the hook",
    )
    add_command(top, "guard", "Judge an agent's command", GUARD, run=served_ahead)
    return root


def commands(root: Parser) -> list[tuple[tuple[str, ...], str, Parser]]:
    """Each command of the parser, its words, its summary and its parser."""
    found: list[tuple[tuple[str, ...], str, Parser]] = []
    for name, child in (root.children or {}).items():
        if child.children is None:
            found.append(((name,), child.summary, child))
        else:
            found += [
                ((name, *words), summary, found_parser)
                for words, summary, found_parser in commands(child)
            ]
    return found


def rows(root: Parser) -> str:
    """One row per command: `epc <command>  <summary>`."""
    listed = [(" ".join(("epc", *words)), summary) for words, summary, _ in commands(root)]
    width = max(len(command) for command, _ in listed)
    return "\n".join(f"{command:<{width}}  {summary}" for command, summary in listed)


def main(argv: list[str]) -> int:
    """Runs the command argv names, or without one lists the commands."""
    root = parser()
    if argv and " " in argv[0]:
        root.refuse(f"{argv[0]!r} is one argument; run `epc {argv[0]}` without quotes")
    if not argv:
        print(rows(root))
        return 0
    args = root.parse_args(argv)
    label = " ".join(filter(None, (args.command, getattr(args, "action", None))))
    style.NEXT.clear()
    status = refused_writes(label, dispatch(args, label))
    if status == 0 and style.NEXT:
        style.say(f"next: {style.NEXT[0]}")
    return status


def opens_issue(branch: str, title: str | None) -> bool:
    """Whether epc feature start opens the issue of branch, which can name an issue instead."""
    from .worktree import item_of

    return title is not None and item_of(branch) is None


def read_once(word: str | tuple[str, str]) -> str | tuple[str, str]:
    """word, what a file option took, with its name a privacy.Given."""
    from . import privacy

    # A reviewer output comes with the size its option names.
    if isinstance(word, tuple):
        return word[0], privacy.Given(word[1])
    return privacy.Given(word)


def private_refusal(args: argparse.Namespace) -> str | None:
    """Why the text the command is given may not reach the host: the private terms it holds."""
    if not args.given:
        return None
    from . import privacy

    terms = privacy.listed(privacy.holding(Path.cwd()))
    out = []
    for dest, (name, kind) in args.given.items() if terms else ():
        value = getattr(args, dest)
        text = kind in ("text", "titles", "branch")
        if not text and value is not None:
            value = [*map(read_once, value)] if isinstance(value, list) else read_once(value)
            setattr(args, dest, value)
        for word in value if isinstance(value, list) else filter(None, [value]):
            # A reviewer output comes with the size its option names.
            option, word = (f"--{word[0]}", word[1]) if isinstance(word, tuple) else (name, word)
            if kind == "branch" and not opens_issue(word, args.title):
                continue
            if text:
                scanned = word
            else:
                assert isinstance(word, privacy.Given)
                # A read that failed gave no text, and fails the command where it reads.
                scanned = privacy.decoded(word.held if isinstance(word.held, bytes) else b"")
            found = privacy.found(terms, scanned)
            if kind == "held" or kind == "titles" and word is value[0]:
                terms = [term for term in terms if term not in found]
            elif found:
                place = option if text else f"{option} {word}"
                out.append(f"{place} has {privacy.named(found)}")
    return ", ".join(out) or None


def dispatch(args: argparse.Namespace, label: str) -> int:
    from . import turn
    from .git import Failure

    try:
        if args.writes if isinstance(args.writes, bool) else getattr(args, args.writes):
            config.require_git()
            turn.load_kit()
        refusal = private_refusal(args)
        if refusal:
            style.error(f"epc {label}", refusal)
            return 1
        return args.run(args)
    except (
        config.ConfigError,
        Failure,
        launcher.Failure,
        layout.LayoutError,
        lock.Refusal,
    ) as error:
        style.error(f"epc {label}", str(error))
        return 1
    except OSError as error:
        style.error(f"epc {label}", layout.os_reason(error))
        return 1
    except host_failures() as error:
        style.error(f"epc {label}", str(error))
        return 1


def host_failures() -> tuple[type[Exception], ...]:
    """The classes of a failed host read, of the modules that the command loaded."""
    return tuple(
        getattr(sys.modules[module], name)
        for module, name in (("epicycle.provider", "HostError"), ("epicycle.watch", "Failure"))
        if module in sys.modules
    )


def refused_writes(label: str, status: int) -> int:
    """status, or 1 where a command exited 0 past a refused host write, printing the refusal,
    or past an edit that overwrote another writer's or went unchecked."""
    provider = sys.modules.get("epicycle.provider")
    unsettled = provider is not None and bool(provider.UNSETTLED)
    if unsettled:
        provider.UNSETTLED.clear()
    agent = sys.modules.get("epicycle.agent")
    if status == 0 and agent is not None and agent.REFUSED:
        style.error(f"epc {label}", str(agent.REFUSED[0]))
        return 1
    return status or int(unsettled)
