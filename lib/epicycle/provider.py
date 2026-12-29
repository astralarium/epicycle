"""The code host, reached through its REST API and its CLI."""

from __future__ import annotations

import contextlib
import datetime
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

WRITES = 3
# The references of the edits that overwrote another writer's or went unchecked;
# bin/epc's exit status reads it.
UNSETTLED: list[str] = []
TIMEOUT = 30
LOOKUPS = 8
# The title prefix of a PR epc reads as a draft: a ready PR on a host refusing drafts.
DRAFT_PREFIX = "Draft: "
# Seconds a head with no checks and a workflow file stays pending, from the later of its commit
# and the PR's creation or last reopening.
QUIET = 600
# The variables that give gh a github.com token in place of its stored login.
TOKEN_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN")
PENDING = ("queued", "in_progress", "waiting", "requested", "pending")
FAILED = ("failure", "cancelled", "timed_out", "startup_failure", "action_required", "error")
STAMP = "%Y-%m-%dT%H:%M:%SZ"
# The host's least wait after a rate limit that names no time, in seconds.
UNNAMED = 60
# (A list of closed PRs' first URL, the default branch's commit) ->
# (its entries read, the next page's URL or None):
# each page is read once a command until a fetch moves the branch,
# a plan of epc next starting afresh.
MERGED: dict[tuple[str, str], tuple[list[Any], str | None]] = {}
STATUSES = ("Backlog", "Todo", "In progress", "In review", "Done")
# An author's trust level: core directs work, team informs it, community offers input.
CORE, TEAM, COMMUNITY = "core", "team", "community"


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
    # (owner/repo, number) of the issue whose sub-issue it is
    parent: tuple[str, int] | None = None
    subs: int = 0  # how many sub-issues an issue has, closed ones included
    completed_subs: int = 0  # how many of them the host counts as completed

    @property
    def reference(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def key(self) -> tuple[str, int]:
        return self.repo.lower(), self.number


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
    result: str  # one of PENDING while it runs, then its conclusion
    time: str  # when it finished; empty while pending
    suite: int = 0  # the check suite of a check run; 0 for a commit status
    # When it, or else its workflow run, started, while pending; empty where the host gives no time.
    began: str = ""


@dataclass(frozen=True)
class Checks:
    head: str
    runs: tuple[Check, ...]
    verdict: str  # pending, failed, passed or conflicting
    workflows: tuple[str, ...]  # the workflow files of a head with no checks
    # When the last check finished, a head with none passed, or its conflict began; else empty.
    finished: str
    # Whether they count as check.pr, their workflow runs then among runs (review.head_checks).
    counted: bool = False
    unread: str = ""  # why the host refused to list the workflow runs of counted checks

    def described(self, shown: bool = True) -> str:
        if self.runs:
            return listed(self.runs)
        if not self.workflows:
            return "none; the head has no workflow file"
        files = style.escaped(f"; workflows {', '.join(self.workflows)}") if shown else ""
        return (
            "none so far" if self.verdict == "pending" else f"none in {QUIET // 60} minutes"
        ) + files


@dataclass(frozen=True)
class Team:
    number: int
    slug: str
    name: str


@dataclass(frozen=True)
class Settings:
    differs: tuple[str, ...]  # each setting that differs, as its line with its fix
    unread: tuple[tuple[str, str], ...]  # (name, why) of each setting the token cannot read
    changes: tuple[Change, ...] = ()  # each Change bringing a differing setting to the kit's
    # The teams a repo's rules ask whose members keep them from approving for a person;
    # organization_access names what is wrong, once for all repos.
    teams: tuple[Team, ...] = ()
    unruled: bool = False  # the repo needs a team's approval, asks none and can take one
    # (Change.setting, why) of each setting unread, or at fault with no change to offer, why None.
    # A name ending in * is that of each setting beginning so.
    standing: tuple[tuple[str, str | None], ...] = ()
    barred: tuple[str, ...] = ()  # why the team the user chose is not asked, each with its fix
    strangers: tuple[str, ...] = ()  # the agent accounts that are no GitHub users
    readers: tuple[str, ...] = ()  # the agent accounts that cannot write to the repo


@dataclass(frozen=True)
class Change:
    """A write of epc doctor --fix. Two are equal where their questions are the same."""

    line: str  # the change as epc doctor --fix prints it
    # What epc doctor --fix asks of it at a terminal: the setting, its value now and after,
    # and whom the change reaches.
    setting: str
    now: str
    new: str
    reach: str
    request: tuple[str, str, dict[str, Any] | None] = field(compare=False)  # (method, URL, body)
    waits: bool = field(default=False, compare=False)  # due only once the change before it is made


@dataclass(frozen=True)
class Unread:
    reason: str


@dataclass(frozen=True)
class Absent(Unread):
    """A 404; detail: the answer's body."""

    detail: str = ""


def unread_entry(setting: str, why: str, page: str) -> tuple[str, str]:
    """An entry of Settings.unread; setting names the value it needs."""
    return setting, f"{why}; check it at {page}"


def listed(runs: Iterable[Check]) -> str:
    return style.escaped(", ".join(f"{run.name} {run.result}" for run in runs))


# {check suite: (series, run number)} of a head's workflow runs, a series being the
# (workflow, event, head branch, head repository) within which a later run replaces an earlier one.
# Two PRs of one branch share a series: a run does not always name its PR.
Placed = dict[int, tuple[tuple[int, str, str, int], int]]


def standing_runs(
    runs: tuple[Check, ...], workflow_runs: Callable[[], Placed]
) -> tuple[Check, ...]:
    """runs less each one that a run of its name in a later run of its series replaces;
    a skipped run replaces none.
    workflow_runs is read only where a failed run shares its name with a run of another suite."""
    suites: dict[str, set[int]] = {}
    for run in runs:
        suites.setdefault(run.name, set()).add(run.suite)
    if not any(run.result in FAILED and len(suites[run.name]) > 1 for run in runs):
        return runs
    placed = workflow_runs()
    newest: dict[tuple[str, tuple[int, str, str, int]], int] = {}
    for run in runs:
        if run.suite in placed and run.result != "skipped":
            series, number = placed[run.suite]
            newest[run.name, series] = max(number, newest.get((run.name, series), 0))

    def stands(run: Check) -> bool:
        if run.suite not in placed:
            return True
        series, number = placed[run.suite]
        return number >= newest.get((run.name, series), 0)

    return tuple(filter(stands, runs))


def unreported(
    runs: tuple[Check, ...], workflow_runs: tuple[Check, ...], placed: Placed
) -> tuple[Check, ...]:
    """The standing workflow_runs that are pending or failed, each as a Check,
    where no check among runs, those of the same head, says so for it."""

    def said(found: Check) -> bool:
        kinds = [kind for kind in (PENDING, FAILED) if found.result in kind]
        return not kinds or any(run.suite == found.suite and run.result in kinds[0] for run in runs)

    return tuple(run for run in standing_runs(workflow_runs, lambda: placed) if not said(run))


def ran(sha: str, runs: tuple[Check, ...]) -> Checks:
    """The Checks of a head with runs."""
    if any(run.result in PENDING for run in runs):
        return Checks(sha, runs, "pending", (), "")
    verdict = "failed" if any(run.result in FAILED for run in runs) else "passed"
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
    Without follow, a redirect raises the HTTPError of its status."""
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
            if not follow:
                return None
            found = super().redirect_request(req, fp, code, msg, headers, newurl)
            # A proxy changes req.host and leaves req.full_url.
            if found is not None and origin(found.full_url) != origin(req.full_url):
                found.remove_header("Authorization")
            return found

    return urllib.request.build_opener(Redirects)


# The host's statuses for a repo that has another name or owner now.
MOVED = (301, 302, 307, 308)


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
    status: the HTTP status, None without one.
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
        self.status, self.detail, self.headers = status, detail, headers or {}
        self.limited = status == 429 or (
            status == 403
            and (
                self.headers.get("X-RateLimit-Remaining") == "0"
                or "Retry-After" in self.headers
                or "rate limit" in detail.lower()
            )
        )
        self.wait, self.until = waited(self.headers) or (UNNAMED if self.limited else 0, "")
        until = f" until {self.until}" if self.until else ""
        self.note = f"rate limit reached{until}" if self.limited else refused

    @property
    def lasting(self) -> bool:
        """Whether a rerun gets the same refusal. Status 200 stands for a repo without a token."""
        return not self.limited and self.status in (200, 403, 404, 410)

    @property
    def paced(self) -> bool:
        """Whether the next read of an upstream waits as after a refusal for good.
        A 401 does too: the user's login stays refused until they log in again."""
        return self.lasting or self.status == 401

    def __str__(self) -> str:
        message = super().__str__()
        # The status line can be the reason too, as `404 Not Found`.
        if self.reason and not message.startswith(f"{self.status} {self.reason} from "):
            message += f": {self.reason}"
        return message if self.note in message else f"{message}: {self.note}"

    def without_url(self) -> str:
        """The status, the host's reason and the note, for a request whose URL has a secret."""
        said = f"{self.status} {self.reason}".strip()
        return style.escaped(f"{said}: {self.note}" if self.note else said)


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


def login_fix(fix: str, account: str | None = None) -> str:
    """The fix of a missing identity, login or token: fix,
    but in a cloud session, where no login can be made, the setup of its account."""
    if not environment.REMOTE_SESSION.read():
        return fix
    named = f" {account}" if account else ""
    return (
        f"this cloud session is not connected as the agents' account{named}; "
        f"ask the user to follow Cloud sessions in the README, {CLOUD_SESSIONS}"
    )


class GitHub:
    name = "GitHub"
    # An origin URL on github.com, https, ssh or scp-like, any user; the group is owner/repo.
    URL = re.compile(r"^(?:https://|ssh://)?(?:[^/@]+@)?github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")
    # API statuses meaning the token or the repo is wrong; a rate-limited 403 is none of them.
    FATAL = (401, 403, 404, 410, 422)

    ITEM_URL = re.compile(
        r"^https://github\.com/([^/]+/[^/]+)/(?:pull|issues)/([0-9]+)(?:[/?#].*)?$"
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
        match = self.URL.match(url)
        return match.group(1) if match else None

    def item_page(self, url: str) -> tuple[str, int] | None:
        match = self.ITEM_URL.match(url)
        return (match.group(1), int(match.group(2))) if match else None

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
        return error.status == 403 and not error.limited and refusal in error.detail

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
        match = re.match(re.escape(self.base()) + r"/repos/([^/?#]+/[^/?#]+)", url)
        return match.group(1) if match else None

    def request_writes(self, url: str, method: str, data: dict[str, Any] | None) -> bool:
        if url.partition("?")[0] == f"{self.base()}/graphql":
            return str((data or {}).get("query", "")).lstrip().startswith("mutation")
        return method != "GET"

    def issues_url(self, repo: str, since: str) -> str:
        return f"{self.api(repo)}/issues?state=all&sort=updated&direction=asc&per_page=100&since={since}"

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

    def reviewers_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/pulls/{number}/requested_reviewers"

    def reviewer_logins(self, data: object) -> list[str]:
        return (
            [login(entry) for entry in (data.get("users") or []) if isinstance(entry, dict)]
            if isinstance(data, dict)
            else []
        )

    def events_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/issues/{number}/events?per_page=100"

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

    def protection_url(self, repo: str, branch: str) -> str:
        return f"{self.api(repo)}/branches/{urllib.parse.quote(branch, safe='')}/protection"

    PULL_REQUESTS = "Settings > General > Pull Requests"
    RULESETS = "Settings > Rules > Rulesets"
    # A fork's one setting, in REPO_SETTINGS' shape: its default branch mirrors upstream's.
    FORK_SETTINGS = (
        (
            "has_issues",
            True,
            "issues",
            "has issues off; turn on Issues in Settings > General > Features",
        ),
    )
    # The kit's settings in the repo answer: (field, value, name, the line where it differs).
    REPO_SETTINGS = (
        *FORK_SETTINGS,
        (
            "delete_branch_on_merge",
            True,
            "head branch deletion",
            f"keeps head branches after a merge; turn on Automatically delete head branches in {PULL_REQUESTS}",
        ),
    )
    # The kit's rules of the default branch: (ruleset rule type, the protection field and its
    # enabled value, name, the line where it differs).
    BRANCH_RULES = (
        (
            "pull_request",
            "required_pull_request_reviews",
            None,
            "pull request required",
            f"takes changes without a pull request; require one in {RULESETS}",
        ),
        (
            "non_fast_forward",
            "allow_force_pushes",
            False,
            "force pushes blocked",
            f"allows force pushes; block them in {RULESETS}",
        ),
        (
            "deletion",
            "allow_deletions",
            False,
            "deletion restricted",
            f"allows its deletion; restrict deletions in {RULESETS}",
        ),
    )
    # Admins meet each BRANCH_RULES rule: a ruleset with an empty bypass list gives it, or the
    # protection gives it with enforce_admins on.
    ADMINS = "admins included"
    PROTECTION_BYPASS = (
        "lets admins bypass its protection; turn on Do not allow bypassing the above settings "
        "in Settings > Branches, or give the rules by a ruleset"
    )
    RULESET_BYPASS = (
        f"lets its ruleset's bypass list skip the rules; empty the bypass list in {RULESETS}"
    )
    ADMIN_READ = "only a token with admin access can read these settings"
    OWNER_READ = (
        "only an organization owner's token with the scope admin:org can read these settings"
    )
    # The media type under which a team's repo answers the team's role.
    REPOSITORY_TYPE = "application/vnd.github.v3.repository+json"
    # Why a setting is unread where the host answers 403 "Upgrade to ..." for an API
    # the repo's plan lacks.
    PLAN_LACKS = (
        "the repository's plan lacks the API; upgrade the plan or make the repository public"
    )

    @staticmethod
    def plan_lacks(error: HostError) -> bool:
        return error.status == 403 and "upgrade to" in error.detail.lower()

    PULL_REQUEST = {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews_on_push": False,
        "require_code_owner_review": False,
        "require_last_push_approval": False,
        "required_review_thread_resolution": False,
        "require_extra_approval_for_unattributed_changes": False,
    }
    # The pull_request parameters of the approval rule: one approval, of the last push too,
    # dismissed by a new push; no extra approval, whatever the host attributes.
    APPROVAL = {
        "required_approving_review_count": 1,
        "require_last_push_approval": True,
        "dismiss_stale_reviews_on_push": True,
        "require_extra_approval_for_unattributed_changes": False,
    }

    def rulesets_url(self, repo: str) -> str:
        return f"{self.api(repo)}/rulesets"

    BRANCH_RULESET = "default branch rules"
    CHECKS_RULESET = "required checks"
    AGENT_RULESET = "agent limits"
    # The agent limits ruleset's one bypass actor: the repository admin role, id 5 on GitHub.
    ADMIN_ROLE = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}
    # The line of a default branch without an approval rule;
    # {bypass} words the bypass list it asks for.
    AGENT_LIMITS = (
        "has no rule requiring an approval of a PR's last push that only the repository admin role "
        "bypasses; require one approval, of the last push too, dismissed by a new push and with the extra approval for "
        "unattributed changes off, by a ruleset "
        "{bypass} in " + RULESETS
    )
    RULESET_FIELDS = ("name", "target", "enforcement", "bypass_actors", "conditions", "rules")

    def ruleset(
        self, name: str, rules: list[dict[str, Any]], bypass: Iterable[dict[str, Any]] = ()
    ) -> dict[str, Any]:
        return {
            "name": name,
            "target": "branch",
            "enforcement": "active",
            "bypass_actors": list(bypass),
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "rules": rules,
        }

    def rulesets_list_url(self, repo: str) -> str:
        return f"{self.rulesets_url(repo)}?includes_parents=false&per_page=100"

    def own_ruleset(self, entry: object) -> bool:
        return (
            isinstance(entry, dict)
            and isinstance(entry.get("id"), int)
            and entry.get("source_type", "Repository") == "Repository"
        )

    def includes_default(self, ruleset: dict[str, Any]) -> bool:
        include = ((ruleset.get("conditions") or {}).get("ref_name") or {}).get("include") or ()
        return "~DEFAULT_BRANCH" in include or "~ALL" in include

    def ruleset_fixes(self, ruleset: dict[str, Any]) -> list[str]:
        fixes = [] if ruleset.get("enforcement") == "active" else ["enable the ruleset"]
        if (
            ruleset.get("target", "branch") != "branch"
            or "conditions" in ruleset
            and not self.includes_default(ruleset)
        ):
            fixes.append("add the default branch to the ruleset's targets")
        return fixes

    def ruleset_holds(self, ruleset: dict[str, Any]) -> str:
        """The enforcement and rule types of ruleset, in words."""
        rules = ", ".join(
            str(rule.get("type")).replace("_", " ") for rule in ruleset.get("rules") or ()
        )
        return f"{ruleset.get('enforcement')}, with {rules or 'no rules'}"

    def ruleset_change(
        self,
        repo: str,
        branch: str,
        wanted: dict[str, Any],
        named: dict[str, dict[str, Any]],
        gives: str,
    ) -> list[Change]:
        """None for a ruleset named holds without its rules, as a write would drop them."""
        existing = named.get(wanted["name"])
        if existing and "rules" not in existing:
            return []
        written = self.merged_ruleset(existing, wanted) if existing else wanted
        but = (
            ""  # the answer leaves the bypass list out, and the write keeps it
            if "bypass_actors" not in written
            else ", admins included"
            if not written["bypass_actors"]
            else ", but its admins"
            if self.only_admins(written)
            else ", but those on its bypass list"
        )
        setting = f"{repo}'s {branch} ruleset {wanted['name']}"
        reach = f"everyone who pushes to {repo}'s {branch}{but}"
        if existing is None:
            create = Change(
                f"{repo}'s {branch}: create a ruleset requiring {gives}",
                setting,
                "none",
                f"requiring {gives}",
                reach,
                ("POST", self.rulesets_url(repo), written),
            )
            return [create]
        fixes = "".join(f"; {fix}" for fix in self.ruleset_fixes(existing))
        update = Change(
            f"{repo}'s {branch}: update ruleset {existing['id']}, {wanted['name']}, to require {gives}"
            f"{fixes}",
            setting,
            self.ruleset_holds(existing),
            f"requiring {gives}{fixes}",
            reach,
            ("PUT", self.ruleset_url(repo, existing["id"]), written),
        )
        return [update]

    def approvals(self, parameters: dict[str, Any]) -> int:
        count = parameters.get("required_approving_review_count")
        return max(count, 1) if isinstance(count, int) and not isinstance(count, bool) else 1

    def approved(self, parameters: dict[str, Any]) -> dict[str, Any]:
        return dict(
            parameters,
            **dict(self.APPROVAL, required_approving_review_count=self.approvals(parameters)),
        )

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
            and parameters.get("require_extra_approval_for_unattributed_changes") is not True
        )

    def merged_ruleset(self, existing: dict[str, Any], wanted: dict[str, Any]) -> dict[str, Any]:
        """The branch rules' ruleset gets an empty bypass list;
        the agent limits' keeps one that only admins are on, else takes wanted's."""
        merged = {field: existing[field] for field in self.RULESET_FIELDS if field in existing}
        merged.update(enforcement="active", target="branch")
        if not self.includes_default(existing):
            conditions = dict(existing.get("conditions") or {})
            ref_name = dict(conditions.get("ref_name") or {})
            ref_name.update(
                include=[*(ref_name.get("include") or ()), "~DEFAULT_BRANCH"],
                exclude=ref_name.get("exclude") or [],
            )
            merged["conditions"] = dict(conditions, ref_name=ref_name)
        rules = [dict(rule) for rule in existing.get("rules") or ()]
        for rule in wanted["rules"]:
            held = next((found for found in rules if found.get("type") == rule["type"]), None)
            if held is None:
                rules.append(rule)
            elif rule["type"] == "required_status_checks":
                parameters = dict(held.get("parameters") or {})
                checks = list(parameters.get("required_status_checks") or ())
                contexts = {check.get("context") for check in checks}
                checks += [
                    check
                    for check in rule["parameters"]["required_status_checks"]
                    if check["context"] not in contexts
                ]
                held["parameters"] = dict(parameters, required_status_checks=checks)
            elif rule["type"] == "pull_request" and wanted["name"] == self.AGENT_RULESET:
                held["parameters"] = self.approved(held.get("parameters") or {})
                asked = rule["parameters"].get("required_reviewers")
                if asked:
                    held["parameters"]["required_reviewers"] = self.reviewers(
                        held["parameters"].get("required_reviewers") or (), asked
                    )
        merged["rules"] = rules
        if wanted["name"] == self.BRANCH_RULESET or (
            wanted["name"] == self.AGENT_RULESET and not self.only_admins(existing)
        ):
            merged["bypass_actors"] = list(wanted["bypass_actors"])
        return merged

    def reviewers(
        self, held: Iterable[dict[str, Any]], asked: Iterable[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """held's required_reviewers entries, with each entry of asked, which covers every file:
        an entry of held for the same team and every file takes one approval or more."""
        entries = [dict(entry) for entry in held]
        for wanted in asked:
            for entry in entries:
                if all(entry.get(key) == wanted[key] for key in ("reviewer", "file_patterns")):
                    count = max(entry.get("minimum_approvals") or 0, wanted["minimum_approvals"])
                    entry["minimum_approvals"] = count
                    break
            else:
                entries.append(dict(wanted))
        return entries

    def approval_ruleset(self, team: int) -> dict[str, Any]:
        """The agent limits' ruleset asking also one approval of team for every file."""
        entry = {
            "file_patterns": ["*"],
            "minimum_approvals": 1,
            "reviewer": {"id": team, "type": "Team"},
        }
        parameters = dict(self.PULL_REQUEST, **self.APPROVAL, required_reviewers=[entry])
        return self.ruleset(
            self.AGENT_RULESET,
            [{"type": "pull_request", "parameters": parameters}],
            [self.ADMIN_ROLE],
        )

    def unfit(self, ruleset: dict[str, Any]) -> list[str]:
        """What the user first does to the agent limits' ruleset before it takes a team's entry.
        Without it the write would do more than add the entry, or the approval would not count."""
        needed = [] if self.only_admins(ruleset) else ["let only admins bypass it"]
        needed += self.ruleset_fixes(ruleset)
        if any(
            rule.get("type") == "pull_request" and not self.approves(rule)
            for rule in ruleset.get("rules") or ()
        ):
            needed.append("correct its approval settings")
        return needed

    def repo_fields(
        self,
        repo: str,
        data: dict[str, Any],
        expected: tuple[tuple[str, bool, str, str], ...],
    ) -> tuple[list[str], list[tuple[str, str]], list[Change]]:
        """(differs, unread, changes) of the repo answer data against expected,
        in REPO_SETTINGS' shape."""
        differs, unread, changes = [], [], []
        for setting, value, name, line in expected:
            if not isinstance(data.get(setting), bool):
                unread.append((name, self.ADMIN_READ))
            elif data[setting] != value:
                differs.append(f"{repo} {line}")
                now, new = ("on" if held else "off" for held in (data[setting], value))
                changes.append(
                    Change(
                        f"{repo}: turn {name} {new}",
                        f"{repo} {name}",
                        now,
                        new,
                        f"everyone working in {repo}",
                        ("PATCH", self.repo_url(repo), {setting: value}),
                    )
                )
        return differs, unread, changes

    def merged_pulls_url(self, repo: str, branch: str) -> str:
        """The closed PRs into branch."""
        base = f"&base={urllib.parse.quote(branch, safe='')}"
        return f"{self.api(repo)}/pulls?state=closed{base}&sort=updated&direction=desc&per_page=100"

    def closed_pulls_url(self, repo: str) -> str:
        return f"{self.api(repo)}/pulls?state=closed&sort=updated&direction=desc&per_page=100"

    def ruleset_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/rulesets/{number}"

    def rule_types(self, rules: object) -> set[str] | None:
        """None for a malformed list."""
        if not isinstance(rules, list) or not all(
            isinstance(rule, dict) and isinstance(rule.get("type"), str) for rule in rules
        ):
            return None
        return {rule["type"] for rule in rules}

    def branch_rulesets(self, rules: list[dict[str, Any]]) -> dict[str, list[int]] | None:
        """BRANCH_RULES type -> the ids of the rulesets giving it;
        None where a rule lacks its id."""
        kinds = [kind for kind, *_ in self.BRANCH_RULES]
        if not all(
            isinstance(rule.get("ruleset_id"), int) for rule in rules if rule["type"] in kinds
        ):
            return None
        return {
            kind: sorted({rule["ruleset_id"] for rule in rules if rule["type"] == kind})
            for kind in kinds
        }

    def unbypassed(self, data: object) -> bool:
        """False where the answer leaves the list out."""
        return self.bypassed(data) is False

    def bypassed(self, data: object) -> bool | None:
        """None where the answer leaves the list out."""
        actors = data.get("bypass_actors") if isinstance(data, dict) else None
        return None if not isinstance(actors, list) else bool(actors)

    def last_merged(self, pulls: list[Any]) -> str | None:
        merged = [pull for pull in pulls if isinstance(pull, dict) and pull.get("merged_at")]
        return max(merged, key=lambda pull: pull["merged_at"])["head"]["sha"] if merged else None

    def protects(self, protection: dict[str, Any], field: str, value: bool | None) -> bool:
        found = protection.get(field)
        if value is None:
            return isinstance(found, dict)
        return isinstance(found, dict) and found.get("enabled") is value

    def settings(
        self,
        repo: str,
        data: dict[str, Any],
        rulesets: dict[str, tuple[bool | Unread, ...]] | Unread,
        protection: dict[str, Any] | Unread,
        reported: set[str] | Unread,
        required: frozenset[str] | Unread,
        named: dict[str, dict[str, Any]] | None = None,
        limited: bool | Unread = True,
    ) -> Settings:
        """The Settings of a repo answer data; a fork takes only FORK_SETTINGS.
        rulesets: BRANCH_RULES type -> True, False or an Unread,
        whether each ruleset giving it holds a bypass list.
        protection: {} where unprotected.
        reported: the checks a merged PR's head reports; required: the checks required.
        reported, required, rulesets and protection are an Unread where unread.
        named: the repo's rulesets of the kit's names, name -> answer.
        limited: True, False or an Unread,
        whether a ruleset with an empty or admin-only bypass list gives an approval rule."""
        named = named or {}
        if data.get("fork") is True:
            differs, unread, changes = self.repo_fields(repo, data, self.FORK_SETTINGS)
            return Settings(tuple(differs), tuple(unread), tuple(changes))
        differs, unread, changes = self.repo_fields(repo, data, self.REPO_SETTINGS)
        standing: list[tuple[str, str | None]] = [(f"{repo} {name}", why) for name, why in unread]
        branch = data.get("default_branch")
        if not isinstance(branch, str) or not branch:
            unread += [
                (name, "the repo has no default branch")
                for name in [rule[3] for rule in self.BRANCH_RULES]
                + [self.ADMINS, "required checks", self.AGENT_RULESET]
            ]
            return Settings(tuple(differs), tuple(unread), tuple(changes), standing=tuple(standing))
        ruled, ruleset = len(differs), f"{repo}'s {branch} ruleset"

        bypassed, admins_unread = [], []

        def unmet(name: str, line: str) -> None:
            held = next((read for read in (rulesets, protection) if isinstance(read, Unread)), None)
            if held is not None:
                unread.append((name, held.reason))
                admins_unread.append(held.reason)
            else:
                differs.append(f"{repo}'s {branch} {line}")

        enforced = isinstance(protection, dict) and self.protects(
            protection, "enforce_admins", True
        )
        for kind, setting, value, name, line in self.BRANCH_RULES:
            given = () if isinstance(rulesets, Unread) else rulesets.get(kind, ())
            classic = isinstance(protection, dict) and self.protects(protection, setting, value)
            if not given and not classic:
                unmet(name, line)
                continue
            if (classic and enforced) or False in given:
                continue
            held = next(
                (read for read in (*given, rulesets, protection) if isinstance(read, Unread)), None
            )
            if held is not None:
                admins_unread.append(held.reason)
                continue
            bypassed += [
                fix
                for fix, source in ((self.PROTECTION_BYPASS, classic), (self.RULESET_BYPASS, given))
                if source and fix not in bypassed
            ]
        differs += [f"{repo}'s {branch} {fix}" for fix in bypassed]
        if len(differs) > ruled:
            standing.append((f"{ruleset} {self.BRANCH_RULESET}", None))
            changes += self.ruleset_change(
                repo,
                branch,
                self.ruleset(
                    self.BRANCH_RULESET,
                    [
                        {"type": "pull_request", "parameters": self.PULL_REQUEST},
                        {"type": "non_fast_forward"},
                        {"type": "deletion"},
                    ],
                ),
                named,
                "a pull request, blocked force pushes and restricted deletion, its bypass list empty",
            )
        if admins_unread and not bypassed:
            unread.append((self.ADMINS, admins_unread[0]))
            standing.append((f"{ruleset} {self.BRANCH_RULESET}", admins_unread[0]))
        if isinstance(reported, Unread):
            unread.append((self.CHECKS_RULESET, reported.reason))
        elif isinstance(required, Unread):
            unread.append((self.CHECKS_RULESET, required.reason))
        elif reported - required:
            standing.append((f"{ruleset} {self.CHECKS_RULESET}", None))
            differs.append(
                f"{repo}'s {branch} does not require checks that a merged PR's head reports: "
                f"{', '.join(sorted(reported - required))}; require them in a ruleset, {self.RULESETS}"
            )
            changes += self.ruleset_change(
                repo,
                branch,
                self.ruleset(
                    self.CHECKS_RULESET,
                    [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "strict_required_status_checks_policy": False,
                                "required_status_checks": [
                                    {"context": name} for name in sorted(reported)
                                ],
                            },
                        }
                    ],
                ),
                named,
                f"the checks {', '.join(sorted(reported))}",
            )
        if isinstance(limited, Unread):
            unread.append((self.AGENT_RULESET, limited.reason))
        elif not limited:
            standing.append((f"{ruleset} {self.AGENT_RULESET}", None))
            unbypassed = self.unbypassed(named.get(self.AGENT_RULESET))
            differs.append(
                f"{repo}'s {branch} "
                + self.AGENT_LIMITS.format(
                    bypass="whose bypass list is empty"
                    if unbypassed
                    else "only the repository admin role bypasses"
                )
            )
            changes += self.ruleset_change(
                repo,
                branch,
                self.ruleset(
                    self.AGENT_RULESET,
                    [
                        {
                            "type": "pull_request",
                            "parameters": dict(self.PULL_REQUEST, **self.APPROVAL),
                        }
                    ],
                    [self.ADMIN_ROLE],
                ),
                named,
                self.approval_words(named.get(self.AGENT_RULESET)),
            )
        named_here = (self.CHECKS_RULESET, self.AGENT_RULESET)
        standing += [(f"{ruleset} {name}", why) for name, why in unread if name in named_here]
        return Settings(tuple(differs), tuple(unread), tuple(changes), standing=tuple(standing))

    def approval_words(self, existing: dict[str, Any] | None) -> str:
        rules = (existing or {}).get("rules")
        held = (
            next(
                (
                    rule.get("parameters")
                    for rule in rules
                    if isinstance(rule, dict) and rule.get("type") == "pull_request"
                ),
                None,
            )
            if isinstance(rules, list)
            else None
        )
        count = self.approvals(held if isinstance(held, dict) else {})
        bypass = (
            "its bypass list empty" if self.unbypassed(existing) else "only admins bypassing it"
        )
        return (
            f"{'one approval' if count == 1 else f'{count} approvals'}, of the last push too and dismissed by "
            f"a new push, {bypass}"
        )

    SECRETS = "Actions secrets"
    ACTIONS_APPROVALS = "Actions approvals"
    APPROVING_ACTIONS = (
        "Actions approve pull requests; turn off Allow GitHub Actions to create and approve pull "
        "requests in Settings > Actions > General"
    )

    def workflow_url(self, repo: str) -> str:
        return f"{self.api(repo)}/actions/permissions/workflow"

    def actions_approvals(
        self, repo: str, data: object
    ) -> tuple[list[str], list[tuple[str, str]], list[Change]]:
        """(differs, unread, changes) of the repo's Actions workflow permissions answer data."""
        if isinstance(data, Unread):
            return [], [(self.ACTIONS_APPROVALS, data.reason)], []
        approves = data.get("can_approve_pull_request_reviews") if isinstance(data, dict) else None
        default = data.get("default_workflow_permissions") if isinstance(data, dict) else None
        if not isinstance(approves, bool) or not isinstance(default, str):
            return (
                [],
                [(self.ACTIONS_APPROVALS, f"{self.workflow_url(repo)}: malformed answer")],
                [],
            )
        if not approves:
            return [], [], []
        return (
            [f"{repo}'s {self.APPROVING_ACTIONS}"],
            [],
            [
                Change(
                    f"{repo}: turn {self.ACTIONS_APPROVALS} off",
                    f"{repo} {self.ACTIONS_APPROVALS}",
                    "on",
                    "off",
                    f"every workflow of {repo}",
                    (
                        "PUT",
                        self.workflow_url(repo),
                        {
                            "default_workflow_permissions": default,
                            "can_approve_pull_request_reviews": False,
                        },
                    ),
                )
            ],
        )

    def secrets_url(self, repo: str, environment: str | None = None) -> str:
        place = (
            f"/environments/{urllib.parse.quote(environment, safe='')}"
            if environment
            else "/actions"
        )
        return f"{self.api(repo)}{place}/secrets?per_page=100"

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

    def secret_line(self, repo: str, branch: str, name: str, environment: str | None = None) -> str:
        where = f" of the environment {environment}" if environment else ""
        reach = "a branch or tag besides " + branch if environment else "any branch"
        return (
            f"{repo}'s Actions secret {name}{where} is readable by a workflow on {reach}; move the secret to an "
            f"environment deploying only from {branch}"
        )

    def secret_names(self, secrets: list[Any]) -> list[str] | None:
        """None for a malformed list."""
        if not all(
            isinstance(entry, dict) and isinstance(entry.get("name"), str) for entry in secrets
        ):
            return None
        return [entry["name"] for entry in secrets]

    def ruled_checks(self, rules: list[Any]) -> set[str] | None:
        """None for a malformed list."""
        if not all(isinstance(rule, dict) for rule in rules):
            return None
        found = [
            (rule.get("parameters") or {})
            for rule in rules
            if rule.get("type") == "required_status_checks"
        ]
        if not all(isinstance(parameters, dict) for parameters in found):
            return None
        return contexts(
            check
            for parameters in found
            for check in parameters.get("required_status_checks") or ()
        )

    def protected_checks(self, data: object) -> set[str] | None:
        """None for a malformed answer."""
        protection = data.get("protection") or {} if isinstance(data, dict) else None
        required = (
            protection.get("required_status_checks") or {} if isinstance(protection, dict) else None
        )
        if not isinstance(required, dict) or not isinstance(required.get("contexts") or [], list):
            return None
        checks = contexts(required.get("checks") or ())
        names = required.get("contexts") or []
        if checks is None or not all(isinstance(name, str) for name in names):
            return None
        return checks | set(names)

    def refuses_drafts(self, detail: str) -> bool:
        detail = detail.lower()
        return "draft" in detail and "not supported" in detail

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

    def organization_url(self, org: str) -> str:
        return f"{self.base()}/orgs/{org}"

    def membership_url(self, org: str, login: str) -> str:
        return f"{self.organization_url(org)}/memberships/{login}"

    def teams_url(self, org: str) -> str:
        return f"{self.organization_url(org)}/teams?per_page=100"

    def team_members_url(self, org: str, slug: str) -> str:
        return f"{self.organization_url(org)}/teams/{slug}/members?per_page=100"

    def team_repo_url(self, org: str, slug: str, repo: str) -> str:
        return f"{self.organization_url(org)}/teams/{slug}/repos/{repo}"

    def new_team_url(self, org: str) -> str:
        return f"{self.organization_url(org)}/teams"

    def team_membership_url(self, org: str, slug: str, login: str) -> str:
        return f"{self.organization_url(org)}/teams/{slug}/memberships/{login}"

    def collaborator_url(self, repo: str, login: str) -> str:
        return f"{self.api(repo)}/collaborators/{login}"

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

    def ruleset_page(self, repo: str, ruleset: dict[str, Any], number: int) -> str:
        if ruleset.get("source_type") == "Organization":
            org = repo.split("/")[0]
            return f"https://github.com/organizations/{org}/settings/rules/{number}"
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

    def role(self, data: object) -> tuple[str, bool] | None:
        """(the role, whether it can write) of a collaborator's permission answer,
        whose permission field holds a custom role's base."""
        base = data.get("permission") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not isinstance(base, str):
            return None
        name = data.get("role_name")
        return name if isinstance(name, str) else base, self.writes(data)

    def find_team(self, teams: Iterable[Team], name: str) -> Team | None:
        """The team of a typed name, or one whose slug GitHub would give an ASCII name."""
        slug = re.sub(r"[^a-z0-9_]+", "-", name.lower()).strip("-") if name.isascii() else ""
        teams = list(teams)
        named = [team for team in teams if team.name.lower() == name.lower()]
        return next(iter(named or [team for team in teams if slug and team.slug == slug]), None)

    def approval_change(
        self, repo: str, branch: str, team: Team, existing: dict[str, Any] | None, waits: bool
    ) -> Change:
        """Asks team's approval of every file by the agent limits' ruleset, existing."""
        wanted = self.approval_ruleset(team.number)
        written = self.merged_ruleset(existing, wanted) if existing else wanted
        return Change(
            f"{repo}'s {branch}: require one approval of the team {team.name} for every file, "
            f"by the ruleset {self.AGENT_RULESET}",
            f"{repo}'s {branch} required team",
            "none",
            team.name,
            f"every PR into {repo}'s {self.covered(written, branch)}, but its admins",
            ("PUT", self.ruleset_url(repo, existing["id"]), written)
            if existing
            else ("POST", self.rulesets_url(repo), written),
            waits,
        )

    def covered(self, ruleset: dict[str, Any], branch: str) -> str:
        """The branches of ruleset, in words, branch being the default one."""
        names = {"~DEFAULT_BRANCH": branch, "~ALL": "every branch"}
        ref_name = (ruleset.get("conditions") or {}).get("ref_name") or {}
        included, excluded = (
            dict.fromkeys(names.get(ref, ref.removeprefix("refs/heads/")) for ref in refs)
            for refs in (
                ref_name.get("include") or ["~DEFAULT_BRANCH"],
                ref_name.get("exclude") or (),
            )
        )
        but = f" without {' and '.join(excluded)}" if excluded else ""
        return " and ".join(included) + but

    def team_writes(self, data: object) -> bool | None:
        """Whether a team's repository answer gives push; None where it names no role."""
        if not isinstance(data, dict):
            return None
        if isinstance(data.get("permissions"), dict):
            return self.pushes(data)
        role = data.get("role_name")
        return role in self.WRITE_ROLES if isinstance(role, str) else None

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

    def fork(self, data: dict[str, Any]) -> bool:
        return data.get("fork") is True

    def parent(self, data: dict[str, Any]) -> str | None:
        parent = data.get("parent")
        name = parent.get("full_name") if isinstance(parent, dict) else None
        return name if isinstance(name, str) and name else None

    def merge_upstream_url(self, repo: str) -> str:
        return f"{self.api(repo)}/merge-upstream"

    def forks_url(self, repo: str) -> str:
        return f"{self.api(repo)}/forks"

    def fork_url(self, url: str, repo: str) -> str:
        match = self.URL.match(url)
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

    def sub_issues_base(self, repo: str, number: int) -> str:
        return f"{self.item_url(repo, number)}/sub_issues"

    def sub_issues_url(self, repo: str, number: int) -> str:
        return f"{self.sub_issues_base(repo, number)}?per_page=100"

    def sub_issue_priority_url(self, repo: str, number: int) -> str:
        return f"{self.sub_issues_base(repo, number)}/priority"

    def remove_sub_issue_url(self, repo: str, number: int) -> str:
        return f"{self.item_url(repo, number)}/sub_issue"

    def comments_url(self, repo: str, number: int) -> str:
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
        self, repo: str, number: int, after: str | None = None
    ) -> tuple[str, dict[str, Any]]:
        """(the GraphQL URL, the query of the item's body and a page of its body edits,
        newest first)."""
        owner, name = repo.split("/", 1)
        fields = (
            "body userContentEdits(first: 100, after: $after) "
            "{ nodes { editedAt diff editor { login __typename } } pageInfo { hasNextPage endCursor } }"
        )
        query = (
            "query($owner: String!, $name: String!, $number: Int!, $after: String) "
            "{ repository(owner: $owner, name: $name) "
            f"{{ issueOrPullRequest(number: $number) {{ ... on Issue {{ {fields} }} "
            f"... on PullRequest {{ {fields} }} }} }} }}"
        )
        return f"{self.base()}/graphql", {
            "query": query,
            "variables": {"owner": owner, "name": name, "number": number, "after": after},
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
        status = 200 if any(error.get("type") for error in errors) else 502
        return HostError(f"{url}: {message}", status, detail)

    def token_fix(self) -> str:
        ahead = "" if environment.agent_session() else "set GH_TOKEN or "
        return login_fix(f"{ahead}run `gh auth login`")

    def no_token(self) -> str:
        return f"no {self.name} token; {self.token_fix()}"

    def scope_fix(self, error: HostError) -> str | None:
        """The command that adds a scope the refused request lacks, else None:
        also where the token is not gh's stored login, which alone the command changes."""
        held = error.headers.get("X-OAuth-Scopes")
        accepted = scopes(error.headers.get("X-Accepted-OAuth-Scopes") or "")
        if error.status not in (403, 404) or error.limited or not held or not accepted:
            return None
        if any(includes(scopes(held), scope) for scope in accepted) or self.token_variable():
            return None
        return (
            f"run `gh auth refresh -h github.com -s {accepted[0]}`, "
            "then run `epc doctor --fix` again"
        )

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
            raise HostError(str(error), 200) from None

    def gh_token(self, login: str | None = None) -> environment.Secret | None:
        """The token gh holds for github.com, or None; raises ValueError for a malformed one.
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
                timeout=TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if run.returncode or not run.stdout.strip():
            return None
        return environment.Secret(
            run.stdout,
            "`gh auth token`",
            "run `gh auth login`, or correct GITHUB_TOKEN",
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
        return error.status in self.FATAL and not error.limited

    def state(self, data: dict[str, Any]) -> str:
        pull = data.get("pull_request")
        if pull is None:
            return data["state"]
        if pull.get("merged_at"):
            return "merged"
        if data["state"] == "open" and (data.get("draft") or drafted(data)):
            return "draft"
        return data["state"]

    def details(self, repo: str, issue: dict[str, Any], pull: dict[str, Any] | None) -> Details:
        """A PR without its pulls entry holds no base, head or fork."""
        head = (pull or {}).get("head") or {}
        fork = (
            pull is not None
            and (head.get("repo") or {}).get("full_name", "").lower() != repo.lower()
        )
        return Details(
            repo=repo,
            number=issue["number"],
            kind="issue" if "pull_request" not in issue else "pr",
            state=self.state(issue),
            author=login(issue.get("user")),
            title=issue.get("title") or "",
            body=self.text(issue),
            assignees=tuple(login(user) for user in issue.get("assignees") or ()),
            base=((pull or {}).get("base") or {}).get("ref", ""),
            head=head.get("ref", ""),
            fork=fork,
            merge_commit_sha=merge_commit(pull),
            sha=head.get("sha", ""),
            base_sha=((pull or {}).get("base") or {}).get("sha", ""),
            created=issue.get("created_at", ""),
            closed=issue.get("closed_at") or "",
            dropped=issue.get("state_reason") in ("not_planned", "duplicate"),
            id=issue.get("id") or 0,
            status=self.status_name(issue) if "pull_request" not in issue else "",
            node=(pull or {}).get("node_id") or "",
            association=association(issue),
            conflicts=conflict_of(pull),
            updated=issue.get("updated_at") or "",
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
        if state == "open" and (pull.get("draft") or drafted(pull)):
            state = "draft"
        head = pull.get("head") or {}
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
            fork=(head.get("repo") or {}).get("full_name", "").lower() != repo.lower(),
            head_repo=(head.get("repo") or {}).get("full_name", ""),
            sha=head.get("sha", ""),
            base_sha=(pull.get("base") or {}).get("sha", ""),
            created=pull.get("created_at", ""),
            closed=pull.get("closed_at") or "",
            updated=pull.get("updated_at") or "",
            node=pull.get("node_id") or "",
            association=association(pull),
            conflicts=conflict_of(pull),
        )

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
        if data.get("status") != "completed":
            began = data.get("started_at") or ""
            return Check(name, data.get("status") or "queued", "", suite, began)
        return Check(
            name, data.get("conclusion") or "neutral", data.get("completed_at") or "", suite
        )

    def workflow_check(self, data: dict[str, Any]) -> Check:
        """A workflow run as a Check, its suite the one that holds its check runs."""
        return self.check_run(
            dict(
                data,
                check_suite={"id": data["check_suite_id"]},
                started_at=data.get("run_started_at"),
                completed_at=data.get("updated_at"),
            )
        )

    def workflow_runs(self, data: list[Any]) -> Placed:
        return {
            run["check_suite_id"]: (
                (
                    run["workflow_id"],
                    run["event"],
                    run["head_branch"] or "",
                    (run.get("head_repository") or {}).get("id", 0),
                ),
                run["run_number"],
            )
            for run in data
        }

    def status(self, data: dict[str, Any]) -> Check:
        name, state = data.get("context", ""), data.get("state", "pending")
        if state == "pending":
            return Check(name, state, "", began=data.get("created_at") or "")
        return Check(name, state, data.get("updated_at", ""))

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


SHIMS = os.path.join(".claude", "shims")


def cli_env() -> dict[str, str]:
    env = environment.copy()
    env["PATH"] = os.pathsep.join(
        folder
        for folder in env.get("PATH", "").split(os.pathsep)
        if not os.path.normpath(folder).endswith(os.sep + SHIMS)
    )
    return env


def contexts(checks: Iterable[Any]) -> set[str] | None:
    """None where a check is malformed."""
    found = list(checks) if not isinstance(checks, (str, dict)) else None
    if found is None or not all(
        isinstance(check, dict) and isinstance(check.get("context", ""), str) for check in found
    ):
        return None
    return {check.get("context", "") for check in found}


def drafted(data: dict[str, Any]) -> bool:
    return (data.get("title") or "").startswith(DRAFT_PREFIX)


def merge_commit(pull: dict[str, Any] | None) -> str:
    found = (pull or {}).get("merge_commit_sha") if (pull or {}).get("merged_at") else None
    return found if isinstance(found, str) else ""


def login(user: object) -> str:
    found = user.get("login") if isinstance(user, dict) else None
    return found if isinstance(found, str) and found else "ghost"


def association(data: dict[str, Any]) -> str:
    found = data.get("author_association")
    return found if isinstance(found, str) else ""


def conflict_of(pull: dict[str, Any] | None) -> bool | None:
    mergeable = (pull or {}).get("mergeable")
    return None if not isinstance(mergeable, bool) else not mergeable


NAME = re.compile(r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#|#)?([0-9]+)")


def parse_name(text: str) -> tuple[GitHub | None, str | None, int]:
    """(host, owner/repo, number) of an item's name; host and repo are None for a bare number,
    host None for <owner>/<repo>#<n>.
    Raises ValueError for any other text."""
    match = NAME.fullmatch(text.strip())
    if match:
        return None, match.group(1), int(match.group(2))
    for host in PROVIDERS:
        found = host.item_page(text.strip())
        if found:
            return (host, *found)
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
        self.lookups = {}

    def get(
        self,
        url: str,
        method: str = "GET",
        data: dict[str, Any] | None = None,
        repo: str | None = None,
        token: environment.Secret | None = None,
        accept: str | None = None,
        secret: str | None = None,
    ) -> tuple[Any, str | None]:
        """(the decoded answer, None for a 204; the next page's URL, or None).
        That URL is url with the query of the host's link, which names the repo by its number:
        the proxy of a cloud session refuses such a path.
        repo: the repo of a request whose URL names none.
        secret: a secret in url, which an error's text leaves out, as it does the token.
        A 401 of the app's token renews it, and the request runs once more.
        Refuses a next page on another origin."""
        answer, headers, secrets = self.request(url, method, data, repo, token, accept, secret)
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
        raise HostError(hide(f"{url}: {problem}", secrets), 200)

    def request(
        self,
        url: str,
        method: str,
        data: dict[str, Any] | None,
        repo: str | None,
        token: environment.Secret | None = None,
        accept: str | None = None,
        secret: str | None = None,
    ) -> tuple[Any, Mapping[str, str] | Message[str, str], list[str]]:  # ty: ignore[invalid-implicit-return]
        """(the decoded answer, its headers, what hide leaves out of an error's text:
        the token and secret).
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
                return *self.exchange(request, not writes), secrets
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

    def exchange(
        self, request: Request, again: bool
    ) -> tuple[Any, Mapping[str, str] | Message[str, str]]:
        """(the decoded answer, its headers); where again, a request with no answer
        or a malformed one, or a server error naming no wait, is sent once more, a second later."""
        import http.client
        import urllib.error

        try:
            with opener(self.follow).open(request, timeout=TIMEOUT) as response:
                self.clock(response.headers)
                body = b"null" if response.status == 204 else response.read()
        except (OSError, http.client.HTTPException) as error:
            if isinstance(error, urllib.error.HTTPError):
                again = again and error.code >= 500 and waited(error.headers) is None
            if not again:
                raise
        else:
            with contextlib.suppress(ValueError):
                return json.loads(body), response.headers
            if not again:
                raise HostError(f"{request.full_url}: malformed answer")
        time.sleep(1)
        return self.exchange(request, False)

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
        """Every entry of a paged list; key names the list inside each page's object.
        repo: the repo of a url that names none."""
        out = []
        next_url: str | None = url
        while next_url:
            data, next_url = self.get(next_url, repo=repo)
            out += data if key is None else data.get(key) or []
        return out

    def details(self, repo: str, number: int) -> Details:
        issue = self.get(self.host.item_url(repo, number))[0]
        pull = self.get(self.host.pull_url(repo, number))[0] if "pull_request" in issue else None
        return self.host.details(repo, issue, pull)

    def item(self, repo: str, number: int) -> Details | None:
        """From one request, which leaves out a PR's base and head;
        None where the host holds none."""
        try:
            return self.host.details(repo, self.get(self.host.item_url(repo, number))[0], None)
        except HostError as error:
            if error.status not in (404, 410):
                raise
            return None

    def pull(self, repo: str, number: int) -> Details:
        return self.host.pull_details(repo, self.get(self.host.pull_url(repo, number))[0])

    def stamped(self, repo: str, since: str) -> tuple[list[tuple[Details, str]], str | None]:
        """([(Details, its stamp)] of the stamped items from the issues list;
        the host's time at its first page)."""
        data, url = self.get(self.host.issues_url(repo, since))
        at = self.now
        return [
            (self.host.details(repo, entry, None), entry.get("updated_at") or "")
            for entry in data + (self.pages(url) if url else [])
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
        The text item opened with is no edit, nor is a rename that moves DRAFT_PREFIX alone.
        history: the edits that body_history gives; None adds none of the description."""
        titles = [
            TextEdit("title", event.actor, event.time)
            for event in self.events(item.repo, item.number)
            if len({title.removeprefix(DRAFT_PREFIX) for title in event.rename}) > 1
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
        else conflicting where the PR conflicts with its base, read anew,
        pending while the host has yet to judge it and for QUIET seconds, then passed.
        whole: as for commit_checks."""
        runs = self.commit_checks(repo, pull.sha, whole=whole)
        if runs:
            return ran(pull.sha, runs)
        committed, workflows = self.head(repo, pull.sha)
        if not workflows:
            return Checks(pull.sha, (), "passed", (), "")
        reopened = [
            event.time for event in self.events(repo, pull.number) if event.kind == "reopened"
        ]
        began = max([committed, pull.created, *reopened])
        conflicts = self.pull(repo, pull.number).conflicts
        if conflicts:
            return Checks(pull.sha, (), "conflicting", workflows, began)
        until = quiet_until(began)
        if conflicts is None or self.now is not None and self.now < until:
            return Checks(pull.sha, (), "pending", workflows, "")
        return Checks(pull.sha, (), "passed", workflows, until)

    def pushed(self, pull: Details) -> str:
        """When the PR's head came to the host, as near as it says:
        the commit's time, or the PR's opening if that is later."""
        commit = self.get(self.host.commit_url(pull.repo, pull.sha))[0]
        return max(self.host.commit_time(commit), pull.created)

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
        A head with no checks is pending for QUIET seconds where it holds a workflow file."""
        url = self.host.statuses_url(repo, urllib.parse.quote(branch, safe=""))
        try:
            status = self.get(url)[0]
        except HostError as error:
            if error.status not in (404, 409, 422):
                raise
            return None
        sha = status["sha"]
        runs = self.commit_checks(repo, sha, status)
        if runs:
            return ran(sha, runs)
        committed, workflows = self.head(repo, sha)
        young = bool(workflows) and self.now is not None and self.now < quiet_until(committed)
        return Checks(sha, (), "pending" if young else "passed", workflows, "")

    def required_reads(self, repo: str, branch: str) -> tuple[frozenset[str], str | None]:
        """(required_checks of branch, the error of a read of them that failed, or None)."""
        required, failed = set(), None
        for url, read, parse in (
            (self.host.rules_url(repo, branch), self.pages, self.host.ruled_checks),
            (
                self.host.branch_url(repo, branch),
                lambda url: self.get(url)[0],
                self.host.protected_checks,
            ),
        ):
            try:
                found = parse(read(url))
                if found is None:
                    raise HostError(f"{url}: malformed answer", 200)
                required |= found
            except HostError as error:
                failed = failed or (
                    self.host.PLAN_LACKS if self.host.plan_lacks(error) else str(error)
                )
        return frozenset(required - {""}), failed

    def settings(self, repo: str, kit: bool = True) -> Settings:
        """Reads only.
        kit: whether the repo holds epicycle.json.
        A fork and a repo without that file take only FORK_SETTINGS.
        Raises HostError where the repo itself fails to read."""
        data = self.repo(repo)
        repo = self.host.full_name(data, repo)
        if not kit and data.get("fork") is not True:
            return Settings((), ())
        found = self.branch_settings(repo, data)
        branch = data.get("default_branch")
        if data.get("fork") is True:
            return found
        url = self.host.workflow_url(repo)
        workflow, _ = self.read(lambda: self.get(url)[0], url, admin=True)
        differs, unread, changes = self.host.actions_approvals(repo, workflow)
        found = Settings(
            found.differs + tuple(differs),
            found.unread + tuple(unread),
            found.changes + tuple(changes),
            standing=found.standing + tuple((f"{repo} {name}", why) for name, why in unread),
        )
        if not isinstance(branch, str) or not branch:
            return replace(
                found,
                unread=found.unread + ((self.host.SECRETS, "the repo has no default branch"),),
            )
        secrets = self.secrets(repo, branch)
        if isinstance(secrets, Unread):
            return replace(found, unread=found.unread + ((self.host.SECRETS, secrets.reason),))
        return replace(found, differs=found.differs + tuple(secrets))

    def branch_settings(self, repo: str, data: dict[str, Any]) -> Settings:
        branch = data.get("default_branch")
        if data.get("fork") is True or not isinstance(branch, str) or not branch:
            return self.host.settings(repo, data, {}, {}, set(), frozenset())
        rules_url = self.host.rules_url(repo, branch)
        rules, _ = self.read(lambda: self.pages(rules_url), rules_url)
        rulesets, limited = (
            (rules, rules)
            if isinstance(rules, Unread)
            else self.branch_rules(repo, rules_url, rules)
        )
        protection, _ = self.read(
            lambda: self.get(self.host.protection_url(repo, branch))[0],
            self.host.protection_url(repo, branch),
            admin=True,
            unprotected=True,
        )
        if not isinstance(protection, (dict, Unread)):
            protection = Unread(f"{self.host.protection_url(repo, branch)}: malformed answer")
        required, failed = self.required_reads(repo, branch)
        reported, _ = self.read(
            lambda: self.merged_checks(repo, branch), self.host.merged_pulls_url(repo, branch)
        )
        named = self.named_rulesets(repo)
        return self.host.settings(
            repo,
            data,
            rulesets,
            protection,
            reported,
            Unread(failed) if failed else required,
            named,
            limited,
        )

    def lookup(self, url: str, accept: str | None = None) -> object:
        """The answer of url, an Absent for a 404 or an Unread for another failure."""
        found, failed = self.read(partial(self.get, url, accept=accept), url)
        return failed or found[0]

    def listed(self, url: str) -> list[dict[str, Any]] | Unread:
        found, failed = self.read(partial(self.pages, url), url)
        if not failed and not all(isinstance(entry, dict) for entry in found):
            return Unread(f"{url}: malformed answer")
        return found

    def membership(self, org: str, account: str) -> str | None | Unread:
        """ "owner" or "member", None for no member of org."""
        url = self.host.membership_url(org, account)
        found = self.lookup(url)
        if isinstance(found, Unread):
            return None if isinstance(found, Absent) else found
        role = found.get("role") if isinstance(found, dict) else None
        if not isinstance(role, str):
            return Unread(f"{url}: malformed answer")
        return "owner" if role == "admin" else "member"

    def own(self) -> str:
        """The token's login in lower case, empty where unread."""
        try:
            return self.own_login() or ""
        except HostError:
            return ""

    def kept(self, account: str) -> str:
        """Why no change lowers or removes account, as the end of its line; empty where one may."""
        own = self.own()
        if not own:
            return "; `epc` cannot read your own login, so it leaves this to you"
        if own == account.lower():
            return "; it is your own login, so another owner or admin has to do this"
        return ""

    def access(
        self,
        repo: str,
        agents: Sequence[str],
        app: str | None,
        team: Team | None = None,
    ) -> Settings:
        """Reads only: the agent accounts' roles on repo, and for an organization's repo
        the team approval its default branch asks.
        agents: the machine accounts to check.
        app: the agents' app's bot login where the app is installed on repo.
        team: the team the user chose to approve where repo asks none."""
        data = self.repo(repo)
        repo = self.host.full_name(data, repo)
        owner = self.host.owner_of(data)
        if owner is None:
            why = "the answer for the repo does not name the owner's type"
            unread = (("agent accounts", why),) if app or agents else ()
            return Settings((), unread, standing=(("*", why),))
        org, organization = owner
        differs, unreads, changes, standing, strangers, readers = [], [], [], [], [], []
        page = self.host.access_page(repo)
        writes = app is not None
        writers = [app] if app else []
        for account in agents:
            if organization and self.membership(org, account) == "owner":
                standing.append((f"{repo} role of {account}", None))
                writes = True
                continue
            url = self.host.permission_url(repo, account)
            found = self.lookup(url)
            if isinstance(found, Absent) and "is not a user" in found.detail:
                strangers.append(account)
                continue
            role = self.host.role(found)
            if role is None:
                why = found.reason if isinstance(found, Unread) else f"{url}: malformed answer"
                unreads.append(unread_entry(f"{account}'s role (Write)", why, page))
                standing.append((f"{repo} role of {account}", why))
                writes = True
                continue
            name, can_write = role
            if not can_write:
                readers.append(account)
                continue
            writes = True
            writers.append(account)
            if name == "write":
                continue
            kept = self.kept(account) if organization else ""
            differs.append(
                f"{repo} gives the agent account {account} the role {name}; give it Write in "
                f"{page}{kept}"
            )
            standing.append((f"{repo} role of {account}", None))
            if organization and not kept:
                changes.append(
                    Change(
                        f"{repo}: lower the agent account {account}'s role from {name} to Write",
                        f"{repo} role of {account}",
                        name,
                        "write",
                        f"{account}, in {repo}",
                        ("PUT", self.host.collaborator_url(repo, account), {"permission": "push"}),
                    )
                )
        if not organization and len(writers) > 1:
            other = ", or take the repo from the app" if app else ""
            differs.append(
                f"{repo} is a person's repo that {' and '.join(writers)} can write to; "
                f"let one of them write: remove an account in {page}{other}"
            )
        found = Settings((), ())
        if organization and writes:
            found = self.team_approval(repo, data.get("default_branch"), org, agents, team)
        return replace(
            found,
            differs=(*differs, *found.differs),
            unread=(*unreads, *found.unread),
            changes=(*found.changes, *changes),
            standing=(*standing, *found.standing),
            strangers=tuple(strangers),
            readers=tuple(readers),
        )

    def team_approval(
        self, repo: str, branch: object, org: str, agents: Sequence[str], chosen: Team | None
    ) -> Settings:
        """One sound team passes; else each team asked gives its lines.
        Where none is asked, the changes make chosen the one."""
        name = "team approval (one approval of a team for the pattern *)"
        page = f"https://github.com/{repo}/settings/rules"
        entry, roles = f"{repo}'s {branch} required team", f"{repo} role of the team *"

        def unread(why: str) -> Settings:
            standing = ((entry, why), (roles, why))
            return Settings((), (unread_entry(name, why, page),), standing=standing)

        if not isinstance(branch, str) or not branch:
            return unread("the repo has no default branch")
        rules_url = self.host.rules_url(repo, branch)
        rules, failed = self.read(partial(self.pages, rules_url), rules_url)
        if failed or self.host.rule_types(rules) is None:
            return unread(failed.reason if failed else f"{rules_url}: malformed answer")
        differs, unreads, changes, teams, judged = [], [], [], [], set()
        standing, barred = [], ()
        for ruleset, number in self.host.team_entries(rules):
            if number in judged:
                continue
            url = self.host.ruleset_url(repo, ruleset)
            answer, failed = self.read(partial(self.get, url), url, admin=True)
            only = None if failed else self.host.only_admins(answer[0])
            if only is None:
                why = failed.reason if failed else self.host.ADMIN_READ
                unreads.append(unread_entry(name, why, page))
                standing += unread(why).standing
            if not only:
                continue
            judged.add(number)
            held = self.org_teams(org)
            if isinstance(held, Unread):
                unreads.append(unread_entry(name, held.reason, page))
                standing.append((roles, held.reason))
                continue
            team = next((team for team in held if team.number == number), None)
            if team is None:
                differs.append(
                    f"{repo}'s {branch} requires the approval of team {number}, which is not among "
                    f"{org}'s teams you see; name a team of persons in "
                    f"{self.host.ruleset_page(repo, answer[0], ruleset)}"
                )
                continue
            found = self.team_access(repo, org, team, agents)
            if found == Settings((), ()):
                return found
            differs += found.differs
            unreads += found.unread
            changes += found.changes
            teams += found.teams
            standing += found.standing
        unruled = not judged and not unreads
        if unruled:
            limits = self.named_rulesets(repo).get(self.host.AGENT_RULESET)
            url = self.host.rulesets_list_url(repo)
            if self.read(partial(self.pages, url), url)[1] or (
                limits and not {"rules", "bypass_actors"} <= limits.keys()
            ):
                name = f"ruleset {self.host.AGENT_RULESET} (one approval of a team too)"
                unreads.append(unread_entry(name, self.host.ADMIN_READ, page))
            needed = self.host.unfit(limits) if limits and not unreads else []
            # While no ruleset gives an approval, the repo's own changes correct this one.
            left = needed and self.branch_rules(repo, rules_url, rules)[1] is not False
            first = f"; first, in its ruleset {self.host.AGENT_RULESET}, {' and '.join(needed)}"
            differs.append(
                f"{repo}'s {branch} does not require a team's approval for every file; require one approval of a "
                f"team for the pattern * by a ruleset that only admins bypass, {page}"
                f"{first if left else ''}"
            )
            unruled = not left and not unreads
            standing.append((entry, None))
        if chosen and not judged:
            found = self.team_access(repo, org, chosen, agents)
            standing += found.standing
            if unruled and not found.teams and not found.unread:
                waits = bool(found.changes or needed)
                asked = self.host.approval_change(repo, branch, chosen, limits, waits)
                changes = [*found.changes, asked]
            else:
                members = self.team_members(org, chosen, agents)
                hidden = (f"{name}: {why}" for name, why in (*found.unread, *members.unread))
                barred = (*found.differs, *members.differs, *hidden)
        return Settings(
            tuple(differs),
            tuple(dict.fromkeys(unreads)),
            tuple(changes),
            tuple(teams),
            unruled,
            tuple(standing),
            barred,
        )

    def team_access(self, repo: str, org: str, team: Team, agents: Sequence[str]) -> Settings:
        """Of a team that approves on repo: its role there, and the team itself in teams where
        its members keep it from approving, which also keep its role from being raised."""
        page = self.host.access_page(repo)
        setting = f"{repo} role of the team {team.name}"
        url = self.host.team_repo_url(org, team.slug, repo)
        held = self.lookup(url, self.host.REPOSITORY_TYPE)
        members = self.team_members(org, team, agents)
        teams = (team,) if members.differs or members.unread else ()
        writes = False if isinstance(held, Absent) else self.host.team_writes(held)
        if writes is None:
            why = held.reason if isinstance(held, Unread) else f"{url}: malformed answer"
            role = unread_entry(f"the role of the team {team.name} (Write)", why, page)
            return Settings((), (role,), teams=teams, standing=((setting, why),))
        if writes:
            return Settings((), (), teams=teams)
        role = str(held.get("role_name") or "below write") if isinstance(held, dict) else "none"
        change = Change(
            f"{repo}: give the team {team.name} the role Write",
            setting,
            role,
            "write",
            f"the members of the team {team.name}, in {repo}",
            ("PUT", url, {"permission": "push"}),
        )
        return Settings(
            (
                f"{repo} gives the team {team.name}, which approves, the role {role}; "
                f"give it Write in {page}",
            ),
            (),
            () if teams else (change,),
            teams,
            standing=((setting, None),),
        )

    def team_members(self, org: str, team: Team, agents: Sequence[str]) -> Settings:
        """Of a team that approves: that it holds a person and none of agents."""
        page = self.host.team_page(org, team.slug)
        members = self.listed(self.host.team_members_url(org, team.slug))
        if isinstance(members, Unread):
            name = f"members of the team {team.name} (a person, and no agent account)"
            standing = ((f"{org} team {team.name}, *", members.reason),)
            return Settings((), (unread_entry(name, members.reason, page),), standing=standing)
        lowered = {agent.lower() for agent in agents}
        held = [member for member in members if login(member).lower() in lowered]
        differs, changes, standing = [], [], []
        if len(held) == len(members):
            differs.append(
                f"{org}'s team {team.name}, which approves, has no person; add one at {page}"
            )
        for member in held:
            account = login(member)
            line = f"{org}'s team {team.name}, which approves, has the agent account {account} as a member"
            standing.append((f"{org} team {team.name}, {account}", None))
            if member.get("inherited") is True:
                differs.append(f"{line} through a child team; remove it there, from {page}/teams")
                continue
            kept = self.kept(account)
            differs.append(f"{line}; remove it at {page}{kept}")
            if not kept:
                changes.append(
                    Change(
                        f"{org}: remove the agent account {account} from the team {team.name}",
                        f"{org} team {team.name}, {account}",
                        "member",
                        "no member",
                        f"{account}, in each repo of the team {team.name}",
                        ("DELETE", self.host.team_membership_url(org, team.slug, account), None),
                    )
                )
        return Settings(tuple(differs), (), tuple(changes), standing=tuple(standing))

    def org_teams(self, org: str) -> list[Team] | Unread:
        url = self.host.teams_url(org)
        found = self.listed(url)
        if isinstance(found, Unread):
            return found
        teams = []
        for entry in found:
            number, slug = entry.get("id"), entry.get("slug")
            if not isinstance(number, int) or not isinstance(slug, str):
                return Unread(f"{url}: malformed answer")
            teams.append(Team(number, slug, style.escaped(entry.get("name") or slug)))
        return teams

    def new_team(
        self, org: str, name: str, members: Sequence[str], agents: Sequence[str]
    ) -> Settings:
        """What makes the team, visible to the organization's members, of members and the
        token's login, which GitHub makes its maintainer: the team itself, and once it stands
        each member it lacks. Only members of org join: GitHub invites another login."""
        teams = self.org_teams(org)
        if isinstance(teams, Unread):
            return Settings(
                (), ((f"{org}'s teams", teams.reason),), standing=(("*", teams.reason),)
            )
        team, lowered = self.host.find_team(teams, name), {agent.lower() for agent in agents}
        held = self.listed(self.host.team_members_url(org, team.slug)) if team else []
        if isinstance(held, Unread):
            standing = ((f"{org} team {name}, *", held.reason),)
            return Settings((), ((f"members of the team {name}", held.reason),), standing=standing)
        differs, changes = [], []
        joined = {login(user).lower() for user in held}
        lacks = [member for member in members if member.lower() not in joined]
        standing = [(f"{org} team {name}, {member}", None) for member in lacks]
        if not team:
            standing.append((f"{org} team {name}", None))
        own = self.own()
        if not own:
            differs.append(f"cannot read your own login, so the team {name} is not made")
        elif own in lowered:
            differs.append(f"the team {name} would include you, {own}, an agent account")
        for member in members:
            found = self.lookup(self.host.membership_url(org, member))
            if member.lower() in lowered:
                differs.append(f"{member} is an agent account")
            elif isinstance(found, Unread) and not isinstance(found, Absent):
                differs.append(f"cannot read {member}'s membership of {org}: {found.reason}")
            elif not isinstance(found, dict) or found.get("state") != "active":
                differs.append(f"{member} is not a member of {org}")
            elif team and member in lacks:
                changes.append(
                    Change(
                        f"{org}: add {member} to the team {name}",
                        f"{org} team {name}, {member}",
                        "no member",
                        "member",
                        member,
                        (
                            "PUT",
                            self.host.team_membership_url(org, team.slug, member),
                            {"role": "member"},
                        ),
                    )
                )
        if not team and not differs:
            holds = ", ".join([own, *members])
            changes.append(
                Change(
                    f"{org}: make the team {name}",
                    f"{org} team {name}",
                    "none",
                    holds,
                    f"every member of {org}, who can see it",
                    ("POST", self.host.new_team_url(org), {"name": name, "privacy": "closed"}),
                )
            )
        return Settings(tuple(differs), (), tuple(changes), standing=tuple(standing))

    def organization_access(
        self, org: str, accounts: Sequence[str], teams: Sequence[Team] = ()
    ) -> Settings:
        """Reads only: the members of teams, which approve,
        and the organization's settings that reach the accounts that are members."""
        differs, unreads, changes, owners, member = [], [], [], [], False
        standing, privileges = [], (f"{org} base permission", f"{org} members create repos")
        for team in teams:
            found = self.team_members(org, team, accounts)
            differs += found.differs
            unreads += found.unread
            changes += found.changes
            standing += found.standing
        page = self.host.settings_page(org, True, "member_privileges")
        people = self.host.people_page(org)
        for account in accounts:
            found = self.membership(org, account)
            if isinstance(found, Unread):
                name = f"{account}'s membership (not an owner)"
                unreads.append(unread_entry(name, found.reason, people))
                names = (f"{org} role of {account}", *privileges)
                standing += [(setting, found.reason) for setting in names]
                continue
            member = member or found is not None
            if found == "owner":
                kept = self.kept(account)
                differs.append(
                    f"{org} counts the agent account {account} as an owner; make it a member at "
                    f"{people}{kept}"
                )
                standing.append((f"{org} role of {account}", None))
                if not kept:
                    owners.append(
                        Change(
                            f"{org}: make the agent account {account} a member, not an owner",
                            f"{org} role of {account}",
                            "owner",
                            "member",
                            f"{account}, in the whole organization",
                            ("PUT", self.host.membership_url(org, account), {"role": "member"}),
                        )
                    )
        if not member:
            return Settings(
                tuple(differs), tuple(unreads), tuple(changes), standing=tuple(standing)
            )
        standing = [entry for entry in standing if entry[0] not in privileges]
        url = self.host.organization_url(org)
        data = self.lookup(url)
        why = data.reason if isinstance(data, Unread) else self.host.OWNER_READ
        data = data if isinstance(data, dict) else {}
        base = data.get("default_repository_permission")
        if not isinstance(base, str):
            unreads.append(unread_entry("base permission (Write or less)", why, page))
            standing.append((privileges[0], why))
        elif base == "admin":
            differs.append(
                f"{org} gives its members the base permission admin; set Write or less in {page}"
            )
            changes.append(
                Change(
                    f"{org}: set the base permission to Write",
                    privileges[0],
                    "admin",
                    "write",
                    f"every member, in each repo of {org}",
                    ("PATCH", url, {"default_repository_permission": "write"}),
                )
            )
        fields = {
            kind: data.get(f"members_can_create_{kind}_repositories")
            for kind in ("public", "private", "internal")
        }
        if fields["internal"] is None and None not in (fields["public"], fields["private"]):
            # An organization without internal repos answers no field for them.
            del fields["internal"]
        hidden = [kind for kind, on in fields.items() if not isinstance(on, bool)]
        unreads += [unread_entry(f"{kind} repository creation (off)", why, page) for kind in hidden]
        standing += [(privileges[1], why)] * bool(hidden)
        created = [kind for kind, on in fields.items() if on is True]
        if created:
            kinds = " and ".join(created)
            differs.append(f"{org} lets its members create {kinds} repos; allow none in {page}")
            changes.append(
                Change(
                    f"{org}: stop members from creating {kinds} repos",
                    privileges[1],
                    kinds,
                    "none",
                    f"every member of {org}",
                    (
                        "PATCH",
                        url,
                        {f"members_can_create_{kind}_repositories": False for kind in created},
                    ),
                )
            )
        return Settings(
            tuple(differs), tuple(unreads), tuple(changes + owners), standing=tuple(standing)
        )

    def secrets(self, repo: str, branch: str) -> list[str] | Unread:
        url = self.host.secrets_url(repo)
        listed, failed = self.read(lambda: self.pages(url, "secrets"), url, admin=True)
        if failed:
            return failed
        names = self.host.secret_names(listed)
        if names is None:
            return Unread(f"{url}: malformed answer")
        out = [self.host.secret_line(repo, branch, name) for name in names]
        listing = self.host.environments_url(repo)
        environments, failed = self.read(
            lambda: self.pages(listing, "environments"), listing, admin=True
        )
        if failed:
            return failed
        for found in environments:
            name = found.get("name") if isinstance(found, dict) else None
            if not isinstance(name, str):
                return Unread(f"{listing}: malformed answer")
            if self.host.custom_policies(found):
                url = self.host.branch_policies_url(repo, name)
                policies, failed = self.read(
                    lambda: self.pages(url, "branch_policies"), url, admin=True
                )
                if failed:
                    return failed
                if not all(isinstance(entry, dict) for entry in policies):
                    return Unread(f"{url}: malformed answer")
                if not self.host.past(policies, branch):
                    continue
            url = self.host.secrets_url(repo, name)
            listed, failed = self.read(lambda: self.pages(url, "secrets"), url, admin=True)
            names = None if failed else self.host.secret_names(listed)
            if names is None:
                return failed or Unread(f"{url}: malformed answer")
            out += [self.host.secret_line(repo, branch, secret, name) for secret in names]
        return out

    def named_rulesets(self, repo: str) -> dict[str, dict[str, Any]]:
        url = self.host.rulesets_list_url(repo)
        listed, _ = self.read(lambda: self.pages(url), url)
        names = (self.host.BRANCH_RULESET, self.host.CHECKS_RULESET, self.host.AGENT_RULESET)
        named = {}
        for entry in () if isinstance(listed, Unread) else listed:
            if self.host.own_ruleset(entry) and entry.get("name") in names:
                url = self.host.ruleset_url(repo, entry["id"])
                found, _ = self.read(partial(self.get, url), url)
                found = found if isinstance(found, Unread) else found[0]
                named[entry["name"]] = dict(entry, **found) if isinstance(found, dict) else entry
        return named

    def anew(self) -> Session:
        """A Session of the same token that has read nothing."""
        return Session(self.host, self.token)

    def settle(
        self, judge: Callable[[Session], Settings], changes: Sequence[Change]
    ) -> tuple[list[str], list[str], list[str]]:
        """Judges anew, makes each of changes that is still due, and judges again.
        judge: gives the Settings that changes come from.
        Returns lines, one per change: (made, not made with the reason,
        accepted by the host and unread since with the reason)."""
        try:
            before = judge(self.anew())
        except HostError as error:
            why = f"cannot read it again: {error}"
            return [], [f"not applied: {change.line}: {why}" for change in changes], []
        found = {change: change for change in before.changes}
        due = [found[change] for change in changes if change in found and not found[change].waits]
        done, unread = [], []
        unmade = [
            f"not applied: {change.line}: "
            + (
                "the change it needs was not made"
                if change in found
                else "it changed since it was read"
            )
            for change in changes
            if change not in due
        ]
        if not due:
            return done, unmade, unread
        refused = self.send(due)
        try:
            after = judge(self.anew())
        except HostError as error:
            after = Settings((), (), standing=(("*", str(error)),))
        left = {change.setting: change for change in after.changes}
        for change in due:
            setting, held = change.setting, left.get(change.setting)
            stands = [
                why
                for name, why in after.standing
                if name == setting or name.endswith("*") and setting.startswith(name[:-1])
            ]
            if change in refused:
                unmade.append(f"refused: {change.line}: {refused[change]}")
            elif held or None in stands:
                now = f"it is now {held.now}" if held and held != change else "it did not change"
                unmade.append(f"refused: {change.line}: {now}")
            elif stands:
                unread.append(
                    f"cannot read the setting after the change: {change.line}: {stands[0]}"
                )
            else:
                done.append(change.line)
        return done, unmade, unread

    def send(self, changes: Sequence[Change]) -> dict[Change, str]:
        """Makes the requests of changes, neighbouring PATCHes of one URL as one,
        since the host refuses some repo fields alone.
        Returns the host's reason per refused change,
        or the command that adds the scope it lacks."""
        requests, refused = [], {}
        for change in changes:
            method, url, data = change.request
            if method == "PATCH" and requests and requests[-1][:2] == (method, url):
                requests[-1][2].update(data)
                requests[-1][3].append(change)
            else:
                requests.append((method, url, dict(data) if data else None, [change]))
        for method, url, data, made in requests:
            try:
                self.get(url, method, data)
            except HostError as error:
                reason = self.host.scope_fix(error) or str(error)
                refused.update(dict.fromkeys(made, reason))
        return refused

    def read(
        self, call: Callable[[], object], url: str, admin: bool = False, unprotected: bool = False
    ) -> tuple[Any, Unread | None]:
        """(call's answer, None), or (an Unread, the Unread) where it fails:
        a 403 or 404 asks for admin access where admin;
        a 404 Branch not protected answers {} where unprotected.
        Each url is called once."""
        if url not in self.lookups:
            try:
                self.lookups[url] = call()
            except (HostError, KeyError, TypeError, AttributeError) as error:
                self.lookups[url] = error
        found = self.lookups[url]
        if not isinstance(found, Exception):
            return found, None
        if not isinstance(found, HostError):
            failure = Unread(f"{url}: malformed answer")
        elif unprotected and found.status == 404 and "not protected" in found.detail.lower():
            return {}, None
        elif self.host.plan_lacks(found):
            failure = Unread(self.host.PLAN_LACKS)
        elif admin and found.status in (403, 404):
            failure = Unread(self.host.ADMIN_READ)
        elif found.status == 404:
            failure = Absent(str(found), found.detail)
        else:
            failure = Unread(str(found))
        return failure, failure

    def branch_rules(
        self, repo: str, rules_url: str, rules: list[dict[str, Any]]
    ) -> tuple[dict[str, tuple[bool | Unread, ...]] | Unread, bool | Unread]:
        """(rulesets, limited) of a branch's rules answer: BRANCH_RULES type -> whether each ruleset
        giving it holds a bypass list, True, False or an Unread;
        both an Unread for malformed rules."""
        given = (
            self.host.branch_rulesets(rules) if self.host.rule_types(rules) is not None else None
        )
        if given is None:
            malformed = Unread(f"{rules_url}: malformed answer")
            return malformed, malformed
        approving = {rule["ruleset_id"] for rule in rules if self.host.approves(rule)}
        answers = {}
        for number in sorted({number for ids in given.values() for number in ids}):
            url = self.host.ruleset_url(repo, number)
            data, failed = self.read(partial(self.get, url), url, admin=True)
            answers[number] = None if failed else data[0]
        # The agent limits' ruleset, or another giving the approval, that admins bypass.
        skipped = {
            number
            for number, answer in answers.items()
            if self.host.only_admins(answer)
            and self.host.bypassed(answer)
            and (
                number in approving
                or self.host.own_ruleset(answer)
                and (answer or {}).get("name") == self.host.AGENT_RULESET
            )
        }

        def bypassed(number: int) -> bool | Unread:
            held = self.host.bypassed(answers[number])
            return Unread(self.host.ADMIN_READ) if held is None else held

        found = {
            kind: tuple(bypassed(number) for number in ids if number not in skipped)
            for kind, ids in given.items()
        }
        only = {self.host.only_admins(answers[number]) for number in approving}
        limited = Unread(self.host.ADMIN_READ) if None in only else False
        return found, True in only or limited

    def merged_checks(self, repo: str, branch: str) -> set[str] | Unread:
        """Reads one page: the 100 closed PRs into branch most recently updated."""
        sha = self.host.last_merged(self.get(self.host.merged_pulls_url(repo, branch))[0])
        if sha is None:
            return Unread(f"no PR merged into {branch}")
        return {run.name for run in self.commit_checks(repo, sha)}

    def commit_checks(
        self,
        repo: str,
        sha: str,
        status: dict[str, Any] | None = None,
        whole: bool = False,
    ) -> tuple[Check, ...]:
        """status: the host's combined status of sha, where already read.
        whole: also the workflow runs that unreported gives; raises where the host refuses them."""
        listed = (
            self.pages(self.host.workflow_runs_url(repo, sha), "workflow_runs") if whole else []
        )
        reported = tuple(self.host.workflow_check(data) for data in listed)
        starts = {run.suite: run.began for run in reported}
        found = [
            self.host.check_run(data)
            for data in self.pages(self.host.check_runs_url(repo, sha), "check_runs")
        ]
        runs = standing_runs(
            tuple(
                replace(run, began=run.began or starts.get(run.suite, ""))
                if run.result in PENDING
                else run
                for run in found
            ),
            lambda: self.host.workflow_runs(listed) if whole else self.workflow_runs(repo, sha),
        )
        runs += unreported(
            runs,
            reported,
            self.host.workflow_runs(listed),
        )
        if status is None:
            status = self.get(self.host.statuses_url(repo, sha))[0]
        return runs + tuple(self.host.status(data) for data in status.get("statuses") or ())

    def workflow_runs(self, repo: str, sha: str) -> Placed:
        """GitHub.workflow_runs of sha; none where the host refuses the list."""
        try:
            found = self.pages(self.host.workflow_runs_url(repo, sha), "workflow_runs")
        except HostError as error:
            if error.status not in (403, 404):
                raise
            return {}
        return self.host.workflow_runs(found)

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
        self, repo: str, number: int, edit: Callable[[str], str], claim: bool = False
    ) -> bool:
        """Writes edit(body) unless it changes the body only in line endings or trailing whitespace,
        then checks the write against the edit history:
        another writer's body written in between takes edit and is written again.
        Where a newer edit follows, WRITES writes left another's change out,
        or the history goes unchecked though the host refuses nothing,
        the write stands and the run is marked.
        A write with no answer or a server error, which may stand, raises that error,
        and marks the run where another's change may be lost.
        This machine's other commands wait from the read to the last write.
        Where edit refuses, that body is written back and the error raised.
        Where agents have an identity, a body another orchestrator owns raises tracking.Owned;
        claim, the write of an Owner line, passes.
        Returns whether it wrote."""
        with item_lock(f"{repo}#{number}"):
            return self.edit_held(repo, number, edit, claim)

    def edit_held(
        self,
        repo: str,
        number: int,
        edit: Callable[[str], str],
        claim: bool,
        footer: bool = False,
    ) -> bool:
        """edit_body under the item's lock; where footer, a body with a proxy's footer is written
        without it, also where edit changes nothing."""
        from epicycle import tracking

        url = self.host.item_url(repo, number)
        data = self.get(url)[0]
        item = self.host.details(repo, data, None)
        before = item.body
        written = edit(before)
        footed = footer and before != (data.get("body") or "")
        if normalised(written) == normalised(before) and not footed:
            return False
        if not claim:
            tracking.check_owner(self, item)
        for count in range(1, WRITES + 1):
            try:
                self.get(url, "PATCH", {"body": written})
            except HostError as error:
                answered = error.status is not None and error.status < 500
                if not answered and self.changed(url, before):
                    lost = self.other_body(repo, number, before, written, True) is not None
                else:
                    # A repair that went unwritten leaves the write below it.
                    lost = count > 1
                if lost:
                    overwrote(item.reference)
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

    def changed(self, url: str, before: str) -> bool:
        """Whether the item's body differs from before, or goes unread."""
        try:
            return normalised(self.host.text(self.get(url)[0])) != normalised(before)
        except HostError:
            return True

    def write_back(self, url: str, reference: str, other: str) -> None:
        try:
            self.get(url, "PATCH", {"body": other})
        except HostError as error:
            print(
                f"epc: {reference}: this command's edit overwrote another writer's, and writing that one back failed: "
                f"{error}; restore it from the edit history of {reference}",
                file=sys.stderr,
                flush=True,
            )
            UNSETTLED.append(reference)

    def other_body(
        self, repo: str, number: int, before: str, written: str, failed: bool = False
    ) -> str | None:
        """The body another writer wrote ahead of the write of written over before;
        None where the edit history holds none, goes unread, or holds a newer edit.
        Where a proxy refuses GraphQL, no write is checked, and nothing says so.
        A history lacking the write is read once more, a second later.
        A newer edit marks the run, and so does a write left unchecked
        where the host refuses nothing or the write failed."""
        reference = f"{repo}#{number}"
        try:
            for wait in (0, 1):
                time.sleep(wait)
                edits = self.host.history_page(
                    self.graphql(repo, self.host.body_history(repo, number))
                )[1]
                held = [normalised(edit.body) == normalised(written) for edit in edits]
                if True in held:
                    break
        except NoGraphQL:
            return None
        except HostError as error:
            if not failed and (error.status == 200 or self.host.refused(error)):
                print(
                    f"epc: {reference}: cannot check whether this command's edit overwrote another writer's: "
                    f"{error}",
                    flush=True,
                )
            else:
                unverified(reference, error)
            return None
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
        """A host refusing drafts gets a ready PR, its title opening with DRAFT_PREFIX."""
        data = {"head": head, "base": base, "title": title, "body": body, "draft": True}
        try:
            answer = self.get(self.host.pulls_url(repo), "POST", data)[0]
        except HostError as error:
            if not (error.status == 422 and self.host.refuses_drafts(error.detail)):
                raise
            answer = self.get(
                self.host.pulls_url(repo),
                "POST",
                dict(data, draft=False, title=DRAFT_PREFIX + title),
            )[0]
        return self.host.pull_details(repo, answer)

    def to_draft(self, details: Details) -> bool:
        """Returns the open PR to draft; a host refusing drafts gets DRAFT_PREFIX on its title.
        Whether the title took the prefix."""
        try:
            self.mark(details.repo, details.number, details.node, False)
        except HostError as error:
            if not self.host.refuses_drafts(error.detail):
                raise
            self.set_title(details.repo, details.number, DRAFT_PREFIX + details.title)
            return True
        return False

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
        raise HostError(
            f"{repo}#{number} is not {wanted}: {failed}; "
            f"mark it {wanted} at {self.host.pull_page(repo, number)}",
            failed.status,
            failed.detail,
            failed.headers,
        )

    def drop_footer(self, repo: str, number: int) -> None:
        """Writes the item's body without the proxy's footers, where it holds one, as edit_body."""
        with item_lock(f"{repo}#{number}"):
            self.edit_held(repo, number, lambda text: text, claim=False, footer=True)

    def ready(self, repo: str, number: int, sha: str | None) -> bool:
        """Marks the PR ready, refusing a head other than sha.
        Returns whether the title lost the prefix."""
        data = self.get(self.host.pull_url(repo, number))[0]
        head = data["head"]["sha"]
        if head != sha:
            raise HostError(f"the head of {repo}#{number} moved to {head[:12]}")
        if data.get("draft"):
            self.mark(repo, number, data.get("node_id") or "", True)
        if drafted(data):
            self.set_title(repo, number, data["title"][len(DRAFT_PREFIX) :])
            return True
        return False

    def set_title(self, repo: str, number: int, title: str) -> None:
        self.get(self.host.item_url(repo, number), "PATCH", {"title": title})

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

    def requested_reviewers(self, repo: str, number: int) -> list[str]:
        return self.host.reviewer_logins(self.get(self.host.reviewers_url(repo, number))[0])

    def request_review(self, repo: str, number: int, login: str) -> None:
        self.get(self.host.reviewers_url(repo, number), "POST", {"reviewers": [login]})

    def unrequest_review(self, repo: str, number: int, login: str) -> None:
        self.get(self.host.reviewers_url(repo, number), "DELETE", {"reviewers": [login]})

    def set_base(self, repo: str, number: int, base: str) -> None:
        self.get(self.host.pull_url(repo, number), "PATCH", {"base": base})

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
        """A type the host refuses gives way to none."""
        offered = kind is not None and kind in self.issue_types(repo)
        url = self.host.new_issue_url(repo)
        try:
            data = self.get(
                url, "POST", self.host.issue_data(title, body, kind if offered else None)
            )[0]
        except HostError as error:
            if not (offered and error.status == 422):
                raise
            data = self.get(url, "POST", self.host.issue_data(title, body, None))[0]
        return self.host.details(repo, data, None)

    def comment(self, repo: str, number: int, text: str) -> None:
        self.get(self.host.comments_url(repo, number), "POST", {"body": text})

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

    def close_issue(self, repo: str, number: int, reason: str = "completed") -> None:
        self.get(
            self.host.item_url(repo, number), "PATCH", {"state": "closed", "state_reason": reason}
        )

    def sub_issues(self, repo: str, number: int) -> list[Details]:
        return [
            self.host.details(self.host.entry_repo(data), data, None)
            for data in self.pages(self.host.sub_issues_url(repo, number))
        ]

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
            raise HostError(f"{self.host.user_url()}: the token does not name a user", 200)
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
            raise HostError(f"{url}: malformed answer", 200)
        created = data.get("created_at")
        made = not (asked and isinstance(created, str) and created < asked)
        if self.host.parent(data):
            self.repos[data["full_name"].lower()] = data
        return data["full_name"], made

    def turn_on_issues(self, repo: str) -> bool:
        field, value = next(
            (field, value) for field, value, name, _ in self.host.FORK_SETTINGS if name == "issues"
        )
        url = self.host.repo_url(repo)
        data = self.get(url)[0]
        if isinstance(data, dict) and data.get(field) == value:
            return False
        self.get(url, "PATCH", {field: value})
        return True

    def repo(self, repo: str) -> dict[str, Any]:
        if repo.lower() not in self.repos:
            url = self.host.repo_url(repo)
            data = self.get(url)[0]
            if not isinstance(data, dict):
                raise HostError(f"{url}: malformed answer", 200)
            self.repos[repo.lower()] = data
        return self.repos[repo.lower()]

    def holds(self, repo: str, path: str, ref: str) -> bool:
        try:
            self.get(self.host.contents_url(repo, path, ref))
        except HostError as error:
            if error.status == 404:
                return False
            raise
        return True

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
            raise HostError(f"{url}: malformed answer", 200)
        return (
            self.host.writes(data)
            or name == self.own_login()
            or name == (self.principal or "").lower()
        )

    def unpushed(self, repo: str, error: HostError) -> bool:
        """False for a 403 naming a rate limit, with or without rate-limit headers."""
        if error.status != 403 or not self.host.refused(error):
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
                raise HostError(f"{url}: malformed answer", 200)
            found = login(data.get("owner"))
            self.apps[slug.lower()] = None if found == "ghost" else found
        return self.apps[slug.lower()]

    @functools.cached_property
    def token_user(self) -> dict[str, Any]:
        url = self.host.user_url()
        try:
            data = self.get(url)[0]
        except HostError as error:
            if error.status not in (403, 404) or error.limited:
                raise
            return {}
        if not isinstance(data, dict) or not isinstance(data.get("login") or "", str):
            raise HostError(f"{url}: malformed answer", 200)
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
