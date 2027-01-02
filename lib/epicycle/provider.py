"""The code host, reached through its REST API and its CLI."""

from __future__ import annotations

import base64
import contextlib
import datetime
import enum
import fnmatch
import functools
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from functools import partial
from typing import Optional

from epicycle import environment
from epicycle import layout
from epicycle import lock
from epicycle import style
from epicycle.body import normalised
from epicycle.git import read_git

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Generator
    from collections.abc import Iterable
    from collections.abc import Mapping
    from collections.abc import Sequence
    from email.message import Message
    from http.client import HTTPMessage
    from pathlib import Path
    from typing import IO
    from typing import Any
    from urllib.request import OpenerDirector
    from urllib.request import Request

    from epicycle import agent

    Decode = Callable[[bytes], Any]  # reads the answer's body

WRITES = 3
# The references of the edits that overwrote another writer's or went unchecked;
# bin/epc's exit status reads it.
UNSETTLED: list[str] = []
TIMEOUT = 30
# gh can wait for the system's keychain to be unlocked.
GH_TIMEOUT = 200
# The source of a token that gh gave.
GH_SOURCE = "`gh auth token`"
LOOKUPS = 8
# Seconds a head with no checks and a workflow file stays pending, from the latest of its commit,
# the PR's creation, each reopening and the push of the head.
QUIET = 600
# The most lines of a job's log that epc gives, and the most characters of one of them.
LOG_LINES, LOG_WIDTH = 300, 2000
# The variables that give gh a github.com token in place of its stored login.
TOKEN_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN")
STAMP = "%Y-%m-%dT%H:%M:%SZ"
# The host's least wait after a rate limit that names no time, in seconds.
UNNAMED = 60
# (A list of closed PRs' first URL, the default branch's commit) ->
# (its entries read, the next page's URL or None):
# each page is read once a command until a fetch moves the branch,
# a plan of epc next starting afresh.
MERGED: dict[tuple[str, str], tuple[list[Any], str | None]] = {}
STATUSES = ("Draft", "Backlog", "Todo", "In progress", "In review", "Done")
# An author's trust level: core directs work, team informs it, community offers input.
CORE, TEAM, COMMUNITY = "core", "team", "community"


class State(enum.StrEnum):
    """The state of a check."""

    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Ref:
    """An issue or PR as a name gives it; repo is empty where the name has none."""

    repo: str  # owner/repo
    number: int

    def __str__(self) -> str:
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class Details:
    repo: str  # owner/repo
    number: int
    kind: str  # pr or issue
    state: str  # open, draft, closed or merged
    author: str
    title: str
    body: str
    assignees: tuple[str, ...]
    base: str  # a PR's base branch; empty for an issue
    head: str  # a PR's head branch; empty for an issue
    fork: bool  # a PR whose head lives in another repo
    sha: str = ""  # a PR's head commit; empty for an issue, or a PR read from the issues list
    base_sha: str = ""  # the base commit the host records for a PR; empty where sha is
    merge_commit_sha: str = ""  # a merged PR's last commit on its base; else empty
    created: str = ""  # ISO 8601 UTC
    closed: str = ""  # when it closed or merged, ISO 8601 UTC; empty while open
    dropped: bool = False  # an issue closed as not planned or as a duplicate
    id: int = 0  # an issue's id on the host, which its sub-issue calls take; 0 for a PR read from its pulls entry
    status: str = ""  # an issue's status, of STATUSES or past them; empty where the host gives none
    node: str = ""  # a PR's GraphQL node id; empty for an issue, or a PR read from the issues list
    association: str = (
        ""  # the author's relation to the repo, the host's author_association: OWNER, NONE, …
    )
    # Whether a PR conflicts with its base, from its own read:
    # None where the host has yet to judge it and in a list's entry.
    conflicts: bool | None = field(default=None, compare=False)
    updated: str = field(default="", compare=False)  # the last change, ISO 8601 UTC
    # The owner/repo of a PR's head; empty where head is, and for a deleted fork.
    head_repo: str = field(default="", compare=False)
    # That repository's id; 0 where head is empty, and for a deleted fork.
    head_id: int = field(default=0, compare=False)
    # (owner/repo, number) of the issue whose sub-issue it is
    parent: tuple[str, int] | None = None
    subs: int = 0  # how many sub-issues an issue has, closed ones included
    completed_subs: int = 0  # how many of them the host counts as completed
    url: str = field(default="", compare=False)  # the item's page
    labels: tuple[str, ...] = field(default=(), compare=False)
    type: str = field(default="", compare=False)  # an issue's type; empty where it has none
    # Who a PR asks for a review: logins, and teams as <org>/<slug>.
    asked: tuple[str, ...] = field(default=(), compare=False)
    # A PR's count of commits, changed files and lines, from its own read:
    # None for an issue and in a list's entry.
    commits: int | None = field(default=None, compare=False)
    changed_files: int | None = field(default=None, compare=False)
    added: int | None = field(default=None, compare=False)
    removed: int | None = field(default=None, compare=False)
    milestone: str = field(default="", compare=False)  # its title; empty where it has none

    @property
    def reference(self) -> str:
        return str(Ref(self.repo, self.number))

    @property
    def key(self) -> tuple[str, int]:
        return self.repo.lower(), self.number


@dataclass(frozen=True)
class Filters:
    """Which items of a repo a list gives; None and empty leave a field open."""

    kind: str  # pr or issue
    state: str = "open"  # open, draft, closed, merged or all
    labels: tuple[str, ...] = ()  # each of them is on the item
    author: str | None = None
    assignee: str | None = None
    words: tuple[str, ...] = ()  # each of them is in the title or the description
    base: str | None = None
    head: str | None = None  # a PR's head branch, in the repo or in a fork

    def meets(self, item: Details) -> bool:
        """Logins, labels and words match in any case, branches in their own.
        The open state has drafts, and the closed state no merged PR."""
        states = {"open": ("open", "draft"), "all": ("open", "draft", "closed", "merged")}
        text = f"{item.title}\n{item.body}".casefold()
        return (
            item.kind == self.kind
            and item.state in states.get(self.state, (self.state,))
            and {label.casefold() for label in self.labels}
            <= {label.casefold() for label in item.labels}
            and (self.author is None or self.author.casefold() == item.author.casefold())
            and (
                self.assignee is None
                or self.assignee.casefold() in (login.casefold() for login in item.assignees)
            )
            and all(word.casefold() in text for word in self.words)
            and self.base in (None, item.base)
            and self.head in (None, item.head)
        )


@dataclass(frozen=True)
class Part:
    kind: str  # comment, review or review comment
    author: str
    time: str  # ISO 8601 UTC
    body: str
    note: str  # a review's verdict, a review comment's file and line; else empty
    association: str = ""  # the author's relation to the repo, as Details.association
    id: int = 0  # a review comment's id; else 0
    reply_to: int = 0  # the id of the thread's first comment, for a review comment replying in it
    host_id: int = 0  # the id of the comment or review, of any kind


@dataclass(frozen=True)
class Event:
    kind: str  # the host's event name: closed, reopened, merged, assigned, renamed, …
    time: str  # ISO 8601 UTC
    rename: tuple[str, ...] = ()  # a renamed event's (old title, new title)
    # The actor's login: an assignment's assigner; [bot] ends a bot's; ghost for a deleted account.
    actor: str = ""


@dataclass(frozen=True)
class Edit:
    time: str  # ISO 8601 UTC
    editor: str  # the editor's login, a bot's ending in [bot]; ghost for a deleted account
    body: str


@dataclass(frozen=True)
class TextEdit:
    field: str  # title or description, of an item
    editor: str  # as Edit.editor
    time: str  # ISO 8601 UTC


@dataclass(frozen=True)
class Check:
    name: str
    # GitHub's word: the status of a run that has not ended, else the run's conclusion
    # or the commit status's state; empty where GitHub gives none.
    result: str
    state: State
    time: str  # when it finished; empty while pending
    suite: int = 0  # the check suite of a check run; 0 for a commit status
    app: int = 0  # the app of GitHub Actions, for a check run of it; else 0
    started: str = ""  # when a check run started
    link: str = ""  # the page of the check; empty where GitHub gives none
    job: int = 0  # the job of a check run of GitHub Actions, which has the log; else 0
    run: int = 0  # the id of the workflow run that the Check stands for; else 0

    @property
    def holds(self) -> bool:
        """Whether a gate holds on the check."""
        return self.state in (State.FAILED, State.CANCELLED)

    @property
    def shown(self) -> str:
        """result as a line gives it."""
        return self.result or "without a result"


@dataclass(frozen=True)
class Passing:
    """The checks of GitHub Actions that passed on each of the judged merged PRs."""

    checks: tuple[tuple[str, int], ...]  # (name, app), by name
    judged: int
    others: tuple[str, ...]  # the other check runs of the PR merged last, by name


@dataclass(frozen=True)
class Checks:
    head: str
    runs: tuple[Check, ...]
    verdict: str  # pending, failed, passed or conflicting
    workflows: tuple[str, ...]  # the workflow files of a head with no checks
    # When the last check finished, a head with none passed, or its conflict began; else empty.
    finished: str
    # Whether they are the PR's full check (review.head_checks).
    counted: bool = False
    # What could not be read of the checks (review.whole_checks), and why:
    # the configuration of the head, the workflow runs, or both.
    unread: str = ""
    # Whether unread has the configuration, so that the PR's full check is unknown.
    unconfigured: bool = False
    local: bool = True  # whether `epc feature check` has a check to run on the head

    def described(self) -> str:
        if self.runs:
            return listed(self.runs)
        if not self.workflows:
            return "none; the head has no workflow file"
        files = style.escaped(f"; workflows {', '.join(self.workflows)}")
        waited = {"pending": "none so far", "conflicting": "none"}
        return waited.get(self.verdict, f"none in {QUIET // 60} minutes") + files


@dataclass(frozen=True)
class Team:
    number: int  # 0 until the host makes the team
    slug: str
    name: str


@dataclass(frozen=True)
class Change:
    """A write of `epc doctor --fix`, which makes only those whose line the user agreed to."""

    line: str
    request: tuple[str, str, dict[str, Any]]  # (method, URL, body)
    recommended: bool = False  # else it sets a limit on the agents


def listed(runs: Iterable[Check]) -> str:
    return style.escaped(", ".join(f"{run.name} {run.shown}" for run in runs))


# {check suite: (series, run number, the run as a Check)} of a head's workflow runs, a series being
# the (workflow, event, head branch, head repository) within which a later run replaces
# an earlier one.
# Two PRs of one branch share a series: a run does not always name its PR.
Placed = dict[int, tuple[tuple[int, str, str, int], int, Check]]


def standing_runs(
    runs: tuple[Check, ...], workflow_runs: Callable[[], Placed]
) -> tuple[Check, ...]:
    """runs less each one that a run of its name in a later run of its series replaces;
    a skipped run replaces none.
    A cancelled run counts as pending while a later run of its series is pending
    and has no run of its name so far, as where a workflow cancels its run in progress.
    workflow_runs is read only where a run was cancelled
    or a failed run shares its name with a run of another suite."""
    suites: dict[str, set[int]] = {}
    for run in runs:
        suites.setdefault(run.name, set()).add(run.suite)
    if not any(
        run.state == State.CANCELLED or run.state == State.FAILED and len(suites[run.name]) > 1
        for run in runs
    ):
        return runs
    placed = workflow_runs()
    newest: dict[tuple[str, tuple[int, str, str, int]], int] = {}
    for run in runs:
        if run.suite in placed and run.state != State.SKIPPED:
            series, number, _ = placed[run.suite]
            newest[run.name, series] = max(number, newest.get((run.name, series), 0))

    def stands(run: Check) -> bool:
        if run.suite not in placed:
            return True
        series, number, _ = placed[run.suite]
        return number >= newest.get((run.name, series), 0)

    def awaited(run: Check) -> Check:
        if run.state != State.CANCELLED or run.suite not in placed:
            return run
        (series, number, _), held = placed[run.suite], suites[run.name]
        for suite, (other, later, found) in placed.items():
            if (
                other == series
                and later > number
                and found.state == State.PENDING
                and suite not in held
            ):
                return replace(found, name=run.name)
        return run

    return tuple(awaited(run) for run in runs if stands(run))


def unreported(
    runs: tuple[Check, ...], workflow_runs: tuple[Check, ...], placed: Placed
) -> tuple[Check, ...]:
    """The standing workflow_runs that are pending or failed, each as a Check,
    where no check among runs, those of the same head, says so for it."""

    def said(found: Check) -> bool:
        if found.state != State.PENDING and not found.holds:
            return True
        return any(
            run.suite == found.suite
            and (run.state == State.PENDING if found.state == State.PENDING else run.holds)
            for run in runs
        )

    return tuple(run for run in standing_runs(workflow_runs, lambda: placed) if not said(run))


def ran(sha: str, runs: tuple[Check, ...]) -> Checks:
    """The Checks of a head with runs."""
    if any(run.state == State.PENDING for run in runs):
        return Checks(sha, runs, "pending", (), "")
    verdict = "failed" if any(run.holds for run in runs) else "passed"
    return Checks(sha, runs, verdict, (), max(run.time for run in runs))


def quiet_until(began: str) -> str:
    return (datetime.datetime.strptime(began, STAMP) + datetime.timedelta(seconds=QUIET)).strftime(
        STAMP
    )


def waited(headers: Mapping[str, str] | Message[str, str]) -> tuple[float, str] | None:
    """(seconds, the host's time they end) that an answer's headers name: Retry-After,
    else the reset time of an empty limit.
    Counted from the answer's Date, so the local clock's offset from the host's cancels;
    at least 0."""
    import email.utils

    def epoch(text: str) -> float | None:
        try:
            return email.utils.parsedate_to_datetime(text).timestamp()
        except (TypeError, ValueError):
            return None

    now = epoch(headers.get("Date") or "") or time.time()
    retry, reset = headers.get("Retry-After"), headers.get("X-RateLimit-Reset") or ""
    at = None
    if retry is not None:
        at = now + float(retry) if retry.strip().isdigit() else epoch(retry)
    elif headers.get("X-RateLimit-Remaining") == "0" and reset.isdigit():
        at = int(reset)
    if at is None:
        return None
    wait = max(at - now, 0)
    until = datetime.datetime.fromtimestamp(now + wait, datetime.timezone.utc)
    return wait, until.strftime(STAMP)


def origin(url: str) -> tuple[str, str | None, int | None]:
    """(scheme, host, port) of url, the port its scheme's default where url names none.
    Raises ValueError for a url that does not parse."""
    parts = urllib.parse.urlsplit(url)
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, parts.hostname, port


@functools.cache
def opener(follow: bool) -> OpenerDirector:
    """Opens requests as urlopen does; a redirect to another origin goes without the token.
    A redirect of a write, or any without follow, raises the HTTPError of its status."""
    import urllib.request

    class Redirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(
            self,
            req: Request,
            fp: IO[bytes],
            code: int,
            msg: str,
            headers: HTTPMessage,
            newurl: str,
        ) -> Request | None:
            # urllib sends a redirected POST on as a GET, whose answer would pass as the write's.
            if not follow or req.get_method() != "GET":
                return None
            found = super().redirect_request(req, fp, code, msg, headers, newurl)
            # A proxy changes req.host and leaves req.full_url.
            if found is not None and origin(found.full_url) != origin(req.full_url):
                found.remove_header("Authorization")
            return found

    return urllib.request.build_opener(Redirects)


# The status of an item that is under another number or repo now.
TRANSFERRED = 301


# The host's statuses for a repo that has another name or owner now.
MOVED = (301, 302, 303, 307, 308)


# The remotes to correct for a moved repo that a workspace lists.
LISTED_REMOTES = f"its remote in the workspace's {layout.CONFIG} and in its checkout"


def moved(repo: str, remotes: str = "its remote") -> str:
    """The message for a repo with another name or owner now; remotes: what to correct."""
    return f"{repo} moved to another name or owner; correct {remotes}"


def item_moved(repo: str) -> str:
    """The message for a redirected write to an issue of repo,
    which the host gives for a transferred issue and for a moved repo."""
    return (
        f"the issue moved to another repo, or {repo} to another name or owner; "
        "open the issue on GitHub, and correct the remote only if the repo moved"
    )


def hide(text: str, secrets: Iterable[str]) -> str:
    """text without the secrets of its request, each as it is or quoted for a URL."""
    for secret in secrets:
        for form in (secret, urllib.parse.quote(secret, safe="")):
            text = text.replace(form, "<secret>")
    return text


def refusal_reason(detail: str, secrets: Sequence[str] = ()) -> str:
    """Why the host refused a request, from detail, the answer's body:
    its message, then those of its errors; empty where it has none.
    secrets: what hide leaves out."""
    try:
        data = json.loads(detail)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(data, dict):
        return ""
    errors = data.get("errors")
    entries = errors if isinstance(errors, list) else [errors]
    said = [entry.get("message") if isinstance(entry, dict) else entry for entry in entries]
    texts = [
        hide(text, secrets).strip().rstrip(".")
        for text in (data.get("message"), *said)
        if isinstance(text, str)
    ]
    first, *rest = list(dict.fromkeys(filter(None, texts))) or [""]
    return f"{first}: {'; '.join(rest)}" if rest else first


class HostError(Exception):
    """An error's text is one line, with what the host wrote escaped.
    status: the HTTP status, None without one; 429 where limited.
    sent: the status that the host sent, ahead of the failure of gh where a renewal failed.
    detail: the answer's body.
    headers: the answer's headers.
    limited: a 429, or a 403 whose headers or body name a rate limit.
    wait, until: as waited gives them; where the answer names no time,
    UNNAMED for a limit and 0 else, and empty.
    reason: why the host refused, which the message appends.
    note: what the message appends last: the limit, else refused, the fix."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        detail: str = "",
        headers: Mapping[str, str] | Message[str, str] | None = None,
        refused: str = "",
        reason: str = "",
    ) -> None:
        super().__init__(style.escaped(message))
        self.reason = style.escaped(reason)
        self.sent, self.detail, self.headers = status, detail, headers or {}
        self.limited = status == 429 or (
            status == 403
            and (
                self.headers.get("X-RateLimit-Remaining") == "0"
                or "Retry-After" in self.headers
                or "rate limit" in detail.lower()
            )
        )
        self.status = 429 if self.limited else status
        self.wait, self.until = waited(self.headers) or (UNNAMED if self.limited else 0, "")
        until = f" until {self.until}" if self.until else ""
        self.note = f"rate limit reached{until}" if self.limited else refused

    @property
    def lasting(self) -> bool:
        """Whether a rerun gets the same refusal."""
        return self.status in (TRANSFERRED, 403, 404, 410)

    @property
    def unanswered(self) -> bool:
        """Whether a write that failed so may have been made:
        the host sent no answer, one that cannot be read, or a server error."""
        return self.status is None or self.status >= 500

    @property
    def standing(self) -> bool:
        """Whether the refusal stays until someone acts.
        A 401 does: the user's login stays refused until they log in again."""
        return self.lasting or self.status == 401

    def __str__(self) -> str:
        message = super().__str__()
        # The status line can be the reason too, as `404 Not Found`.
        if self.reason and not message.startswith(f"{self.sent} {self.reason} from "):
            message += f": {self.reason}"
        return message if self.note in message else f"{message}: {self.note}"

    def without_url(self) -> str:
        """The status, the host's reason and the note, for a request whose URL has a secret."""
        said = f"{self.sent} {self.reason}".strip()
        return style.escaped(f"{said}: {self.note}" if self.note else said)


class Refused(HostError):
    """A failure that epc itself decides and that a second request does not change:
    a request it refuses to send, or an answer it cannot use."""

    @property
    def unanswered(self) -> bool:
        return False

    @property
    def lasting(self) -> bool:
        return True


class Hidden(HostError):
    """The host left out what it shows only to an admin."""


class NoGraphQL(HostError):
    """The proxy of a cloud session refuses GraphQL."""


class NotAssigned(HostError):
    """The host left the login out of an assignment, as it does for each issue of the repo."""


@contextlib.contextmanager
def item_lock(reference: str) -> Generator[None]:
    """lock.alone of the item; its lock.Refusal is a HostError,
    so a command past its first write warns and names its rerun."""
    try:
        with lock.alone("item", reference):
            yield
    except lock.Refusal as error:
        raise HostError(str(error)) from None


def overwrote(reference: str) -> None:
    """Prints that the edit of reference stands over another writer's change, and marks the run.
    No error: the command's later steps still run, and a rerun could make the edit twice."""
    print(
        f"epc: {reference}: this command's edit overwrote another writer's; "
        f"restore that one from the edit history of {reference}",
        file=sys.stderr,
        flush=True,
    )
    UNSETTLED.append(reference)


def unverified(reference: str, why: object) -> None:
    """Prints that the edit of reference stands unchecked, and marks the run, as overwrote."""
    print(
        f"epc: {reference}: cannot check whether this command's edit overwrote another writer's: {why}; "
        f"check the edit history of {reference}",
        file=sys.stderr,
        flush=True,
    )
    UNSETTLED.append(reference)


def scopes(header: str) -> list[str]:
    return [scope.strip() for scope in header.split(",") if scope.strip()]


def includes(held: Sequence[str], scope: str) -> bool:
    """Whether the scopes held give scope, by itself or by a scope that includes it."""
    level, _, area = scope.partition(":")
    # "repo:status" is part of "repo", and "read:org" of "write:org" and "admin:org".
    wider = {scope, level}
    if level in ("read", "write"):
        wider |= {area, f"admin:{area}"}
    if level == "read":
        wider.add(f"write:{area}")
    if scope in ("public_repo", "repo_deployment", "security_events"):
        wider.add("repo")
    return not wider.isdisjoint(held)


CLOUD_SESSIONS = "https://github.com/astralarium/epicycle#cloud-sessions"


def login_fix(fix: str, account: str | None = None, to_user: bool = False) -> str:
    """The fix of a missing identity, login or token: fix,
    but in a cloud session, where no login can be made, the setup of its account."""
    if not environment.REMOTE_SESSION.read():
        return fix
    named = f" {account}" if account else ""
    follow = f"follow Cloud sessions in the README, {CLOUD_SESSIONS}"
    return (
        f"this cloud session is not connected as the agents' account{named}; "
        f"{style.ask(follow, to_user)}"
    )


class GitHub:
    name = "GitHub"
    # An origin URL on github.com, to match in full; the group is owner/repo.
    URL = re.compile(
        r"(?:(?:https://)?(?:[^/@]+@)?github\.com/|(?:[^/@:]+@)?github\.com:"
        r"|ssh://(?:[^/@]+@)?(?:github\.com(?::22)?|ssh\.github\.com:443)/)"
        rf"({layout.OWNER_REPO})(?<!\.git)(?:\.git)?/?"
    )
    # API statuses meaning the token or the repo is wrong; a rate-limited 403 is none of them.
    FATAL = (401, 403, 404, 410, 422)

    # The names of an item without a URL: <n>, #<n> and <owner>/<repo>#<n>.
    NAME = re.compile(r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#|#)?([0-9]+)")

    # The state of each word of a run or a status that has ended; any other word has failed.
    CHECK_STATES = {
        "success": State.PASSED,
        "neutral": State.PASSED,
        "failure": State.FAILED,
        "error": State.FAILED,
        "timed_out": State.FAILED,
        "startup_failure": State.FAILED,
        "action_required": State.FAILED,
        "skipped": State.SKIPPED,
        "cancelled": State.CANCELLED,
    }

    # The time that GitHub puts ahead of each line of a job's log.
    LOG_TIME = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
    # The start of a URL, which a path of the REST API does not have.
    SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
    ITEM_URL = re.compile(
        rf"^https://github\.com/({layout.OWNER_REPO})/(?:pull|issues)/([0-9]+)(?:[/?#].*)?$"
    )
    WRITE_ROLES = ("admin", "maintain", "write")
    # The author associations of the team trust level: a relation to the repo,
    # collaborators at any level.
    TEAM = ("OWNER", "MEMBER", "COLLABORATOR")
    VERDICTS = {
        "APPROVED": "approved",
        "CHANGES_REQUESTED": "changes requested",
        "COMMENTED": "comment",
        "DISMISSED": "dismissed",
    }

    def repo(self, url: str) -> str | None:
        match = self.URL.fullmatch(url)
        return match.group(1) if match else None

    def api_path(self, path: str) -> tuple[str, str | None]:
        """(the URL of a GET of path, a path of the REST API, what a URL cannot hold encoded;
        the repo that path names, or None).
        Raises HostError for any other text."""
        bare = path.removeprefix("/")
        if "".join(path.splitlines()) != path:
            raise HostError(f"<path> has a line break: {path!r}")
        if bare.startswith("/") or self.SCHEME.match(bare):
            raise HostError(
                f"{path!r} is not a path of GitHub's REST API, such as repos/<owner>/<repo>"
            )
        if re.split("[?#]", bare)[0].strip("/").lower() == "graphql":
            raise HostError("GraphQL is not a path of GitHub's REST API")
        # Every character that a request can hold stays, and so does each %xx.
        quoted = urllib.parse.quote(bare, safe="%:/?[]@!$&'()*+,;=", errors="surrogateescape")
        url = f"{self.base()}/{re.sub('%(?![0-9A-Fa-f]{2})', '%25', quoted)}"
        return url, self.request_repo(url)

    def ref(self, text: str) -> Ref | None:
        """The item that text, a name of it or its URL, names; None for any other text."""
        match = self.NAME.fullmatch(text) or self.ITEM_URL.match(text)
        return Ref(match[1] or "", int(match[2])) if match else None

    def ready_mutation(self, node: str, ready: bool) -> tuple[str, dict[str, Any]]:
        """(the GraphQL URL, the mutation marking the PR of node ready where ready, else draft)."""
        name = "markPullRequestReadyForReview" if ready else "convertPullRequestToDraft"
        return f"{self.base()}/graphql", {
            "query": f"mutation($id: ID!) {{ {name}(input: {{pullRequestId: $id}}) {{ pullRequest {{ isDraft }} }} }}",
            "variables": {"id": node},
        }

    # How a cloud session's proxy refuses GraphQL, and a path outside the session's repos:
    # https://code.claude.com/docs/en/cloud-environments#github-proxy
    # GitHub's own 403, as for a missing scope, reads otherwise.
    NO_GRAPHQL = "GraphQL is not available"
    NO_ACCESS = "is not enabled for this session"

    def proxy_refuses(self, error: HostError, refusal: str) -> bool:
        """refusal: NO_GRAPHQL or NO_ACCESS."""
        return error.status == 403 and refusal in error.detail

    def proxy_draft_url(self, repo: str, number: int, ready: bool) -> str:
        """The proxy's undocumented route, a POST, that marks the PR ready where ready,
        else a draft."""
        return f"{self.pull_url(repo, number)}/ccr/{'ready_for_review' if ready else 'convert_to_draft'}"

    # The footers that the proxy of a cloud session adds to each text it writes:
    # those that follow each other, with the blank line before them and the blank lines after.
    FOOTERS = re.compile(
        r"(\A|\r?\n\r?\n)"
        r"(?:---\r?\n_Generated by \[Claude Code\]\(https://claude\.ai/[^()\s]*\)_(?:\s*\n|\s*\Z))+"
    )

    def text(self, data: dict[str, Any], field: str = "body") -> str:
        """The text of field without the proxy's footers;
        a blank line stays between the text above one and the text below."""
        return self.FOOTERS.sub(
            lambda found: found[1] if found.end() < len(found.string) else "",
            data.get(field) or "",
        )

    HOST_APPS = "github"

    def app_url(self, slug: str) -> str:
        return f"{self.base()}/apps/{urllib.parse.quote(slug)}"

    def request_repo(self, url: str) -> str | None:
        """The repo that url names, None for a URL outside /repos/.
        Raises HostError for a URL below it whose repo is not plain <owner>/<repo>."""
        start = f"{self.base()}/repos/"
        if not url.startswith(start):
            return None
        match = re.match(rf"({layout.OWNER_REPO})(?![^/?#])", url.removeprefix(start))
        if match is None:
            raise HostError(f"{url} does not name its repo as <owner>/<repo>")
        return match.group(1)

    def request_writes(self, url: str, method: str, data: dict[str, Any] | None) -> bool:
        if url.partition("?")[0] == f"{self.base()}/graphql":
            return str((data or {}).get("query", "")).lstrip().startswith("mutation")
        return method != "GET"

    def issues_url(self, repo: str, since: str) -> str:
        return f"{self.api(repo)}/issues?state=all&sort=updated&direction=desc&per_page=100&since={since}"

    def item_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/issues/{number}"

    def assignees_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/issues/{number}/assignees"

    def new_issue_url(self, repo: str) -> str:
        return f"{self.api(repo)}/issues"

    def issue_types_url(self, repo: str) -> str:
        return f"{self.api(repo)}/issue-types"

    def issue_data(self, title: str, body: str, kind: str | None) -> dict[str, Any]:
        return {
            "title": title,
            "body": body,
            **({"type": kind} if kind else {}),
        }

    def type_names(self, data: list[Any]) -> list[str]:
        return [
            entry.get("name")
            for entry in data
            if isinstance(entry, dict) and entry.get("name") and entry.get("is_enabled") is True
        ]

    def account_url(self, login: str) -> str:
        return f"{self.base()}/users/{login}"

    def user_url(self) -> str:
        return environment.GITHUB_API.read().rstrip("/") + "/user"

    def pull_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/pulls/{number}"

    def pulls_url(self, repo: str) -> str:
        return f"{self.api(repo)}/pulls"

    def activity_url(self, repo: str, branch: str) -> str:
        """The pushes to the branch, newest first."""
        ref = urllib.parse.quote(f"refs/heads/{branch}", safe="")
        return f"{self.api(repo)}/activity?ref={ref}&per_page=100"

    def push_time(self, data: list[Any], sha: str) -> str:
        """When the newest push of sha in an activity list was; empty where it lists none."""
        return next(
            (entry.get("timestamp") or "" for entry in data if entry.get("after") == sha), ""
        )

    def reviewers_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/pulls/{number}/requested_reviewers"

    def reviewers(self, data: object) -> tuple[list[str], list[str]]:
        """(the logins, the team slugs) of data, the answer of reviewers_url."""
        users, teams = (
            [entry for entry in (data.get(key) or []) if isinstance(entry, dict)]
            if isinstance(data, dict)
            else []
            for key in ("users", "teams")
        )
        return [login(entry) for entry in users], [str(team.get("slug")) for team in teams]

    def events_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/issues/{number}/events?per_page=100"

    def log_url(self, repo: str, job: int) -> str:
        return f"{self.api(repo)}/actions/jobs/{job}/logs"

    def rerun_url(self, repo: str, run: int) -> str:
        return f"{self.api(repo)}/actions/runs/{run}/rerun-failed-jobs"

    def log_excerpt(self, log: str) -> tuple[int, list[str]]:
        """(how many lines of the job's log are left out, the lines that show its failure):
        the failed step up to its last error, else the end of the log.
        The lines are without their times and escape sequences."""
        lines = [
            style.ESCAPES.sub("", self.LOG_TIME.sub("", line, count=1))
            for line in log.removesuffix("\n").split("\n")
        ]
        end, start = len(lines), 0
        errors = [at for at, line in enumerate(lines) if line.startswith("##[error]")]
        if errors:
            end = errors[-1] + 1
            steps = (at for at in reversed(range(end)) if lines[at].startswith("##[group]Run"))
            start = next(steps, 0)
        shown = lines[max(start, end - LOG_LINES) : end]
        return len(lines) - len(shown), [self.log_line(line) for line in shown]

    def log_line(self, line: str) -> str:
        """line cut to LOG_WIDTH, its characters that do not print as escapes, tabs aside."""
        cut = len(line) - LOG_WIDTH
        held = "\t".join(style.escaped(part) for part in line[:LOG_WIDTH].split("\t"))
        return f"{held} [{cut} characters left out]" if cut > 0 else held

    def lacks_right(self, error: HostError) -> bool:
        """Whether GitHub refused a request since the login has no right to make it."""
        return error.status == 403 and error.reason.startswith(
            ("Resource not accessible by", "Must have admin rights")
        )

    def check_runs_url(self, repo: str, sha: str) -> str:
        return f"{self.api(repo)}/commits/{sha}/check-runs?per_page=100"

    def workflow_runs_url(self, repo: str, sha: str) -> str:
        return f"{self.api(repo)}/actions/runs?head_sha={sha}&per_page=100"

    def statuses_url(self, repo: str, sha: str) -> str:
        return f"{self.api(repo)}/commits/{sha}/status?per_page=100"

    def commit_url(self, repo: str, sha: str) -> str:
        return f"{self.api(repo)}/commits/{sha}"

    def workflows_url(self, repo: str, sha: str) -> str:
        return f"{self.api(repo)}/contents/.github/workflows?ref={sha}"

    def rules_url(self, repo: str, branch: str) -> str:
        return f"{self.api(repo)}/rules/branches/{urllib.parse.quote(branch, safe='')}?per_page=100"

    def branch_url(self, repo: str, branch: str) -> str:
        return f"{self.api(repo)}/branches/{urllib.parse.quote(branch, safe='')}"

    # The media type under which a team's repo answers the team's role.
    REPOSITORY_TYPE = "application/vnd.github.v3.repository+json"

    NO_RULESETS = (
        "the repo's plan has no rulesets, so only the guard keeps agents from merging; "
        "a public repo or a paid plan has them"
    )

    @staticmethod
    def plan_lacks(error: HostError) -> bool:
        return error.status == 403 and "upgrade to" in error.detail.lower()

    AGENT_RULESET = "agent limits"
    # The one actor on its bypass list: the repository's admin role, which is 5 on GitHub.
    ADMIN_ROLE = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}
    RULESET_FIELDS = ("name", "target", "enforcement", "bypass_actors", "conditions", "rules")
    # The approval of the last push, where 1 is the least count.
    APPROVAL = {
        "required_approving_review_count": 1,
        "require_last_push_approval": True,
        "dismiss_stale_reviews_on_push": True,
    }
    # The other parameters of a pull_request rule, where it does not state them.
    PULL_REQUEST = {
        # GitHub turns it on where a rule leaves it out.
        "require_extra_approval_for_unattributed_changes": False,
        "require_code_owner_review": False,
        "required_review_thread_resolution": False,
    }

    def rulesets_url(self, repo: str) -> str:
        return f"{self.api(repo)}/rulesets"

    def ruleset_list_url(self, repo: str) -> str:
        return f"{self.rulesets_url(repo)}?includes_parents=false&per_page=100"

    def agent_ruleset(self, held: dict[str, Any] | None, team: int | None) -> dict[str, Any]:
        """The whole `agent limits` to write: held, the active one, with what it lacks.
        team: the team whose approval it then asks for every file."""
        start = held or {
            "name": self.AGENT_RULESET,
            "target": "branch",
            "enforcement": "active",
            "bypass_actors": [self.ADMIN_ROLE],
        }
        written = {field: start[field] for field in self.RULESET_FIELDS if field in start}
        if not self.only_admins(start):
            written["bypass_actors"] = [self.ADMIN_ROLE]
        conditions = start.get("conditions") or {}
        names = {"include": [], "exclude": [], **(conditions.get("ref_name") or {})}
        if not {"~DEFAULT_BRANCH", "~ALL"} & set(names["include"]):
            names["include"] = [*names["include"], "~DEFAULT_BRANCH"]
        written["conditions"] = {**conditions, "ref_name": names}
        rules = [dict(rule) for rule in start.get("rules") or ()]
        kinds = {rule["type"] for rule in rules}
        needed = ("pull_request", "deletion", "non_fast_forward")
        rules += [{"type": kind} for kind in needed if kind not in kinds]
        pull = next(rule for rule in rules if rule["type"] == "pull_request")
        asked = pull.get("parameters") or {}
        count = max(asked.get("required_approving_review_count") or 0, 1)
        pull["parameters"] = {
            **self.PULL_REQUEST,
            **asked,
            **self.APPROVAL,
            "required_approving_review_count": count,
        }
        if team is not None:
            entry = {"file_patterns": ["*"], "reviewer": {"id": team, "type": "Team"}}
            entries = asked.get("required_reviewers") or []
            same = [
                other for other in entries if all(other.get(key) == entry[key] for key in entry)
            ]
            least = max([1, *(other["minimum_approvals"] for other in same)])
            pull["parameters"]["required_reviewers"] = [
                *(other for other in entries if other not in same),
                {**entry, "minimum_approvals": least},
            ]
        written["rules"] = rules
        return written

    def excludes(self, ruleset: dict[str, Any], branch: str) -> bool:
        """Whether the ruleset leaves out branch, the default one, whatever it includes."""
        names = (ruleset.get("conditions") or {}).get("ref_name") or {}
        return any(
            pattern in ("~DEFAULT_BRANCH", "~ALL")
            or fnmatch.fnmatchcase(f"refs/heads/{branch}", pattern)
            for pattern in names.get("exclude") or ()
        )

    def ruleset_line(
        self, repo: str, held: dict[str, Any] | None, written: dict[str, Any], team: str | None
    ) -> str:
        """What the write of agent_ruleset's answer changes in held.
        team: the name of the team it asks."""

        def rules(ruleset: dict[str, Any], pull: bool) -> list[dict[str, Any]]:
            found = ruleset.get("rules") or ()
            return [rule for rule in found if (rule["type"] == "pull_request") is pull]

        old = held or {}
        approval = "a PR needs an approval of its last push"
        if team:
            approval += f" and one of the team {team}"
        parts = (
            ("it covers the default branch", old.get("conditions") != written["conditions"]),
            (approval, rules(old, True) != rules(written, True)),
            ("it refuses a force push and a deletion", rules(old, False) != rules(written, False)),
            (
                "only admins can bypass it, through a PR",
                old.get("bypass_actors") != written["bypass_actors"],
            ),
        )
        said = "; ".join(text for text, differs in parts if differs)
        verb = "correct" if held else "create"
        return f"{repo}: {verb} the ruleset `{self.AGENT_RULESET}`: {said}"

    REQUIRED_RULESET = "required checks"

    def checks_gain(self, branch: str, passing: Passing) -> str:
        """What requiring the checks of passing on branch gives, as the user agrees to it."""

        def named(names: Sequence[str]) -> str:
            *rest, last = (f"`{name}`" for name in names)
            return f"{', '.join(rest)} and {last}" if rest else last

        names = [name for name, _ in passing.checks]
        judged = (
            "the last merged PR"
            if passing.judged == 1
            else f"each of the last {passing.judged} merged PRs"
        )
        verb = "passes" if len(names) == 1 else "pass"
        said = [f"{branch} takes a change only once {named(names)} {verb}, as on {judged}"]
        if passing.others:
            said.append(f"it does not require {named(passing.others)}")
        said.append(f"it creates the ruleset `{self.REQUIRED_RULESET}`, which holds for admins too")
        return style.escaped("; ".join(said))

    def checks_change(self, repo: str, gain: str, passing: Passing) -> Change:
        """The change that creates the ruleset that requires the checks of passing, giving gain."""
        required = [{"context": name, "integration_id": app} for name, app in passing.checks]
        ruleset = {
            "name": self.REQUIRED_RULESET,
            "target": "branch",
            "enforcement": "active",
            "bypass_actors": [],
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "rules": [
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "strict_required_status_checks_policy": False,
                        "required_status_checks": required,
                    },
                }
            ],
        }
        request = ("POST", self.rulesets_url(repo), ruleset)
        return Change(style.escaped(f"{repo}: {gain}"), request, recommended=True)

    def approves(self, rule: dict[str, Any]) -> bool:
        parameters = rule.get("parameters") if rule.get("type") == "pull_request" else None
        if not isinstance(parameters, dict):
            return False
        count = parameters.get("required_approving_review_count")
        return (
            isinstance(count, int)
            and not isinstance(count, bool)
            and count >= 1
            and parameters.get("require_last_push_approval") is True
            and parameters.get("dismiss_stale_reviews_on_push") is True
        )

    # The permissions with which an app can change the limits on it.
    ADMINISTERS = ("administration", "organization_administration", "members")

    def administers(self, installation: dict[str, Any]) -> list[str]:
        """The permissions of ADMINISTERS that the installation has write for."""
        held = installation["permissions"]
        return [name for name in self.ADMINISTERS if held.get(name) in ("write", "admin")]

    def closed_pulls_url(self, repo: str) -> str:
        return f"{self.api(repo)}/pulls?state=closed&sort=updated&direction=desc&per_page=100"

    def ruleset_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/rulesets/{number}"

    def workflow_url(self, repo: str) -> str:
        return f"{self.api(repo)}/actions/permissions/workflow"

    def secrets_url(self, repo: str, environment: str | None = None) -> str:
        place = (
            f"/environments/{urllib.parse.quote(environment, safe='')}"
            if environment
            else "/actions"
        )
        return f"{self.api(repo)}{place}/secrets?per_page=100"

    def org_secrets_url(self, repo: str) -> str:
        """The organization's secrets that are shared with repo."""
        return f"{self.api(repo)}/actions/organization-secrets?per_page=100"

    def environments_url(self, repo: str) -> str:
        return f"{self.api(repo)}/environments?per_page=100"

    def branch_policies_url(self, repo: str, environment: str) -> str:
        return (
            f"{self.api(repo)}/environments/{urllib.parse.quote(environment, safe='')}"
            "/deployment-branch-policies?per_page=100"
        )

    def custom_policies(self, environment: dict[str, Any]) -> bool:
        policy = environment.get("deployment_branch_policy")
        return (
            isinstance(policy, dict)
            and policy.get("custom_branch_policies") is True
            and policy.get("protected_branches") is not True
        )

    def past(self, policies: list[dict[str, Any]], branch: str) -> bool:
        return any(
            entry.get("type", "branch") != "branch" or entry.get("name") != branch
            for entry in policies
        )

    def secrets_note(self, repo: str, branch: str, count: int) -> str:
        secrets = "1 Actions secret" if count == 1 else f"{count} Actions secrets"
        return (
            f"a workflow on a branch besides {branch} can read {secrets} of {repo}; "
            f"keep each in an environment that deploys from {branch} alone"
        )

    def parts_urls(
        self, repo: str, number: int, pr: bool, since: str | None = None
    ) -> dict[str, str]:
        after = f"&since={since}" if since else ""
        urls = {"comment": f"{self.api(repo)}/issues/{number}/comments?per_page=100{after}"}
        if pr:
            urls["review"] = f"{self.api(repo)}/pulls/{number}/reviews?per_page=100"
            urls["review comment"] = f"{self.api(repo)}/pulls/{number}/comments?per_page=100{after}"
        return urls

    def review_comments_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/pulls/{number}/comments?per_page=100"

    def inline_comments_url(self, repo: str, number: int, review: int) -> str:
        return f"{self.api(repo)}/pulls/{number}/reviews/{review}/comments?per_page=100"

    def review_reply_url(self, repo: str, number: int, comment: int) -> str:
        return f"{self.api(repo)}/pulls/{number}/comments/{comment}/replies"

    def thread_root(self, data: list[dict[str, Any]], comment: int) -> int | None:
        """The id of the thread's first comment where data, a PR's review comments,
        holds comment; else None."""
        found = next((entry for entry in data if entry.get("id") == comment), None)
        return None if found is None else found.get("in_reply_to_id") or comment

    def html_url(self, data: dict[str, Any]) -> str:
        return data.get("html_url") or ""

    def permission_url(self, repo: str, login: str) -> str:
        return f"{self.api(repo)}/collaborators/{login}/permission"

    def new_team_url(self, org: str) -> str:
        return f"{self.base()}/orgs/{org}/teams"

    def teams_url(self, org: str) -> str:
        return f"{self.new_team_url(org)}?per_page=100"

    def team_members_url(self, org: str, slug: str) -> str:
        return f"{self.new_team_url(org)}/{slug}/members?per_page=100"

    def team_repo_url(self, org: str, slug: str, repo: str) -> str:
        return f"{self.new_team_url(org)}/{slug}/repos/{repo}"

    def team_page(self, org: str, slug: str) -> str:
        return f"https://github.com/orgs/{org}/teams/{slug}"

    def people_page(self, org: str) -> str:
        return f"https://github.com/orgs/{org}/people"

    def branch_page(self, repo: str, branch: str) -> str:
        """The page listing branch of repo, where the user deletes it."""
        query = urllib.parse.quote(branch, safe="")
        return f"https://github.com/{repo}/branches/all?query={query}"

    def compare_page(self, repo: str, start: str, end: str) -> str:
        """The page showing what the commit end of repo changes since start."""
        return f"https://github.com/{repo}/compare/{start}...{end}"

    def pull_page(self, repo: str, number: int) -> str:
        return f"https://github.com/{repo}/pull/{number}"

    def pulls_page(self, repo: str) -> str:
        return f"https://github.com/{repo}/pulls"

    def new_pull_page(self, repo: str, base: str, fork: str, branch: str, body: str = "") -> str:
        """The form that opens a PR into base of repo from branch of its fork.
        GitHub fills it from the branch's one commit, and the description from body if given."""
        head = urllib.parse.quote(branch, safe="/")
        page = f"https://github.com/{repo}/compare/{urllib.parse.quote(base, safe='/')}"
        query = {"quick_pull": "1", **({"body": body} if body else {})}
        filled = urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
        return f"{page}...{fork.split('/')[0]}:{head}?{filled}"

    def access_page(self, repo: str) -> str:
        return f"https://github.com/{repo}/settings/access"

    def repo_page(self, repo: str) -> str:
        return f"https://github.com/{repo}"

    def rulesets_page(self, repo: str) -> str:
        return f"https://github.com/{repo}/settings/rules"

    def actions_settings_page(self, repo: str) -> str:
        return f"https://github.com/{repo}/settings/actions"

    def installations_page(self, repo: str) -> str:
        return f"https://github.com/{repo}/settings/installations"

    def ruleset_page(self, repo: str, number: int) -> str:
        return f"https://github.com/{repo}/settings/rules/{number}"

    def settings_page(self, account: str, organization: bool, page: str) -> str:
        """The page of the settings of account, an organization or the token's user."""
        root = f"organizations/{account}/settings" if organization else "settings"
        return f"https://github.com/{root}/{page}"

    def app_page(self, data: dict[str, Any]) -> str:
        """The Permissions & events page of the app answer data."""
        owner = data.get("owner") or {}
        organization = owner.get("type") == "Organization"
        return self.settings_page(
            login(owner), organization, f"apps/{data.get('slug')}/permissions"
        )

    def installation_page(self, data: dict[str, Any]) -> str:
        account = data.get("account") or {}
        return data.get("html_url") or self.settings_page(
            login(account), account.get("type") == "Organization", f"installations/{data.get('id')}"
        )

    def owner_of(self, data: dict[str, Any]) -> tuple[str, bool] | None:
        """(the owner's login, whether it is an organization) of a repo answer."""
        owner = data.get("owner")
        if not isinstance(owner, dict) or owner.get("type") not in ("User", "Organization"):
            return None
        name = owner.get("login")
        return (name, owner["type"] == "Organization") if isinstance(name, str) else None

    def full_name(self, data: dict[str, Any], repo: str) -> str:
        """The name of a repo answer; repo, the name asked, may be one from before a move."""
        name = data.get("full_name")
        return name if isinstance(name, str) and name else repo

    def find_team(self, teams: Iterable[Team], name: str) -> Team | None:
        """The team of a typed name, or one whose slug GitHub would give an ASCII name."""
        slug = re.sub(r"[^a-z0-9_]+", "-", name.lower()).strip("-") if name.isascii() else ""
        teams = list(teams)
        named = [team for team in teams if team.name.lower() == name.lower()]
        return next(iter(named or [team for team in teams if slug and team.slug == slug]), None)

    def team_entries(self, rules: list[dict[str, Any]]) -> list[tuple[int, int]]:
        """(ruleset id, team id) of each required_reviewers entry of the rules
        that asks one approval or more of a team for every file."""
        found = []
        for rule in rules:
            parameters = rule.get("parameters") if rule["type"] == "pull_request" else None
            if not isinstance(parameters, dict) or not isinstance(rule.get("ruleset_id"), int):
                continue
            for entry in parameters.get("required_reviewers") or ():
                reviewer = entry.get("reviewer") if isinstance(entry, dict) else None
                if not isinstance(reviewer, dict) or reviewer.get("type") != "Team":
                    continue
                count = entry.get("minimum_approvals")
                if (
                    entry.get("file_patterns") == ["*"]
                    and isinstance(count, int)
                    and count >= 1
                    and isinstance(reviewer.get("id"), int)
                ):
                    found.append((rule["ruleset_id"], reviewer["id"]))
        return found

    def only_admins(self, data: object) -> bool | None:
        """Whether no one but an admin bypasses the ruleset answer data;
        None where the answer leaves the list out."""
        actors = data.get("bypass_actors") if isinstance(data, dict) else None
        if not isinstance(actors, list):
            return None
        return all(
            isinstance(actor, dict)
            and (
                actor.get("actor_type") == "OrganizationAdmin"
                or actor.get("actor_type") == "RepositoryRole"
                and actor.get("actor_id") == self.ADMIN_ROLE["actor_id"]
            )
            for actor in actors
        )

    def contents_url(self, repo: str, path: str, ref: str) -> str:
        return f"{self.api(repo)}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref, safe='')}"

    def file_bytes(self, data: object) -> bytes:
        """The file in the contents answer data."""
        content = data.get("content") if isinstance(data, dict) else None
        if isinstance(content, str):
            with contextlib.suppress(ValueError):
                return base64.b64decode(content)
        raise Refused("malformed answer, not a file")

    def fork(self, data: dict[str, Any]) -> bool:
        return data.get("fork") is True

    def admin(self, data: dict[str, Any]) -> bool:
        """Whether the repo answer data lets the token's user administer the repo."""
        return (data.get("permissions") or {}).get("admin") is not False

    def settings_change(self, repo: str, gain: str, values: dict[str, bool]) -> Change:
        """The change that sets the fields of the repo's settings to values, which give gain."""
        request = ("PATCH", self.repo_url(repo), dict(values))
        return Change(style.escaped(f"{repo}: {gain}"), request, recommended=True)

    def parent(self, data: dict[str, Any]) -> str | None:
        parent = data.get("parent")
        name = parent.get("full_name") if isinstance(parent, dict) else None
        return name if isinstance(name, str) and name else None

    def merge_upstream_url(self, repo: str) -> str:
        return f"{self.api(repo)}/merge-upstream"

    def forks_url(self, repo: str) -> str:
        return f"{self.api(repo)}/forks"

    def fork_url(self, url: str, repo: str) -> str:
        match = self.URL.fullmatch(url)
        assert match is not None
        return url[: match.start(1)] + repo + url[match.end(1) :]

    def actions_page(self, repo: str) -> str:
        return f"https://github.com/{repo}/actions"

    def push_refusal(self, detail: str) -> bool:
        return "must have push access" in detail.lower()

    def unpushable(self, data: dict[str, Any]) -> bool:
        return isinstance(data.get("permissions"), dict) and not self.pushes(data)

    def pushes(self, data: dict[str, Any]) -> bool:
        permissions = data.get("permissions") or {}
        return isinstance(permissions, dict) and any(
            permissions.get(role) is True for role in ("admin", "maintain", "push")
        )

    def epic_room(self, subs: Sequence[Details]) -> int:
        """How many more features an epic takes whose sub-issues, closed ones included, are subs."""
        return max(0, 100 - len(subs))

    def files_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/pulls/{number}/files?per_page=100"

    def changed_file(self, data: dict[str, Any]) -> dict[str, Any]:
        """A PR's changed file as --json of a view gives it;
        previous is a renamed file's old path."""
        return {
            "path": data.get("filename", ""),
            "previous": data.get("previous_filename"),
            "status": data.get("status", ""),
            "added": data.get("additions", 0),
            "removed": data.get("deletions", 0),
        }

    def sub_issues_base(self, repo: str, number: int) -> str:
        return f"{self.item_url(repo, number)}/sub_issues"

    def sub_issues_url(self, repo: str, number: int) -> str:
        return f"{self.sub_issues_base(repo, number)}?per_page=100"

    def sub_issue_priority_url(self, repo: str, number: int) -> str:
        return f"{self.sub_issues_base(repo, number)}/priority"

    def remove_sub_issue_url(self, repo: str, number: int) -> str:
        return f"{self.item_url(repo, number)}/sub_issue"

    def comments_url(self, repo: str, number: int) -> str:
        return f"{self.new_comment_url(repo, number)}?per_page=100"

    def new_comment_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/issues/{number}/comments"

    def comment_url(self, repo: str, comment: int) -> str:
        return f"{self.api(repo)}/issues/comments/{comment}"

    def open_issues_url(self, repo: str) -> str:
        return f"{self.api(repo)}/issues?state=open&per_page=100"

    def head_pulls_url(
        self, repo: str, branch: str, state: str = "all", fork: str | None = None
    ) -> str:
        head = urllib.parse.quote(f"{(fork or repo).split('/')[0]}:{branch}", safe="")
        return f"{self.api(repo)}/pulls?state={state}&head={head}&per_page=100"

    def open_pulls_url(self, repo: str) -> str:
        return f"{self.api(repo)}/pulls?state=open&per_page=100"

    def list_url(self, repo: str, filters: Filters) -> str:
        """The list of repo's issues or PRs, newest first, that has each item filters meet.
        It names the filters that the host takes in the same sense, and may give other items too."""
        state = {"draft": "open", "merged": "closed"}.get(filters.state, filters.state)
        query = {"state": state, "sort": "created", "direction": "desc", "per_page": "100"}
        if filters.kind == "pr":
            # Its head takes an owner too, and then leaves out the forks.
            named = {"base": filters.base}
        else:
            # A comma separates labels.
            # No login: the host's filters know Copilot and a deleted account by other names
            # than its entries have.
            named = {"labels": ",".join(label for label in filters.labels if "," not in label)}
        query.update((name, value) for name, value in named.items() if value)
        listed = "pulls" if filters.kind == "pr" else "issues"
        return f"{self.api(repo)}/{listed}?{urllib.parse.urlencode(query)}"

    def list_entry(self, repo: str, kind: str, data: dict[str, Any]) -> Details:
        """The Details of an entry of the list that list_url names for kind."""
        return self.pull_details(repo, data) if kind == "pr" else self.details(repo, data, None)

    def repo_url(self, repo: str) -> str:
        return self.api(repo)

    def api(self, repo: str) -> str:
        return f"{self.base()}/repos/{repo}"

    def base(self) -> str:
        return environment.GITHUB_API.read().rstrip("/")

    def git_url(self, repo: str) -> str:
        base = environment.GITHUB_GIT.read().rstrip("/")
        return f"{base}/{repo}.git"

    def body_history(
        self, repo: str, number: int, after: str | None = None, size: int = 100
    ) -> tuple[str, dict[str, Any]]:
        """(the GraphQL URL, the query of the item's body and a page of its body edits,
        newest first), size edits to the page."""
        owner, name = repo.split("/", 1)
        fields = (
            "body userContentEdits(first: $size, after: $after) "
            "{ nodes { editedAt diff editor { login __typename } } pageInfo { hasNextPage endCursor } }"
        )
        query = (
            "query($owner: String!, $name: String!, $number: Int!, $size: Int!, $after: String) "
            "{ repository(owner: $owner, name: $name) "
            f"{{ issueOrPullRequest(number: $number) {{ ... on Issue {{ {fields} }} "
            f"... on PullRequest {{ {fields} }} }} }} }}"
        )
        return f"{self.base()}/graphql", {
            "query": query,
            "variables": {
                "owner": owner,
                "name": name,
                "number": number,
                "size": size,
                "after": after,
            },
        }

    def history_page(self, data: dict[str, Any]) -> tuple[str, list[Edit], str | None]:
        """(the body, the edits as Edit, newest first, the next page's cursor or None)."""
        item = ((data.get("data") or {}).get("repository") or {}).get("issueOrPullRequest") or {}
        edits = item.get("userContentEdits") or {}
        info = edits.get("pageInfo") or {}
        return (
            self.text(item),
            [
                Edit(
                    edit.get("editedAt") or "",
                    self.editor(edit.get("editor")),
                    self.text(edit, "diff"),
                )
                for edit in edits.get("nodes") or ()
                if edit
            ],
            info.get("endCursor") if info.get("hasNextPage") else None,
        )

    def editor(self, actor: object) -> str:
        found = login(actor)
        return (
            f"{found}[bot]"
            if isinstance(actor, dict) and actor.get("__typename") == "Bot"
            else found
        )

    def graphql_error(
        self,
        url: str,
        errors: list[dict[str, Any]],
        headers: Mapping[str, str] | Message[str, str],
    ) -> HostError:
        detail = "\n".join(str(error.get("message", "")) for error in errors)
        message = "; ".join(filter(None, detail.splitlines())) or "GraphQL error"
        if any(error.get("type") == "RATE_LIMITED" for error in errors):
            return HostError(f"{url}: {message}", 429, detail, headers)
        # An error without a type is the host's own failure, which passes in time.
        if any(error.get("type") for error in errors):
            return Refused(f"{url}: {message}")
        return HostError(f"{url}: {message}", 502, detail)

    def token_fix(self, to_user: bool = False) -> str:
        """to_user: as in style.ask."""
        ahead = "" if environment.agent_session() else "set GH_TOKEN or "
        return login_fix(style.ask(f"{ahead}run `gh auth login`", to_user), to_user=to_user)

    def no_token(self) -> str:
        return f"no {self.name} token; {self.token_fix()}"

    def scope_fix(self, error: HostError) -> str | None:
        """The command that adds a scope the refused request lacks, else None:
        also where the token is not gh's stored login, which alone the command changes."""
        held = error.headers.get("X-OAuth-Scopes")
        accepted = scopes(error.headers.get("X-Accepted-OAuth-Scopes") or "")
        if error.status not in (403, 404) or not held or not accepted:
            return None
        if any(includes(scopes(held), scope) for scope in accepted) or self.token_variable():
            return None
        return (
            f"run `gh auth refresh -h github.com -s {accepted[0]}`, "
            "then run `epc doctor --fix` again"
        )

    def why(self, error: Exception) -> str:
        """The reason of a failed request, one of UNREADABLE, or the command that ends it."""
        if not isinstance(error, HostError):
            return "malformed answer"
        return self.scope_fix(error) or str(error)

    def gh_env(self, stored: bool = False) -> dict[str, str]:
        """The environment gh gives a token in, without its blank token variables;
        an agent session's names no token, and neither does it where stored."""
        env = cli_env()
        for name in TOKEN_VARIABLES:
            if stored or environment.agent_session() or not env.get(name, "").strip():
                env.pop(name, None)
        return env

    def token_variable(self) -> str | None:
        """The variable that token() takes ahead of gh's stored login; None where none is set."""
        env = self.gh_env()
        return next((name for name in TOKEN_VARIABLES if env.get(name)), None)

    def token(self) -> environment.Secret | None:
        """The user's token, or None: GH_TOKEN outside an agent session, else gh_token().
        Raises HostError for a malformed one."""
        try:
            held = None if environment.agent_session() else environment.GH_TOKEN.token()
            return held or self.gh_token()
        except ValueError as error:
            raise Refused(str(error)) from None

    def gh_token(self, login: str | None = None) -> environment.Secret | None:
        """The token gh holds for github.com, or None without gh or a login.
        Raises ValueError for a malformed one, and HostError where gh fails otherwise.
        login: the stored login to read, in place of the active one."""
        user = ["--user", login] if login else []
        try:
            run = subprocess.run(
                ["gh", "auth", "token", "--hostname", "github.com", *user],
                capture_output=True,
                text=True,
                errors="replace",
                env=self.gh_env(stored=bool(login)),
                stdin=subprocess.DEVNULL,
                timeout=GH_TIMEOUT,
            )
        except FileNotFoundError:
            return None
        except subprocess.TimeoutExpired:
            raise HostError(f"{GH_SOURCE} did not answer in {GH_TIMEOUT} s") from None
        except OSError as error:
            raise HostError(f"cannot run {GH_SOURCE}: {error.strerror}") from None
        if run.returncode and "no oauth token found" not in run.stderr:
            said = run.stderr.strip().splitlines() or [f"status {run.returncode}"]
            raise HostError(f"{GH_SOURCE} failed: {said[0]}")
        if run.returncode or not run.stdout.strip():
            return None
        return environment.Secret(
            run.stdout,
            GH_SOURCE,
            f"{style.ask('run `gh auth login`')}, or correct GITHUB_TOKEN",
        )

    def headers(self, token: environment.Secret | None) -> dict[str, str]:
        return {
            **({"Authorization": f"Bearer {token.reveal()}"} if token else {}),
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def refused(self, error: HostError) -> bool:
        """Whether an API error answer is final: a wrong token or repo.
        A rate limit and a server error pass in time."""
        return error.status in self.FATAL

    def state(self, data: dict[str, Any]) -> str:
        pull = data.get("pull_request")
        if pull is None:
            return data["state"]
        if pull.get("merged_at"):
            return "merged"
        if data["state"] == "open" and data.get("draft"):
            return "draft"
        return data["state"]

    def details(self, repo: str, issue: dict[str, Any], pull: dict[str, Any] | None) -> Details:
        """A PR without its pulls entry holds no base, head or fork."""
        found = (
            self.pull_details(repo, pull)
            if pull is not None
            else Details(
                repo=repo,
                number=issue["number"],
                kind="issue" if "pull_request" not in issue else "pr",
                state=self.state(issue),
                author=login(issue.get("user")),
                title=issue.get("title") or "",
                body=self.text(issue),
                assignees=tuple(login(user) for user in issue.get("assignees") or ()),
                base="",
                head="",
                fork=False,
                created=issue.get("created_at", ""),
                closed=issue.get("closed_at") or "",
                status=self.status_name(issue) if "pull_request" not in issue else "",
                association=association(issue),
                updated=issue.get("updated_at") or "",
                url=self.html_url(issue),
                labels=label_names(issue),
                milestone=milestone_title(issue),
            )
        )
        # What only the issues entry holds.
        return replace(
            found,
            dropped=issue.get("state_reason") in ("not_planned", "duplicate"),
            type=(issue.get("type") or {}).get("name") or "",
            id=issue.get("id") or 0,
            parent=self.parent_issue(issue.get("parent_issue_url")),
            subs=(issue.get("sub_issues_summary") or {}).get("total", 0),
            completed_subs=(issue.get("sub_issues_summary") or {}).get("completed", 0),
        )

    def parent_issue(self, url: str | None) -> tuple[str, int] | None:
        if not url:
            return None
        owner, name, _, number = url.split("/")[-4:]
        return f"{owner}/{name}", int(number)

    def status_name(self, issue: dict[str, Any]) -> str:
        status = issue.get("status")
        return (status.get("name") or "") if isinstance(status, dict) else ""

    def pull_details(self, repo: str, pull: dict[str, Any]) -> Details:
        state = "merged" if pull.get("merged_at") else pull.get("state", "open")
        if state == "open" and pull.get("draft"):
            state = "draft"
        head = pull.get("head") or {}
        head_repo = head.get("repo") or {}
        base_repo = (pull.get("base") or {}).get("repo") or {}
        return Details(
            repo=repo,
            number=pull["number"],
            kind="pr",
            state=state,
            author=login(pull.get("user")),
            title=pull.get("title") or "",
            body=self.text(pull),
            assignees=tuple(login(user) for user in pull.get("assignees") or ()),
            base=(pull.get("base") or {}).get("ref", ""),
            head=head.get("ref", ""),
            merge_commit_sha=merge_commit(pull),
            # By id, which a rename keeps; a head whose repo is gone is a fork's.
            fork=head_repo.get("id") is None or head_repo["id"] != base_repo.get("id"),
            head_repo=head_repo.get("full_name", ""),
            head_id=head_id(pull),
            sha=head.get("sha", ""),
            base_sha=(pull.get("base") or {}).get("sha", ""),
            created=pull.get("created_at", ""),
            closed=pull.get("closed_at") or "",
            updated=pull.get("updated_at") or "",
            node=pull.get("node_id") or "",
            association=association(pull),
            conflicts=conflict_of(pull),
            url=self.html_url(pull),
            labels=label_names(pull),
            milestone=milestone_title(pull),
            asked=(
                *(login(user) for user in pull.get("requested_reviewers") or ()),
                *(
                    f"{repo.split('/')[0]}/{team['slug']}"
                    for team in pull.get("requested_teams") or ()
                ),
            ),
            commits=pull.get("commits"),
            changed_files=pull.get("changed_files"),
            added=pull.get("additions"),
            removed=pull.get("deletions"),
        )

    def field(self, data: dict[str, Any], name: str) -> object:
        """The value of name in an entry, as a write of that field sends it."""
        if name == "base":
            return (data.get("base") or {}).get("ref")
        return data.get(name)

    def entry_repo(self, data: dict[str, Any]) -> str:
        return "/".join(data["repository_url"].rstrip("/").split("/")[-2:])

    def default_branch(self, data: dict[str, Any]) -> str:
        return data.get("default_branch") or ""

    def part(self, kind: str, data: dict[str, Any]) -> Part | None:
        """None for a review not yet submitted."""
        if kind == "review":
            if not data.get("submitted_at"):
                return None
            return Part(
                kind,
                login(data.get("user")),
                data["submitted_at"],
                self.text(data),
                self.VERDICTS.get(data.get("state"), (data.get("state") or "").lower()),
                association(data),
                host_id=data.get("id") or 0,
            )
        note = ""
        if kind == "review comment":
            line = data.get("line") or data.get("original_line")
            note = f"{data.get('path', '')}:{line}" if line else data.get("path", "")
        return Part(
            kind,
            login(data.get("user")),
            data.get("created_at", ""),
            self.text(data),
            note,
            association(data),
            data.get("id") or 0 if kind == "review comment" else 0,
            data.get("in_reply_to_id") or 0,
            host_id=data.get("id") or 0,
        )

    def writes(self, data: dict[str, Any]) -> bool:
        return (
            data.get("role_name") in self.WRITE_ROLES or data.get("permission") in self.WRITE_ROLES
        )

    def event(self, data: dict[str, Any]) -> Event:
        """For an assignment the actor is the assignee, the author the assigner."""
        rename = data.get("rename") or {}
        kind = data.get("event", "")
        author = (data.get("assigner") if kind in ("assigned", "unassigned") else None) or data.get(
            "actor"
        )
        return Event(
            kind,
            data.get("created_at", ""),
            (rename.get("from", ""), rename.get("to", "")) if rename else (),
            login(author),
        )

    def check_run(self, data: dict[str, Any]) -> Check:
        name, suite = data.get("name", ""), (data.get("check_suite") or {}).get("id", 0)
        by = data.get("app") or {}
        app = by.get("id", 0) if by.get("slug") == "github-actions" else 0
        started, link = data.get("started_at") or "", data.get("html_url") or ""
        job = data.get("id", 0) if app else 0
        if data.get("status") != "completed":
            word = data.get("status") or "queued"
            return Check(name, word, State.PENDING, "", suite, app, started, link, job)
        word, time = data.get("conclusion") or "", data.get("completed_at") or ""
        state = self.CHECK_STATES.get(word, State.FAILED)
        return Check(name, word, state, time, suite, app, started, link, job)

    def workflow_check(self, data: dict[str, Any]) -> Check:
        """A workflow run as a Check, its suite the one that holds its check runs."""
        check = self.check_run(
            dict(
                data,
                check_suite={"id": data["check_suite_id"]},
                completed_at=data.get("updated_at"),
            )
        )
        return replace(check, run=data.get("id", 0))

    def of_head(self, data: list[Any], head: int | None) -> tuple[list[Any], set[int]]:
        """(those of the workflow runs of data whose head repository is head,
        the check suites of the others).
        head: the repository's id; None: the repo that lists the runs;
        0: a deleted one, whose id no PR gives, so that every run counts."""
        own, others = [], set()
        for run in data:
            wanted = run["repository"]["id"] if head is None else head
            if wanted in (0, head_repository(run)):
                own.append(run)
            else:
                others.add(run["check_suite_id"])
        return own, others

    def workflow_runs(self, data: list[Any]) -> Placed:
        return {
            run["check_suite_id"]: (
                (
                    run["workflow_id"],
                    run["event"],
                    run["head_branch"] or "",
                    head_repository(run),
                ),
                run["run_number"],
                self.workflow_check(run),
            )
            for run in data
        }

    def status(self, data: dict[str, Any]) -> Check:
        name, word = data.get("context", ""), data.get("state") or ""
        link = data.get("target_url") or ""
        if word == "pending":
            return Check(name, word, State.PENDING, "", link=link)
        state = self.CHECK_STATES.get(word, State.FAILED)
        return Check(name, word, state, data.get("updated_at", ""), link=link)

    def commit_time(self, data: dict[str, Any]) -> str:
        return ((data.get("commit") or {}).get("committer") or {}).get("date", "")

    def workflow_files(self, data: list[Any]) -> tuple[str, ...]:
        return tuple(
            sorted(
                entry["path"]
                for entry in data
                if isinstance(entry, dict)
                and entry.get("type") == "file"
                and entry.get("name", "").endswith((".yml", ".yaml"))
            )
        )

    def person(self, data: dict[str, Any]) -> str | None:
        """None for a bot."""
        found = data.get("login") or ""
        return None if data.get("type") == "Bot" or found.endswith("[bot]") or not found else found


# An answer as text, such as a job's log.
answer_text = partial(bytes.decode, errors="replace")


def cli_env() -> dict[str, str]:
    env = environment.copy()
    env["PATH"] = os.pathsep.join(
        folder
        for folder in env.get("PATH", "").split(os.pathsep)
        if not os.path.normpath(folder).endswith(os.sep + layout.SHIMS)
    )
    return env


def merge_commit(pull: dict[str, Any] | None) -> str:
    found = (pull or {}).get("merge_commit_sha") if (pull or {}).get("merged_at") else None
    return found if isinstance(found, str) else ""


def head_id(pull: dict[str, Any]) -> int:
    """The id of the head repository of a PR's pulls entry; 0 where it is deleted."""
    return ((pull.get("head") or {}).get("repo") or {}).get("id") or 0


def head_repository(run: dict[str, Any]) -> int:
    """The id of a workflow run's head repository, a deleted fork included; 0 where it has none."""
    return (run.get("head_repository") or {}).get("id") or 0


def login(user: object) -> str:
    found = user.get("login") if isinstance(user, dict) else None
    return found if isinstance(found, str) and found else "ghost"


def milestone_title(data: dict[str, Any]) -> str:
    return (data.get("milestone") or {}).get("title") or ""


def label_names(data: dict[str, Any]) -> tuple[str, ...]:
    return tuple(label.get("name") or "" for label in data.get("labels") or ())


def association(data: dict[str, Any]) -> str:
    found = data.get("author_association")
    return found if isinstance(found, str) else ""


def conflict_of(pull: dict[str, Any] | None) -> bool | None:
    mergeable = (pull or {}).get("mergeable")
    return None if not isinstance(mergeable, bool) else not mergeable


def parse_name(text: str) -> tuple[GitHub | None, str | None, int]:
    """(host, owner/repo, number) of an item's name; host and repo are None for a bare number,
    host None for <owner>/<repo>#<n>.
    Raises ValueError for any other text."""
    name = text.strip()
    for host in PROVIDERS:
        if found := host.ref(name):
            # Of the two forms, a URL alone has a scheme.
            return host if "://" in name else None, found.repo or None, found.number
    raise ValueError(
        f"{text!r} does not name an issue or PR; give <n>, <owner>/<repo>#<n> or its URL"
    )


class Session:
    """Calls of one host's API, each with token, else with the token tokens gives its repo.
    of_app: token is the agents' app's JWT or installation token.
    follow: whether a GET follows a redirect, else a HostError of the redirect's status.
    now: the host's time at its last answer, started at its first;
    None for an answer without a Date."""

    def __init__(
        self,
        host: GitHub,
        token: environment.Secret | None = None,
        tokens: agent.Tokens | None = None,
        of_app: bool = False,
        follow: bool = True,
    ) -> None:
        self.of_app, self.follow = of_app, follow
        self.host, self.token, self.tokens, self.permissions, self.repos = (
            host,
            token,
            tokens,
            {},
            {},
        )
        self.now, self.started, self.heads, self.apps = None, None, {}, {}
        # (repo, check suite) -> its workflow run, whose head repository never changes
        self.suites: dict[tuple[str, int], dict[str, Any]] = {}

    def get(
        self,
        url: str,
        method: str = "GET",
        data: dict[str, Any] | None = None,
        repo: str | None = None,
        token: environment.Secret | None = None,
        accept: str | None = None,
        secret: str | None = None,
        read: Callable[[bytes], Any] = json.loads,
    ) -> tuple[Any, str | None]:
        """(the answer as read decodes it, None for a 204; the next page's URL, or None).
        That URL is url with the query of the host's link, which names the repo by its number:
        the proxy of a cloud session refuses such a path.
        repo: the repo of a request whose URL names none.
        secret: a secret in url, which an error's text leaves out, as it does the token.
        A 401 renews a token of gh or of the app, and the request runs once more with another.
        Refuses a next page on another origin."""
        answer, headers, secrets = self.request(
            url, method, data, repo, token, accept, secret, read
        )
        link = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link") or "")
        if link is None:
            return answer, None
        problem = "malformed answer"
        with contextlib.suppress(ValueError):
            following = hide(urllib.parse.urljoin(url, link.group(1)), secrets)
            if origin(following) == origin(url):
                query = urllib.parse.urlsplit(following).query
                return answer, urllib.parse.urlsplit(url)._replace(query=query).geturl()
            problem = f"the next page is on another host, {following}"
        raise Refused(hide(f"{url}: {problem}", secrets))

    def request(
        self,
        url: str,
        method: str,
        data: dict[str, Any] | None,
        repo: str | None,
        token: environment.Secret | None = None,
        accept: str | None = None,
        secret: str | None = None,
        read: Callable[[bytes], Any] = json.loads,
    ) -> tuple[Any, Mapping[str, str] | Message[str, str], list[str]]:  # ty: ignore[invalid-implicit-return]
        """(the answer as read decodes it, its headers,
        what hide leaves out of an error's text: the token and secret).
        Raises outside each except, so that the error holds no exception with the answer's text."""
        # Loaded at the first request: importers of this module stay off the network modules.
        import email.message
        import http.client
        import urllib.error
        import urllib.request

        named, writes = self.host.request_repo(url), self.host.request_writes(url, method, data)
        repo = repo or named
        for renewed in (False, True):
            held = token or (self.token if self.tokens is None else self.tokens.token(repo, writes))
            # A refusal's text leaves out the request's token.
            secrets = [*([held.reveal()] if held else []), *([secret] if secret else [])]
            headers = dict(
                self.host.headers(held),
                **({"Content-Type": "application/json"} if data is not None else {}),
                **({"Accept": accept} if accept else {}),
            )
            try:
                request = urllib.request.Request(
                    url,
                    headers=headers,
                    method=method,
                    data=None if data is None else json.dumps(data).encode(),
                )
                return *self.exchange(request, not writes, read), secrets
            except urllib.error.HTTPError as error:
                try:
                    detail = error.read().decode(errors="replace")
                except (OSError, http.client.HTTPException):
                    detail = ""
                error.close()
                if (
                    error.code == 401
                    and not renewed
                    and token is None
                    and self.tokens is not None
                    and self.tokens.renew(repo, held)
                ):
                    continue
                refused = ""
                if error.code == 401:
                    refused = f"{self.host.name} refused the token; {self.host.token_fix()}"
                    if self.tokens is not None and held != self.tokens.user:
                        refused = self.tokens.refused_fix()
                    elif self.of_app:
                        refused = (
                            f"{self.host.name} refused the app's token; check the app's ID and key"
                        )
                # A read ends in a redirect only where the redirects do not end.
                if error.code in MOVED and named and writes:
                    if url.startswith(f"{self.host.api(named)}/issues/"):
                        refused = item_moved(named)
                    elif self.tokens is not None and self.tokens.known(named):
                        refused = moved(named, LISTED_REMOTES)
                    else:
                        refused = moved(named)
                given = email.message.Message()
                for name, value in error.headers.items():
                    given[name] = hide(value, secrets)
                failure = HostError(
                    hide(f"{error.code} {error.reason} from {url}", secrets),
                    error.code,
                    hide(detail, secrets),
                    given,
                    refused,
                    refusal_reason(detail, secrets),
                )
                if self.host.proxy_refuses(failure, self.host.NO_ACCESS):
                    if named:
                        failure.reason = ""
                    failure.note = (
                        f"this cloud session was opened without {named}; "
                        f"ask the user to open a session with {named} too"
                        if named
                        else "a cloud session cannot reach it; ask the user to run the command on their machine"
                    )
                if self.tokens is not None:
                    self.tokens.refuse(held, failure)
            except HostError as error:
                failure = HostError(hide(str(error), secrets))
            except (OSError, http.client.HTTPException) as error:
                failure = HostError(hide(f"{url}: {' '.join(str(error).split())}", secrets))
            except ValueError:
                failure = HostError(hide(f"{url}: the request could not be made", secrets))
            raise failure

    def read_text(self, url: str) -> str:
        """The answer of a GET of url as text, such as a job's log."""
        return self.request(url, "GET", None, None, read=answer_text)[0] or ""

    def exchange(
        self, request: Request, again: bool, read: Callable[[bytes], Any]
    ) -> tuple[Any, Mapping[str, str] | Message[str, str]]:
        """(the answer as read decodes it, None for a 204; its headers).
        read raises ValueError for a malformed answer.
        Where again, a request with no answer
        or a malformed one, or a server error naming no wait, is sent once more, a second later."""
        import http.client
        import urllib.error

        try:
            with opener(self.follow).open(request, timeout=TIMEOUT) as response:
                self.clock(response.headers)
                body = None if response.status == 204 else response.read()
        except (OSError, http.client.HTTPException) as error:
            if isinstance(error, urllib.error.HTTPError):
                again = again and error.code >= 500 and waited(error.headers) is None
            if not again:
                raise
        else:
            with contextlib.suppress(ValueError):
                return None if body is None else read(body), response.headers
            if not again:
                raise HostError(f"{request.full_url}: malformed answer")
        time.sleep(1)
        return self.exchange(request, False, read)

    def graphql(
        self, repo: str, request: tuple[str, dict[str, Any]], again: bool = True
    ) -> dict[str, Any]:
        """Raises NoGraphQL where a proxy refuses GraphQL,
        and graphql_error's HostError for an answer holding errors.
        Where again, a query that failed by the host's own error is sent once more."""
        url, query = request
        try:
            data, headers, secrets = self.request(url, "POST", query, repo)
        except HostError as error:
            if not self.host.proxy_refuses(error, self.host.NO_GRAPHQL):
                raise
            raise NoGraphQL(str(error), error.status, error.detail, error.headers) from None
        if data.get("errors"):
            errors = [
                {**entry, "message": hide(str(entry.get("message", "")), secrets)}
                for entry in data["errors"]
            ]
            error = self.host.graphql_error(url, errors, headers)
            reads = not self.host.request_writes(url, "POST", query)
            if again and reads and error.status == 502 and waited(headers) is None:
                time.sleep(1)
                return self.graphql(repo, request, False)
            raise error
        return data

    def clock(self, headers: Mapping[str, str] | Message[str, str]) -> None:
        """Sets now, and started at the first answer, from an answer's Date header."""
        import email.utils

        try:
            moment = email.utils.parsedate_to_datetime(headers.get("Date") or "")
        except (TypeError, ValueError):
            moment = None
        self.now = (
            None if moment is None else moment.astimezone(datetime.timezone.utc).strftime(STAMP)
        )
        if self.started is None:
            self.started = self.now

    def pages(self, url: str, key: str | None = None, repo: str | None = None) -> list[Any]:
        """Every entry of a paged list, as paged takes url, key and repo."""
        return [entry for entries, _ in self.paged(url, key, repo) for entry in entries]

    def paged(
        self, url: str, key: str | None = None, repo: str | None = None, read: Decode = json.loads
    ) -> Generator[tuple[Any, bool]]:
        """(the entries of a page, whether another page follows) of each page of a paged list,
        reading a page only when the caller asks for it.
        key names the list inside each page's object; repo: the repo of a url that names none;
        read: how a page is decoded, as for get."""
        next_url: str | None = url
        while next_url:
            data, next_url = self.get(next_url, repo=repo, read=read)
            yield data if key is None else data.get(key) or [], next_url is not None

    def joined(self, url: str, path: str) -> str:
        """The pages of the list at url as one JSON answer:
        a list, or the first page's object with its one list taking the entries of every page.
        path: what a refusal names."""
        refusal = f"the answer of {path} has no one list to join; run it without --pages"
        entries: list[Any] = []
        first, key = None, None
        for text, _ in self.paged(url, read=answer_text):
            try:
                data = json.loads(text or "")
            except (ValueError, RecursionError):
                raise HostError(refusal) from None
            if first is None:
                first = data
                held = data.items() if isinstance(data, dict) else ()
                lists = [name for name, value in held if isinstance(value, list)]
                key = lists[0] if len(lists) == 1 else None
            page = data if key is None else data.get(key) if isinstance(data, dict) else None
            if not isinstance(page, list):
                raise HostError(refusal)
            entries += page
        joined = entries if key is None else {**(first or {}), key: entries}
        # A lone surrogate, which UTF-8 cannot hold, stays as its JSON escape.
        return json.dumps(joined, ensure_ascii=False).encode(errors="backslashreplace").decode()

    def listed(self, repo: str, filters: Filters) -> Generator[tuple[list[Details], bool]]:
        """paged of GitHub.list_url, its entries as Details;
        the caller leaves out those that do not meet filters."""
        for entries, following in self.paged(self.host.list_url(repo, filters)):
            yield [self.host.list_entry(repo, filters.kind, data) for data in entries], following

    def entry(self, repo: str, number: int) -> dict[str, Any]:
        """The host's issues entry of the number.
        Raises a HostError of status TRANSFERRED for a transferred issue,
        which the host answers with the issue in its new repo, under that repo's number."""
        data = self.get(self.host.item_url(repo, number))[0]
        if data["number"] != number:
            to = f"{self.host.entry_repo(data)}#{data['number']}"
            raise HostError(f"{repo}#{number} was transferred to {to}", TRANSFERRED)
        return data

    def details(self, repo: str, number: int) -> Details:
        issue = self.entry(repo, number)
        pull = self.get(self.host.pull_url(repo, number))[0] if "pull_request" in issue else None
        return self.host.details(repo, issue, pull)

    def item(self, repo: str, number: int) -> Details | None:
        """From one request, which leaves out a PR's base and head;
        None where the host holds none."""
        try:
            return self.host.details(repo, self.entry(repo, number), None)
        except HostError as error:
            if error.status not in (404, 410):
                raise
            return None

    def pull(self, repo: str, number: int) -> Details:
        return self.host.pull_details(repo, self.get(self.host.pull_url(repo, number))[0])

    def stamped(self, repo: str, since: str) -> tuple[list[tuple[Details, str]], str | None]:
        """([(Details, its stamp)] of the stamped items from the issues list;
        the host's time at its first page).
        Each item once, oldest stamp first."""
        url = self.host.issues_url(repo, since)
        first, following = self.get(url)
        at = self.now
        found: dict[int, dict[str, Any]] = {}
        for entry in first + (self.pages(following) if following else []):
            found.setdefault(entry["number"], entry)
        # An item that changes between two pages moves to the first, past the pages read.
        again = following is not None
        while again:
            late = [entry for entry in self.get(url)[0] if entry["number"] not in found]
            found.update((entry["number"], entry) for entry in late)
            again = bool(late)
        entries = sorted(found.values(), key=lambda entry: entry.get("updated_at") or "")
        return [
            (self.host.details(repo, entry, None), entry.get("updated_at") or "")
            for entry in entries
        ], at

    def open_items(self, repo: str) -> list[Details]:
        pulls = {pull.number: pull for pull in self.open_pulls(repo)}
        issues = [
            self.host.details(repo, data, None)
            for data in self.pages(self.host.open_issues_url(repo))
        ]
        return [
            pulls.get(item.number, item)
            for item in issues
            if item.kind == "issue" or item.number in pulls
        ]

    def events(self, repo: str, number: int) -> list[Event]:
        return [self.host.event(data) for data in self.pages(self.host.events_url(repo, number))]

    def body_history(
        self, item: Details, until: str | None = None
    ) -> tuple[str, list[Edit] | None]:
        """(the item's body, its edits as Edit, oldest first,
        the earliest the original body where it was edited).
        None in place of the edits where a proxy refuses GraphQL.
        Pages the edits, newest first, until one precedes until where given, else to the first."""
        edits, after = [], None
        while True:
            query = self.host.body_history(item.repo, item.number, after)
            try:
                body, page, after = self.host.history_page(self.graphql(item.repo, query))
            except NoGraphQL:
                return item.body, None
            edits += page
            if after is None or until is not None and any(edit.time < until for edit in page):
                break
        # The host lists newest first and dates to the second.
        return body, sorted(reversed(edits), key=lambda edit: edit.time)

    def text_edits(
        self, item: Details, history: list[Edit] | None, since: str | None = None
    ) -> list[TextEdit]:
        """Each edit of item's title and description, oldest first, those from since on where given.
        The text item opened with is no edit.
        history: the edits that body_history gives; None adds none of the description."""
        titles = [
            TextEdit("title", event.actor, event.time)
            for event in self.events(item.repo, item.number)
            if event.rename
        ]
        opening = item.created, item.author
        bodies = [
            TextEdit("description", edit.editor, edit.time)
            for edit in history or ()
            if (edit.time, edit.editor) != opening
        ]
        found = [edit for edit in titles + bodies if since is None or edit.time >= since]
        return sorted(found, key=lambda edit: edit.time)

    def checks(self, repo: str, pull: Details, whole: bool = False) -> Checks:
        """The Checks of the PR's head: pending while a check runs, failed where one failed;
        with none, passed where the head holds no workflow file;
        else conflicting where an open or draft PR conflicts with its base, read anew,
        pending while the host has yet to judge that and for QUIET seconds, then passed.
        whole: as for commit_checks."""
        runs = self.commit_checks(repo, pull.sha, whole=whole, head=pull.head_id)
        if runs:
            return ran(pull.sha, runs)
        committed, workflows = self.head(repo, pull.sha)
        if not workflows:
            return Checks(pull.sha, (), "passed", (), "")
        reopened = [
            event.time for event in self.events(repo, pull.number) if event.kind == "reopened"
        ]
        began = max([committed, pull.created, *reopened, self.pushed(pull)])
        read = self.pull(repo, pull.number)
        # GitHub does not judge the conflict of a merged or closed PR.
        conflicts = read.conflicts if read.state in ("open", "draft") else False
        if conflicts:
            return Checks(pull.sha, (), "conflicting", workflows, began)
        until = quiet_until(began)
        if conflicts is None or self.now is not None and self.now < until:
            return Checks(pull.sha, (), "pending", workflows, "")
        return Checks(pull.sha, (), "passed", workflows, until)

    def pushed(self, pull: Details) -> str:
        """When the PR's head was pushed; empty where the host does not say or refuses the read."""
        # The workspace lists a renamed repo, and its token, by the name in pull.repo.
        repo = pull.head_repo if pull.fork else pull.repo
        if not repo:
            return ""
        try:
            data = self.get(self.host.activity_url(repo, pull.head))[0]
        except HostError as error:
            # epc's own refusal too: it can have no token for a stranger's fork.
            if not error.lasting:
                raise
            return ""
        return self.host.push_time(data, pull.sha)

    def branch_head(self, repo: str, branch: str) -> str | None:
        """The commit the host holds for branch; None where it holds no branch of that name."""
        try:
            return self.get(self.host.branch_url(repo, branch))[0]["commit"]["sha"]
        except HostError as error:
            if error.status not in (404, 409):
                raise
            return None

    def branch_checks(self, repo: str, branch: str) -> Checks | None:
        """The Checks of the head the host holds for branch; None where it holds none.
        A head with no checks is pending for QUIET seconds where it holds a workflow file.
        The checks are the whole ones of commit_checks, less what GitHub refuses of the runs."""
        url = self.host.statuses_url(repo, urllib.parse.quote(branch, safe=""))
        try:
            status = self.get(url)[0]
        except HostError as error:
            if error.status not in (404, 409, 422):
                raise
            return None
        try:
            return self.commit_verdict(repo, status["sha"], status, whole=True)
        except HostError as error:
            if error.status not in (403, 404):
                raise
            # A refusal of another read repeats here and raises.
            return self.commit_verdict(repo, status["sha"], status)

    def commit_sha(self, repo: str, sha: str) -> str:
        """The full SHA of the commit that sha, whole or short, names."""
        return self.get(self.host.commit_url(repo, sha))[0]["sha"]

    def commit_verdict(
        self, repo: str, sha: str, status: dict[str, Any] | None = None, whole: bool = False
    ) -> Checks:
        """The Checks of a commit: with none,
        pending for QUIET seconds where it holds a workflow file, else passed.
        status, whole: as for commit_checks."""
        runs = self.commit_checks(repo, sha, status, whole)
        if runs:
            return ran(sha, runs)
        committed, workflows = self.head(repo, sha)
        young = bool(workflows) and self.now is not None and self.now < quiet_until(committed)
        return Checks(sha, (), "pending" if young else "passed", workflows, "")

    def teams(self, org: str) -> list[Team]:
        """The organization's teams that the token's login can see."""
        return [
            Team(entry["id"], entry["slug"], style.escaped(entry["name"]))
            for entry in self.pages(self.host.teams_url(org))
        ]

    def team_members(self, org: str, slug: str) -> set[str]:
        """The logins in lower case, those of child teams too."""
        members = self.pages(self.host.team_members_url(org, slug))
        return {member["login"].lower() for member in members}

    def limits(self, repo: str, accounts: Sequence[str], agents: agent.Presence | None) -> Limits:
        """Reads only: the limits that keep the agents' login from merging its own PRs in repo.
        accounts: the machine accounts to check, that of agents among them.
        agents: the agents' login there; None where they have none of their own."""
        found = Limits(self, repo, accounts, agents)
        found.read()
        return found

    def open_secrets(self, repo: str, branch: str) -> int:
        """How many Actions secrets a workflow on a branch besides branch can read,
        of those the host shows."""

        def shown(url: str, key: str) -> list[Any]:
            try:
                return self.pages(url, key)
            except UNREADABLE:
                return []

        count = len(shown(self.host.secrets_url(repo), "secrets"))
        count += len(shown(self.host.org_secrets_url(repo), "secrets"))
        for place in shown(self.host.environments_url(repo), "environments"):
            name = place["name"]
            if self.host.custom_policies(place):
                url = self.host.branch_policies_url(repo, name)
                if not self.host.past(shown(url, "branch_policies"), branch):
                    continue
            count += len(shown(self.host.secrets_url(repo, name), "secrets"))
        return count

    def new_team(self, org: str, name: str, own: str) -> Change:
        """own: the token's login, which GitHub makes the team's one member."""
        line = f"{org}: create the team {name} with {own} as its one member"
        body = {"name": name, "privacy": "closed"}
        return Change(style.escaped(line), ("POST", self.host.new_team_url(org), body))

    def anew(self) -> Session:
        """A Session of the same token that has read nothing."""
        return Session(self.host, self.token)

    def commit_checks(
        self,
        repo: str,
        sha: str,
        status: dict[str, Any] | None = None,
        whole: bool = False,
        head: int | None = None,
    ) -> tuple[Check, ...]:
        """status: the host's combined status of sha, where already read.
        whole: also the workflow runs that unreported gives; raises where the host refuses them.
        head: as for check_runs."""
        listed = (
            self.pages(self.host.workflow_runs_url(repo, sha), "workflow_runs") if whole else None
        )
        runs = self.check_runs(repo, sha, head, listed)
        own = self.host.of_head(listed or [], head)[0]
        reported = tuple(map(self.host.workflow_check, own))
        runs += unreported(runs, reported, self.host.workflow_runs(own))
        if status is None:
            status = self.get(self.host.statuses_url(repo, sha))[0]
        return runs + tuple(self.host.status(data) for data in status.get("statuses") or ())

    def check_runs(
        self,
        repo: str,
        sha: str,
        head: int | None = None,
        listed: list[Any] | None = None,
        before: str = "",
    ) -> tuple[Check, ...]:
        """The standing check runs of sha, less those of another head repository's workflow runs.
        head: the id of the head repository whose checks they are, as for GitHub.of_head.
        listed: the workflow runs of sha, where already read.
        before: only those started by that time.
        Where the host refuses the workflow runs, none is left out."""
        runs = tuple(
            self.host.check_run(data)
            for data in self.pages(self.host.check_runs_url(repo, sha), "check_runs")
        )
        key = repo.lower()
        # Only a check run of GitHub Actions has a workflow run.
        if listed is None and any(run.job and (key, run.suite) not in self.suites for run in runs):
            listed = self.workflow_runs(repo, sha)
        self.suites.update({(key, data["check_suite_id"]): data for data in listed or ()})
        known = [
            self.suites[key, suite]
            for suite in {run.suite for run in runs}
            if (key, suite) in self.suites
        ]
        others = self.host.of_head(known, head)[1]

        def placed() -> Placed:
            found = self.workflow_runs(repo, sha) if listed is None else listed
            return self.host.workflow_runs(self.host.of_head(found, head)[0])

        return standing_runs(
            tuple(
                run
                for run in runs
                if run.suite not in others and (not before or run.started <= before)
            ),
            placed,
        )

    def merged_last(self, repo: str, branch: str) -> list[dict[str, Any]]:
        """The PRs merged into branch among the closed PRs of the list's first page,
        the one merged last first."""
        entries = self.get(self.host.closed_pulls_url(repo))[0]
        merged = [
            entry for entry in entries if entry.get("merged_at") and entry["base"]["ref"] == branch
        ]
        return sorted(merged, key=lambda entry: entry["merged_at"], reverse=True)

    def passing_checks(self, repo: str, branch: str) -> Passing:
        """The checks to require on branch, judged on the five PRs merged last into it:
        none where GitHub Actions ran nothing on one of them."""
        heads = [
            self.check_runs(repo, entry["head"]["sha"], head_id(entry), before=entry["merged_at"])
            for entry in self.merged_last(repo, branch)[:5]
        ]
        if not heads:
            return Passing((), 0, ())

        def passed(name: str, runs: tuple[Check, ...]) -> bool:
            named = [run for run in runs if run.name == name]
            return any(run.app for run in named) and all(run.result == "success" for run in named)

        found = {
            run.name: run.app
            for run in heads[0]
            if run.app and all(passed(run.name, runs) for runs in heads)
        }
        others = {run.name for run in heads[0]} - set(found)
        return Passing(tuple(sorted(found.items())), len(heads), tuple(sorted(others)))

    def last_merged(self, repo: str, branch: str) -> tuple[int, bool] | None:
        """(number, whether its head has a check) of the PR merged last into branch
        among the closed PRs of the list's first page; None where none there is."""
        merged = self.merged_last(repo, branch)
        if not merged:
            return None
        last = merged[0]
        checks = self.commit_checks(repo, last["head"]["sha"], head=head_id(last))
        return last["number"], bool(checks)

    def requires_check(self, repo: str, branch: str) -> bool:
        """Whether a ruleset or the classic protection of branch requires a check or a workflow."""
        for rule in self.pages(self.host.rules_url(repo, branch)):
            if rule["type"] == "workflows" or (
                rule["type"] == "required_status_checks"
                and rule["parameters"]["required_status_checks"]
            ):
                return True
        protection = self.get(self.host.branch_url(repo, branch))[0]["protection"]
        return bool(protection["required_status_checks"]["contexts"])

    def merge_queue(self, repo: str, branch: str) -> bool:
        rules = self.pages(self.host.rules_url(repo, branch))
        return any(rule["type"] == "merge_queue" for rule in rules)

    def has_ruleset(self, repo: str, name: str) -> bool:
        """Whether repo has a ruleset of its own of that name, in force or not."""
        return any(entry["name"] == name for entry in self.pages(self.host.ruleset_list_url(repo)))

    def lacks_rulesets(self, repo: str, branch: str) -> bool:
        """Whether the repo's plan has no rulesets; False where the read fails otherwise."""
        try:
            self.get(self.host.rules_url(repo, branch))
        except HostError as error:
            return self.host.plan_lacks(error)
        return False

    def workflow_runs(self, repo: str, sha: str) -> list[Any]:
        """The workflow runs of sha; none where the host refuses the list."""
        try:
            return self.pages(self.host.workflow_runs_url(repo, sha), "workflow_runs")
        except HostError as error:
            if error.status not in (403, 404):
                raise
            return []

    def runs_of(self, repo: str, sha: str, checks: Sequence[Check]) -> dict[int, list[Check]]:
        """{workflow run: those of checks that are its own}, checks being of sha;
        a check that GitHub Actions does not run is in none.
        Refuses where GitHub does not list the workflow run of a job."""
        ids: dict[int, int] = {}
        if any(check.job for check in checks):
            url = self.host.workflow_runs_url(repo, sha)
            ids = {data["check_suite_id"]: data["id"] for data in self.pages(url, "workflow_runs")}
        out: dict[int, list[Check]] = {}
        for check in checks:
            if check.job and check.suite not in ids:
                name = style.escaped(check.name)
                raise Refused(f"GitHub lists no workflow run for the check {name} of {sha}")
            if run := ids[check.suite] if check.job else check.run:
                out.setdefault(run, []).append(check)
        return out

    def rerun_failed(self, repo: str, run: int) -> None:
        """Asks GitHub to run the failed jobs of the workflow run again."""
        # The body of the 201 is empty or an empty object.
        self.request(self.host.rerun_url(repo, run), "POST", {}, None, read=lambda body: None)

    def head(self, repo: str, sha: str) -> tuple[str, tuple[str, ...]]:
        """(the commit's time, its workflow files), each read once."""
        key = (repo.lower(), sha)
        if key not in self.heads:
            try:
                workflows = self.host.workflow_files(
                    self.get(self.host.workflows_url(repo, sha))[0]
                )
            except HostError as error:
                if error.status != 404:
                    raise
                workflows = ()
            committed = (
                self.host.commit_time(self.get(self.host.commit_url(repo, sha))[0])
                if workflows
                else ""
            )
            self.heads[key] = committed, workflows
        return self.heads[key]

    def edit_body(
        self,
        repo: str,
        number: int,
        edit: Callable[[str], str],
        claim: bool = False,
        correction: bool = False,
    ) -> bool:
        """Writes edit(body), then checks the write against the edit history:
        where another writer's body came in between, edit runs again, on that body,
        and the result is written; where edit then raises, that body is written back.
        A body that changes only in line endings or trailing whitespace is not written.
        A write stands, and marks the run, where it may have lost another's change
        or the history does not show whether it did, though the host refuses nothing.
        claim: the edit writes an Owner line, so it may change a body
        that another orchestrator owns, for which any other edit raises tracking.Owned.
        correction: such a body passes also where the issue is closed as this write reads it,
        unless the edit changes its owner.
        Returns whether it wrote."""
        with item_lock(f"{repo}#{number}"):
            return self.edit_held(repo, number, edit, claim, correction=correction)

    def edit_held(
        self,
        repo: str,
        number: int,
        edit: Callable[[str], str],
        claim: bool,
        footer: bool = False,
        correction: bool = False,
    ) -> bool:
        """edit_body under the item's lock; where footer, a body with a proxy's footer is written
        without it, also where edit changes nothing.
        A write that the host made and answered with an error counts as made."""
        from epicycle import tracking

        url = self.host.item_url(repo, number)
        data = self.get(url)[0]
        item = self.host.details(repo, data, None)
        before = item.body
        written = edit(before)
        if correction:
            claim = claim or tracking.corrects(item, written)
        footed = footer and before != (data.get("body") or "")
        if normalised(written) == normalised(before) and not footed:
            return False
        if not claim:
            tracking.check_owner(self, item)
        for count in range(1, WRITES + 1):
            try:
                self.get(url, "PATCH", {"body": written})
            except HostError as error:
                answered = isinstance(error, Refused) or (
                    error.sent is not None and error.sent < 500
                )
                # A repair can read as the other writer's own edit: the history shows none as made.
                since = data.get("updated_at") or "" if count == 1 else ""
                made = not answered and self.made(repo, number, since, before, written, footed)
                if not made:
                    # A repair that went unwritten leaves the write below it.
                    if count > 1:
                        overwrote(item.reference)
                    elif made is None:
                        unverified(item.reference, error)
                    raise
            other = self.other_body(repo, number, before, written)
            if other is None:
                break
            if count == WRITES:
                overwrote(item.reference)
                break
            try:
                if not claim:
                    tracking.check_owner(self, replace(item, body=other))
                repaired = edit(other)
            except Exception:
                self.write_back(url, item.reference, other)
                raise
            if normalised(repaired) == normalised(written):
                break
            before, written = written, repaired
        return True

    def made(
        self,
        repo: str,
        number: int,
        since: str,
        before: str,
        written: str,
        footed: bool,
    ) -> bool | None:
        """Whether the host made the write of written over before, which it answered with an error:
        True where the body read back has it, or an edit above that of before;
        else None where another's write may hide it.
        since: the item's last update ahead of the write; where empty, the body alone tells."""
        held = self.read_back(self.host.item_url(repo, number))
        wanted = normalised(written)
        # Where the write only drops a footer, the text reads the same before and after.
        if held is not None and wanted == normalised(
            held.get("body") or "" if footed else self.host.text(held)
        ):
            return True
        try:
            edits = self.history(repo, number, written) if since else []
        except NoGraphQL:
            return False
        except HostError:
            edits = []
        for edit in edits:
            # The edit of before and those below it are older than the write, and can read the same.
            if edit.time <= since and normalised(edit.body) == normalised(before):
                break
            if normalised(edit.body) == wanted:
                return True
        unchanged = held is not None and normalised(self.host.text(held)) == normalised(before)
        return False if unchanged else None

    def read_back(self, url: str) -> dict[str, Any] | None:
        """The item's entry, read anew; None where it goes unread."""
        try:
            return self.get(url)[0]
        except HostError:
            return None

    def write_back(self, url: str, reference: str, other: str) -> None:
        try:
            self.get(url, "PATCH", {"body": other})
        except HostError as error:
            held = self.read_back(url)
            if held is not None and normalised(self.host.text(held)) == normalised(other):
                return
            print(
                f"epc: {reference}: this command's edit overwrote another writer's, and writing that one back failed: "
                f"{error}; restore it from the edit history of {reference}",
                file=sys.stderr,
                flush=True,
            )
            UNSETTLED.append(reference)

    def history(self, repo: str, number: int, written: str) -> list[Edit]:
        """The item's body edits, newest first, far enough to hold written and the edit below it.
        A history lacking the write is read once more, a second later."""
        for wait in (0, 1):
            time.sleep(wait)
            # The long page only where the short one lacks this edit with another below.
            for size in (5, 100):
                query = self.host.body_history(repo, number, size=size)
                _, edits, after = self.host.history_page(self.graphql(repo, query))
                held = [normalised(edit.body) == normalised(written) for edit in edits]
                if after is None or True in held and False in held[held.index(True) :]:
                    break
            if True in held:
                break
        return edits

    def other_body(self, repo: str, number: int, before: str, written: str) -> str | None:
        """The body another writer wrote ahead of the write of written over before;
        None where the edit history holds none, goes unread, or holds a newer edit.
        Where a proxy refuses GraphQL, no write is checked, and nothing says so.
        A newer edit marks the run,
        and so does a write left unchecked where the host refuses nothing."""
        reference = f"{repo}#{number}"
        try:
            edits = self.history(repo, number, written)
        except NoGraphQL:
            return None
        except HostError as error:
            if isinstance(error, Refused) or self.host.refused(error):
                print(
                    f"epc: {reference}: cannot check whether this command's edit overwrote another writer's: "
                    f"{error}",
                    flush=True,
                )
            else:
                unverified(reference, error)
            return None
        held = [normalised(edit.body) == normalised(written) for edit in edits]
        if True not in held:
            unverified(reference, "the first page of the edit history does not have this edit")
            return None
        newest = held.index(True)
        below = next((index for index in range(newest, len(edits)) if not held[index]), len(edits))
        if below == len(edits) or normalised(edits[below].body) == normalised(before):
            return None
        # A write that only drops a footer reads like the body before it.
        # Where the next older edit reads so too, nobody wrote in between.
        if normalised(written) == normalised(before) and below > newest + 1:
            return None
        if newest > 0:
            overwrote(reference)
            return None
        return edits[below].body

    def create_pull(self, repo: str, head: str, base: str, title: str, body: str) -> Details:
        data = {"head": head, "base": base, "title": title, "body": body, "draft": True}
        answer = self.get(self.host.pulls_url(repo), "POST", data)[0]
        return self.host.pull_details(repo, answer)

    def mark(self, repo: str, number: int, node: str, ready: bool) -> None:
        """Marks the PR, node its GraphQL ID, ready where ready, else a draft.
        Where a proxy refuses GraphQL, the proxy's own route does it,
        and a read of the PR tells whether it did."""
        try:
            self.graphql(repo, self.host.ready_mutation(node, ready))
            return
        except NoGraphQL:
            pass
        failed = HostError("the cloud session's proxy did not change it")
        try:
            self.get(self.host.proxy_draft_url(repo, number, ready), "POST")
        except HostError as error:
            failed = error
        if bool(self.get(self.host.pull_url(repo, number))[0].get("draft")) != ready:
            return
        wanted = "ready" if ready else "a draft"
        raise type(failed)(
            f"{repo}#{number} is not {wanted}: {failed}; "
            f"mark it {wanted} at {self.host.pull_page(repo, number)}",
            failed.sent,
            failed.detail,
            failed.headers,
        )

    def drop_footer(self, repo: str, number: int) -> None:
        """Writes the item's body without the proxy's footers, where it holds one, as edit_body."""
        with item_lock(f"{repo}#{number}"):
            self.edit_held(repo, number, lambda text: text, claim=False, footer=True)

    def ready(self, repo: str, number: int, sha: str | None) -> None:
        """Marks the PR ready, refusing a head other than sha."""
        data = self.get(self.host.pull_url(repo, number))[0]
        head = data["head"]["sha"]
        if head != sha:
            raise HostError(f"the head of {repo}#{number} moved to {head[:12]}")
        if data.get("draft"):
            self.mark(repo, number, data.get("node_id") or "", True)

    def change(self, item: Details, **fields: str) -> Details:
        """Sets fields of item, of title, state, state_reason and a PR's base;
        returns item as the host's answer has it.
        Raises HostError where the answer shows that a value did not take."""
        pull = item.kind == "pr"
        url = self.host.pull_url if pull else self.host.item_url
        data = self.get(url(item.repo, item.number), "PATCH", fields)[0]
        kept = [name for name, value in fields.items() if self.host.field(data, name) != value]
        if kept:
            raise Refused(f"{self.host.name} did not set the {', '.join(kept)} of {item.reference}")
        if pull:
            return self.host.pull_details(item.repo, data)
        return self.host.details(item.repo, data, None)

    def assign(self, repo: str, number: int, user: str) -> None:
        """Assigns the workspace's user.
        GitHub reports no error for a login without access: its answer lacks the login."""
        from epicycle import config

        url = self.host.assignees_url(repo, number)
        answer = self.get(url, "POST", {"assignees": [user]})[0]
        if user.lower() not in (login(held).lower() for held in answer.get("assignees") or ()):
            assert self.tokens is not None and self.tokens.root is not None  # user's source
            raise NotAssigned(
                f"{self.host.name} did not assign {user} to {repo}#{number}; give it access to "
                f"{repo}, or correct `user` in {self.tokens.root / config.CONFIG}"
            )

    def unassign(self, repo: str, number: int, login: str) -> None:
        self.get(self.host.assignees_url(repo, number), "DELETE", {"assignees": [login]})

    def requested_reviewers(self, repo: str, number: int) -> tuple[list[str], list[str]]:
        """(the logins, the team slugs) that the PR asks for a review."""
        return self.host.reviewers(self.get(self.host.reviewers_url(repo, number))[0])

    def request_review(self, repo: str, number: int, login: str) -> None:
        self.get(self.host.reviewers_url(repo, number), "POST", {"reviewers": [login]})

    def unrequest_review(self, repo: str, number: int, login: str) -> None:
        self.get(self.host.reviewers_url(repo, number), "DELETE", {"reviewers": [login]})

    def issue_types(self, repo: str) -> list[str]:
        try:
            data = self.get(self.host.issue_types_url(repo))[0]
        except HostError as error:
            if error.status not in (403, 404):
                raise
            return []
        return self.host.type_names(data) if isinstance(data, list) else []

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        kind: str | None = None,
    ) -> Details:
        """A type the repo does not offer gives way to none."""
        offered = kind if kind is not None and kind in self.issue_types(repo) else None
        data = self.get(
            self.host.new_issue_url(repo), "POST", self.host.issue_data(title, body, offered)
        )[0]
        return self.host.details(repo, data, None)

    def comment(self, repo: str, number: int, text: str) -> str:
        """Posts text on the issue or PR; returns the comment's URL.
        Refuses a text that has the mark of a review record, which only post_comment takes."""
        from epicycle import review

        if review.MARK in text:
            raise Refused(
                f"the text has `{review.MARK}`, the mark of a review record; "
                "leave the mark out, or run `epc review record`"
            )
        return self.post_comment(repo, number, text)

    def post_comment(self, repo: str, number: int, text: str) -> str:
        return self.host.html_url(
            self.get(self.host.new_comment_url(repo, number), "POST", {"body": text})[0]
        )

    def review_thread(self, repo: str, number: int, comment: int) -> int | None:
        """The id of the first comment of the thread of review comment `comment` of the PR;
        None where it holds none."""
        return self.host.thread_root(
            self.pages(self.host.review_comments_url(repo, number)), comment
        )

    def reply_review(self, repo: str, number: int, thread: int, text: str) -> str:
        """Posts text in the thread of review comment `thread`; returns the reply's URL."""
        return self.host.html_url(
            self.get(self.host.review_reply_url(repo, number, thread), "POST", {"body": text})[0]
        )

    def edit_comment(self, repo: str, comment: int, text: str) -> None:
        self.get(self.host.comment_url(repo, comment), "PATCH", {"body": text})

    def add_sub_issue(
        self, repo: str, number: int, sub: Details, before: Details | None = None
    ) -> None:
        """Makes sub the issue's last sub-issue, or places it ahead of before;
        it leaves a parent it had in the same write."""
        self.get(
            self.host.sub_issues_base(repo, number),
            "POST",
            {"sub_issue_id": sub.id, "replace_parent": True},
        )
        if before is not None:
            self.move_sub_issue(repo, number, sub, before_id=before.id)

    def move_sub_issue(self, repo: str, number: int, sub: Details, **anchor: int) -> None:
        """Moves sub among the issue's sub-issues, anchor its before_id or after_id."""
        self.get(
            self.host.sub_issue_priority_url(repo, number),
            "PATCH",
            {"sub_issue_id": sub.id, **anchor},
        )

    def remove_sub_issue(self, repo: str, number: int, sub: Details) -> None:
        self.get(self.host.remove_sub_issue_url(repo, number), "DELETE", {"sub_issue_id": sub.id})

    def advance(self, issue: Details, status: str) -> bool:
        """Best effort: a refused write passes.
        Whether it wrote."""
        if issue.status not in STATUSES or STATUSES.index(issue.status) >= STATUSES.index(status):
            return False
        try:
            self.get(self.host.item_url(issue.repo, issue.number), "PATCH", {"status": status})
        except HostError:
            return False
        return True

    def set_status(self, issue: Details, status: str) -> bool:
        """Whether it wrote."""
        if issue.status == status:
            return False
        self.get(self.host.item_url(issue.repo, issue.number), "PATCH", {"status": status})
        return True

    def sub_issues(self, repo: str, number: int) -> list[Details]:
        return [
            self.host.details(self.host.entry_repo(data), data, None)
            for data in self.pages(self.host.sub_issues_url(repo, number))
        ]

    def changed_files(self, repo: str, number: int) -> list[dict[str, Any]]:
        """The PR's files, as GitHub.changed_file gives each; the host lists at most 3000."""
        url = self.host.files_url(repo, number)
        return [self.host.changed_file(data) for data in self.pages(url)]

    def open_issues(self, repo: str) -> list[Details]:
        return [
            self.host.details(repo, data, None)
            for data in self.pages(self.host.open_issues_url(repo))
            if "pull_request" not in data
        ]

    def head_pulls(
        self, repo: str, branch: str, state: str = "all", fork: str | None = None
    ) -> list[Details]:
        """The PRs of repo from branch of repo itself, or of fork, oldest first."""
        found = (
            self.host.pull_details(repo, data)
            for data in self.pages(self.host.head_pulls_url(repo, branch, state, fork))
        )
        return sorted(
            (pull for pull in found if pull.fork == (fork is not None) and pull.head == branch),
            key=lambda pull: pull.number,
        )

    def merged_pulls(self, repo: str, tip: str, since: str) -> list[Details]:
        """The merged PRs into any branch, updated at since or later (MERGED).
        tip: the commit the default branch is fetched at."""
        first = self.host.closed_pulls_url(repo)
        entries, url = MERGED.get((first, tip), ([], first))
        # The newest updated come first.
        while url and (not entries or entries[-1].get("updated_at", "") >= since):
            data, url = self.get(url, repo=repo)
            entries = entries + data
            MERGED[first, tip] = entries, url
        recent = (entry for entry in entries if entry.get("updated_at", "") >= since)
        found = (self.host.pull_details(repo, entry) for entry in recent)
        return [pull for pull in found if pull.state == "merged"]

    @contextlib.contextmanager
    def limits_apart(self) -> Generator[None]:
        """For a read that the work goes on without: a refused token or a limit it meets
        stops no other request of the token and fails no `epc sync`."""
        tokens = self.tokens
        if tokens is None or tokens.refusals is None:
            yield
            return
        held, tokens.refusals = tokens.refusals, dict(tokens.refusals)
        try:
            yield
        finally:
            tokens.refusals = held

    def open_pulls(self, repo: str) -> list[Details]:
        return [
            self.host.pull_details(repo, data)
            for data in self.pages(self.host.open_pulls_url(repo))
        ]

    def trusted_open(self, pull: Details) -> bool:
        return pull.state in ("open", "draft") and self.trusted(pull.repo, pull.author)

    def default_branch(self, repo: str) -> str:
        return self.host.default_branch(self.repo(repo))

    def parent(self, repo: str) -> str | None:
        return self.host.parent(self.repo(repo))

    def sync_fork(self, repo: str, branch: str) -> None:
        self.get(self.host.merge_upstream_url(repo), "POST", {"branch": branch})

    def user_fork(self, upstream: str) -> str | None:
        login = self.token_user.get("login")
        if not login:
            raise Refused(f"{self.host.user_url()}: the token does not name a user")
        name = f"{login}/{upstream.split('/', 1)[1]}"
        try:
            data = self.get(self.host.repo_url(name))[0]
        except HostError as error:
            if error.status == 404:
                return None
            raise
        parent = self.host.parent(data) if isinstance(data, dict) else None
        if not parent or parent.lower() != upstream.lower():
            return None
        self.repos[data["full_name"].lower()] = data
        return data["full_name"]

    def make_fork(self, upstream: str) -> tuple[str, bool]:
        """(owner/repo, whether the host made it now) of the token user's fork of upstream.
        An answer naming the fork's parent is kept as the fork's answer."""
        url = self.host.forks_url(upstream)
        asked = self.now
        data = self.get(url, "POST", {})[0]
        if not isinstance(data, dict) or not isinstance(data.get("full_name"), str):
            raise Refused(f"{url}: malformed answer")
        created = data.get("created_at")
        made = not (asked and isinstance(created, str) and created < asked)
        if self.host.parent(data):
            self.repos[data["full_name"].lower()] = data
        return data["full_name"], made

    def turn_on_issues(self, repo: str) -> bool:
        url = self.host.repo_url(repo)
        data = self.get(url)[0]
        if isinstance(data, dict) and data.get("has_issues") is True:
            return False
        self.get(url, "PATCH", {"has_issues": True})
        return True

    def repo(self, repo: str) -> dict[str, Any]:
        if repo.lower() not in self.repos:
            url = self.host.repo_url(repo)
            data = self.get(url)[0]
            if not isinstance(data, dict):
                raise Refused(f"{url}: malformed answer")
            self.repos[repo.lower()] = data
        return self.repos[repo.lower()]

    def holds(self, repo: str, path: str, ref: str) -> bool:
        return self.contents(repo, path, ref) is not None

    def contents(self, repo: str, path: str, ref: str) -> object:
        """The host's answer on path at ref, for GitHub.file_bytes; None where there is no path."""
        try:
            return self.get(self.host.contents_url(repo, path, ref))[0]
        except HostError as error:
            if error.status == 404:
                return None
            raise

    def parts(self, details: Details, since: str | None = None) -> list[Part]:
        found = [
            self.host.part(kind, data)
            for kind, url in self.host.parts_urls(
                details.repo, details.number, details.kind == "pr", since
            ).items()
            for data in self.pages(url)
        ]
        if since:
            found = [part for part in found if part is not None and part.time >= since]
        return sorted((part for part in found if part is not None), key=lambda part: part.time)

    def trusted(self, repo: str, author: str) -> bool:
        """Whether author is of the core trust level in repo.
        Where the host refuses the permission read to a token without push access, or answers 404,
        only the principal and the token's login are core.
        With tokens, in a repo the workspace does not list,
        only the principal and the agents' login are core, and the host is not asked.
        The workspace's user field gives no trust."""
        key = (repo.lower(), author.lower())
        if key not in self.permissions:
            self.permissions[key] = self.judged(repo, author)
        return self.permissions[key]

    def trust_level(self, repo: str, author: str, association: str = "") -> str:
        if self.trusted(repo, author):
            return CORE
        return (
            TEAM
            if association in self.host.TEAM and not author.lower().endswith("[bot]")
            else COMMUNITY
        )

    def judged(self, repo: str, author: str) -> bool:
        name = author.lower()
        listed = self.tokens is None or self.tokens.lists(repo)
        if name.endswith("[bot]"):
            if name == self.own_login() or (
                self.identified()
                and self.tokens is not None
                and name == self.tokens.login().lower()
            ):
                return True
            if not listed:
                return False
            owner = self.app_owner(author[: -len("[bot]")], repo)
            return (
                owner is not None
                and owner.lower() != self.host.HOST_APPS
                and self.trusted(repo, owner)
            )
        url = self.host.permission_url(repo, author)
        try:
            data = self.get(url)[0] if listed else {}
        except HostError as error:
            if error.status != 404 and not self.unpushed(repo, error):
                raise
            data = {}
        if not isinstance(data, dict):
            raise Refused(f"{url}: malformed answer")
        return (
            self.host.writes(data)
            or name == self.own_login()
            or name == (self.principal or "").lower()
        )

    def unpushed(self, repo: str, error: HostError) -> bool:
        """False for a 403 naming a rate limit, with or without rate-limit headers."""
        if error.status != 403:
            return False
        return self.host.push_refusal(error.detail) or self.host.unpushable(self.repo(repo))

    def identified(self) -> bool:
        """Whether agents write as a login of their own: the app's bot or the machine account."""
        return self.tokens is not None and self.tokens.who is not None

    def own_login(self) -> str | None:
        """The login the session's token writes as, lowercased; None for the app's."""
        if self.tokens is not None and self.tokens.who is not None:
            return self.tokens.account.lower() if self.tokens.account else None
        return (self.token_user.get("login") or "").lower()

    def app_owner(self, slug: str, repo: str) -> str | None:
        if slug.lower() not in self.apps:
            url = self.host.app_url(slug)
            try:
                data = self.get(url, repo=repo)[0]
            except HostError as error:
                if error.status != 404 and not self.host.proxy_refuses(error, self.host.NO_ACCESS):
                    raise
                data = {"owner": None}
            if not isinstance(data, dict):
                raise Refused(f"{url}: malformed answer")
            found = login(data.get("owner"))
            self.apps[slug.lower()] = None if found == "ghost" else found
        return self.apps[slug.lower()]

    @functools.cached_property
    def token_user(self) -> dict[str, Any]:
        url = self.host.user_url()
        try:
            data = self.get(url)[0]
        except HostError as error:
            if error.status not in (403, 404):
                raise
            return {}
        if not isinstance(data, dict) or not isinstance(data.get("login") or "", str):
            raise Refused(f"{url}: malformed answer")
        return data

    @functools.cached_property
    def principal(self) -> str | None:
        """The login the credentials act for: the agents' app's owner, else the token's person."""
        owner = None if self.tokens is None else self.tokens.owner()
        return owner or self.host.person(self.token_user)

    @property
    def user(self) -> str | None:
        """The login that takes assignments and review requests; None where none is named.
        Trust reads principal instead."""
        return None if self.tokens is None else self.tokens.user_login()

    def no_user(self) -> str:
        """The message where user is None."""
        from epicycle import config

        return config.no_user(None if self.tokens is None else self.tokens.root)


# What a read of a malformed answer raises beside a HostError.
UNREADABLE = (HostError, KeyError, TypeError, AttributeError)
# What is wrong, then the fix if an admin of the repo can make it; None for a limit that holds.
Missing = Optional[tuple[str, ...]]


class Limits:
    """The limits that keep the agents' login from merging its own PRs in a repo.
    approval, role and permissions, actions, and second_login each read one.
    findings: a line for each one that is missing or unread.
    writes: whether each login of agents can write to the repo; None where that is unread.
    teamless: the organization whose team `epc doctor --fix` has to make a ruleset ask."""

    APP = "the agents' app"
    # The roles of a machine account with which it cannot change or bypass a ruleset.
    ROLES = ("write", "triage", "read", "none")
    COMMAND = "epc doctor --fix"
    FIX = f"run `{COMMAND}`"

    def __init__(
        self,
        session: Session,
        repo: str,
        accounts: Sequence[str],
        agents: agent.Presence | None,
    ) -> None:
        self.session, self.host, self.repo = session, session.host, repo
        self.accounts, self.agents = accounts, agents
        self.findings: list[style.Finding] = []
        self.writes: dict[str, bool | None] = {}
        self.data: dict[str, Any] = {}
        self.rules: list[dict[str, Any]] | None = None
        self.has_rulesets = True
        self.admin = True
        self.teamless: str | None = None
        # Whether a write of `agent limits` sets a limit without a further team.
        self.correctable = False
        # GitHub's answer where Actions can approve PRs.
        self.workflow: dict[str, Any] | None = None
        self.unbypassed = functools.cache(self.holds_agents)

    def read(self) -> None:
        """Leaves out a fork, and past the first limit a repo whose plan has no rulesets."""
        self.judge(self.repo, self.host.repo_page(self.repo), self.load)
        if self.findings or self.host.fork(self.data):
            return
        repo, host = self.repo, self.host
        rulesets, access = host.rulesets_page(repo), host.access_page(repo)
        self.judge("the rules for merging", rulesets, self.approval)
        if not self.has_rulesets:
            return
        for account in self.accounts:
            role = partial(self.role, account)
            self.judge(f"the role of the agents' account {account}", access, role)
        if self.agents and self.agents.app:
            page = host.installations_page(repo)
            what = f"the permissions of {self.APP}"
            self.judge(what, page, self.permissions, for_admin=False)
        page = host.actions_settings_page(repo)
        self.judge("whether GitHub Actions can approve PRs", page, self.actions, hidden=True)
        if self.rules is not None and any(can is not False for can in self.writes.values()):
            self.judge("whose approval a PR needs", rulesets, self.second_login)

    def add(
        self,
        text: str,
        kind: str = style.FAILED,
        command: str | None = None,
        for_admin: bool = True,
    ) -> None:
        """for_admin: as in judge."""
        text, admin = style.escaped(text), self.admin or not for_admin
        self.findings.append(style.Finding(kind, text, command=command, limit=True, admin=admin))

    def judge(
        self,
        what: str,
        page: str,
        read: Callable[[], Missing],
        hidden: bool = False,
        for_admin: bool = True,
    ) -> None:
        """Adds the line of the limit that read finds missing or fails to read.
        hidden: only an admin of the repo can read it.
        for_admin: whether it takes an admin of the repo to mend it."""
        ask = "" if self.admin or not for_admin else f"ask an admin of {self.repo} to "
        try:
            missing = read()
        except UNREADABLE as error:
            refused = error if isinstance(error, HostError) else HostError("malformed answer")
            if self.host.proxy_refuses(refused, self.host.NO_ACCESS):
                away = "ask the user to run `epc doctor` on their machine"
                self.add(f"a cloud session cannot read {what}; {away}", style.NOTE)
            elif not self.admin and (hidden or isinstance(error, Hidden)):
                line = f"only an admin can read {what}; {ask}run `epc doctor`"
                self.add(line, style.NOTE)
            else:
                line = f"cannot read {what}: {refused}; {ask}check {page}"
                self.add(line, for_admin=for_admin)
            return
        if missing:
            wrong, *fix = missing
            command = self.COMMAND if self.FIX in fix else None
            if command and self.admin and environment.agent_session():
                ask = "ask the user to "
            line = "; ".join([f"agents could merge: {wrong}", *(f"{ask}{step}" for step in fix)])
            self.add(line, command=command, for_admin=for_admin)

    def load(self) -> None:
        self.data = self.session.repo(self.repo)
        self.repo = self.host.full_name(self.data, self.repo)
        self.admin = self.host.admin(self.data)

    def one_holds(self, checks: Iterable[Callable[[], bool]]) -> bool:
        """Whether one of checks holds. Where none does, raises the error of one that failed,
        one that judge can turn into a note only for want of another."""
        errors: list[Exception] = []
        for check in checks:
            try:
                if check():
                    return True
            except UNREADABLE as error:
                errors.append(error)
        if errors:
            raise min(errors, key=self.excused)
        return False

    def excused(self, error: Exception) -> int:
        """0 for a failure, 1 for what an admin can read, 2 for a refusal of a cloud session."""
        if isinstance(error, HostError) and self.host.proxy_refuses(error, self.host.NO_ACCESS):
            return 2
        return int(isinstance(error, Hidden))

    def holds_agents(self, ruleset: int) -> bool:
        """Whether only admins, and so no agents, can bypass the ruleset.
        Without the list of who can, the token of the workspace's login reads whether it can,
        which says nothing of another account."""
        from epicycle import agent

        url = self.host.ruleset_url(self.repo, ruleset)
        only = self.host.only_admins(self.session.get(url)[0])
        if only is not None:
            return only
        token = self.agents.token() if self.agents else None
        if self.agents is None or token is None:
            raise Hidden("the answer has no bypass list")
        if Session(self.host, token).get(url)[0]["current_user_can_bypass"] != "never":
            return False
        who = self.agents.who
        own = who.login.lower() if isinstance(who, agent.Account) else None
        if any(account.lower() != own for account in self.accounts):
            raise Hidden("the answer has no bypass list")
        return True

    def approval(self) -> Missing:
        branch = self.data["default_branch"]
        try:
            rules = self.session.pages(self.host.rules_url(self.repo, branch))
        except HostError as error:
            if not self.host.plan_lacks(error):
                raise
            self.has_rulesets = False
            self.add(self.host.NO_RULESETS, style.NOTE)
            return None
        numbers = [rule["ruleset_id"] for rule in rules if self.host.approves(rule)]
        self.rules = rules
        if self.one_holds(partial(self.unbypassed, number) for number in numbers):
            return None
        self.correctable = self.own_ruleset[0]
        return (
            f"no ruleset that only admins can bypass asks an approval of a PR's last push to "
            f"{branch}, dismissed by a new push",
            self.ruleset_fix(f"add one at {self.host.rulesets_page(self.repo)}"),
        )

    @functools.cached_property
    def own_ruleset(self) -> tuple[bool, dict[str, Any] | None]:
        """(whether `epc doctor --fix` can set a limit by the repo's own `agent limits`,
        that ruleset, None where there is none)."""
        host, session = self.host, self.session
        try:
            listed = session.pages(host.ruleset_list_url(self.repo))
            number = next((e["id"] for e in listed if e.get("name") == host.AGENT_RULESET), None)
            if number is None:
                return True, None
            held = session.get(host.ruleset_url(self.repo, number))[0]
            settable = (
                held["enforcement"] == "active"
                and held["target"] == "branch"
                and not host.excludes(held, self.data["default_branch"])
                and (not self.admin or {"rules", "bypass_actors"} <= held.keys())
            )
        except UNREADABLE:
            return False, None
        return settable, held

    def ruleset_fix(self, other: str) -> str:
        """FIX, else the page of `agent limits`; other where there is none that can be read."""
        settable, held = self.own_ruleset
        if settable:
            return self.FIX
        if held is None:
            return other
        page = self.host.ruleset_page(self.repo, held["id"])
        return f"correct the ruleset `{self.host.AGENT_RULESET}` at {page}"

    def role(self, account: str) -> Missing:
        self.writes[account] = None
        found = self.session.get(self.host.permission_url(self.repo, account))[0]
        self.writes[account] = self.host.writes(found)
        name = "none" if found["permission"] == "none" else found["role_name"]
        if name in self.ROLES:
            return None
        owner, organization = self.host.owner_of(self.data) or ("", False)
        member = (
            f"; if it owns the organization, make it a member at {self.host.people_page(owner)}"
        )
        return (
            f"the agents' account {account} has the role {name}",
            f"give it the role Write at {self.host.access_page(self.repo)}"
            f"{member if organization else ''}",
        )

    def permissions(self) -> Missing:
        assert self.agents is not None
        self.writes[self.APP] = None
        found = self.agents.installation(self.repo)
        self.writes[self.APP] = found is not None
        held = self.host.administers(found) if found is not None else []
        if not held:
            return None
        try:
            fix = f"its owner can take that away at {self.agents.permissions_page()}"
        except UNREADABLE:
            page = self.host.installations_page(self.repo)
            fix = f"its owner can take that away; its installation is at {page}"
        return (f"{self.APP} has write for {', '.join(held)}; {fix}",)

    def actions(self) -> Missing:
        found = self.session.get(self.host.workflow_url(self.repo))[0]
        if found["can_approve_pull_request_reviews"] is False:
            return None
        self.workflow = found
        return "GitHub Actions can approve PRs", self.FIX

    def second_login(self) -> Missing:
        """That no login of agents can approve for another: by a team in an organization,
        in a person's repo by having one login alone."""
        assert self.rules is not None
        owner = self.host.owner_of(self.data)
        if owner is None:
            raise HostError("the answer for the repo does not name the owner's type")
        org, organization = owner
        if not organization:
            writers = [name for name, can in self.writes.items() if can]
            if len(writers) < 2:
                return None
            page = self.host.access_page(self.repo)
            return (
                f"{' and '.join(writers)} can both write to {self.repo}",
                f"leave write access to one of them at {page}",
            )
        inside: list[tuple[str, str]] = []
        entries = self.host.team_entries(self.rules)
        if self.one_holds(partial(self.asks_people, org, inside, *entry) for entry in entries):
            return None
        if inside:
            account, team = inside[0]
            return (
                f"the agents' account {account} is in the team {team}, whose approval counts",
                f"remove it at {self.host.team_page(org, team)}",
            )
        if self.own_ruleset[0]:
            if self.has_team(org):
                self.correctable = True
            else:
                self.teamless = org
        return (
            "no ruleset that only admins can bypass asks the approval of a team for every file",
            self.ruleset_fix(f"add a team to one at {self.host.rulesets_page(self.repo)}"),
        )

    def asks_people(
        self, org: str, inside: list[tuple[str, str]], ruleset: int, number: int
    ) -> bool:
        """Whether the ruleset counts and the team that it asks is one of people."""
        try:
            counts = self.unbypassed(ruleset)
        except Hidden:
            # With an account of agents in the team, the answer is no whoever can bypass it.
            if self.of_people(org, inside, number):
                raise
            return False
        return counts and self.of_people(org, inside, number)

    def has_team(self, org: str) -> bool:
        """Whether `agent limits` asks a team of people for every file, whatever its branches."""
        held = self.own_ruleset[1] or {}
        rules = [{**rule, "ruleset_id": held["id"]} for rule in held.get("rules") or ()]
        teams = [team for _, team in self.host.team_entries(rules)]
        try:
            return self.one_holds(partial(self.of_people, org, [], team) for team in teams)
        except UNREADABLE:
            # The report after the correction says what cannot be read.
            return True

    def of_people(self, org: str, inside: list[tuple[str, str]], number: int) -> bool:
        """Whether the team has none of the accounts;
        adds each (account, team) that is a member to inside."""
        if not self.accounts:
            return True
        teams = {team.number: team.slug for team in self.session.teams(org)}
        if number not in teams:
            raise HostError(f"{org} does not list the team {number}, which a ruleset asks")
        logins = self.session.team_members(org, teams[number])
        held = [account for account in self.accounts if account.lower() in logins]
        inside += [(account, teams[number]) for account in held]
        return not held

    def team_role(self, team: Team) -> Change | None:
        """What gives the team of teamless the role Write; None where it has that or a higher one.
        Raises one of UNREADABLE."""
        assert self.teamless is not None
        url = self.host.team_repo_url(self.teamless, team.slug, self.repo)
        if team.number:
            try:
                data = self.session.get(url, accept=self.host.REPOSITORY_TYPE)[0]
                if data["permissions"]["push"]:
                    return None
            except HostError as error:
                if error.status != 404:
                    raise
        line = f"{self.repo}: give the team {team.name} the role Write"
        return Change(style.escaped(line), ("PUT", url, {"permission": "push"}))

    def changes(self, team: Team | None) -> list[Change]:
        """What sets the missing limits, none where the user does not administer the repo.
        team: the one a ruleset then asks, if none does."""
        if not self.admin:
            return []
        host, changes = self.host, []
        team = team if self.teamless else None
        if team or self.correctable:
            held = self.own_ruleset[1]
            written = host.agent_ruleset(held, team.number if team else None)
            line = host.ruleset_line(self.repo, held, written, team.name if team else None)
            request = (
                ("PUT", host.ruleset_url(self.repo, held["id"]), written)
                if held
                else ("POST", host.rulesets_url(self.repo), written)
            )
            changes.append(Change(style.escaped(line), request))
        if self.workflow is not None:
            line = f"{self.repo}: stop GitHub Actions from approving PRs"
            body = {**self.workflow, "can_approve_pull_request_reviews": False}
            changes.append(Change(style.escaped(line), ("PUT", host.workflow_url(self.repo), body)))
        return changes


PROVIDERS = (GitHub(),)


def session_of(host: GitHub, cwd: str | Path | None = None) -> Session:
    """Raises HostError without a token or for a broken app."""
    from epicycle import agent

    return Session(host, tokens=agent.Tokens(host, cwd))


def user_session(host: GitHub) -> Session:
    """Raises HostError without a token."""
    token = host.token()
    if token is None:
        raise HostError(host.no_token())
    return Session(host, token)


def origin_url(root: str | Path) -> str:
    return read_git("remote", "get-url", "origin", cwd=root) or ""


def provider(url: str) -> tuple[GitHub, str] | tuple[None, None]:
    """(provider, repo), or (None, None)."""
    for host in PROVIDERS:
        repo = host.repo(url)
        if repo:
            return host, repo
    return None, None


def open_pulls(heads: Sequence[tuple[str | Path, str, str | None]]) -> list[Details | None]:
    """The Details of the open PR of each (checkout, branch, base) of heads, by a core author:
    the one into base, else the newest.
    None without one, a provider for its host, a token or an answer."""
    from concurrent.futures import ThreadPoolExecutor

    found = [provider(origin_url(root)) for root, _, _ in heads]
    sessions = {}
    for host, _ in found:
        if host is not None and host.name not in sessions:
            try:
                sessions[host.name] = session_of(host)
            except HostError:
                sessions[host.name] = None

    def session(origin: tuple[GitHub, str] | tuple[None, None]) -> Session | None:
        host, _ = origin
        return sessions.get(host.name) if host is not None else None

    def lookup(
        head: tuple[str | Path, str, str | None], origin: tuple[GitHub, str] | tuple[None, None]
    ) -> list[Details] | None:
        _, branch, _ = head
        _, repo = origin
        held = session(origin)
        if held is None:
            return None
        assert repo is not None
        try:
            return held.head_pulls(repo, branch, "open")
        except (HostError, KeyError, TypeError, AttributeError):
            return None

    # (host, repo, author) of each trust level read that failed.
    failed = set()

    def pick(
        head: tuple[str | Path, str, str | None],
        origin: tuple[GitHub, str] | tuple[None, None],
        pulls: list[Details] | None,
    ) -> Details | None:
        if pulls is None:
            return None
        _, _, base = head
        host, _ = origin
        held = session(origin)
        assert host is not None and held is not None
        kept = []
        for pull in pulls:
            key = (host.name, pull.repo.lower(), pull.author.lower())
            if key in failed:
                return None
            try:
                if held.trusted_open(pull):
                    kept.append(pull)
            except HostError:
                failed.add(key)
                return None
        return next((pull for pull in kept if pull.base == base), kept[-1] if kept else None)

    with ThreadPoolExecutor(max_workers=LOOKUPS) as pool:
        read = list(pool.map(lookup, heads, found))
    return [pick(head, origin, pulls) for head, origin, pulls in zip(heads, found, read)]
