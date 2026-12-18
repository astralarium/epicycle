"""epc's argument parser: each command's summary, description and arguments."""

from __future__ import annotations

import argparse
import sys
from typing import Any
from typing import Optional

from . import config
from . import launcher

SETUP = """Print the folder's state and the questions, each with its default and JSON key.
--plan and --apply read JSON on stdin:
{"dir": <dir>, "move": {<entry>: <path>}, "repos": {<name>: {"url": <url>,
"adopt": false | <epicycle.json keys>, "skip_setup": true}}}; defaults: dir here,
adopt {} where the repo can, each entry stays; skip_setup commits checkout.setup unrun.
--plan prints --apply's steps and command.
Plain setup and --plan write nothing and stop on a missing prerequisite.
--apply builds the workspace, adds and moves what the answers name,
then names the session's restart;
in the workspace it opens each adopted repo's issue and commits its task,
then prints its action items and next step; a rerun resumes.
It stops in one line at a failing checkout setup or check commit,
or origin's chore/epicycle from a past adoption; it refuses empty stdin or stale answers,
naming --plan, and, like --end, a missing Python 3.9+ or gh login or agents' app;
it refuses an adopted repo outside the app's installation.
Each mode stops at a repo holding several open adoption issues, one GitHub leaves unread,
or one it converts or adds by URL holding an open adoption issue.
--end <repo> ends that repo's adoption and closes its issue as not planned;
it refuses a repo whose PR merged, and one holding no open adoption issue."""
INIT = """Build an empty workspace in <dir> (default: here), pinned at the newest release."""
CLONE = """Clone each repo to `main/<name>` in <dir> (default, for one URL: its name).
A rerun keeps them.
--fork clones the user's fork of each <url>, as epc repo add --fork does."""
CONVERT = """Convert the checkout holding <path> (default: here) in place, or gather several into <dir>.
--worktrees moves linked worktrees in as features; --dry-run prints the plan,
each refusal with its fix."""
REPO_ADD = """Clone each repo to `main/<name>` and list it in the workspace.
--fork clones the user's fork of each <url> as origin and lists <url> as upstream:
it makes the fork where the user holds none,
waits up to five minutes until GitHub serves each fork and turns its issues on,
each with the user's token.
A fork it makes starts with its Actions off: it prints where to turn them on.
Where the agents' app's installation leaves a fork out, it prints the app's install page.
The user runs --fork; the guard blocks agents."""
SYNC = """Clone missing repos, sync each fork's default branch with its upstream's on the host,
a refusal printing one note, fast-forward each primary checkout,
remove merged feature folders and refresh their epics' lists and status, closing or reopening it.
On the host it writes nothing else: it names each task line, PR, base, issue,
assignment or epic's lists that differs, with its fix.
A primary checkout's marked block that differs from the kit it pins fails, naming the fix."""
INSTALL = """In a checkout: pin <version> (default: the pin, else the workspace's), fill the marked blocks,
add the conventions block to `AGENTS.md` and `@AGENTS.md` to `CLAUDE.md`, creating each,
write the hook shims; a task worktree of a repo new to the kit gains `epicycle.json`.
Elsewhere: pin the workspace, write its harness.
A repo's files: the kit's `DEVELOPMENT.md`, The consumer interface."""
UPDATE = """Move the pin to <version> (default: the newest release) and print the release notes since;
make their edits in the same change."""
DOCTOR = """Doctor names each missing or stale piece of the workspace, the primary checkouts, the agents' app,
the host settings of adopted repos and forks, an origin that is no fork of its upstream,
and a check lock that refuses; it writes nothing in the workspace or on the host.
--fix prints each change bringing the host settings to the kit's and asks before applying them;
--yes applies them unasked, and without a terminal --fix needs --yes.
The user runs --fix, which refuses in an agent session."""
WORKTREE_ADD = """Add the feature worktree `<branch folder>/<repo>`,
other repos joining as peers (default: all; --peers names them).
An <item>, an open feature issue, gives the branch its title names in its repo.
A local branch is taken as it is; a new one, named `<type>/<slug>` with a commit type,
starts at --base (default: the feature issue's Base line, else origin's default branch).
In a repo listing upstream, a new branch based on origin's default branch starts at upstream's.
--take takes over a branch origin holds and the workspace lacks:
it creates the branch from origin's,
fast-forwards a local one origin's is ahead of and refuses one diverged from it.
With the agents' app, the feature issue's Owner line names the bot owning the feature:
add writes it where the issue holds none and refuses another bot's feature; --take rewrites it."""
WORKTREE_MERGE = """Land a checked merge of <base> (default: the PR's base, else the feature's) in a task folder;
on a conflict, commit the resolution and rerun with --continue, or drop it with --abort.
It takes origin's branch, commits and pushes as finish does, then removes the task folder;
a failure keeps it, a move of origin's branch naming the redo.
A rerun pushes a landed merge origin lacks.
Check runs check.merge in each feature worktree of <branch> (default: each repo's),
clean and on it, recording its head."""
WORKTREE_REMOVE = """Remove each feature folder, or the task folder, with its peers and branch,
a patch's `<repo>#0.1` taking its <branch>; a task yet to land has its line set back to Planned.
Refuses uncommitted work, and unmerged commits unless its PR closed unmerged."""
TASK = """Add lists a Planned task after --after's, else the last, with --file's section; edit rewrites it.
Block sets its line `Blocked by <item>`; unblock clears it.
View prints its line, waits, section, base, worktree, branch, range since its last review round,
rulings and Decisions of its feature and epic; a checked task's commit;
a patch's PR and the Decisions of the epic the PR names.
Start adds `.tasks/<branch folder>/<repo>-<n>.<k>/<repo>` on `task/<branch>/<repo>-<n>.<k>`
from the head of the branch its issue's title names, its line In progress;
a Planned task waits until each task its section's `- **Waits for**:` names has a checked line,
and its feature branch holds the work of each, where its stack's branches hold it.
With the agents' app, start refuses a feature whose Owner line names another bot,
and refuses a task In progress whose task branch the workspace lacks;
--take starts it from the branch's head, its line as it stands.
Finish fast-forwards the branch to origin's and lands the task
as one checked commit of <message> with `Task: <task>`:
it pushes the commit to origin's branch before the local branch moves,
then checks its line, opens the feature's draft PR and removes the task folder;
for a landed task it lands nothing and redoes those steps left undone.
Origin's branch moving during the build takes one rebuild; a branch diverged from origin's,
an issue's Owner line naming another bot or a refused push keeps every branch and the task folder.
With the agents' app, the commit's author is its bot
and a push to github.com carries its token over HTTPS;
in an agent session (EPICYCLE_AGENT) without it,
finish lands locally, push and host steps wait, and it exits 1.
Cancel drops the task folder and branch with their work and strikes its line,
`Cancelled: <reason>`.
A patch's `<repo>#0.1` takes its <branch>.
Its first finish opens its PR with --file's sections, as pr body writes them,
and --epic's Epic line; its cancel drops the patch,
commenting the reason on its PR closed unmerged."""
WORKTREE_LIST = """Print each feature folder's branch, last landed task,
commits ahead of its base and open PR by a core author; then the checkouts in trouble."""
WATCH = """Wait for the user's or CI's changes to the workspace's PRs and issues, or to the --pr PRs.
Prints a line per change, each author it names labelled with its trust level,
runs epc sync after a merge, then `since <time>` for the next watch's --since."""
VIEW = """Print <item> with its comments and reviews, each author labelled with its trust level:
core (the user, writers and bots of their apps),
team (the repo's other members and collaborators) or community (everyone else);
team and community text is fenced."""
NEEDS = """Each takes -R <owner>/<repo>.
--ask lists `- [ ] **<name>.** <text>` under Needs attention, each further line a sub-bullet,
and leaves the assignment; a ready PR returns to draft, assigned to the user.
--assign assigns the user where Needs attention holds an unchecked item.
--ask and --assign end with the item's epc watch.
--done checks it, unassigning the user at the last; an <answer> first writes the Decision <name>,
on a feature PR's issue.
Decide writes `- **<name>.** <file's text>` under Decisions in place of <name>'s, else last,
in the <details> group --topic names where the Decisions hold some."""
READY = """Mark the PR ready to merge, its issue In review, after #<base PR> where its base has an open PR,
and request the user's review where another opened it; ends with its epc watch.
Refuses a base besides the default without an open PR, a failed check,
a pending one outside the base's required checks, an unchecked item,
a head epc worktree check passed on none,
a head commit holding a marked block that differs from the kit it pins,
fetched where the workspace lacks it,
no feature review or a last round holding a defect not ruled refuted, documented,
answered or confirmed,
or a later commit but a task its review clears or a clean base merge.
Both write Review from the records, listing each finding ruled documented, with its reason:
the feature review's, its tasks' reviews' and the epic review's whose reason names the PR;
body the file's sections, Decisions by name as decide does, keeping the rest.
The user's approval before the merge is the host's review request."""
REVIEW = """Record a round in one comment: a feature's on its PR; an epic's on its issue;
a feature's task reviews all in one on its feature issue, each task's line `Review <n>`,
a task's record moving to a further one where it would pass the host's limit.
--round <n> --file <rulings> rules on it by lines `F<n> <ruling>[: <reason>]`, each ruling fixed,
disputed, stands, refuted, documented, answered or confirmed; documented takes a reason,
an epic review's naming a PR; confirmed takes the test or command that confirms the fix.
--check <file> records a task's round of a tool's check on its head, holding no finding:
the file's first line is the command, its output below; it takes no reviewer output
and refuses a task whose record holds a reviewer's round.
A reviewer output's findings open `F<n> defect` or `F<n> suggestion`
and end `Defects: n, suggestions: m`; refuted, documented, answered and confirmed pass a defect.
A round on the head of the last round, one defect ruled fixed and each other a passing ruling,
confirms the fixes.
View prints the range since the last round, rulings and Decisions."""
PLAN = """Post each file (title line, blank line, body) in order
as a feature issue of the repo its task ids <repo>#N.<k> name, else the epic's repo:
in that repo's milestone of the epic, typed Feature where offered,
as the epic's last sub-issue or ahead of --before, with an Epic line.
The issue's number fills its task ids and a later file's Base naming its branch in that repo.
Refuses, before any post, each file it can't post, naming the file and the fix;
a branch is `<type>/<slug>`.
--backlog posts with no milestone, Epic line or sub-issue, status Backlog.
--pr opens the feature issue of a patch's open PR,
its task `<repo>#<n>.1` checked at the landed commit, holding the PR's Decisions;
the PR gains its Closes line and drops its Decisions.
Rerun to finish a failed post.
Move places a feature as add does, status Todo (Backlog in a Backlog epic),
its Base the repo's base branch outside its own epic, then refreshes each epic it leaves or joins;
within its own epic a status of In progress or In review stays.
Cancel makes --backlog's edits, comments <text>,
drops its local worktrees and branch and closes it as not planned.
A cancel, or a move to the backlog or another epic,
refuses while a feature outside that epic has a Base naming this one, naming that feature's move,
its Base then the default branch.
Move keeps each feature after the one its Base names,
and refuses a local worktree or an open PR where the Base or the epic changes;
cancel refuses an open PR."""
EPIC_REFRESH = """Rewrite the epic's lists, its features with their PRs and its milestones' other open issues,
and its status: In progress at a first task, Backlog features Todo; Done, closing it,
once all merged."""
AGENT_SETUP = """Create the agents' app on the user's GitHub account through GitHub's manifest flow in the browser:
<user>-epicycle, or <user>-epicycle-<name> for another workspace or a cloud environment.
Its key goes to $XDG_CONFIG_HOME/epicycle/<slug>.pem, mode 600, in a folder of mode 700;
agent.json names the app where none exists,
else setup prints its ID and key path for a workspace's agent field or the cloud secrets.
It opens the app's install page last: install the app on the workspace's repos.
The user runs it; the guard blocks agents."""
AGENT_TOKEN = """Print the token of the agents' app for the repo (default: the checkout's origin,
else its workspace entry, else the workspace's first repo),
reused until five minutes before its expiry.
The app: EPICYCLE_APP and EPICYCLE_APP_KEY, its ID and key's text, else the workspace's agent,
else the user's agent.json.
epc's host requests take its token, the user's for a read of a repo it leaves out;
an agent session without it writes nothing to the host."""
AGENT_ENV = """Print an agent session's exports, which the workspace's Claude settings load at its start:
EPICYCLE_AGENT and, in a workspace, PATH led by the gh shim's folder.
The shim runs gh with the app's token for the command's repo.
A session of a known harness (Claude Code, Codex) with a model table
also gets EPICYCLE_MODELS='<size>=<model> …' in scale order:
the harness's built-in table with the workspace's models overrides;
an entry is a name the harness takes at launch, an alias for Claude Code,
and Codex loads the table once its harness runs `epc agent env`.
A models field breaking its schema warns on stderr and leaves the built-in table."""
CHECK = """Run check.commit, with --merge check.merge, of the checkout holding the current directory,
from its root, in the machine's check turn: of its own epicycle.json,
else of the workspace's entry for its repo.
A failing check, or a refusal by the lock, exits 1; a checkout holding no check warns.
It refuses outside a git checkout, and in one outside a workspace holding no epicycle.json."""
HOOK = """Run the kit's git hook <name>; the hook shims call it."""
GUARD = """Judge an agent's command from its pre-command hook: exit 0 allows it,
2 blocks it with the reason on stderr.
--cwd takes <command> as one quoted argument; split words block.
A command's target is a literal cd, pushd or git -C ahead of it, else the session's directory;
a target outside every workspace passes, but for a linked worktree of a workspace's repo,
and an unresolved target is guarded.
A workspace whose epicycle.json or pin fails passes every command
with a warning; the guard failing to run blocks."""
NEEDS_RULE = "Takes one of --ask, --assign and --done.\n"
CLOSING = "\n\n".join((
    """An <item> is <n>, <owner>/<repo>#<n> or its URL, on GitHub.
A <task> is `<repo>#<n>.<k>`: task `<k>` of the repo's feature issue `<n>`.
A <version> is a release, a tag vMAJOR.MINOR.PATCH annotated with its notes; 1.2.3 means v1.2.3.
In a workspace, epc runs its pinned release from `.epicycle/<version>/`.
Commands that change a workspace need git @git@+.""",
    """A checkout's `epicycle.json`, at its root ([optional]; other fields are refused):
  version, commit    the pinned release; install writes them
  [check]            a command run from the root, or the keys below; without one, commits warn
    commit           run on every commit
    [merge]          run before a merge; default: commit
  [checkout]         commands run from a checkout's root:
    [setup]          after its creation
    [teardown]       before its removal
    [prune]          sweeping leftovers of removed checkouts""",
    """The workspace's `epicycle.json`, in its folder:
  repos              repo name -> its entry:
    remotes          remote name -> URL, origin required
      [upstream]     the repo origin forks; sync syncs origin's default branch with it
    [check]          as a checkout's, for a repo without `epicycle.json`
    [checkout]       as a checkout's, for a repo without `epicycle.json`
  [version, commit]  the workspace's pin; version main runs the kit's primary checkout in place
  [agent]            {"app": <ID>, "key": <path>} over $XDG_CONFIG_HOME/epicycle/agent.json
  [models]           harness -> size -> its model name or alias at launch, over the kit's tables""",
    """Environment: EPICYCLE_REMOTE (kit git URL), EPICYCLE_ARCHIVE (archive URL with {commit}),
EPICYCLE_CACHE (the cache folder of kit releases, the check lock and the agents' tokens;
default: ${XDG_CACHE_HOME:-~/.cache}/epicycle), EPICYCLE_GITHUB_API (API base URL),
EPICYCLE_GITHUB_GIT (push base URL; default https://github.com),
GH_TOKEN (the user's token; default, and in an agent session: `gh auth token`),
EPICYCLE_USER (default: the agents' app's owner, else the token's login);
setup's restart step reads CLAUDECODE, CLAUDE_CODE_ENTRYPOINT, CODEX_SESSION_ID and CODEX_THREAD_ID,
and epc agent env reads CLAUDECODE, CODEX_SESSION_ID and CODEX_THREAD_ID.""",
)).replace("@git@", ".".join(map(str, config.GIT_FLOOR)))

USAGE = "Usage: epc [--kit <version>] <command> [<arguments>]"
USAGE_NOTE = ("  Bare epc lists the commands; epc <command> -h, its usage and description;"
            " --kit runs that release.")


class Formatter(argparse.RawDescriptionHelpFormatter):
    """Prints a description with its line breaks as written."""


class Parser(argparse.ArgumentParser):
    children: Optional[dict[str, Command]] = None

    def error(self, message: str) -> Any:
        print(f"{self.prog}: {message}; {self.prog} -h prints its usage", file=sys.stderr)
        self.exit(2)

    def parse_known_args(self, args: Any = None, namespace: Any = None) -> Any:
        """Intermixed: an option may come between a command's positionals.
        A `--` keeps argparse's own parse, which ends the options there."""
        words = sys.argv[1:] if args is None else args
        if self._subparsers is not None or getattr(self, "_intermixed", False) or "--" in words:
            return super().parse_known_args(args, namespace)
        self._intermixed = True
        try:
            return self.parse_known_intermixed_args(args, namespace)
        finally:
            self._intermixed = False


class Command(Parser):
    summary: str

    def __init__(self, *, summary: str, description: str, **options: Any) -> None:
        if not summary.strip():
            raise ValueError("a command's summary is blank")
        if not description.strip():
            raise ValueError(f"the description of `{summary}` is blank")
        super().__init__(description=description, **options)
        self.summary = summary


class Root(Parser):

    def format_help(self) -> str:
        return "\n".join([USAGE, USAGE_NOTE, "", rows(self), "", CLOSING, ""])


def add_command(parent: argparse._SubParsersAction[Command], name: str, summary: str, description: str,
                **options: Any) -> Command:
    """options pass to argparse's parser."""
    options = {"formatter_class": Formatter, **options}
    return parent.add_parser(name, help=summary, summary=summary, description=description, **options)


def add_group(parent: argparse._SubParsersAction[Command], name: str, summary: str,
              **options: Any) -> argparse._SubParsersAction[Command]:
    """Returns the group's commands' parent."""
    group = add_command(parent, name, summary, summary, **options)
    inside = group.add_subparsers(dest="action", required=True, metavar="<command>", title="commands",
                                  parser_class=Command)
    group.children = inside.choices
    return inside


def since_time(text: str) -> Any:
    from epicycle import watch
    try:
        return watch.stamp(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is no ISO 8601 time") from None


def repo_option(command: Command) -> None:
    command.add_argument("-R", "--repo", metavar="<owner>/<repo>")


def parser() -> Root:
    root = Root(prog="epc")
    top = root.add_subparsers(dest="command", required=True, metavar="<command>", parser_class=Command)
    root.children = top.choices
    command = add_command(top, "setup", "Set up a folder as an epicycle workspace", SETUP)
    mode = command.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--end", metavar="<repo>")
    add_command(top, "init", "Initialize an empty workspace", INIT).add_argument(
        "dir", nargs="?", metavar="<dir>")
    command = add_command(top, "clone", "Clone git repos into a new workspace", CLONE)
    command.add_argument("urls", nargs="+", metavar="[<name>=]<url>")
    command.add_argument("--dir", metavar="<dir>")
    command.add_argument("--fork", action="store_true")
    command = add_command(top, "convert", "Convert a checkout, or several, into a workspace", CONVERT)
    command.add_argument("paths", nargs="*", metavar="[<name>=]<path>")
    command.add_argument("--dir", metavar="<dir>")
    command.add_argument("--worktrees", action="store_true")
    command.add_argument("--dry-run", action="store_true")
    actions = add_group(top, "repo", "Manage the workspace's repos")
    command = add_command(actions, "add", "Add repos to the workspace", REPO_ADD)
    command.add_argument("urls", nargs="+", metavar="[<name>=]<url>")
    command.add_argument("--fork", action="store_true")
    add_command(top, "sync", "Sync the workspace", SYNC)
    for name, summary, text in (("install", "Install the epicycle workflow", INSTALL),
                                ("update", "Update the epicycle workflow", UPDATE)):
        add_command(top, name, summary, text).add_argument("version", nargs="?", metavar="<version>")
    command = add_command(top, "doctor", "Check the setup; --fix applies the host settings", DOCTOR,
                          allow_abbrev=False)
    command.add_argument("--fix", action="store_true")
    command.add_argument("--yes", action="store_true")
    actions = add_group(top, "worktree", "Feature worktrees")
    command = add_command(actions, "add", "Start a feature worktree", WORKTREE_ADD)
    command.add_argument("branch", metavar="<item>|<branch>")
    command.add_argument("--base", metavar="<ref>")
    command.add_argument("--repo", dest="repos", action="append", default=[], metavar="<name>")
    command.add_argument("--peers", metavar="<name>,…|none")
    command.add_argument("--take", action="store_true")
    command = add_command(actions, "merge", "Merge the base into the worktree", WORKTREE_MERGE)
    mode = command.add_mutually_exclusive_group()
    mode.add_argument("--continue", dest="resume", action="store_true")
    mode.add_argument("--abort", action="store_true")
    command.add_argument("branch", metavar="<branch>")
    command.add_argument("base", nargs="?", metavar="<base>")
    command.add_argument("--repo", dest="repos", action="append", default=[], metavar="<name>")
    command = add_command(actions, "check", "Run the merge check and record its head", WORKTREE_MERGE)
    command.add_argument("branch", metavar="<branch>")
    command.add_argument("--repo", dest="repos", action="append", default=[], metavar="<name>")
    add_command(actions, "remove", "Remove a worktree", WORKTREE_REMOVE).add_argument(
        "names", nargs="+", metavar="<branch>|<task>")
    add_command(actions, "list", "List features and their state", WORKTREE_LIST)
    actions = add_group(top, "task", "Tasks of a feature issue")
    command = add_command(actions, "add", "Add a task to a feature issue", TASK)
    command.add_argument("feature", metavar="<item>|<branch>")
    command.add_argument("--after", metavar="<task>")
    command.add_argument("--title", required=True, metavar="<title>")
    command.add_argument("--file", metavar="<section>")
    command = add_command(actions, "edit", "Edit a task's title and section", TASK)
    command.add_argument("task", metavar="<task>")
    command.add_argument("--title", metavar="<title>")
    command.add_argument("--file", metavar="<section>")
    command = add_command(actions, "block", "Block a task on an issue", TASK)
    command.add_argument("task", metavar="<task>")
    command.add_argument("item", metavar="<item>")
    add_command(actions, "unblock", "Unblock a task", TASK).add_argument("task", metavar="<task>")
    command = add_command(actions, "start", "Start a task worktree", TASK)
    command.add_argument("task", metavar="<task>")
    command.add_argument("branch", nargs="?", metavar="<branch>")
    command.add_argument("--take", action="store_true")
    command = add_command(actions, "finish", "Land a task onto the feature", TASK)
    command.add_argument("task", metavar="<task>")
    command.add_argument("branch", nargs="?", metavar="<branch>")
    command.add_argument("-m", "--message", metavar="<message>")
    command.add_argument("--file", metavar="<sections>")
    command.add_argument("--epic", metavar="<item>")
    command = add_command(actions, "cancel", "Cancel a task", TASK)
    command.add_argument("task", metavar="<task>")
    command.add_argument("branch", nargs="?", metavar="<branch>")
    command.add_argument("--reason", required=True, metavar="<text>")
    command = add_command(actions, "view", "View a task's context", TASK)
    command.add_argument("task", metavar="<task>")
    command.add_argument("branch", nargs="?", metavar="<branch>")
    command = add_command(top, "watch", "Wait for changes on the git host", WATCH)
    command.add_argument("--pr", dest="prs", nargs="+", action="extend", default=[], metavar="<item>")
    repo_option(command)
    command.add_argument("--since", type=since_time, metavar="<time>")
    pr = add_group(top, "pr", "Pull requests on the git host")
    issue = add_group(top, "issue", "Issues on the git host")
    for actions, noun in ((pr, "a PR"), (issue, "an issue")):
        command = add_command(actions, "view", f"View {noun}", VIEW)
        command.add_argument("item", metavar="<item>")
        repo_option(command)
        command = add_command(actions, "needs", "Raise an item for the user", NEEDS_RULE + NEEDS)
        command.add_argument("item", metavar="<item>")
        command.add_argument("text", nargs="?", metavar="<text>")
        command.add_argument("--ask", metavar="<name>")
        command.add_argument("--done", metavar="<name>")
        command.add_argument("--assign", action="store_true")
        command.add_argument("--topic", metavar="<topic>")
        repo_option(command)
    command = add_command(issue, "decide", "Record a Decision", NEEDS)
    command.add_argument("item", metavar="<item>")
    command.add_argument("name", metavar="<name>")
    command.add_argument("--file", required=True, metavar="<file>")
    command.add_argument("--topic", metavar="<topic>")
    repo_option(command)
    command = add_command(pr, "body", "Write a PR's sections", READY)
    command.add_argument("item", metavar="<item>")
    command.add_argument("--file", required=True, metavar="<sections>")
    command.add_argument("--topic", metavar="<topic>")
    repo_option(command)
    command = add_command(pr, "ready", "Mark a PR ready to merge", READY)
    command.add_argument("item", metavar="<item>")
    repo_option(command)
    actions = add_group(top, "review", "Review rounds")
    command = add_command(actions, "record", "Record a review round", REVIEW)
    command.add_argument("item", metavar="<item>|<task>")
    command.add_argument("branch", nargs="?", metavar="<branch>")
    for size in ("xl", "lg", "md"):
        command.add_argument(f"--{size}", dest="outputs", action="append", default=[], metavar="<file>",
                             type=lambda path, size=size: (size, path))
    command.add_argument("--file", dest="files", action="append", default=[], metavar="<rulings>")
    command.add_argument("--round", type=int, metavar="<n>")
    command.add_argument("--check", metavar="<file>")
    add_command(actions, "view", "View a review's context", REVIEW).add_argument("item", metavar="<item>")
    actions = add_group(top, "plan", "Plan feature issues")
    command = add_command(actions, "add", "Post a plan's feature issues", PLAN)
    command.add_argument("epic", nargs="?", metavar="<epic>")
    command.add_argument("files", nargs="*", metavar="<file>")
    command.add_argument("--before", metavar="<item>")
    command.add_argument("--backlog", action="store_true")
    command.add_argument("--pr", metavar="<pr>")
    command = add_command(actions, "move", "Move a feature to an epic or the backlog", PLAN)
    command.add_argument("item", metavar="<item>")
    mode = command.add_mutually_exclusive_group(required=True)
    mode.add_argument("--epic", metavar="<epic>")
    mode.add_argument("--backlog", action="store_true")
    command.add_argument("--before", metavar="<item>")
    command = add_command(actions, "cancel", "Cancel a feature", PLAN)
    command.add_argument("item", metavar="<item>")
    command.add_argument("--reason", required=True, metavar="<text>")
    actions = add_group(top, "epic", "Epics")
    command = add_command(actions, "refresh", "Update epic status", EPIC_REFRESH)
    command.add_argument("item", metavar="<item>")
    repo_option(command)
    actions = add_group(top, "agent", "The agents' app")
    add_command(actions, "setup", "Set up the agents' app on GitHub", AGENT_SETUP).add_argument(
        "name", nargs="?", metavar="<name>")
    repo_option(add_command(actions, "token", "Print the token of the agents' app", AGENT_TOKEN))
    add_command(actions, "env", "Print the agent session's environment", AGENT_ENV)
    command = add_command(top, "check", "Run the checkout's check in the check turn", CHECK)
    command.add_argument("--merge", action="store_true")
    add_command(top, "lock", "Run a command in the machine's check turn", launcher.LOCK_DESCRIPTION,
                usage=launcher.LOCK_SYNOPSIS)
    command = add_command(top, "hook", "Run a git hook", HOOK)
    command.add_argument("name", metavar="<name>")
    command.add_argument("arguments", nargs="*", metavar="<git's arguments>")
    command = add_command(top, "guard", "Judge an agent's command", GUARD)
    command.add_argument("--cwd", metavar="<dir>")
    command.add_argument("command", nargs="*", metavar="<command>")
    return root


def commands(root: Parser) -> list[tuple[tuple[str, ...], str, Command]]:
    """Each command of the parser, its words, its summary and its parser."""
    found: list[tuple[tuple[str, ...], str, Command]] = []
    for name, child in (root.children or {}).items():
        if child.children is None:
            found.append(((name,), child.summary, child))
        else:
            found += [((name, *words), summary, found_parser)
                      for words, summary, found_parser in commands(child)]
    return found


def command_parser(root: Parser, *words: str) -> Command:
    return next(found for found_words, _, found in commands(root) if found_words == words)


def rows(root: Parser) -> str:
    """One row per command: `epc <command>  <summary>`."""
    listed = [(" ".join(("epc", *words)), summary) for words, summary, _ in commands(root)]
    width = max(len(command) for command, _ in listed)
    return "\n".join(f"{command:<{width}}  {summary}" for command, summary in listed)
