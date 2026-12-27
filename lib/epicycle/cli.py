"""epc's commands: each one's help, arguments and function, and the run of one."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from collections.abc import Iterable
from pathlib import Path
from textwrap import fill
from typing import Any
from typing import NoReturn
from typing import Optional

from . import config
from . import environment
from . import launcher
from . import layout
from . import style

import epicycle

TYPE_CHECKING = False
if TYPE_CHECKING:
    import epicycle.agent
    import epicycle.autopilot
    import epicycle.combine
    import epicycle.convert
    import epicycle.doctor
    import epicycle.epic
    import epicycle.feature
    import epicycle.harness
    import epicycle.install
    import epicycle.items
    import epicycle.listing
    import epicycle.plan
    import epicycle.provider
    import epicycle.review
    import epicycle.send
    import epicycle.setup
    import epicycle.steps
    import epicycle.sync
    import epicycle.tasks
    import epicycle.turn
    import epicycle.watch
    import epicycle.workspace
    import epicycle.worktree

SETUP = """Print what holds in this folder and the next step, with who takes it.
Setup changes nothing: run it again after each step.
In a workspace it reads GitHub and runs `epc doctor`'s checks."""
INIT = """Build an empty workspace pinned at the release of this `epc`."""
CLONE = """Clone each repo to `main/<name>` in --dir.
A rerun keeps them.
Add only repos you trust: their setup, hooks and agent instructions run on this machine."""
CONVERT = """Convert the checkout holding a path in place, or gather several into --dir."""
REPO_ADD = """Clone each repo to `main/<name>` and list it in the workspace.
Add only repos you trust: their setup, hooks and agent instructions run on this machine.
--fork makes the user's fork where none exists,
gives a listed upstream or fork both remotes,
waits up to five minutes for GitHub to serve each fork, then turns its issues on,
all with the user's token.
A new fork starts with its Actions off: epc prints where to turn them on.
Where the agents' app's installation leaves a fork out, epc prints the app's install page.
Refuses --fork in an agent session."""
REPO_COMBINE = """Bring the branches and tags of another clone into a repo, as its remote `clone-<folder>`,
and name what stays only in the clone, each with what to do.
Nothing in the clone is written.
`--remote origin` makes the repo's origin until now its upstream.
Do it before a feature opens: from then on `epc` reads the fork's issues and PRs.
Turn on the fork's Issues on GitHub.
`--remote upstream` lists the clone of the repo your fork came from.
Once nothing is left there, a run names the folders to delete."""
SYNC = """Clone missing repos, sync each fork's default branch with its upstream's on the host,
fast-forward each primary checkout, fetch each pinned release that is missing,
write the kit's git hooks and the harness,
remove merged feature folders.
It deletes `<ws>/.notes/<repo>-<n>/` once issue or PR `<n>` is closed or merged.
A fork's refused sync prints one note.
A branch whose base merged moves to the base of the merged PR,
in its branch's config and, for a feature, in its issue's Base line.
An owned feature's PR with a stale recorded base gets its base set again.
Sync writes nothing else on the host: it names each task line, PR, PR base, issue,
assignment or epic list that differs, with its fix.
A feature another orchestrator owns gets one line, its owner, in place of its fixes.
An epic no orchestrator leads gets one line, its take,
and so does another's epic whose Needs attention lacks a feature quiet for two days.
It names each task in progress in the workspace.
A primary checkout's marked block that differs from the pinned kit's fails, naming the fix."""
INSTALL = """In a checkout: pin the version, fill the marked blocks,
add the core block to `AGENTS.md` and `@AGENTS.md` to `CLAUDE.md`, creating each.
A task worktree of a repo new to the kit gains `epicycle.json`.
Elsewhere: pin the workspace, write its harness.
A repo's files: the kit's `DEVELOPMENT.md`, The consumer interface."""
UPDATE = """Move the pin to the version and print the release notes since;
make their edits in the same change.
Without a version, the pin moves to the newest release that is not yanked, never to an older one;
on the newest release, `epc update` fills the blocks as `epc install` does.
Refuses in a primary checkout."""
DOCTOR = """Name each missing or stale piece of the workspace, the primary checkouts, the agents' app,
the host settings of adopted repos and forks, an origin that is no fork of its upstream,
and a check lock that refuses.
Without --fix, doctor writes nothing in the workspace or on the host.
--fix runs `git worktree repair`, writes the harness and deletes unused version folders,
asks which team approves where an organization's repos ask none, making a new one once agreed,
asks each change of an organization and its required team's members, one question each,
applies the repos' settings and roles after one question, then reports.
Where a repo's default branch holds epicycle.json, only branches without it still use the check
and checkout of its workspace entry: doctor names them, and --fix removes them.
--yes applies the repos' changes unasked and changes no organization.
In an agent session, and without a terminal or --yes, it changes nothing on the host.
The user runs --fix; an agent runs `epc sync` for the local fixes it shares with --fix.
Only --fix removes an entry's commands."""
FEATURE_START = """Add the feature worktree `<branch>/<repo>`, other repos joining as peers.
A local branch that start or take began in this workspace resumes.
Start refuses any other local branch, and a branch that origin alone holds, naming the ways on.
A new branch is named `<type>/<slug>` with a commit type and starts at --base.
A branch without a feature issue takes --title, which opens one titled "`<branch>`: <title>"
with the task `#<n>.1`, in each repo named.
A rerun completes the issue; start refuses a branch whose issue has another title.
In a repo listing upstream, a new branch based on origin's default branch starts at upstream's.
With the agents' app, the feature issue's Owner line names the orchestrator that owns the feature,
the sessions of one workspace, as `<login>/<id>`.
Before it adds a worktree, start writes the line where the issue has none
and refuses another orchestrator's feature.
For a feature the workspace owns, start creates and fast-forwards the branch as take does.
Where the line goes unread or unwritten, it refuses and names the rerun."""
FEATURE_TAKE = """Take over the feature <branch> that origin holds, in the worktree `<branch>/<repo>`,
other repos joining as peers.
Take creates the branch from origin's and fast-forwards a local branch that origin's is ahead of.
It takes a local branch whose commits origin's holds, and refuses one diverged from origin's.
It refuses a branch no origin holds, unless an orchestrator owns it.
A branch without a feature issue takes --title, as in epc feature start.
With the agents' app, take writes this workspace's orchestrator into the feature issue's Owner line,
another orchestrator's line included.
Where the line goes unread or unwritten, it refuses and names the rerun."""
FEATURE_MERGE = """Finish a merge of <base> in a task folder.
A clean merge runs no check.feature; --continue runs it.
On a conflict, commit the resolution and rerun with --continue, or drop the merge with --abort.
Where a check.feature is named, the merge holds the check turn from its build to its push.
The merge takes origin's branch, commits and pushes as finish does, then removes the task folder.
A failure keeps the folder; a move of origin's branch names the redo.
In a repo listing upstream, upstream's default branch takes the place of origin's as the base.
The merge records the base's commit, so --continue works after the base's branch goes.
A held base whose PR merged gives way to that PR's base.
So does a base that holds the commits of its own squash-merged PR, to the default branch.
A branch holding the commits of its own squash-merged PR refuses, as <branch> or as <base>:
new work takes a new branch, and reverted work the Revert button of the PR that reverted it.
A rerun pushes a finished merge that origin lacks.
--clean-only merges only a base whose merges are all clean, and otherwise names the conflicting paths.
A feature whose PR is ready refuses, with --continue too: run epc pr draft first."""
FEATURE_CHECK = """Run check.pr, by default check.feature, in each feature worktree of <branch> that is clean and on it,
recording its head.
Where the repo's own epicycle.json names that check, a head holding the files of a pass,
from this command, a finish or epc feature merge --continue, runs nothing and is recorded."""
FEATURE_READY = """In a repo listing upstream, ask the user to send the feature upstream.
It has no PR there: its issue gets the item `Send`, with a link to the change and the command to run,
is assigned to the user and turns In review.
The first fenced block under `## Upstream` of the issue is the message of the commit to send.
Ready fetches origin and upstream first.
It refuses for each gate of epc pr ready that needs no PR, a base besides upstream's default branch,
an open PR of the branch, an upstream PR with the feature's files,
commits of another feature that upstream's default branch lacks,
no message and, in a repo holding epicycle.json, one that fails the commit-message check
or lacks the `!` of a breaking commit.
Where the issue holds the item for an earlier commit, the new one takes its place.
Where upstream goes unread, ready adds no item and judges the one there by the copy last fetched.
Where the issue holds the item and a gate fails, ready takes the item and the assignment away,
turns the issue In progress, names each gate and exits 0."""
FEATURE_SEND = """For the user, in a terminal outside an agent's session:
send the feature that the issue's item `Send` names.
Send makes one commit of the feature's files on upstream's default branch,
with the message under `## Upstream` of the issue, you as its author and your sign-off.
It signs the commit where commit.gpgSign is true, shows it, and on your yes
pushes it to `send/<branch>` of origin.
Then it opens upstream's form for a new PR; a second fenced block under `## Upstream`
fills the description.
With that PR open, send prints its page instead.
Where `send/<branch>` has the files already, send shows its commit and pushes nothing.
Send refuses without the item, a branch that moved past the item's commit,
and a term of `.epicycle/private-terms`.
It writes nothing on the issue."""
WORKTREE_REMOVE = """Remove each feature folder, or the task folder, with its peers and branch.
A <task> here holds `#`: `<n>.<k>` alone names a branch, and so does an existing branch's name.
A task not yet finished has its line set back to Planned.
Remove refuses uncommitted work, and unmerged commits unless the PR closed unmerged."""
TASK_ADD = """Add a Planned task after the --after task, else last.
A `- **Waits for**:` line of the section names each task it waits for as `#<n>.<k>`,
or `<owner>/<repo>#<n>.<k>` for a task of another repo."""
TASK_EDIT = """Rewrite the task's title and section.
A `- **Waits for**:` line of the section names each task it waits for as `#<n>.<k>`,
or `<owner>/<repo>#<n>.<k>` for a task of another repo."""
TASK_BLOCK = """Set the task's `Blocked by` line to the issue or PR."""
TASK_UNBLOCK = """Clear the task's `Blocked by` line."""
TASK_START = """Add `.tasks/<branch>/<repo>-<n>.<k>/<repo>` on `task/<branch>/<repo>-<n>.<k>`
from the head of the branch its issue's title names, its line In progress.
A Planned task waits until each task its section's `- **Waits for**:` names is finished
and its feature branch holds each one's work, where a branch of its stack holds it.
With the agents' app, start refuses a feature whose Owner line names another orchestrator,
one whose issue holds no Owner line
and a task In progress whose task branch the workspace lacks."""
TASK_FINISH = """Fast-forward the branch to origin's and commit the task
as one checked commit with `Task: #<n>.<k>`.
Where the task's checkout names a check.feature, finish holds the check turn from its build to its push.
Finish pushes the commit to origin's branch before the local branch moves,
then writes the commit into the task's line, opens the feature's draft PR and removes the task folder.
In a repo listing upstream it opens no PR: at the feature's end, run epc feature ready.
For a finished task it commits nothing and redoes the steps left undone.
A feature whose PR is ready refuses before the commit: run epc pr draft first.
Origin's branch moving during the build takes one rebuild.
A branch diverged from origin's, an issue's Owner line naming another orchestrator
or a refused push keeps every branch and the task folder.
With the agents' app, the commit's author is its bot
and a push to github.com carries its token over HTTPS.
In an agent session (EPICYCLE_AGENT) without the app,
finish commits locally, leaves the push and host steps for a rerun, and exits 1."""
TASK_CANCEL = """Drop the task folder and branch with their work, strike the task's line,
`Cancelled: <reason>`, and drop its section."""
TASK_VIEW = """Print the task's line, waits, section, base, worktree, branch,
range since its last review round, rulings and Decisions of its feature and epic.
For a finished task, print its commit."""
WORKTREE_LIST = """Print each feature folder's branch, last finished task,
commits ahead of its base and open PR by a core author, in the repo or its upstream;
then the checkouts in trouble.
With the agents' app, the name this workspace takes in an Owner line comes first,
and each open issue another orchestrator owns last, with its owner and the date of its last change."""
NEXT = """Print the steps the workspace's state calls for, one line each:
`<issue, PR, branch or repo>: <what holds>; run `<command>``, in the order of epc sync,
a failed check of a default branch, which names no command and whose repair comes first,
epc epic refresh, epc plan move where an epic you lead orders a feature ahead of one it waits for,
epc pr draft, or epc feature ready where a feature to send no longer passes or is sent,
the waiting PR's epc pr ready, view or draft,
epc feature merge --continue, epc feature merge, epc feature merge --clean-only.
After them, without a command, it names the next task of an epic that can start:
`<repo>#<n>.<k>: can start`.
Then, under `Under way:`, a line for each feature this workspace has under way:
its tasks in progress and blocked, the counts of the planned and the finished,
the last round of each review with the defects it left and the commits since,
and its PR or that it goes upstream.
Last, it says where no autopilot runs in the workspace.
It writes nothing.
A host or an origin left unread refuses.
An upstream left unread gets the first line, and the steps go by the copy last fetched."""
WATCH = """Wait for the user's or CI's changes to the workspace's PRs and issues.
Print a line per change, each author labelled with its trust level,
the checks that finish on a ready PR, and those that fail on a draft of this workspace;
name a PR conflicting with its base, where its head holds no check,
with the epc feature merge to run;
report the opening, comments, reviews, checks and end of a PR that sends a feature upstream;
then print `since <time>` for the next watch's --since.
A change shows 15 seconds after its date, so one the host lists late is still reported.
With the agents' app:
This workspace's issues and PRs show what others change.
What one of its features builds on shows every change.
Another orchestrator's shows only a PR's merge or close.
`owner <name>` says an Owner line stopped naming this workspace,
`title edited` and `description edited` that a person of the core level
edited the text of a PR or of a core author's issue.
It writes nothing: no epc sync, no checkout."""
AUTOPILOT = """Run the steps of epc next that need no judgement, and exit once the orchestrator has something to do.
Polls as epc watch does and plans again after each step and each change on the host or a branch.
Print `ran <command>: <reason>` for each step it ran,
the steps it leaves as epc next prints them,
`failed <command>: <error>` for a failure left to you, any other on stderr,
the lines of a step that open with an issue, a PR or a branch, and the watch's lines.
It plans again too once a pending check of a default branch finishes
and once a feature of an epic you lead falls quiet.
A line left to you that is due at the start is printed and does not end the run:
run epc next first and act on its lines.
One that comes up later ends the run with exit 0, as any line of the watch does.
Each run reads on from where the last one stopped,
a workspace's first run from the host's first answer.
Not shown again: lines a session ended without reading, and what changed in a repo a run skipped.
It prints a `can start` line only while no task is in progress.
One runs in a workspace; run it from the workspace's root or below."""
VIEW = """Print {noun} with its comments{reviews}, each author labelled with its trust level:
core (the user, writers and bots of their apps;
in a repo the workspace does not list, the user and the agents' app alone),
team (the repo's other members and collaborators) or community (everyone else).
Team and community text is fenced.{more}"""
NEEDS = """Raise an item on an issue for the user, or check one off.
Takes --ask <name> with <text>, with --assign or without; --assign alone;
or --done <name>, with an <answer> as <text>.
--ask lists `- [ ] **<name>.** <text>` under Needs attention, each further line a sub-bullet,
and leaves the assignment; it refuses while the issue's PR is ready: run epc pr draft first.
--assign assigns the user where Needs attention holds an unchecked item.
--done checks the item and unassigns the user at the last one.
An <answer> first writes the Decision <name>."""
DECIDE = """Write `- **<name>.** <file's text>` under Decisions in place of <name>'s, else last."""
READY = """Mark the PR ready to merge while its checks run,
its issue In review, and request the user's review where another opened it.
Ready fetches origin first.
A draft holding another open PR's commits, or whose base is its branch, stays a draft:
its issue's Needs attention gets `Ready once #<n> merges`,
and epc autopilot marks the PR after the merge.
Ready refuses
for a draft in a repo holding epicycle.json, a title that with ` (#<n>)` is no commit header,
there, a title without `!` where a commit of the feature or the description is breaking,
there, a breaking change without `BREAKING CHANGE:` text in the description,
there, a title or description whose closing words stand ahead of an issue outside a Closes line,
a head or base branch holding the commits of its own squash-merged PR,
a base besides the default without an open PR,
a failed check,
a PR without its one open issue,
a task of that issue neither finished nor cancelled,
a recorded base that is stale, which epc sync sets again,
a conflict with its base,
for a draft, a conflict in text with a ready PR,
a head lacking the squash commit of a PR whose commits it holds,
a task worktree of its feature in the workspace, a merge under way included,
an unchecked item on its issue,
a head holding files that check.pr passed on in no finish, resolved merge or epc feature check,
a head commit with a marked block that differs from the pinned kit's,
no feature review, for which a feature of one task takes its task's review:
by two reviewers for a breaking commit and, in a draft, for a breaking title;
for a draft, this checkout holds the commit read,
a last round with a defect not ruled refuted, documented, answered or confirmed,
and a commit, other than a clean base merge, that no recorded round read
and no ruling of its round names.
The user's approval before the merge is the host's review request."""
DRAFT = """Return the open PR to draft for agents to work on:
the user's review request is removed where the host allows it,
and the feature issue's status turns In progress and loses its `Ready once` lines.
A host refusing drafts gets the draft prefix on the title.
A merged or closed PR, and a PR whose feature another orchestrator owns, refuse."""
REPLY = """Post a reply in the thread of review comment <comment-id> as the agents' app
and print the reply's URL.
Takes the reply's <text> or --file <file>.
The ids are those `epc pr view` prints; an id naming no review comment of the PR refuses.
A reply to a reply goes to the thread's first comment."""
EDIT = """Replace one passage of {text}: the text of --old with that of --new.
Read it with `{read}` and copy --old from it.
It must hold --old once.
Where --new contains --old, a text already holding --new refuses, a rerun included.
An empty --old gives --new to an empty body.
An empty --new drops the passage.
Each file's final newline is left out.
Files differing only in trailing whitespace refuse."""
EDIT_PULL = """
--title replaces the whole title in place of a passage; <old> is the title as it is.
Edit takes a draft with its one open issue: a ready PR takes `epc pr draft` first.
A `Draft: ` that opens the title of a draft stays."""
REVIEW_RECORD = """Record a round in one comment.
A feature's or an epic's goes on its issue.
A task's goes in its own comment on its feature issue; its task line reads `Review <n>`.
Takes reviewer outputs (--xl, --lg, --md), each repeatable,
and --commit <sha>, the commit the reviewers read, one for each repo an epic spans.
--round <n> --file <rulings> rules on a round by lines `<n>. <ruling>[: <reason>]`,
numbered as the round's findings.
A ruling is fixed, refuted, documented, answered or confirmed.
Documented takes a reason; confirmed takes the test or command that confirms the fix.
A round refuses while a defect of the last one has no ruling.
A reviewer output is a numbered list of findings,
each opening `<n>. defect <place> <text>` or `<n>. suggestion <place> <text>`,
and ends `Defects: n, suggestions: m`; refuted, documented, answered and confirmed pass a defect.
A round on the head of the last round, with one defect ruled fixed and each other passing,
confirms the fixes.
With the agents' app, a feature another orchestrator owns refuses, and an epic it leads."""
REVIEW_VIEW = """Print the rules of the review due, those of a fix review where the range holds only fixes;
then the range since the last round, rulings and Decisions, of a task what epc task view prints.
With --plan, print the rules of a plan review, then each issue's title and body,
an epic's open sub-issues in order and their epic's Decisions;
with --code, the rules of a code review alone, without the host."""
PLAN_ADD = """Post each file (title line, blank line, body) in order
as a feature issue of the repo its task sections name, ## <owner>/<repo>#N.<k> <title>,
else of the repo a bare issue number would name,
in that repo's milestone of the epic, typed Feature where offered,
as the epic's last sub-issue or ahead of --before.
A body holds its Base line, its Decisions and a section ## #N.<k> <title> for each task;
the issue gains the Epic line, Needs attention and a Planned task line for each section,
and collapses its Decisions and each task section.
Takes an <epic> or --backlog, and files.
The issue's number fills its task ids #N.<k> and the Base of a later file naming its branch
in that repo.
In a later file, `<branch>` task <k> becomes that task's id.
Before any post, refuse each file that can't be posted, naming the file and the fix;
a branch is `<type>/<slug>`.
Where another orchestrator leads the epic, or none does, add names the lead
and leaves the epic's lists as they are.
--backlog posts with no milestone, Epic line or sub-issue, status Backlog.
Rerun to finish a failed post."""
PLAN_MOVE = """Place a feature as add does, status Todo (Backlog in a Backlog epic),
its Base the repo's base branch outside its own epic, then refresh each epic it leaves or joins
that this workspace leads, and name the lead of any other.
Within its own epic a status of In progress or In review stays.
Takes --epic, with --before, or --backlog.
A move to the backlog or another epic
refuses while a feature outside that epic has a Base naming this one, naming that feature's move,
its Base then the default branch.
A move keeps each feature after the feature its Base names.
The move refuses a local worktree or an open PR where the Base or the epic changes.
With the agents' app it refuses another orchestrator's feature,
and a move to the backlog drops the Owner line."""
PLAN_CANCEL = """Make --backlog's edits, comment the reason,
drop the feature's local worktrees and branch and close it as not planned.
Where another open issue names the branch, it closes this issue alone,
and refuses while a task folder of this issue stands.
It refuses while a feature outside its epic has a Base naming it, naming that feature's move,
its Base then the default branch.
It refuses an open PR and, with the agents' app, another orchestrator's feature."""
EPIC_REFRESH = """Rewrite the epic's lists
(Open PRs, Needs attention and its milestones' other open issues)
and its status.
Needs attention names a quiet feature with its owner and the date of its last change:
another orchestrator owns it, wrote nothing for a day and has nothing to wait for.
Status: In progress at a first task, Backlog features Todo.
Done, closing it, once each feature is done or dropped, one of them merged,
its milestones hold no other open issue and its Needs attention no unchecked item;
the line on the close names the epic review where none is recorded.
A close or reopen the host refuses exits 1.
It refuses an issue no milestone names as its epic.
With the agents' app, the epic's Owner line names its lead, the one orchestrator that refreshes it;
--take, at the user's word, writes this workspace's name into the line first.
The lead is an orchestrator that keeps running, on a person's machine where one exists,
and its workspace lists each repo of the epic.
The lead closes the epic's milestones after the epic and its review."""
AGENT_SETUP = """Create the agents' app on the user's GitHub account through GitHub's manifest flow in the browser:
<user>-epicycle, or <user>-epicycle-<name> for another workspace.
The key goes to $XDG_CONFIG_HOME/epicycle/<slug>.pem, mode 600, in a folder of mode 700.
Where no agent.json exists, setup writes it, naming the app;
else setup prints its ID and key path for a workspace's agent field.
Setup opens the app's install page last: install the app on the workspace's repos.
Refused in an agent session."""
AGENT_ENV = """Print an agent session's exports, which the workspace's Claude settings load at its start:
EPICYCLE_AGENT and, in a workspace, PATH led by the gh shim's folder.
The shim runs gh with the app's token for the command's repo.
A session of a known harness (Claude Code, Codex) with a model table
also gets EPICYCLE_MODELS='<size>=<model> …' in scale order:
the harness's built-in table with the workspace's models overrides.
An entry is a name the harness takes at launch, an alias for Claude Code.
Codex loads the table once its harness runs `epc agent env`.
A models field that breaks its schema warns on stderr and leaves the built-in table."""
AGENT_COMPACTED = """Print the reminder for a compacted session,
which the workspace's Claude settings run after each compaction."""
AGENT_COMPACTING = """Print what a compaction's summary leaves out and keeps,
which the workspace's Claude settings run before each compaction."""
CHECK = """Run check.feature, or with --pr check.pr, of the checkout holding the current directory,
from its root, in the machine's check turn: of its own epicycle.json,
else of the workspace's entry for its repo.
The check reads EPICYCLE_CHECK_KIND, feature or pr, and EPICYCLE_CHECK_BASE,
the commit to measure its change from.
A failing check or a refusal by the lock exits 1; a checkout with no check warns,
and one lacking the check asked for names it and exits 0.
Check refuses outside a git checkout, and in one outside a workspace with no epicycle.json."""
HOOK = """Run the kit's git hook; the entries in each clone's git config call it."""
GUARD = """Judge an agent's command from its pre-command hook, read from the PreToolUse payload
on stdin or given with --cwd: exit 0 allows it, 2 blocks it with the reason on stderr.
With --cwd, pass `-- <command>`, the command one quoted argument; split words block.
A git command is judged by its target:
a literal cd, pushd or git -C ahead of it, else the session's directory.
It passes unless its target is a checkout of a workspace's repo;
a target the guard cannot resolve passes.
The gh rules hold where the session's directory or the target is in a workspace;
`gh pr checkout` is judged as a git command.
A workspace whose epicycle.json or pin fails passes every command with a warning;
a guard that fails to run blocks."""


def field_label(field: config.Field) -> str:
    if field.name.startswith("<") or field.need == config.REQUIRED:
        return field.name
    if field.need == config.PINNED:
        return f"{field.name} (pinned)"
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
        """An <issue>, a <pr> or an <epic> is <n>, <owner>/<repo>#<n> or its URL, on GitHub.
A <task> is `<repo>#<n>.<k>`: task `<k>` of the repo's feature issue `<n>`.
It also reads `<owner>/<repo>#<n>.<k>`, `#<n>.<k>` and `<n>.<k>`;
without a repo it is of the current checkout's repo, else of the workspace's only one.
Quote a `'#<n>.<k>'`: a shell drops a word that opens with `#`.
Issues, PRs, comments and commit messages hold `#<n>.<k>`, from another repo
`<owner>/<repo>#<n>.<k>`; `<repo>#<n>.<k>`, with the repo's folder, is for `epc` commands.
A <version> is a release, vMAJOR.MINOR.PATCH; 1.2.3 means v1.2.3.
In a workspace, epc runs its pinned release from `.epicycle/<version>/`.
Commands that change a workspace need git @git@+.""",
        field_table(
            "A checkout's `epicycle.json`, at its root ([optional]; other fields are refused):\n"
            "(pinned) fields are required once `epc install` has run.",
            config.CHECKOUT_FIELDS,
        ),
        field_table("The workspace's `epicycle.json`, in its folder:", config.WORKSPACE_FIELDS),
        environment_table(),
    )
).replace("@git@", ".".join(map(str, config.GIT_FLOOR)))

USAGE = "Usage: epc [--kit <version>] <command> [<arguments>]\n       epc --version"
USAGE_NOTE = (
    "  Bare epc lists the commands; epc <command> -h, its usage and description;"
    " --kit runs that release;\n"
    "  --version prints the installed version and the workspace's pin."
)


class Formatter(argparse.RawDescriptionHelpFormatter):
    """Prints a description with its line breaks as written."""


class Parser(argparse.ArgumentParser):
    children: Optional[dict[str, Parser]] = None
    summary: str = ""

    def error(self, message: str) -> NoReturn:
        style.error(self.prog, f"{message}; {self.prog} -h prints its usage")
        self.exit(2)

    def parse_known_args(
        self, args: Optional[Iterable[str]] = None, namespace: object = None
    ) -> tuple[Any, list[str]]:
        """Intermixed: an option may come between a command's positionals.
        A `--` keeps argparse's own parse, which ends the options there."""
        args = None if args is None else list(args)
        words = sys.argv[1:] if args is None else args
        if self._subparsers is not None or getattr(self, "_intermixed", False) or "--" in words:
            return super().parse_known_args(args, namespace)
        self._intermixed = True
        try:
            return self.parse_known_intermixed_args(args, namespace)
        finally:
            self._intermixed = False


class Root(Parser):
    def format_help(self) -> str:
        return "\n".join([USAGE, USAGE_NOTE, "", rows(self), "", CLOSING, ""])


def nonblank(text: str, what: str) -> str:
    if not text.strip():
        raise ValueError(f"{what} has no text")
    return text


class Exclusive:
    """A mutually exclusive group of a command."""

    def __init__(self, group: argparse._MutuallyExclusiveGroup) -> None:
        self._group = group

    def argument(self, *names: str, help: str, **options: Any) -> None:
        self._group.add_argument(*names, help=nonblank(help, f"the help of {names[0]}"), **options)


class Command:
    """A command's parser, offering `argument` in place of argparse's `add_argument`."""

    def __init__(self, parser: Parser) -> None:
        self._parser = parser
        # The destinations of the arguments holding host text -> (name in a message, kind):
        # text, file or held as below, titles for the title as it is and the one in its place.
        self.given: dict[str, tuple[str, str]] = {}

    def argument(self, *names: str, help: str, given: str = "", **options: Any) -> None:
        nonblank(help, f"the help of {names[0]}")
        action = self._parser.add_argument(*names, help=help, **options)
        if given:
            name = names[0] if action.option_strings else options["metavar"]
            self.given[action.dest] = (name, given)

    def text(self, *names: str, **options: Any) -> None:
        """An argument holding text for the host."""
        self.argument(*names, given="text", **options)

    def file(self, *names: str, **options: Any) -> None:
        """An argument naming a file of text for the host."""
        self.argument(*names, given="file", **options)

    def held(self, *names: str, **options: Any) -> None:
        """An argument naming a file of text the host holds; comes ahead of the `file`
        that takes its place."""
        self.argument(*names, given="held", **options)

    def subcommands(self, **options: Any) -> argparse._SubParsersAction[Parser]:
        """Adds the command's own commands; the parser's `children` lists them."""
        inside = self._parser.add_subparsers(**options)
        self._parser.children = inside.choices
        return inside

    def exclusive(self, *, required: bool = False) -> Exclusive:
        return Exclusive(self._parser.add_mutually_exclusive_group(required=required))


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
        raise argparse.ArgumentTypeError(f"{text!r} is no ISO 8601 time") from None


def repo_option(command: Command, help: str) -> None:
    command.argument("-R", "--repo", metavar="<owner>/<repo>", help=help)


def passage_options(command: Command, required: bool) -> None:
    command.held(
        "--old", required=required, metavar="<file>", help="a file with the passage as it is"
    )
    command.file(
        "--new", required=required, metavar="<file>", help="a file with the text in its place"
    )


def run_doctor(args: argparse.Namespace) -> int:
    if args.yes and not args.fix:
        command_parser(parser(), "doctor").error("--yes needs --fix")
    doctor = epicycle.doctor
    if args.fix:
        return doctor.fix(Path.cwd(), args.yes)
    alone = environment.INSTALLER.read() == "1"  # a handed-off doctor
    return doctor.report(*doctor.doctor(Path.cwd(), checkout_alone=alone))


def served_ahead(args: argparse.Namespace) -> int:
    """For guard, hook and lock, which bin/epc runs before it reads the parser."""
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
        run=lambda a: launcher.handing_over(epicycle.setup.main),
    )
    add_command(
        top,
        "init",
        "Initialize an empty workspace",
        INIT,
        run=lambda a: epicycle.workspace.init(a.dir),
    ).argument("dir", nargs="?", metavar="<dir>", help="the workspace's folder; default: here")
    command = add_command(
        top,
        "clone",
        "Clone git repos into a new workspace",
        CLONE,
        run=lambda a: launcher.handing_over(
            lambda: epicycle.workspace.clone(a.urls, a.dir, fork=a.fork)
        ),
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
        run=lambda a: launcher.handing_over(
            lambda: epicycle.convert.convert(a.paths, a.dir, a.dry_run, a.worktrees)
        ),
    )
    command.argument(
        "paths",
        nargs="*",
        metavar="[<name>=]<path>",
        help="a path in a checkout, with its repo's name; default: here",
    )
    command.argument("--dir", metavar="<dir>", help="the workspace's folder for several checkouts")
    command.argument(
        "--worktrees", action="store_true", help="move linked worktrees in as features"
    )
    command.argument(
        "--dry-run", action="store_true", help="print the plan, each refusal with its fix"
    )
    actions = add_group(top, "repo", "Add or combine the workspace's repos")
    command = add_command(
        actions,
        "add",
        "Add repos to the workspace",
        REPO_ADD,
        run=lambda a: epicycle.workspace.repo_add(a.urls, fork=a.fork),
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
    command = add_command(
        actions,
        "combine",
        "Combine another clone into a repo",
        REPO_COMBINE,
        run=lambda a: epicycle.combine.combine(a.path, a.repo, a.remote),
    )
    command.argument("path", metavar="<path>", help="a path in the clone")
    command.argument(
        "--repo",
        metavar="<name>",
        help="the repo to combine into; default: by the clone's origin URL, else the current "
        "directory's repo",
    )
    command.argument(
        "--remote", metavar="<name>", help="the remote name the clone's URL takes in the repo"
    )
    add_command(top, "sync", "Sync the workspace", SYNC, run=lambda a: epicycle.sync.sync())
    command = add_command(
        top,
        "install",
        "Install the epicycle workflow",
        INSTALL,
        run=lambda a: epicycle.install.install(Path.cwd(), a.version, update=False),
    )
    command.argument(
        "version",
        nargs="?",
        metavar="<version>",
        help="a release; default: the pin, else the workspace's",
    )
    command = add_command(
        top,
        "update",
        "Update the epicycle workflow",
        UPDATE,
        run=lambda a: epicycle.install.install(Path.cwd(), a.version, update=True),
    )
    command.argument(
        "version", nargs="?", metavar="<version>", help="a release; default: the newest"
    )
    command = add_command(
        top,
        "doctor",
        "Check the setup; --fix fixes it",
        DOCTOR,
        run=run_doctor,
        writes="fix",
        allow_abbrev=False,
    )
    command.argument(
        "--fix",
        action="store_true",
        help="run the local fixes and apply the host settings, then report",
    )
    command.argument("--yes", action="store_true", help="apply the repos' changes unasked")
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
            help="an open feature issue, its title naming the branch in its repo, or a branch",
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
            help="with --title: the epic the issue joins last; default: the backlog",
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
        "Run check.pr and record the head it passed on",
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
    command.argument("feature", metavar="<issue>|<branch>", help="the feature issue, or its branch")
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
    command.argument("item", metavar="<issue>|<pr>", help="the issue or PR the task waits on")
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
        help="the feature branch, for an issue that goes unread",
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
    pr = add_group(top, "pr", "Pull requests on the git host")
    issue = add_group(top, "issue", "Issues on the git host")
    for actions, noun, kind in ((pr, "a PR", "PR"), (issue, "an issue", "issue")):
        command = add_command(
            actions,
            "view",
            f"View {noun}",
            VIEW.format(
                noun=noun,
                reviews=" and reviews" if kind == "PR" else "",
                more="\nIt names the last editor of the title and of the description,"
                " the agents' app aside;\ntext that a login outside core edited last is fenced."
                + (
                    "\nA review comment's heading holds its id, for `epc pr reply`;"
                    " a reply follows its thread's first comment."
                    if kind == "PR"
                    else ""
                ),
            ),
            run=lambda a: epicycle.items.view(a.command, a.item, a.repo),
            writes=False,
        )
        command.argument("item", metavar=f"<{kind.lower()}>", help=f"the {kind}")
        repo_option(command, f"the {kind}'s repo")
    command = add_command(
        issue,
        "needs",
        "Raise an item for the user",
        NEEDS,
        run=lambda a: epicycle.items.needs(a.item, a.ask, a.done, a.text, a.repo, a.assign),
    )
    command.argument("item", metavar="<issue>", help="the issue")
    command.text(
        "text", nargs="?", metavar="<text>", help="the item's text, or the answer of --done"
    )
    command.text("--ask", metavar="<name>", help="the item to list under Needs attention")
    command.argument("--done", metavar="<name>", help="the item to check")
    command.argument("--assign", action="store_true", help="assign the user")
    repo_option(command, "the issue's repo")
    command = add_command(
        issue,
        "decide",
        "Record a Decision",
        DECIDE,
        run=lambda a: epicycle.items.decide(a.item, a.name, a.file, a.repo),
    )
    command.argument("item", metavar="<issue>", help="the issue")
    command.text("name", metavar="<name>", help="the Decision's name")
    command.file("--file", required=True, metavar="<file>", help="a file with the Decision's text")
    repo_option(command, "the issue's repo")
    command = add_command(
        issue,
        "edit",
        "Replace a passage of an issue's body",
        EDIT.format(text="an issue's body", read="gh issue view <issue> --json body --jq .body"),
        run=lambda a: epicycle.items.edit("issue", a.item, a.old, a.new, repo_option=a.repo),
    )
    command.argument("item", metavar="<issue>", help="the issue")
    passage_options(command, required=True)
    repo_option(command, "the issue's repo")
    command = add_command(
        pr,
        "edit",
        "Replace a PR's title or a passage of its description",
        EDIT.format(text="a PR's description", read="epc pr view <pr>") + EDIT_PULL,
        run=lambda a: epicycle.items.edit("pr", a.item, a.old, a.new, a.title, a.repo),
    )
    command.argument("item", metavar="<pr>", help="the PR")
    passage_options(command, required=False)
    command.argument(
        "--title",
        nargs=2,
        metavar=("<old>", "<new>"),
        given="titles",
        help="the title as it is, and the title in its place",
    )
    repo_option(command, "the PR's repo")
    command = add_command(
        pr,
        "ready",
        "Mark a PR ready to merge",
        READY,
        run=lambda a: epicycle.items.ready(a.item, a.repo),
    )
    command.argument("item", metavar="<pr>", help="the PR")
    repo_option(command, "the PR's repo")
    command = add_command(
        pr,
        "reply",
        "Reply to a review comment",
        REPLY,
        run=lambda a: epicycle.items.reply(a.item, a.comment, a.text, a.file, a.repo),
    )
    command.argument("item", metavar="<pr>", help="the PR")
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
    command.argument("item", metavar="<pr>", help="the PR")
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
    command.argument(
        "item", metavar="<issue>|<epic>|<task>", help="the feature issue, the epic, or a task"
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
        help="a task, a feature issue or an epic; with --plan, one or more issues",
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
    command.file("epic", nargs="?", metavar="<epic>", help="the epic the features join")
    command.file("files", nargs="*", metavar="<file>", help="a file with a feature issue")
    command.argument("--before", metavar="<issue>", help="the feature the new ones precede")
    command.argument("--backlog", action="store_true", help="post to the backlog")
    command = add_command(
        actions,
        "move",
        "Move a feature to an epic or the backlog",
        PLAN_MOVE,
        run=lambda a: epicycle.plan.move(a.item, a.epic, a.before, a.backlog, out=sys.stdout),
    )
    command.argument("item", metavar="<issue>", help="the feature issue")
    mode = command.exclusive(required=True)
    mode.argument("--epic", metavar="<epic>", help="the epic to move the feature to")
    mode.argument("--backlog", action="store_true", help="move the feature to the backlog")
    command.argument("--before", metavar="<issue>", help="the feature the moved one precedes")
    command = add_command(
        actions,
        "cancel",
        "Cancel a feature",
        PLAN_CANCEL,
        run=lambda a: epicycle.plan.cancel(a.item, a.reason, out=sys.stdout),
    )
    command.argument("item", metavar="<issue>", help="the feature issue")
    command.text("--reason", required=True, metavar="<text>", help="why the feature is cancelled")
    actions = add_group(top, "epic", "Epics")
    command = add_command(
        actions,
        "refresh",
        "Update epic status",
        EPIC_REFRESH,
        run=lambda a: epicycle.epic.main(a.item, a.repo, a.take, out=sys.stdout),
    )
    command.argument("item", metavar="<epic>", help="the epic issue")
    command.argument(
        "--take", action="store_true", help="make this workspace's orchestrator the epic's lead"
    )
    repo_option(command, "the epic's repo")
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
    command = add_command(
        top,
        "check",
        "Run check.feature or check.pr in the check turn",
        CHECK,
        run=lambda a: epicycle.turn.check_checkout(a.pr),
        writes=False,
    )
    command.argument("--pr", action="store_true", help="run check.pr in place of check.feature")
    add_command(
        top,
        "lock",
        "Run a command in the machine's check turn",
        launcher.LOCK_DESCRIPTION,
        run=served_ahead,
        usage=launcher.LOCK_SYNOPSIS,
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
    command = add_command(top, "guard", "Judge an agent's command", GUARD, run=served_ahead)
    command.argument("--cwd", metavar="<dir>", help="the directory the command runs in")
    command.argument("judged", nargs="*", metavar="<command>", help="the command to judge")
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


def command_parser(root: Parser, *words: str) -> Parser:
    return next(found for found_words, _, found in commands(root) if found_words == words)


def rows(root: Parser) -> str:
    """One row per command: `epc <command>  <summary>`."""
    listed = [(" ".join(("epc", *words)), summary) for words, summary, _ in commands(root)]
    width = max(len(command) for command, _ in listed)
    return "\n".join(f"{command:<{width}}  {summary}" for command, summary in listed)


def main(argv: list[str]) -> int:
    """Runs the command argv names, or without one lists the commands."""
    root = parser()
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


def private_refusal(args: argparse.Namespace) -> str | None:
    """Why the text the command is given may not reach the host: the private terms it holds."""
    if not args.given:
        return None
    from . import privacy

    terms = privacy.listed(privacy.holding(Path.cwd()))
    out = []
    for dest, (name, kind) in args.given.items() if terms else ():
        value = getattr(args, dest)
        for word in value if isinstance(value, list) else filter(None, [value]):
            # A reviewer output comes with the size its option names.
            option, word = (f"--{word[0]}", word[1]) if isinstance(word, tuple) else (name, word)
            text = kind in ("text", "titles")
            found = privacy.found(terms, word if text else privacy.file_text(word))
            if kind == "held" or kind == "titles" and word is value[0]:
                terms = [term for term in terms if term not in found]
            elif found:
                place = option if text else f"{option} {word}"
                out.append(f"{place} holds {privacy.named(found)}")
    return f"{', '.join(out)}; leave that out" if out else None


def dispatch(args: argparse.Namespace, label: str) -> int:
    from . import lock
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
