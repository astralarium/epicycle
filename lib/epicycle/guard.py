"""The agent guard: stops a git or gh command that is likely an agent's mistake before it runs."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import BinaryIO
from typing import Callable
from typing import Container
from typing import Iterable
from typing import Iterator
from typing import NamedTuple
from typing import Optional
from typing import Union

from . import layout

EVERY = "every checkout"
# Wherever the command runs: the rule's match decides.
ANYWHERE = "any folder"
FAST_FORWARD = "the primary checkout, feature worktrees and peers"
# Target kinds beside the layout's primary, feature, peer and task:
# a linked worktree of a workspace repo outside the workspace folder
# or a folder outside the primary checkouts of a workspace whose config cannot be read,
# and a workspace directory holding no checkout of the workspace.
OTHER = "other"
OUTSIDE = "outside"
FAST_FORWARD_KINDS = {"primary", "feature", "peer"}
LAYOUT_KINDS = FAST_FORWARD_KINDS | {"task"}
KIND_NAMES = {
    "primary": "the primary checkout",
    "feature": "a feature worktree",
    "peer": "a peer",
    "task": "a task worktree",
    OTHER: "a folder outside the workspace's known checkouts",
}
# The fix key for every kind not named.
OTHERWISE = ""


class Rule(NamedTuple):
    """One likely mistake of an agent: the command to block, why, and what to do instead.

    Blocks `command` in the checkouts of `where`.
    With `words`, blocks only a form that has one of them, as an option or as its first argument.
    With `match`, blocks only a form that `match` names."""

    command: str
    words: tuple[str, ...]
    where: str
    reason: str
    # The fix: a string, or one per checkout kind with OTHERWISE for the rest.
    fix: Union[str, dict[str, str]]
    # Options that make the command harmless.
    unless: tuple[str, ...] = ()
    # Words right after the subcommand that make it harmless.
    allow: tuple[str, ...] = ()
    # The form to block, as the words naming it after the command ("" for none), or None to pass:
    # a function of the options as (name, value), the arguments, the target and the Checkouts.
    match: Optional[
        Callable[[list[tuple[str, str]], list[str], Optional[str], "Checkouts"], Optional[str]]
    ] = None


def options_named(found: list[tuple[str, str]], names: Container[str]) -> str | None:
    return next((option for option, _ in found if option in names), None)


def changes_branch(
    found: list[tuple[str, str]], arguments: list[str], target: str | None, checkouts: Checkouts
) -> str | None:
    """A `git checkout` carrying -b, -B, --orphan or --detach,
    or one argument, no `--`, that can name a branch and names no existing path from the target;
    `-p` and `--patch` leave the branch."""
    if options_named(found, ("-p", "--patch")):
        return None
    flag = options_named(found, ("-b", "-B", "--orphan", "--detach"))
    if flag:
        return flag
    if options_named(found, ("--",)) or len(arguments) != 1:
        return None
    # A pathspec such as `:/` or `*`: git refuses these characters in a branch name.
    if any(character in arguments[0] for character in ":*?["):
        return None
    if target is not None and os.path.lexists(os.path.join(target, arguments[0])):
        return None
    return arguments[0]


# The `--json` fields of `gh pr view` and `gh issue view` holding comments.
COMMENT_FIELDS = {"comments", "reviews", "latestReviews"}


def reads_comments(
    found: list[tuple[str, str]], arguments: list[str], target: str | None, checkouts: Checkouts
) -> str | None:
    fields = [
        field.strip() for option, value in found if option == "--json" for field in value.split(",")
    ]
    if options_named(found, ("--json",)):
        return next((f"--json {field}" for field in fields if field in COMMENT_FIELDS), None)
    return options_named(found, ("--comments", "-c"))


def removes_checkout(
    found: list[tuple[str, str]], arguments: list[str], target: str | None, checkouts: Checkouts
) -> str | None:
    flag = options_named(found, ("-f", "--force"))
    path = resolve(arguments[0], target) if flag and arguments else None
    if (
        path is None
        or not os.path.isdir(path)
        or layout.checkout_root(path) != Path(path).resolve()
    ):
        return None
    kind = checkouts(path)
    return f"{flag} of {KIND_NAMES[kind]}" if kind in LAYOUT_KINDS else None


def sends(
    found: list[tuple[str, str]], arguments: list[str], target: str | None, checkouts: Checkouts
) -> str | None:
    """The refspec of a push to a ref that `epc feature send` pushes."""
    pushed = r"(.*:|\+)?((refs/)?(heads/)?send/|refs/epicycle/sent/)"
    return next((ref for ref in arguments[1:] if re.match(pushed, ref)), None)


def api_path(arguments: list[str], path: str) -> str | None:
    """The path of a `gh api` request that ends as the pattern path, a query aside."""
    return next((word for word in arguments if re.search(rf"{path}/?(\?.*)?$", word)), None)


def marks_ready(
    found: list[tuple[str, str]], arguments: list[str], target: str | None, checkouts: Checkouts
) -> str | None:
    """The path of a cloud session's proxy that marks a PR ready (provider.proxy_draft_url),
    or the mutation that does."""
    return api_path(arguments, "/ccr/ready_for_review") or mutation_named(
        found, arguments, ("markPullRequestReadyForReview",)
    )


def api_writes(found: list[tuple[str, str]], arguments: list[str], path: str) -> str | None:
    """api_path of a request besides a GET."""
    return api_path(arguments, path) if api_method(found) != "GET" else None


def mutation_named(
    found: list[tuple[str, str]], arguments: list[str], names: tuple[str, ...]
) -> str | None:
    """The one of names that a mutation in the text of a `gh api graphql` request calls."""
    if arguments[:1] != ["graphql"]:
        return None
    words = {word for query in api_mutations(found) for word in re.findall(r"\w+", query)}
    return next((name for name in names if name in words), None)


def merges(
    found: list[tuple[str, str]], arguments: list[str], target: str | None, checkouts: Checkouts
) -> str | None:
    names = ("mergePullRequest", "enablePullRequestAutoMerge", "enqueuePullRequest")
    return api_writes(found, arguments, r"/pulls/[^/]+/merge") or mutation_named(
        found, arguments, names
    )


def approves(
    found: list[tuple[str, str]], arguments: list[str], target: str | None, checkouts: Checkouts
) -> str | None:
    """The path of a request that makes or submits a review with the event APPROVE."""
    if ("event", "APPROVE") not in api_fields(found):
        return None
    return api_writes(found, arguments, r"/pulls/[^/]+/reviews(/[^/]+/events)?")


HELP = {"-h", "--help"}
# The git commands running a hook.
HOOK_COMMANDS = {
    f"git {name}"
    for name in (
        "am",
        "checkout",
        "cherry-pick",
        "commit",
        "merge",
        "pull",
        "push",
        "rebase",
        "revert",
        "switch",
        "worktree add",
    )
}
SKIPS_HOOKS = "skips the hooks"
HOOK_FIX = "fix what the hook refuses"
RESUME = ("--abort", "--continue", "--quit", "--skip", "--edit-todo", "--show-current-patch")
DRY_RUN = ("--dry-run",)
TASK_FIX = "run `epc task start <task>` and commit in its worktree"
USER_WORK = "leave its uncommitted work to the user"
STASH_FIXES = {
    "feature": USER_WORK,
    "peer": USER_WORK,
    "task": "commit work in progress on its branch",
    OTHERWISE: "run `epc task start <task>` and commit the work in its worktree",
}
START_FIX = "run `epc feature start <branch> --title <title>`"
CHECKOUT_FIX = (
    "run `epc pr view <pr>` or `gh pr diff <pr>` to read the pull request; "
    "if the user asks you to take over its feature, run `epc feature take <branch>`"
)
BASE_FIX = "run `epc feature merge <feature> [<base>]`"
PEER_FIX = "run `epc feature start <branch> --repo <repo> --title <title>`"
BRANCH_FIXES = {"peer": PEER_FIX, OTHERWISE: START_FIX}
PULL_FIX = {"primary": "run `git pull --ff-only`", "peer": PEER_FIX, OTHERWISE: BASE_FIX}
SEND_FIX = (
    "only the user sends a feature upstream; to ask for that, run `epc feature ready <branch>`"
)
READY = "`epc pr ready <pr>`"
MARK_READY = f"only the user merges; run {READY} to mark the PR ready"
CHECKOUT_REASON = "switches this checkout to a pull request's branch"
NO_APP_REASON = "writes to the host, which needs the agents' login"
MAY_WRITE_REASON = "may write to the host, which needs the agents' login"
QUERY_FIX = "pass the query as `-f query=<query>`"
COMMENTS_REASON = "shows comments without their authors' trust levels (core, team, community)"
MERGES = "merges a pull request", MARK_READY
APPROVES = "approves a pull request", f"only the user approves; run {READY} to mark the PR ready"
MERGE_REASON = "without --ff-only can make a merge commit"

RULES = (
    Rule("git commit", ("-n", "--no-verify"), EVERY, SKIPS_HOOKS, HOOK_FIX),
    Rule("git push", ("--no-verify",), EVERY, SKIPS_HOOKS, HOOK_FIX),
    Rule(
        "git push",
        ("upstream",),
        EVERY,
        "writes to the upstream project",
        SEND_FIX,
    ),
    Rule(
        "git push",
        (),
        EVERY,
        "pushes a ref that only `epc feature send` may push",
        SEND_FIX,
        match=sends,
    ),
    Rule(
        "git stash",
        (),
        EVERY,
        "uses the one stash list every worktree shares",
        STASH_FIXES,
        allow=("list", "show"),
    ),
    Rule("gh pr", ("merge",), EVERY, *MERGES),
    Rule("gh api", (), EVERY, *MERGES, match=merges),
    Rule(
        "gh pr ready", (), EVERY, "marks a pull request ready", f"run {READY}", unless=("--undo",)
    ),
    Rule("gh api", (), EVERY, "marks a pull request ready", f"run {READY}", match=marks_ready),
    Rule(
        "gh pr review",
        ("-a", "--approve"),
        EVERY,
        *APPROVES,
    ),
    Rule("gh api", (), EVERY, *APPROVES, match=approves),
    Rule(
        "gh pr create",
        (),
        EVERY,
        "opens a pull request ready for review",
        "run `epc task finish <task> -m <message>`, which opens the feature's draft PR",
        unless=("-d", "--draft", "--dry-run"),
    ),
    Rule("gh pr view", (), EVERY, COMMENTS_REASON, "run `epc pr view <pr>`", match=reads_comments),
    Rule(
        "gh issue view",
        (),
        EVERY,
        COMMENTS_REASON,
        "run `epc issue view <issue>`",
        match=reads_comments,
    ),
    Rule(
        "gh issue edit",
        ("-b", "--body", "-F", "--body-file"),
        EVERY,
        "overwrites others' changes to the issue's body",
        "run `epc issue edit <issue> --old <file> --new <file>`",
    ),
    Rule(
        "gh pr edit",
        ("-t", "--title", "-b", "--body", "-F", "--body-file"),
        EVERY,
        "overwrites others' changes to the PR's title or description",
        "run `epc pr edit <pr> --title <old> <new>` or "
        "`epc pr edit <pr> --old <file> --new <file>`",
    ),
    Rule("gh pr checkout", (), EVERY, CHECKOUT_REASON, CHECKOUT_FIX),
    Rule("gh co", (), EVERY, CHECKOUT_REASON, CHECKOUT_FIX),
    Rule(
        "git worktree remove",
        (),
        ANYWHERE,
        "discards its uncommitted work",
        "run `epc worktree remove <branch>` or `epc worktree remove <task>`",
        match=removes_checkout,
    ),
    Rule("git commit", (), FAST_FORWARD, "adds a commit", TASK_FIX, unless=DRY_RUN),
    Rule("git rebase", (), FAST_FORWARD, "rewrites the branch", PULL_FIX, unless=RESUME),
    Rule("git switch", (), FAST_FORWARD, "changes the branch", BRANCH_FIXES),
    Rule(
        "git checkout",
        (),
        FAST_FORWARD,
        "changes the branch",
        BRANCH_FIXES,
        match=changes_branch,
    ),
    Rule(
        "git merge",
        (),
        FAST_FORWARD,
        MERGE_REASON,
        {"primary": MARK_READY, "peer": PEER_FIX, OTHERWISE: BASE_FIX},
        unless=("--ff-only",) + RESUME,
    ),
    Rule(
        "git pull",
        (),
        FAST_FORWARD,
        f"{MERGE_REASON} or rewrite the branch",
        PULL_FIX,
        unless=("--ff-only",) + DRY_RUN,
    ),
)


class Options(NamedTuple):
    # Short flags whose value is the rest of the cluster, else the next word.
    short: str = ""
    # Short flags whose optional value is the rest of the cluster.
    attached: str = ""
    # Long options whose value is the next word unless attached with `=`.
    long: frozenset[str] = frozenset()


GIT_OPTIONS = Options(
    short="Cc",
    long=frozenset(
        {
            "--git-dir",
            "--work-tree",
            "--namespace",
            "--config-env",
            "--super-prefix",
            "--attr-source",
        }
    ),
)
GH_OPTIONS = Options(short="R", long=frozenset({"--repo"}))
GH_VIEW_OPTIONS = Options(short="Rqt", long=frozenset({"--repo", "--json", "--jq", "--template"}))
GH_API_OPTIONS = Options(
    short="XFfHqtp",
    long=frozenset(
        {
            "--method",
            "--field",
            "--raw-field",
            "--header",
            "--input",
            "--jq",
            "--template",
            "--preview",
            "--cache",
            "--hostname",
        }
    ),
)
FIELDS = ("-F", "-f", "--field", "--raw-field")
# A GraphQL mutation operation: the keyword opening the document, which can be a heredoc in
# `$(cat <<EOF`, or following an operation's closing brace.
MUTATION = re.compile(r"(?:\A(?:\$\(\s*cat\b[^\n]*<<[^\n]*\n)?|\})\s*mutation\b")
# GraphQL strings and comments: no operation words sit inside.
GRAPHQL_TEXT = re.compile(r'"""(?:[^"\\]|\\.|"(?!""))*"""|"(?:[^"\\\n]|\\.)*"|#[^\n]*')
# The options of a gh command that SUBCOMMAND_OPTIONS lacks, as far as a value can be free text.
GH_TEXT = Options(
    short="RbFnt",
    long=frozenset(
        ("--repo", "--body", "--body-file", "--comment", "--notes", "--notes-file")
        + ("--subject", "--title")
    ),
)
SUBCOMMAND_OPTIONS = {
    "git commit": Options(
        short="mFCct",
        attached="Su",
        long=frozenset(
            {
                "--message",
                "--file",
                "--author",
                "--date",
                "--template",
                "--reuse-message",
                "--reedit-message",
                "--fixup",
                "--squash",
                "--trailer",
                "--cleanup",
                "--pathspec-from-file",
            }
        ),
    ),
    "git push": Options(
        short="o", long=frozenset({"--repo", "--receive-pack", "--exec", "--push-option"})
    ),
    "git switch": Options(short="cC", long=frozenset({"--create", "--force-create", "--orphan"})),
    "git worktree add": Options(),
    "git merge": Options(
        short="mFsX",
        long=frozenset({"--message", "--file", "--strategy", "--strategy-option", "--into-name"}),
    ),
    "git pull": Options(short="sX", long=frozenset({"--strategy", "--strategy-option"})),
    "git rebase": Options(
        short="sXx", long=frozenset({"--onto", "--strategy", "--strategy-option", "--exec"})
    ),
    "git revert": Options(
        short="mX", long=frozenset({"--mainline", "--strategy", "--strategy-option"})
    ),
    "git cherry-pick": Options(
        short="mX", long=frozenset({"--mainline", "--strategy", "--strategy-option"})
    ),
    "git checkout": Options(short="bB", long=frozenset({"--orphan", "--pathspec-from-file"})),
    "git clone": Options(
        short="bcjou",
        long=frozenset(
            {"--branch", "--config", "--depth", "--jobs", "--origin", "--reference", "--template"}
        ),
    ),
    "git init": Options(
        short="b",
        long=frozenset(
            {
                "--template",
                "--separate-git-dir",
                "--object-format",
                "--ref-format",
                "--initial-branch",
            }
        ),
    ),
    "git stash": Options(short="m", long=frozenset({"--message", "--pathspec-from-file"})),
    "gh pr": Options(short="Rbt", long=frozenset({"--repo", "--body", "--subject"})),
    "gh pr ready": GH_OPTIONS,
    "gh pr edit": Options("RBbFmt", long=GH_TEXT.long),
    "gh pr close": Options("Rc", long=GH_TEXT.long),
    "gh pr reopen": Options("Rc", long=GH_TEXT.long),
    "gh issue create": Options("RabFlmptT", long=GH_TEXT.long),
    "gh issue close": Options("Rcr", long=GH_TEXT.long),
    "gh issue reopen": Options("Rc", long=GH_TEXT.long),
    "gh discussion create": Options("RbcFlt", long=GH_TEXT.long),
    "gh discussion edit": Options("RbcFt", long=GH_TEXT.long),
    "gh pr review": Options(short="bFR", long=frozenset({"--body", "--body-file", "--repo"})),
    "gh pr create": Options(
        short="aBbFHlmprtTR",
        long=frozenset(
            {
                "--assignee",
                "--base",
                "--body",
                "--body-file",
                "--head",
                "--label",
                "--milestone",
                "--project",
                "--reviewer",
                "--title",
                "--template",
                "--recover",
                "--repo",
            }
        ),
    ),
    "gh pr view": GH_VIEW_OPTIONS,
    "gh issue view": GH_VIEW_OPTIONS,
    "gh issue edit": Options(
        short="bFmRt", long=frozenset({"--body", "--body-file", "--repo", "--title"})
    ),
    "gh pr checkout": Options(short="bR", long=frozenset({"--branch", "--repo"})),
    "gh repo edit": Options(
        short="dh",
        long=frozenset(
            {
                "--description",
                "--homepage",
                "--default-branch",
                "--add-topic",
                "--remove-topic",
                "--visibility",
                "--squash-merge-commit-message",
            }
        ),
    ),
    "gh repo sync": Options(short="bs", long=frozenset({"--branch", "--source"})),
    "gh api": GH_API_OPTIONS,
}

# gh's own aliases of the commands that have a rule.
ALIASES = {"gh pr new": "gh pr create", "gh pr co": "gh pr checkout"}

# The gh subcommands writing to the host (`new` aliases create); WORKFLOW_WRITES are gh workflow's.
GH_WRITES = {
    "create",
    "new",
    "edit",
    "comment",
    "close",
    "reopen",
    "ready",
    "review",
    "merge",
    "update-branch",
    "delete",
    "delete-asset",
    "revert",
    "rerun",
    "cancel",
    "lock",
    "unlock",
    "transfer",
    "pin",
    "unpin",
    "develop",
    "fork",
    "sync",
    "rename",
    "archive",
    "unarchive",
    "set",
    "upload",
}
WORKFLOW_WRITES = {"run", "enable", "disable"}
# The gh groups that work on a repo: the one a command names, else the checkout's.
GH_REPO_GROUPS = {
    "pr",
    "issue",
    "discussion",
    "release",
    "run",
    "workflow",
    "label",
    "secret",
    "variable",
    "cache",
    "ruleset",
    "repo",
}
# The gh subcommands that only read, in these groups;
# GH_READ_COMMANDS are whole groups and commands of one group that only read the host.
GH_READS = {
    "view",
    "list",
    "ls",
    "status",
    "diff",
    "checks",
    "watch",
    "download",
    "item-list",
    "field-list",
}
GH_READ_GROUPS = GH_REPO_GROUPS | {"gist", "org", "project"}
GH_READ_COMMANDS = {
    "search",
    "status",
    "browse",
    "co",
    "pr checkout",
    "repo clone",
    "gist clone",
    "extension list",
    "attestation",
    "codespace logs",
    "release verify",
    "release verify-asset",
    "repo read-dir",
    "repo read-file",
    "ruleset check",
    "skill preview",
    "skill search",
    "variable get",
}
# The gh commands switching the checkout they run in.
GH_CHECKOUTS = {"gh pr checkout", "gh co"}
# The gh groups and commands that act on this machine alone.
GH_LOCAL = {"config", "alias", "extension", "auth", "help", "version", "completion"}
GH_LOCAL |= {"repo set-default", "skill install", "skill update"}
# gh's short names of its groups.
GH_SHORT = {"at": "attestation", "cs": "codespace", "rs": "ruleset", "skills": "skill"}
GH_SHORT |= {"ext": "extension", "extensions": "extension"}

OPERATOR_CHARS = ";<>|&"
# Plain word text, read in one step.
PLAIN = re.compile(r"[^\\'\"$`#\s();<>|&]+")
# Plain text inside `"…"` and `$'…'`.
PLAIN_QUOTED = {'"': re.compile(r'[^"\\$`]+'), "'": re.compile(r"[^'\\]+")}
REDIRECT = re.compile(r"&?[<>]+[&|-]?")
HEREDOC = re.compile(r"(?<!<)<<-?$")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=.*", re.DOTALL)
# Variables that point git at a repository or work tree of their own.
GIT_PLACE = re.compile(r"(GIT_DIR|GIT_WORK_TREE)\+?=.*", re.DOTALL)
# A word's shape (a substitution as SUBSTITUTED) when the substitution reads as commands.
COMMAND_SHAPE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*\+?=)?\0")
SUBSTITUTED = "\0"
# Shells running a script `<shell> -c <script>`, and their options taking a separate value.
SHELLS = {"bash", "sh", "zsh"}
SHELL_VALUE_OPTIONS = {"-o", "+o", "-O", "+O"}
# Operators ahead of and after a command that run it in a subshell: a pipeline, a background job.
SUBSHELL_BEFORE = {"|", "|&"}
SUBSHELL_AFTER = {"|", "|&", "&"}
# Words ahead of the command they run.
KEYWORDS = {"if", "then", "do", "else", "elif", "while", "until", "!", "{", "time", "nohup"}
# Options of timeout that take a separate value; a duration follows the options.
TIMEOUT_VALUE_OPTIONS = {"-s", "--signal", "-k", "--kill-after"}


class Unparseable(Exception):
    """Text the shell refuses to run: an unclosed quote or substitution."""


def scan(
    text: str, i: int = 0, nested: bool = False, commands: list[tuple[int, str]] | None = None
) -> tuple[list[tuple[str, bool]], int]:
    """Splits shell text from `i` into (text, is_operator) tokens; heredoc bodies drop out.

    Quoted text and substitutions stay inside their word.
    Inside `$(`, stops after its closing parenthesis.
    Returns the tokens and the index after the scanned text.
    Appends to `commands` (token index, body)
    for each word that is a substitution reading as commands.
    Raises Unparseable on an unclosed quote or substitution.
    """
    tokens, delimiters = [], []
    word, shape = [], []
    state = {"in_word": False, "quoted": False, "delimiter": False}

    def add(value: str, quoted: bool = False, shaped: str | None = None) -> None:
        word.append(value)
        shape.append(value if shaped is None else shaped)
        state["in_word"] = True
        state["quoted"] = state["quoted"] or quoted

    def drop() -> None:
        word.clear()
        shape.clear()
        state.update(in_word=False, quoted=False)

    def finish() -> None:
        if state["in_word"]:
            text = "".join(word)
            tokens.append((text, False))
            if state["delimiter"]:
                delimiters.append(text)
                state["delimiter"] = False
            found = COMMAND_SHAPE.fullmatch("".join(shape))
            body = found and substitution_body(text[len(found.group(1) or "") :])
            if body is not None and commands is not None:
                commands.append((len(tokens) - 1, body))
        drop()

    depth = 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            if text[i + 1 : i + 2] != "\n":
                add(text[i + 1 : i + 2], quoted=True)
            i += 2
        elif char == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise Unparseable("an unclosed '")
            add(text[i + 1 : end], quoted=True)
            i = end + 1
        elif char == '"' or text.startswith(("$'", '$"'), i):
            closer = text[i + 1] if char == "$" else char
            i, value, shaped = quoted(text, i + (2 if char == "$" else 1), closer)
            add(value, quoted=True, shaped=shaped)
        elif char in "$`" and (end := substitution(text, i)) is not None:
            add(text[i:end], shaped=SUBSTITUTED)
            i = end
        elif char == "#" and not state["in_word"]:
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif char == "\n":
            finish()
            tokens.append(("\n", True))
            i = heredoc_end(text, i + 1, delimiters)
            delimiters.clear()
        elif char in " \t\r":
            finish()
            i += 1
        elif char == "(":
            finish()
            end = arithmetic(text, i + 2) if text.startswith("((", i) else None
            if end is None:
                depth += 1
                tokens.append(("(", True))
                i += 1
            else:
                tokens.append(("((", True))
                i = end
        elif char == ")":
            finish()
            if nested and depth == 0:
                return tokens, i + 1
            depth -= 1
            tokens.append((")", True))
            i += 1
        elif char in OPERATOR_CHARS:
            descriptor = state["in_word"] and not state["quoted"] and "".join(word).isdigit()
            start = i
            while i < len(text) and text[i] in OPERATOR_CHARS:
                i += 1
            if text[start:i].endswith("<<") and text[i : i + 1] == "-":
                i += 1
            operator = text[start:i]
            if descriptor and REDIRECT.fullmatch(operator):
                drop()
            finish()
            tokens.append((operator, True))
            state["delimiter"] = bool(HEREDOC.search(operator))
        else:
            end = PLAIN.match(text, i)
            end = end.end() if end else i + 1
            add(text[i:end])
            i = end
    if nested:
        raise Unparseable("an unclosed $(")
    finish()
    return tokens, i


# The escapes of `$'…'` text and the characters bash reads them as;
# another escape stays as written.
ANSI_C = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}


def quoted(text: str, i: int, closer: str) -> tuple[int, str, str]:
    """Reads `"…"` (closer `"`) or `$'…'` (closer `'`) text from `i`.

    Returns the index after the closer, the text with substitutions as written,
    and its shape: the text with each substitution as SUBSTITUTED.
    """
    escapes = '"\\$`\n' if closer == '"' else None
    plain = PLAIN_QUOTED[closer]
    value, shape = [], []
    while i < len(text) and text[i] != closer:
        if run := plain.match(text, i):
            value.append(run.group())
            shape.append(run.group())
            i = run.end()
        elif text[i] == "\\" and i + 1 < len(text) and (escapes is None or text[i + 1] in escapes):
            after = text[i + 1]
            if escapes is None:
                char = ANSI_C.get(after, "\\" + after)
            else:
                char = "" if after == "\n" else after
            value.append(char)
            shape.append(char)
            i += 2
        elif closer == '"' and text[i] in "$`" and (end := substitution(text, i)) is not None:
            value.append(text[i:end])
            shape.append(SUBSTITUTED)
            i = end
        else:
            value.append(text[i])
            shape.append(text[i])
            i += 1
    if i >= len(text):
        raise Unparseable(f"an unclosed {closer}")
    return i + 1, "".join(value), "".join(shape)


def substitution(text: str, i: int) -> int | None:
    """The index after the `$((`, `$(` or backtick substitution at `i`, or None."""
    if text.startswith("$((", i):
        end = arithmetic(text, i + 3)
        if end is not None:
            return end
    if text.startswith("$(", i):
        return scan(text, i + 2, nested=True)[1]
    if text.startswith("`", i):
        i += 1
        while i < len(text) and text[i] != "`":
            i += 2 if text[i] == "\\" else 1
        if i >= len(text):
            raise Unparseable("an unclosed `")
        return i + 1
    return None


def substitution_body(word: str) -> str | None:
    """The commands of the `$(…)` or backtick substitution `word`; None for arithmetic `$((…))`."""
    if word.startswith("$((") and arithmetic(word, 3) == len(word):
        return None
    if word.startswith("$("):
        return word[2:-1]
    return word[1:-1]


def arithmetic(text: str, i: int) -> int | None:
    """The index after the `((…))` whose body starts at `i`; None unless it closes with `))`."""
    depth = 2
    while i < len(text):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i + 1 if text[i - 1] == ")" else None
        i += 1
    return None


def heredoc_end(text: str, i: int, delimiters: list[str]) -> int:
    for delimiter in delimiters:
        while i < len(text):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            line, i = text[i:end], end + 1
            if line.strip() == delimiter:
                break
    return min(i, len(text))


def simple_commands(
    tokens: list[tuple[str, bool]], commands: list[tuple[int, str]]
) -> Iterator[tuple[list[str], list[str], str]]:
    """Yields (words, substitution bodies, operator after) per simple command;
    redirection targets drop out of the words, and the operator after the last command is ""."""
    bodies = {}
    for index, body in commands:
        bodies.setdefault(index, []).append(body)
    words, inner, redirect = [], [], False
    for index, (token, is_operator) in enumerate(tokens):
        inner += bodies.get(index, [])
        if is_operator and REDIRECT.fullmatch(token):
            redirect = True
        elif is_operator:
            yield words, inner, token
            words, inner, redirect = [], [], False
        elif redirect:
            redirect = False
        else:
            words.append(token)
    yield words, inner, ""


def command_words(words: list[str]) -> tuple[list[str], bool]:
    """(the words of the command a simple command runs,
    whether a GIT_DIR or GIT_WORK_TREE assignment ahead of it moves git off its directory)."""
    placed = False
    while words:
        word = words[0]
        if ASSIGNMENT.fullmatch(word) or word in KEYWORDS:
            placed = placed or bool(GIT_PLACE.fullmatch(word))
            words = words[1:]
            continue
        if os.path.basename(word) == "env":
            words = words[1:]
            while words and words[0].startswith("-"):
                option, words = words[0], words[1:]
                if option == "--":
                    break
                if option in ("-u", "--unset") and words:
                    words = words[1:]
            continue
        if word == "exec":
            # exec [-cl] [-a name]: -a takes the rest of its cluster, else the next word.
            words = words[1:]
            while words and words[0].startswith("-"):
                option, words = words[0], words[1:]
                if option == "--":
                    break
                if option.endswith("a") and "a" not in option[1:-1] and words:
                    words = words[1:]
            continue
        elif os.path.basename(word) in ("timeout", "gtimeout"):
            words = words[1:]
            while words and words[0].startswith("-"):
                option, words = words[0], words[1:]
                if option == "--":
                    break
                if option in TIMEOUT_VALUE_OPTIONS and words:
                    words = words[1:]
        elif os.path.basename(word) == "epc" and words[1:2] == ["lock"] and "--" in words[2:]:
            # epc lock [<options>] -- <command>: options stand before the first `--`.
            words = words[words.index("--", 2) :]
        elif word == "command":
            if words[1:2] and words[1] in ("-v", "-V"):
                return [], placed
            if words[1:2] == ["-p"]:
                words = words[1:]
        else:
            break
        words = words[1:]
    return words, placed


def read_options(
    args: list[str], options: Options, first: bool = False
) -> tuple[list[tuple[str, str]], list[str]]:
    """(options, arguments) of `args`: each option as (name, value),
    a short cluster one pair per flag, `--` as ("--", "").
    With `first`, the arguments start at the first one, the words after it unread."""
    found, arguments, i = [], [], 0
    while i < len(args):
        word, i = args[i], i + 1
        if word == "--":
            found.append((word, ""))
            arguments += args[i:]
            break
        if word.startswith("--"):
            name, attached, value = word.partition("=")
            if not attached and name in options.long and i < len(args):
                value, i = args[i], i + 1
            found.append((name, value))
        elif word.startswith("-") and len(word) > 1:
            for index, flag in enumerate(word[1:], 2):
                takes_value = flag in options.short or flag in options.attached
                value = word[index:] if takes_value else ""
                if not value and flag in options.short and i < len(args):
                    value, i = args[i], i + 1
                found.append(("-" + flag, value))
                if takes_value:
                    break
        else:
            arguments.append(word)
            if first:
                arguments += args[i:]
                break
    return found, arguments


def resolve(directory: str, base: str | None) -> str | None:
    """`directory` taken from `base`; None for a variable, a substitution or an unknown base."""
    if "$" in directory or "`" in directory:
        return None
    directory = os.path.expanduser(directory)
    if not os.path.isabs(directory) and base is None:
        return None
    return os.path.normpath(os.path.join(base or "", directory))


# Words the shell expands to the folder the command runs in, or to its checkout.
RUNS_IN = {"$PWD", "${PWD}", "$(git rev-parse --show-toplevel)"}


def cd_target(args: list[str], here: str | None) -> str | None:
    args = [word for word in args if word not in ("-L", "-P", "-e", "-@", "--")]
    if not args:
        return os.path.expanduser("~")
    if args[0] in RUNS_IN:
        return here
    return None if args[0] == "-" else resolve(args[0], here)


def shell_script(args: list[str]) -> str | None:
    words = iter(args)
    for word in words:
        if word in SHELL_VALUE_OPTIONS:
            next(words, None)
        elif word.startswith("--"):
            continue
        elif word.startswith("-") and len(word) > 1:
            if "c" in word[1:]:
                return next(words, None)
        else:
            return None
    return None


def invocation(
    name: str, args: list[str], here: str | None
) -> tuple[str, list[tuple[str, str]], list[str], str | None, str | None] | None:
    """(command, options, arguments, next word, target) of a git or gh command run in `here`,
    or None.

    The command is `<name> <subcommand>`, or `<name> <subcommand> <action>` where
    RULES or SUBCOMMAND_OPTIONS names one (`git worktree add`), an alias as what it stands for;
    the options are (name, value) pairs;
    the next word is the one right after the command;
    the target is the directory it acts on, None when unknown.
    None too where an option ahead of the subcommand asks for help.
    """
    if name not in ("git", "gh"):
        return None
    found, arguments = read_options(args, {"git": GIT_OPTIONS, "gh": GH_OPTIONS}[name], first=True)
    if any(option in HELP for option, _ in found):
        return None
    target = here
    # git reads --git-dir, which names the repo, from the folder every -C leads to.
    for placing in ("-C", "--git-dir") if name == "git" else ():
        for option, value in found:
            if option == placing:
                target = here if value in RUNS_IN else resolve(value, target)
    if not arguments:
        return None
    command, rest = f"{name} {arguments[0]}", arguments[1:]
    # gh takes its options ahead of the action too: `gh pr -R <repo> view`.
    action = read_options(rest, GH_OPTIONS, first=True)[1] if name == "gh" else rest
    longer = " ".join((command, *action[:1]))
    longer = ALIASES.get(longer, longer)
    if action and (longer in SUBCOMMAND_OPTIONS or any(r.command == longer for r in RULES)):
        command, rest = longer, rest[: len(rest) - len(action)] + action[1:]
    found, arguments = read_options(rest, SUBCOMMAND_OPTIONS.get(command, Options()))
    return command, found, arguments, rest[0] if rest else None, target


def set_hooks_key(args: list[str]) -> str | None:
    """The config key, core.hooksPath or one of a hook, that `git <args>` sets for its one run."""
    for option, value in read_options(args, GIT_OPTIONS, first=True)[0]:
        key = value.partition("=")[0]
        if option == "-c" and key.lower().startswith(("core.hookspath", "hook.")):
            return key
    return None


def gh_help(args: list[str]) -> set[str]:
    """The options asking `gh <args>` for help: HELP,
    but only --help for gh repo edit and gh repo create (or new), whose -h is --homepage,
    and for gh auth, whose -h is --hostname."""
    words = read_options(args, GH_OPTIONS, first=True)[1]
    action = read_options(words[1:], GH_OPTIONS, first=True)[1][:1]
    homepage = words[:1] == ["repo"] and action in (["edit"], ["create"], ["new"])
    return {"--help"} if homepage or words[:1] == ["auth"] else HELP


def api_fields(found: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [
        (value.partition("=")[0], value.partition("=")[2])
        for option, value in found
        if option in FIELDS
    ]


def mutations(queries: Iterable[str]) -> list[str]:
    """The GraphQL texts of queries holding a mutation,
    their strings emptied and their comments removed."""
    bare = (
        GRAPHQL_TEXT.sub(lambda text: "" if text.group().startswith("#") else '""', query)
        for query in queries
    )
    return [query for query in bare if MUTATION.search(query)]


def api_mutations(found: list[tuple[str, str]]) -> list[str]:
    """mutations of the text of a `gh api graphql` request."""
    return mutations(value for name, value in api_fields(found) if name == "query")


def api_method(found: list[tuple[str, str]]) -> str:
    method = next(
        (value for option, value in reversed(found) if option in ("-X", "--method")), None
    )
    if method is not None:
        return method.removeprefix("=").upper()
    return "POST" if options_named(found, FIELDS + ("--input",)) else "GET"


def gh_words(args: list[str]) -> tuple[str, str, list[str]]:
    """(group, action, every word after the group) of `gh <args>`,
    the group by its full name; "" for a missing one."""
    group, *rest = read_options(args, GH_OPTIONS, first=True)[1] or [""]
    action = "".join(read_options(rest, GH_OPTIONS, first=True)[1][:1])
    return GH_SHORT.get(group, group), action, rest


def gh_write(args: list[str]) -> str | None:
    """The form of `gh <args>` writing to the host, as the words naming it after gh;
    None for a read.
    A write: a GraphQL mutation, a `gh api` request besides a GET, a subcommand of GH_WRITES.
    """
    group, action, rest = gh_words(args)
    if group in GH_LOCAL:
        return None
    if group == "api":
        found, arguments = read_options(rest, GH_API_OPTIONS)
        if arguments[:1] == ["graphql"]:
            return "api graphql mutation" if api_mutations(found) else None
        method = api_method(found)
        if method == "GET":
            return None
        return (
            f"api -X {method}"
            if options_named(found, ("-X", "--method"))
            else f"api {options_named(found, FIELDS + ('--input',))}"
        )
    writes = WORKFLOW_WRITES if group == "workflow" else GH_WRITES
    return f"{group} {action}" if action in writes else None


def gh_read(args: list[str]) -> bool:
    """Whether `gh <args>` is known to only read the host.
    False also for a command that gh_write does not know as a write,
    such as one of an extension, or a GraphQL query that gh reads from a file."""
    group, action, rest = gh_words(args)
    if group == "api":
        found, path = read_options(rest, GH_API_OPTIONS)
        if path[:1] != ["graphql"]:
            return api_method(found) == "GET"
        queries = [value for name, value in api_fields(found) if name == "query"]
        in_file = options_named(found, ("--input",)) or any(q.startswith("@") for q in queries)
        return bool(queries) and not in_file and not api_mutations(found)
    return (
        group in GH_READ_GROUPS
        and action in GH_READS
        or not GH_READ_COMMANDS.isdisjoint((group, f"{group} {action}"))
    )


def gh_unknown(args: list[str]) -> str | None:
    """The group of `gh <args>`, or "api graphql", where gh_write does not know it as a write
    and it is not known to leave the host as it is."""
    group, action, rest = gh_words(args)
    words = read_options(rest, GH_OPTIONS)[1]
    if gh_read(args) or gh_write(args) or not words:
        return None
    if group == "api":
        return "api graphql"
    # A read of a group within a group too: `gh repo deploy-key list`.
    if not GH_READS.isdisjoint(words[:2]) or not GH_LOCAL.isdisjoint((group, f"{group} {action}")):
        return None
    return group


def unknown_line(form: str) -> str:
    """The refusal of the command that gh_unknown names form, for want of the agents' login."""
    from . import agent
    from . import provider

    hint = f"; to read, {QUERY_FIX}" if form == "api graphql" else ""
    return f"gh {form} {MAY_WRITE_REASON}; {provider.login_fix(agent.SETUP)}{hint}"


class Checkouts:
    """The kind of checkout per directory: the layout's primary, feature, peer or task;
    OTHER for a linked worktree of a workspace repo outside the workspace folder,
    and for a folder of a workspace whose epicycle.json cannot be read, its error kept in warnings,
    unless a primary checkout holds the folder;
    OUTSIDE for another workspace directory;
    None elsewhere: for an unknown directory,
    and in and below a new repo a `git init` or `git clone` of the command makes.
    A `git init` of an existing checkout, or above one, leaves that checkout its kind.
    A directory not yet created takes its nearest existing ancestor's kind."""

    def __init__(self) -> None:
        # The session's folder, None until the payload is read.
        self.session: str | None = None
        self.cache = {}
        self.warnings = []
        # Directories made repos by an earlier `git init` or `git clone` in the command.
        self.initialized = []
        # Whether one of them is in a folder that cannot be told, such as a variable's.
        self.initialized_unknown = False
        # Directory -> whether its workspace's agents have an identity.
        self.identities = {}

    def __call__(self, directory: str | None) -> str | None:
        if directory is None:
            return None
        directory = os.path.abspath(directory)
        found = self.existing(directory)
        made = [
            repo
            for repo in self.initialized
            if directory == repo or directory.startswith(repo.rstrip(os.sep) + os.sep)
        ]
        if made:
            # A new repo: the checkout already holding the directory, if any, sits above it.
            root = layout.checkout_root(found)
            if root is None or any(root in Path(os.path.realpath(repo)).parents for repo in made):
                return None
        return self.kind(found)

    def of_session(self) -> str | None:
        """The kind of the session's folder, whatever the command makes there."""
        return self.kind(self.existing(self.session)) if self.session else None

    @staticmethod
    def existing(directory: str) -> Path:
        found = Path(directory)
        while not found.is_dir() and found != found.parent:
            found = found.parent
        return found

    def kind(self, found: Path) -> str | None:
        if str(found) not in self.cache:
            try:
                self.cache[str(found)] = self.read(found)
            except layout.LayoutError as error:
                if str(error) not in self.warnings:
                    self.warnings.append(str(error))
                checkout = layout.checkout_root(found)
                primary = checkout is not None and layout.is_primary(checkout)
                self.cache[str(found)] = "primary" if primary else OTHER
        return self.cache[str(found)]

    def identified(self, directory: str) -> bool:
        if directory not in self.identities:
            from . import agent

            self.identities[directory] = agent.has_identity(directory)
        return self.identities[directory]

    @staticmethod
    def read(directory: str | Path) -> str | None:
        place = layout.locate(directory)
        if place is None:
            checkout = layout.checkout_root(directory)
            return OTHER if checkout and layout.stray_workspace(checkout) else None
        return place.kind or OUTSIDE


def judge(
    words: list[str], here: str | None, stack: tuple[str | None, ...], checkouts: Checkouts
) -> tuple[str | None, str | None, tuple[str | None, ...]]:
    """(the reason to block the simple command `words` run in `here` with the pushd stack `stack`,
    or None; the directory the commands after it run in; the stack after it)."""
    words, placed = command_words(words)
    if not words:
        return None, here, stack
    name = os.path.basename(words[0])
    if name == "cd":
        return None, cd_target(words[1:], here), stack
    # `pushd <dir>` and `popd` keep a stack of directories;
    # a popd on an empty stack fails and stays;
    # their other forms rotate the stack, unknown.
    args = [word for word in words[1:] if word != "--"]
    if name == "pushd":
        if len(args) == 1 and not args[0].startswith(("-", "+")):
            return None, resolve(args[0], here), stack + (here,)
        return None, None, ()
    if name == "popd":
        if args:
            return None, None, ()
        return (None, stack[-1], stack[:-1]) if stack else (None, here, stack)
    runs_in = None if placed else here
    if name in SHELLS:
        script = shell_script(words[1:])
        return (None if script is None else check(script, runs_in, checkouts)), here, stack
    parsed = invocation(name, words[1:], runs_in)
    if parsed is None:
        return None, here, stack
    command, found, arguments, following, target = parsed

    def place(reason: str = "") -> str | None:
        """The kind of checkout the rules hold in, None where they pass:
        the target's, and for a gh command that acts on the host the session's first.
        A rule whose reason is SKIPS_HOOKS holds for a target in a variable as in the session's
        folder, unless the command made a repo in such a folder."""
        kind = checkouts(target)
        if name == "gh" and command not in GH_CHECKOUTS:
            return checkouts.of_session() or kind
        if reason == SKIPS_HOOKS and target is None and not placed:
            return None if checkouts.initialized_unknown else checkouts.of_session()
        return None if kind == OUTSIDE else kind

    def inside(kind: str | None) -> str:
        return f" in {KIND_NAMES[kind]}" if kind and target is not None else ""

    def hook_fix(option: str) -> str:
        if target is not None:
            return HOOK_FIX
        return f"the folder is unknown, so leave out `{option}` or write out the folder's path"

    options = {option for option, _ in found}
    if options & (gh_help(words[1:]) if name == "gh" else HELP):
        return None, here, stack
    if command in ("git init", "git clone"):
        made = arguments[-1] if arguments else "."
        if command == "git clone" and len(arguments) == 1:
            made = re.split("[/:]", made.rstrip("/"))[-1].removesuffix(".git")
        initialized = resolve(made, target)
        if initialized is None:
            checkouts.initialized_unknown = True
        else:
            checkouts.initialized.append(initialized)
    hooks_key = set_hooks_key(words[1:]) if command in HOOK_COMMANDS else None
    if hooks_key:
        kind = place(SKIPS_HOOKS)
        if kind:
            named = f"git -c {hooks_key}{inside(kind)} {SKIPS_HOOKS}"
            return f"{named}; {hook_fix(f'-c {hooks_key}')}", here, stack
    for rule in RULES:
        if rule.command != command or options.intersection(rule.unless) or following in rule.allow:
            continue
        if rule.words:
            word = next(
                (
                    word
                    for word in rule.words
                    if (word in options if word.startswith("-") else arguments[:1] == [word])
                ),
                None,
            )
            if word is None:
                continue
            named = f"{command} {word}"
        else:
            named = (
                f"{command} {following}"
                if rule.allow and following and not following.startswith("-")
                else command
            )
        kind = place(rule.reason)
        if rule.where != ANYWHERE and (
            not kind or rule.where == FAST_FORWARD and kind not in FAST_FORWARD_KINDS
        ):
            continue
        if rule.match:
            form = rule.match(found, arguments, target, checkouts)
            if form is None:
                continue
            named = f"{command} {form}" if form else named
        fix = rule.fix if isinstance(rule.fix, str) else rule.fix.get(kind, rule.fix[OTHERWISE])
        if rule.reason == SKIPS_HOOKS:
            fix = hook_fix(named.removeprefix(f"{command} "))
        if rule.match is changes_branch and not named.startswith("git checkout -"):
            fix += "; if you meant a path, put `--` before it"
        where = inside(kind) if name == "git" and rule.where != ANYWHERE else ""
        return f"{named}{where} {rule.reason}; {fix}", here, stack
    form = gh_write(words[1:]) if name == "gh" else None
    unknown = gh_unknown(words[1:]) if name == "gh" else None
    folder = target if checkouts(target) else checkouts.session
    if (form or unknown) and folder and place() and not checkouts.identified(folder):
        if unknown:
            return unknown_line(unknown), here, stack
        from . import agent
        from . import provider

        return f"gh {form} {NO_APP_REASON}; {provider.login_fix(agent.SETUP)}", here, stack
    return None, here, stack


def check(command: str, cwd: str | None, checkouts: Checkouts) -> str | None:
    """The reason to block `command` run in `cwd` (None when unknown), or None.
    Text the shell refuses to run passes.
    Commands written to evade the guard are out of scope;
    the remote's ruleset and PR review are the backstop.
    """
    commands = []
    try:
        tokens = scan(command, commands=commands)[0]
    except Unparseable:
        return None
    here, stack, scopes, before = cwd, (), [], ""
    for words, bodies, operator in simple_commands(tokens, commands):
        for body in bodies:
            reason = check(body, here, checkouts)
            if reason:
                return reason
        reason, after, stack_after = judge(words, here, stack, checkouts)
        if reason:
            return reason
        if before not in SUBSHELL_BEFORE and operator not in SUBSHELL_AFTER:
            here, stack = after, stack_after
        before = operator
        if operator == "(":
            scopes.append((here, stack))
        elif operator == ")" and scopes:
            here, stack = scopes.pop()
    return None


NAME = "epc guard"
WARNING = (
    "{name}: {error}; until that is fixed, "
    "the rules for feature worktrees, task worktrees and peers do not apply"
)
USAGE = "usage: {name} < <PreToolUse payload>"


class Refusal(Exception):
    """The guard cannot read its input; it blocks."""


def read_payload(args: list[str], stdin: BinaryIO) -> tuple[str, str]:
    """(cwd, command) from a PreToolUse payload on stdin."""
    if args:
        raise Refusal(USAGE.format(name=NAME))
    try:
        payload = json.loads(stdin.read())
    except ValueError as error:
        raise Refusal(f"the payload is not JSON ({error})")
    if not isinstance(payload, dict):
        raise Refusal("the payload is not a JSON object")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        raise Refusal("tool_input is not a JSON object")
    command = tool_input.get("command")
    if not isinstance(command, str):
        raise Refusal("tool_input.command is not a string")
    cwd = payload["cwd"] if "cwd" in payload else os.getcwd()
    if not isinstance(cwd, str) or not cwd:
        raise Refusal("cwd is not a directory name")
    return cwd, command


def in_gone_folder() -> bool:
    try:
        os.getcwd()
    except FileNotFoundError:
        return True
    return False


def gone_reason(args: list[str], stdin: BinaryIO) -> str:
    """The reason to block any command while the current folder is gone."""
    from . import environment
    from . import style

    pwd = environment.copy().get("PWD", "")
    folders = [pwd]
    try:
        folders.insert(0, read_payload(args, stdin)[0])
    except (Refusal, FileNotFoundError):
        pass
    # The folder of PWD can exist: it was made again. One of the input may be another folder.
    gone = next((folder for folder in folders if folder and not os.path.isdir(folder)), pwd)
    named = f" {style.escaped(gone)}" if gone else ""
    return (
        f"the session's folder{named} is gone; ask the user to start a new session in the workspace"
    )


def main(args: list[str], stdin: BinaryIO) -> int:
    """The hook's exit status: 0 allows the command, 2 blocks it with the reason on stderr."""
    checkouts = Checkouts()
    try:
        if in_gone_folder():
            reason = gone_reason(args, stdin)
        else:
            cwd, command = read_payload(args, stdin)
            checkouts.session = os.path.abspath(cwd)
            reason = check(command, checkouts.session, checkouts)
    except Refusal as error:
        reason = f"the guard cannot read its input ({error})"
    except Exception as error:
        said = " ".join(f"{type(error).__name__}: {error}".split())
        reason = f"the guard failed ({said})"
    for error in checkouts.warnings:
        print(WARNING.format(name=NAME, error=error), file=sys.stderr)
    if reason:
        print(f"Blocked by {NAME}: {reason}.", file=sys.stderr)
        return 2
    return 0
