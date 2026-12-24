"""The code host, reached through its REST API and its CLI."""

from __future__ import annotations

import datetime
import functools
import json
import os
import re
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from functools import partial

from epicycle import environment
from epicycle.body import normalised

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from collections.abc import Mapping
    from collections.abc import Sequence
    from email.message import Message
    from pathlib import Path
    from typing import Any

    from epicycle import agent

WRITES = 3
TIMEOUT = 30
LOOKUPS = 8
# The title prefix of a PR epc reads as a draft: a ready PR on a host refusing drafts.
DRAFT_PREFIX = "Draft: "
# Seconds a head with no checks and a workflow file stays pending, from the later of its commit
# and the PR's creation or last reopening.
QUIET = 600
PENDING = ("queued", "in_progress", "waiting", "requested", "pending")
FAILED = ("failure", "cancelled", "timed_out", "startup_failure", "action_required", "error")
STAMP = "%Y-%m-%dT%H:%M:%SZ"
# The host's least wait after a rate limit that names no time, in seconds.
UNNAMED = 60
# (A list of merged PRs' first URL, the branch's commit) -> (its entries read, the next page's
# URL or None): each page is read once a command until a fetch moves the branch,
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
    milestone: str  # empty without one
    base: str  # a PR's base branch; empty for an issue
    head: str  # a PR's head branch; empty for an issue
    fork: bool  # a PR whose head lives in another repo
    sha: str = ""  # a PR's head commit; empty for an issue, or a PR read from the issues list
    base_sha: str = ""  # the base commit the host records for a PR; empty where sha is
    merge_commit_sha: str = ""  # a merged PR's merge or squash commit; else empty
    created: str = ""  # ISO 8601 UTC
    id: int = 0  # an issue's id on the host, which its sub-issue calls take; 0 for a PR read from its pulls entry
    status: str = ""  # an issue's status, of STATUSES or past them; empty where the host gives none
    node: str = ""  # a PR's GraphQL node id; empty for an issue, or a PR read from the issues list
    association: str = (
        ""  # the author's relation to the repo, the host's author_association: OWNER, NONE, …
    )
    # Whether a PR conflicts with its base, from its own read:
    # None where the host has yet to judge it and in a list's entry.
    conflicts: bool | None = field(default=None, compare=False)

    @property
    def reference(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def key(self) -> tuple[str, int]:
        return self.repo.lower(), self.number


@dataclass(frozen=True)
class Milestone:
    number: int
    title: str
    description: str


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
class Check:
    name: str
    result: str  # one of PENDING while it runs, then its conclusion
    time: str  # when it finished; empty while pending


@dataclass(frozen=True)
class Checks:
    head: str
    runs: tuple[Check, ...]
    verdict: str  # pending, failed, passed or conflicting
    workflows: tuple[str, ...]  # the workflow files of a head with no checks
    # When the last check finished, a head with none passed, or its conflict began; else empty.
    finished: str

    def described(self, shown: bool = True) -> str:
        if self.runs:
            return listed(self.runs)
        if not self.workflows:
            return "none; the head holds no workflow file"
        files = f"; workflows {', '.join(self.workflows)}" if shown else ""
        return (
            "none yet" if self.verdict == "pending" else f"none in {QUIET // 60} minutes"
        ) + files


@dataclass(frozen=True)
class Team:
    number: int
    slug: str
    name: str


@dataclass(frozen=True)
class TeamFault:
    """A fault of a required team's members, the same for each repo asking its approval."""

    org: str
    slug: str
    team: str  # its name
    asked: str  # "<repo>'s <branch>" whose rule asks its approval
    agents: tuple[str, ...]  # the agent accounts it holds; empty: it holds no person


@dataclass(frozen=True)
class Settings:
    differs: tuple[str, ...]  # each setting that differs, as its line with its fix
    unread: tuple[tuple[str, str], ...]  # (name, why) of each setting the token cannot read
    changes: tuple[Change, ...] = ()  # each Change bringing a differing setting to the kit's
    faults: tuple[TeamFault, ...] = ()  # printed by GitHub.team_lines, once for all repos
    steps: tuple[str, ...] = ()  # what epc doctor --fix leaves the user for an unread setting
    unruled: str = ""  # the default branch, where it needs a team's approval and asks none


@dataclass(frozen=True)
class Change:
    line: str  # the change as epc doctor --fix prints it
    # The repo fields it sets by a PATCH of the repo; empty for the others.
    fields: dict[str, bool | str]
    ruleset: dict[
        str, Any
    ]  # the ruleset it creates, or merges into the existing one; empty for the others
    existing: int | None = None  # the id of the repo's ruleset of the kit's name, which it updates
    request: tuple[str, str, dict[str, Any] | None] | None = (
        None  # the (method, URL, body) of the one request making it; None for the others
    )
    # What epc doctor --fix asks of it at a terminal: the setting, its value now and after,
    # and whom the change reaches.
    setting: str = ""
    now: str = ""
    new: str = ""
    reach: str = ""
    # What the user does where the host refuses the request; empty for a change whose
    # refusal fails epc doctor --fix.
    step: str = ""
    lowers: str = ""  # the permission URL of an account's role it lowers, read again after it
    account: str = ""  # the login whose role or place it lowers or removes
    # Reads anew whether what the question named still holds; None where no account or team's
    # state decides the change.
    unchanged: Callable[[Session], bool] | None = None
    # Reads anew and gives the request, where request is None until then.
    build: Callable[[Session], tuple[str, str, dict[str, Any]]] | None = None
    team: int = 0  # the number of the team whose approval the written ruleset has to ask
    needs: Change | None = None  # the change it is left unmade without


@dataclass(frozen=True)
class Unread:
    reason: str


@dataclass(frozen=True)
class Absent(Unread):
    """A 404; detail: the answer's body."""

    detail: str = ""


class Unfit(Exception):
    """Why a change is not made, its state read."""


def listed(runs: Iterable[Check]) -> str:
    return ", ".join(f"{run.name} {run.result}" for run in runs)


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


class HostError(Exception):
    """status: the HTTP status, None without one.
    detail: the answer's body.
    headers: the answer's headers.
    limited: a 429, or a 403 whose headers or body name a rate limit.
    wait, until: as waited gives them; where the answer names no time,
    UNNAMED for a limit and 0 else, and empty.
    note: what the message appends: the limit, else refused, the fix of a refused token."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        detail: str = "",
        headers: Mapping[str, str] | Message[str, str] | None = None,
        refused: str = "",
    ) -> None:
        super().__init__(message)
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

    def __str__(self) -> str:
        message = super().__str__()
        return message if self.note in message else f"{message}: {self.note}"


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

    def issue_data(
        self, title: str, body: str, kind: str | None, milestone: int | None = None
    ) -> dict[str, Any]:
        return {
            "title": title,
            "body": body,
            **({"type": kind} if kind else {}),
            **({"milestone": milestone} if milestone is not None else {}),
        }

    def type_names(self, data: list[Any]) -> list[str]:
        return [
            entry.get("name")
            for entry in data
            if isinstance(entry, dict) and entry.get("name") and entry.get("is_enabled") is True
        ]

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
            "is a fork with issues off; turn on Issues in Settings > General > Features",
        ),
    )
    SQUASH_DEFAULT = (
        "set the default squash merge message to Pull request title and description in "
        + PULL_REQUESTS
    )
    # The kit's settings in the repo answer: (field, value, name, the line where it differs).
    REPO_SETTINGS = (
        (
            "allow_merge_commit",
            False,
            "merge commits",
            f"allows merge commits; turn them off in {PULL_REQUESTS}",
        ),
        (
            "allow_squash_merge",
            True,
            "squash merging",
            f"refuses squash merging; allow it in {PULL_REQUESTS}",
        ),
        (
            "squash_merge_commit_title",
            "PR_TITLE",
            "squash commit title",
            f"takes a squash commit's title from elsewhere than the PR's title; {SQUASH_DEFAULT}",
        ),
        (
            "squash_merge_commit_message",
            "PR_BODY",
            "squash commit message",
            f"takes a squash commit's message from elsewhere than the PR's description; {SQUASH_DEFAULT}",
        ),
        (
            "allow_rebase_merge",
            False,
            "rebase merging",
            f"allows rebase merging; turn it off in {PULL_REQUESTS}",
        ),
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
    ADMIN_READ = "a token with admin access reads these settings"
    OWNER_READ = "a token of an organization's owner reads these settings"
    # The media type under which a team's repo answers the team's role.
    REPOSITORY_TYPE = "application/vnd.github.v3.repository+json"
    TEAM_APPROVAL = "team approval"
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
        "holds no rule requiring an approval of a PR's last push that only the repository admin role "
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
    ) -> Change:
        existing = named.get(wanted["name"])
        written = self.merged_ruleset(existing, wanted) if existing else wanted
        but = (
            ""  # the answer leaves the bypass list out, and the write keeps it
            if "bypass_actors" not in written
            else ", admins included"
            if not written["bypass_actors"]
            else ", but its admins"
            if self.admins_alone(written)
            else ", but those on its bypass list"
        )
        setting = f"{repo}'s {branch} ruleset {wanted['name']}"
        reach = f"everyone who pushes to {repo}'s {branch}{but}"
        if existing is None:
            return Change(
                f"{repo}'s {branch}: create a ruleset requiring {gives}",
                {},
                wanted,
                now="none",
                new=f"requiring {gives}",
                setting=setting,
                reach=reach,
            )
        fixes = "".join(f"; {fix}" for fix in self.ruleset_fixes(existing))
        return Change(
            f"{repo}'s {branch}: update ruleset {existing['id']}, {wanted['name']}, to require {gives}"
            f"{fixes}",
            {},
            wanted,
            existing["id"],
            now=self.ruleset_holds(existing),
            new=f"requiring {gives}{fixes}",
            setting=setting,
            reach=reach,
        )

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
        the agent limits' keeps an empty one or one holding only the repository admin role,
        else takes wanted's."""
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
        kept = (
            self.unbypassed(existing)
            or self.admins_alone(existing)
            # A write adding a team's entry drops no admin's bypass.
            or any("required_reviewers" in rule.get("parameters", {}) for rule in wanted["rules"])
            and self.only_admins(existing)
        )
        if wanted["name"] == self.BRANCH_RULESET or (
            wanted["name"] == self.AGENT_RULESET and not kept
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

    def asks_team(self, ruleset: object, team: int) -> bool:
        """Whether a ruleset answer asks team's approval of every file."""
        rules = ruleset.get("rules") if isinstance(ruleset, dict) else None
        if self.rule_types(rules) is None:
            return False
        assert isinstance(rules, list)
        entries = self.team_entries([dict(rule, ruleset_id=0) for rule in rules])
        return (0, team) in entries

    def repo_fields(
        self,
        repo: str,
        data: dict[str, Any],
        expected: tuple[tuple[str, bool | str, str, str], ...],
    ) -> tuple[list[str], list[tuple[str, str]], list[Change]]:
        """(differs, unread, changes) of the repo answer data against expected,
        in REPO_SETTINGS' shape."""
        differs, unread, changes = [], [], []
        for setting, value, name, line in expected:
            if not isinstance(data.get(setting), type(value)):
                unread.append((name, self.ADMIN_READ))
            elif data[setting] != value:
                differs.append(f"{repo} {line}")
                fields = {setting: value}
                if setting == "squash_merge_commit_message":
                    # The host takes a squash commit's message only along with its title.
                    fields["squash_merge_commit_title"] = "PR_TITLE"
                now, new = data[setting], value
                if isinstance(value, bool):
                    now, new = ("on" if held else "off" for held in (now, new))
                    change = f"turn {name} {new}"
                else:
                    change = f"set the {name} to {value}"
                changes.append(
                    Change(
                        f"{repo}: {change}",
                        fields,
                        {},
                        setting=f"{repo} {name}",
                        now=str(now),
                        new=str(new),
                        reach=f"everyone working in {repo}",
                    )
                )
        return differs, unread, changes

    def merged_pulls_url(self, repo: str, branch: str) -> str:
        return (
            f"{self.api(repo)}/pulls?state=closed&base={urllib.parse.quote(branch, safe='')}"
            "&sort=updated&direction=desc&per_page=100"
        )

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

    def admins_alone(self, data: object) -> bool | None:
        """None where the answer leaves the list out."""
        actors = data.get("bypass_actors") if isinstance(data, dict) else None
        if not isinstance(actors, list):
            return None
        return (
            len(actors) == 1
            and isinstance(actors[0], dict)
            and actors[0].get("actor_type") == "RepositoryRole"
            and actors[0].get("actor_id") == self.ADMIN_ROLE["actor_id"]
        )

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
        branch = data.get("default_branch")
        if not isinstance(branch, str) or not branch:
            unread += [
                (name, "the repo names no default branch")
                for name in [rule[3] for rule in self.BRANCH_RULES]
                + [self.ADMINS, "required checks", self.AGENT_RULESET]
            ]
            return Settings(tuple(differs), tuple(unread), tuple(changes))
        ruled = len(differs)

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
            changes.append(
                self.ruleset_change(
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
            )
        if admins_unread and not bypassed:
            unread.append((self.ADMINS, admins_unread[0]))
        if isinstance(reported, Unread):
            unread.append(("required checks", reported.reason))
        elif isinstance(required, Unread):
            unread.append(("required checks", required.reason))
        elif reported - required:
            differs.append(
                f"{repo}'s {branch} requires no check {', '.join(sorted(reported - required))} of those "
                f"a merged PR's head reports; require them in a ruleset, {self.RULESETS}"
            )
            changes.append(
                self.ruleset_change(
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
            )
        if isinstance(limited, Unread):
            unread.append((self.AGENT_RULESET, limited.reason))
        elif not limited:
            unbypassed = self.unbypassed(named.get(self.AGENT_RULESET))
            differs.append(
                f"{repo}'s {branch} "
                + self.AGENT_LIMITS.format(
                    bypass="whose bypass list is empty"
                    if unbypassed
                    else "only the repository admin role bypasses"
                )
            )
            changes.append(
                self.ruleset_change(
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
            )
        return Settings(tuple(differs), tuple(unread), tuple(changes))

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
            "its bypass list empty"
            if self.unbypassed(existing)
            else "the repository admin role its one bypass actor"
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
                    {},
                    {},
                    request=(
                        "PUT",
                        self.workflow_url(repo),
                        {
                            "default_workflow_permissions": default,
                            "can_approve_pull_request_reviews": False,
                        },
                    ),
                    setting=f"{repo} {self.ACTIONS_APPROVALS}",
                    now="on",
                    new="off",
                    reach=f"every workflow of {repo}",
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

    def role(self, data: object) -> str | None:
        """The role of a collaborator's permission answer; a custom role counts as its base."""
        if not isinstance(data, dict):
            return None
        role = data.get("role_name")
        if role not in (*self.WRITE_ROLES, "triage", "read", "none"):
            role = data.get("permission")
            # permission answers write for a custom role based on Maintain.
            user = data.get("user")
            held = user.get("permissions") if isinstance(user, dict) else None
            if role == "write" and isinstance(held, dict) and held.get("maintain") is True:
                role = "maintain"
        return role if isinstance(role, str) else None

    def team_lines(self, faults: Iterable[TeamFault]) -> list[str]:
        """One line for each team and fault, naming each repo whose rule asks for the team."""
        found = {}
        for fault in faults:
            key = (fault.org.lower(), fault.slug, bool(fault.agents))
            entry = found.setdefault(key, (fault, {}, {}))
            entry[1][fault.asked] = None
            entry[2].update((name.lower(), name) for name in fault.agents)
        lines = []
        for fault, asked, agents in found.values():
            page = self.team_page(fault.org, fault.slug)
            held = (
                f"holds the agent account {', '.join(agents.values())}; remove it at {page}"
                if agents
                else f"holds no person; add one at {page}"
            )
            verb = "asks" if len(asked) == 1 else "ask"
            lines.append(
                f"{' and '.join(asked)} {verb} the approval of the team {fault.team}, which {held}"
            )
        return lines

    def unread_step(self, what: str) -> str:
        """The step for the user where a setting is unread."""
        return f"{what}; it is unread"

    def role_step(self, repo: str, account: str) -> str:
        return (
            f"give the agent account {account} the role Write on {repo} at {self.access_page(repo)}"
        )

    def team_role_step(self, repo: str, team: str) -> str:
        return f"give the team {team} the role Write on {repo} at {self.access_page(repo)}"

    def approval_step(self, repo: str, branch: str) -> str:
        return (
            f"require one approval of a team for every file on {repo}'s {branch} by a ruleset "
            f"that only admins bypass, at https://github.com/{repo}/settings/rules"
        )

    def team_slug(self, name: str) -> str:
        """The slug GitHub gives a team of the name."""
        return re.sub(r"[^a-z0-9_]+", "-", name.lower()).strip("-")

    def team_step(self, repo: str, branch: str, org: str, team: str = "") -> str:
        """The whole of a required team's setup, as one step."""
        named = f"the team {team}, of persons only," if team else "a team of persons only"
        return (
            f"give {named} the role Write on {repo} at {self.access_page(repo)} and require one "
            f"approval of it for every file on {repo}'s {branch} by a ruleset that only admins "
            f"bypass, at https://github.com/{repo}/settings/rules; {org}'s teams are at "
            f"https://github.com/orgs/{org}/teams"
        )

    def approval_change(
        self, repo: str, branch: str, org: str, team: Team, accounts: Sequence[str]
    ) -> Change:
        """Asks team's approval of every file by the agent limits' ruleset."""
        return Change(
            f"{repo}'s {branch}: require one approval of the team {team.name} for every file, "
            f"by the ruleset {self.AGENT_RULESET}",
            {},
            {},
            setting=f"{repo}'s {branch} required team",
            now="none",
            new=team.name,
            reach=f"every PR into {repo}'s {branch}, but its admins",
            step=self.team_step(repo, branch, org, team.name),
            unchanged=partial(
                Session.team_sound, repo=repo, org=org, slug=team.slug, accounts=tuple(accounts)
            ),
            build=partial(Session.approval_request, repo=repo, team=team.number),
            team=team.number,
        )

    def team_changes(self, faults: Iterable[TeamFault]) -> list[Change]:
        """Each agent account's removal from each team of faults holding it."""
        found = {}
        for fault in faults:
            for account in fault.agents:
                url = self.team_membership_url(fault.org, fault.slug, account)
                found[url.lower()] = Change(
                    f"{fault.org}: remove the agent account {account} from the team {fault.team}",
                    {},
                    {},
                    request=("DELETE", url, None),
                    setting=f"{fault.org} team {fault.team}, {account}",
                    now="member",
                    new="no member",
                    reach=f"{account}, in each repo of the team {fault.team}",
                    step=f"remove the agent account {account} from the team {fault.team} at "
                    f"{self.team_page(fault.org, fault.slug)}",
                    account=account,
                    unchanged=partial(
                        Session.in_team, org=fault.org, slug=fault.slug, account=account
                    ),
                )
        return list(found.values())

    def role_change(self, repo: str, account: str, role: str) -> Change:
        """Lowers the role of account on repo to Write."""
        return Change(
            f"{repo}: lower the agent account {account}'s role from {role} to Write",
            {},
            {},
            request=("PUT", self.collaborator_url(repo, account), {"permission": "push"}),
            setting=f"{repo} role of {account}",
            now=role,
            new="write",
            reach=f"{account}, in {repo}",
            step=self.role_step(repo, account),
            lowers=self.permission_url(repo, account),
            account=account,
            unchanged=partial(Session.has_role, repo=repo, account=account, role=role),
        )

    def team_role_change(
        self, repo: str, org: str, slug: str, team: str, role: str, agents: frozenset[str]
    ) -> Change:
        """Gives the team, holding none of agents, the role Write on repo, up from role."""
        return Change(
            f"{repo}: give the team {team} the role Write",
            {},
            {},
            request=("PUT", self.team_repo_url(org, slug, repo), {"permission": "push"}),
            setting=f"{repo} role of the team {team}",
            now=role,
            new="write",
            reach=f"the members of the team {team}, in {repo}",
            step=self.team_role_step(repo, team),
            unchanged=partial(
                Session.team_below, repo=repo, org=org, slug=slug, role=role, agents=agents
            ),
        )

    def organization_change(
        self,
        org: str,
        line: str,
        fields: dict[str, Any],
        setting: str,
        now: str,
        new: str,
        reach: str,
        step: str,
    ) -> Change:
        return Change(
            f"{org}: {line}",
            {},
            {},
            request=("PATCH", self.organization_url(org), fields),
            setting=f"{org} {setting}",
            now=now,
            new=new,
            reach=reach,
            step=f"{step} at {self.settings_page(org, True, 'member_privileges')}",
        )

    def owner_change(self, org: str, account: str) -> Change:
        """Makes account, an owner of org, a member."""
        return Change(
            f"{org}: make the agent account {account} a member, no owner",
            {},
            {},
            request=("PUT", self.membership_url(org, account), {"role": "member"}),
            setting=f"{org} role of {account}",
            now="owner",
            new="member",
            reach=f"{account}, in the whole organization",
            step=f"make the agent account {account} a member of {org} at {self.people_page(org)}",
            account=account,
            unchanged=partial(Session.owns, org=org, account=account),
        )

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

    def milestones_url(self, repo: str, state: str) -> str:
        return f"{self.api(repo)}/milestones?state={state}&per_page=100"

    def open_issues_url(self, repo: str) -> str:
        return f"{self.api(repo)}/issues?state=open&per_page=100"

    def milestone_issues_url(self, repo: str, number: int) -> str:
        return f"{self.api(repo)}/issues?milestone={number}&state=open&per_page=100"

    def head_pulls_url(self, repo: str, branch: str, state: str = "all") -> str:
        head = urllib.parse.quote(f"{repo.split('/')[0]}:{branch}", safe="")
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
            item.get("body") or "",
            [
                Edit(
                    edit.get("editedAt") or "",
                    self.editor(edit.get("editor")),
                    edit.get("diff") or "",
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
        if any(error.get("type") == "RATE_LIMITED" for error in errors):
            return HostError(url, 429, detail, headers)
        message = errors[0].get("message", "GraphQL error")
        return HostError(f"{url}: {message}", 200, detail)

    def token_fix(self) -> str:
        if environment.agent_session():
            return "run `gh auth login`"
        return "set GH_TOKEN or run `gh auth login`"

    def no_token(self) -> str:
        return f"no {self.name} token; {self.token_fix()}"

    def token(self) -> str | None:
        """The user's token, or None.
        An agent session reads `gh auth token` with GH_TOKEN,
        GITHUB_TOKEN and GH_ENTERPRISE_TOKEN unset."""
        session = environment.agent_session()
        if environment.GH_TOKEN.read() and not session:
            return environment.GH_TOKEN.read()
        env = cli_env()
        if session:
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
                env.pop(name, None)
        try:
            run = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                timeout=TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        token = run.stdout.strip() if run.returncode == 0 else ""
        return token or None

    def headers(self, token: str | None) -> dict[str, str]:
        return {
            **({"Authorization": f"Bearer {token}"} if token else {}),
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
        milestone = issue.get("milestone") or {}
        return Details(
            repo=repo,
            number=issue["number"],
            kind="issue" if "pull_request" not in issue else "pr",
            state=self.state(issue),
            author=login(issue.get("user")),
            title=issue.get("title") or "",
            body=issue.get("body") or "",
            assignees=tuple(login(user) for user in issue.get("assignees") or ()),
            milestone=milestone.get("title") or "",
            base=((pull or {}).get("base") or {}).get("ref", ""),
            head=head.get("ref", ""),
            fork=fork,
            merge_commit_sha=merge_commit(pull),
            sha=head.get("sha", ""),
            base_sha=((pull or {}).get("base") or {}).get("sha", ""),
            created=issue.get("created_at", ""),
            id=issue.get("id") or 0,
            status=self.status_name(issue) if "pull_request" not in issue else "",
            node=(pull or {}).get("node_id") or "",
            association=association(issue),
            conflicts=conflict_of(pull),
        )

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
            body=pull.get("body") or "",
            assignees=tuple(login(user) for user in pull.get("assignees") or ()),
            milestone=(pull.get("milestone") or {}).get("title") or "",
            base=(pull.get("base") or {}).get("ref", ""),
            head=head.get("ref", ""),
            merge_commit_sha=merge_commit(pull),
            fork=(head.get("repo") or {}).get("full_name", "").lower() != repo.lower(),
            sha=head.get("sha", ""),
            base_sha=(pull.get("base") or {}).get("sha", ""),
            created=pull.get("created_at", ""),
            node=pull.get("node_id") or "",
            association=association(pull),
            conflicts=conflict_of(pull),
        )

    def entry_repo(self, data: dict[str, Any]) -> str:
        return "/".join(data["repository_url"].rstrip("/").split("/")[-2:])

    def milestone(self, data: dict[str, Any]) -> Milestone:
        return Milestone(data["number"], data.get("title") or "", data.get("description") or "")

    def public(self, data: dict[str, Any]) -> bool:
        return (
            data.get("visibility") or ("private" if data.get("private") else "public")
        ) == "public"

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
                data.get("body") or "",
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
            data.get("body") or "",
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
        if data.get("status") != "completed":
            return Check(data.get("name", ""), data.get("status") or "queued", "")
        return Check(
            data.get("name", ""),
            data.get("conclusion") or "neutral",
            data.get("completed_at") or "",
        )

    def status(self, data: dict[str, Any]) -> Check:
        state = data.get("state", "pending")
        return Check(
            data.get("context", ""), state, "" if state == "pending" else data.get("updated_at", "")
        )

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
    raise ValueError(f"{text!r} names no issue or PR: give <n>, <owner>/<repo>#<n> or its URL")


class Session:
    """Calls of one host's API, each with token, else with the token tokens gives its repo.
    of_app: token is the agents' app's JWT or installation token.
    now: the host's time at its last answer, started at its first;
    None for an answer without a Date."""

    def __init__(
        self,
        host: GitHub,
        token: str | None = None,
        tokens: agent.Tokens | None = None,
        of_app: bool = False,
    ) -> None:
        self.of_app = of_app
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
        token: str | None = None,
        accept: str | None = None,
    ) -> tuple[Any, str | None]:
        """(the decoded answer, None for a 204; the next page's URL, or None).
        repo: the repo of a request whose URL names none.
        A 401 of the app's token renews it, and the request runs once more."""
        answer, headers = self.request(url, method, data, repo, token, accept)
        link = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link") or "")
        return answer, link.group(1) if link else None

    def request(
        self,
        url: str,
        method: str,
        data: dict[str, Any] | None,
        repo: str | None,
        token: str | None = None,
        accept: str | None = None,
    ) -> tuple[Any, Mapping[str, str] | Message[str, str]]:  # ty: ignore[invalid-implicit-return]
        """(the decoded answer, its headers)."""
        # Loaded at the first request: importers of this module stay off the network modules.
        import http.client
        import urllib.error
        import urllib.request

        repo = repo or self.host.request_repo(url)
        for renewed in (False, True):
            held = token or (
                self.token
                if self.tokens is None
                else self.tokens.token(repo, self.host.request_writes(url, method, data))
            )
            headers = dict(
                self.host.headers(held),
                **({"Content-Type": "application/json"} if data is not None else {}),
                **({"Accept": accept} if accept else {}),
            )
            request = urllib.request.Request(
                url,
                headers=headers,
                method=method,
                data=None if data is None else json.dumps(data).encode(),
            )
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                    self.clock(response.headers)
                    answer = None if response.status == 204 else json.load(response)
                return answer, response.headers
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
                    and self.tokens.renew(repo)
                ):
                    continue
                refused = ""
                if error.code == 401:
                    refused = f"{self.host.name} refused the token; {self.host.token_fix()}"
                    if self.of_app or self.tokens is not None and held != self.tokens.user:
                        refused = (
                            f"{self.host.name} refused the app's token; check the app's ID and key"
                        )
                refusal = HostError(
                    f"{error.code} {error.reason} from {url}",
                    error.code,
                    detail,
                    error.headers,
                    refused,
                )
                if self.tokens is not None:
                    self.tokens.refuse(held, refusal)
                raise refusal from error
            except (OSError, ValueError, http.client.HTTPException) as error:
                raise HostError(f"{url}: {' '.join(str(error).split())}") from error

    def graphql(self, repo: str, request: tuple[str, dict[str, Any]]) -> dict[str, Any]:
        """Raises graphql_error's HostError for an answer holding errors."""
        url, query = request
        data, headers = self.request(url, "POST", query, repo)
        if data.get("errors"):
            raise self.host.graphql_error(url, data["errors"], headers)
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
        Each page takes the token of repo, by default the first URL's:
        the host's next pages name the repo by its id."""
        repo = repo or self.host.request_repo(url)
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

    def pull(self, repo: str, number: int) -> Details:
        return self.host.pull_details(repo, self.get(self.host.pull_url(repo, number))[0])

    def stamped(self, repo: str, since: str) -> tuple[list[tuple[Details, str]], str | None]:
        """([(Details, its stamp)] of the stamped items from the issues list;
        the host's time at its first page)."""
        data, url = self.get(self.host.issues_url(repo, since))
        at = self.now
        return [
            (self.host.details(repo, entry, None), entry.get("updated_at") or "")
            for entry in data + (self.pages(url, repo=repo) if url else [])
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

    def body_edits(
        self, repo: str, number: int, until: str | None = None
    ) -> tuple[str, list[Edit]]:
        """(the item's body, its edits as Edit, oldest first,
        the earliest the original body where it was edited).
        Pages the edits, newest first, until one precedes until where given, else to the first."""
        edits, after = [], None
        while True:
            body, page, after = self.host.history_page(
                self.graphql(repo, self.host.body_history(repo, number, after))
            )
            edits += page
            if after is None or until is not None and any(edit.time < until for edit in page):
                break
        return body, sorted(edits, key=lambda edit: edit.time)

    def checks(self, repo: str, pull: Details) -> Checks:
        """The Checks of the PR's head: pending while a check runs, failed where one failed;
        with none, passed where the head holds no workflow file;
        else conflicting where the PR conflicts with its base, read anew,
        pending while the host has yet to judge it and for QUIET seconds, then passed."""
        runs = self.commit_checks(repo, pull.sha)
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

    def settings(self, repo: str, unmanaged: bool = False) -> Settings:
        """Reads only.
        A fork and an unmanaged repo take only FORK_SETTINGS.
        Raises HostError where the repo itself fails to read."""
        url = self.host.repo_url(repo)
        data = self.get(url)[0]
        if not isinstance(data, dict):
            raise HostError(f"{url}: malformed answer", 200)
        self.repos[repo.lower()] = data
        if unmanaged and data.get("fork") is not True:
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
        )
        if not isinstance(branch, str) or not branch:
            return replace(
                found,
                unread=found.unread + ((self.host.SECRETS, "the repo names no default branch"),),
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
        """The answer of url, an Absent for a 404 or an Unread for another failure;
        each url is read once."""
        if url not in self.lookups:
            try:
                self.lookups[url] = self.get(url, accept=accept)[0]
            except HostError as error:
                self.lookups[url] = (
                    Absent(str(error), error.detail) if error.status == 404 else Unread(str(error))
                )
        return self.lookups[url]

    def listed(self, url: str) -> list[dict[str, Any]] | Unread:
        """The entries of the paged list at url, or an Unread; each url is read once."""
        if url not in self.lookups:
            found, failed = self.read(lambda: self.pages(url), url)
            if not failed and not all(isinstance(entry, dict) for entry in found):
                found = Unread(f"{url}: malformed answer")
            self.lookups[url] = found
        return self.lookups[url]

    def membership(self, org: str, account: str) -> str | None | Unread:
        """ "owner" or "member", None for no member of org."""
        url = self.host.membership_url(org, account)
        found = self.lookup(url)
        if isinstance(found, Absent):
            return None
        if isinstance(found, Unread):
            return found
        role = found.get("role") if isinstance(found, dict) else None
        if not isinstance(role, str):
            return Unread(f"{url}: malformed answer")
        return "owner" if role == "admin" else "member"

    def access(
        self,
        repo: str,
        data: dict[str, Any],
        accounts: Sequence[str],
        app: str | None,
        known: Sequence[str] = (),
    ) -> Settings:
        """Reads only: the agent accounts' roles on repo, a repo answer data, and for an
        organization's repo the team approval its default branch asks.
        accounts: the machine accounts of epicycle.json.
        app: the agents' app's bot login where the app is installed on repo.
        known: the accounts of the organization's other repos, which no required team holds."""
        agents = [*([app] if app else ()), *accounts]
        if not agents:
            return Settings((), ())
        owner = self.host.owner_of(data)
        if owner is None:
            return Settings((), (("agent accounts", "the repo answer names no owner type"),))
        org, organization = owner
        differs, unread, changes, steps = [], [], [], []
        page = self.host.access_page(repo)
        if not organization and len(agents) > 1:
            differs.append(
                f"{repo} is a person's repo with {len(agents)} agent accounts, {', '.join(agents)}; "
                "it takes one: move it to an organization, or take a listed account's access away in "
                f"Settings > Collaborators, {page}, and remove it from accounts"
            )
        writes, faults, unruled = app is not None, (), ""
        for account in accounts:
            if organization and self.membership(org, account) == "owner":
                writes = True
                continue
            url = self.host.permission_url(repo, account)
            found = self.lookup(url)
            if isinstance(found, Absent) and "is not a user" in found.detail:
                differs.append(
                    f"{repo}'s accounts holds {account}, which is no GitHub user; "
                    "correct it in epicycle.json"
                )
                continue
            role = None if isinstance(found, Unread) else self.host.role(found)
            if role is None:
                reason = found.reason if isinstance(found, Unread) else f"{url}: malformed answer"
                unread.append((f"{account}'s role", reason))
                steps.append(self.host.unread_step(self.host.role_step(repo, account)))
                writes = True
                continue
            writes = writes or role in self.host.WRITE_ROLES
            if role != "write":
                differs.append(
                    f"{repo} gives the agent account {account} the role {role}; give it Write in {page}"
                )
                if organization and role in ("admin", "maintain"):
                    changes.append(self.host.role_change(repo, account, role))
        if organization and writes:
            found = self.team_approval(repo, data.get("default_branch"), org, [*accounts, *known])
            steps += found.steps
            differs += found.differs
            unread += found.unread
            faults, unruled = found.faults, found.unruled
            changes[:0] = found.changes  # the team's role before the accounts'
        return Settings(
            tuple(differs), tuple(unread), tuple(changes), faults, tuple(steps), unruled
        )

    def team_approval(
        self, repo: str, branch: object, org: str, accounts: Sequence[str]
    ) -> Settings:
        """One sound team passes; else each team asked gives its lines."""
        name = self.host.TEAM_APPROVAL
        if not isinstance(branch, str) or not branch:
            step = self.host.unread_step(self.host.approval_step(repo, "default branch"))
            return Settings((), ((name, "the repo names no default branch"),), steps=(step,))
        url = self.host.rules_url(repo, branch)
        rules, failed = self.read(lambda: self.pages(url), url)
        if not failed and self.host.rule_types(rules) is None:
            failed = Unread(f"{url}: malformed answer")
        unruled = self.host.unread_step(self.host.approval_step(repo, branch))
        if failed:
            return Settings((), ((name, failed.reason),), steps=(unruled,))
        differs, unread, faults, changes, steps, judged = [], [], [], [], [], set()
        for number, team in self.host.team_entries(rules):
            if team in judged:
                continue
            url = self.host.ruleset_url(repo, number)
            answer, failed = self.read(partial(self.get, url), url, admin=True)
            ruleset = None if failed else answer[0]
            only = self.host.only_admins(ruleset)
            if only is None:
                unread.append((name, failed.reason if failed else self.host.ADMIN_READ))
                steps.append(unruled)
                continue
            if not only:
                continue
            assert isinstance(ruleset, dict)
            judged.add(team)
            page = self.host.ruleset_page(repo, ruleset, number)
            found = self.team_problems(repo, branch, org, team, accounts, page)
            if not found.differs and not found.faults and not found.unread:
                return Settings((), ())
            differs += found.differs
            faults += found.faults
            changes += found.changes
            unread += found.unread
            steps += found.steps
        unruled = "" if judged or unread else branch
        if unruled:
            differs.append(
                f"{repo}'s {branch} asks no team's approval of every file; require one approval of a "
                "team for the pattern * by a ruleset that only admins bypass, "
                f"https://github.com/{repo}/settings/rules"
            )
        return Settings(
            tuple(differs),
            tuple(dict.fromkeys(unread)),
            tuple(changes),
            tuple(faults),
            tuple(steps),
            unruled,
        )

    def team_problems(
        self,
        repo: str,
        branch: str,
        org: str,
        number: int,
        accounts: Sequence[str],
        ruleset_page: str,
    ) -> Settings:
        """Of the team numbered number: its lines, its members' faults and the change of its role.
        The role stays where the team may hold an agent account, which it would raise."""
        name = self.host.TEAM_APPROVAL
        url = self.host.teams_url(org)
        teams = self.listed(url)
        if isinstance(teams, Unread):
            step = self.host.unread_step(
                f"give {org}'s team number {number}, holding a person and no agent account, the "
                f"role Write on {repo} at https://github.com/orgs/{org}/teams"
            )
            return Settings((), ((name, teams.reason),), steps=(step,))
        team = next((entry for entry in teams if entry.get("id") == number), None)
        asked = f"{repo}'s {branch} asks the approval of"
        if team is None:
            line = (
                f"{asked} team {number}, which is not among {org}'s teams you see, as a deleted or "
                f"hidden one; name a team of persons in {ruleset_page}"
            )
            return Settings((line,), ())
        slug = team.get("slug")
        if not isinstance(slug, str):
            step = self.host.unread_step(self.host.approval_step(repo, branch))
            return Settings((), ((name, f"{url}: malformed answer"),), steps=(step,))
        title = team.get("name") or slug
        asked = f"{asked} the team {title}"
        lines, unread, steps, lower = [], [], [], None
        url = self.host.team_repo_url(org, slug, repo)
        held = self.lookup(url, self.host.REPOSITORY_TYPE)
        reason = None
        if isinstance(held, Unread) and not isinstance(held, Absent):
            reason = held.reason
        else:
            writes = False if isinstance(held, Absent) else self.host.team_writes(held)
            if writes is None:
                reason = f"{url}: malformed answer"
            elif not writes:
                role = held.get("role_name") if isinstance(held, dict) else "none"
                lower = str(role or "below write")
                lines.append(
                    f"{asked}, which has the role {role}; give it Write in "
                    f"{self.host.access_page(repo)}"
                )
        if reason is not None:
            unread.append((name, reason))
            steps.append(self.host.unread_step(self.host.team_role_step(repo, title)))
        url = self.host.team_members_url(org, slug)
        members = self.listed(url)
        if isinstance(members, Unread):
            unread.append((name, members.reason))
            steps.append(
                self.host.unread_step(
                    f"keep a person and no agent account in the team {title} at "
                    f"{self.host.team_page(org, slug)}"
                )
            )
            return Settings(tuple(lines), tuple(unread), steps=tuple(steps))
        logins = [login(member) for member in members]
        agents = frozenset(account.lower() for account in accounts)
        held_agents = tuple(member for member in logins if member.lower() in agents)
        faults = []
        if held_agents or not logins:
            faults.append(TeamFault(org, slug, title, f"{repo}'s {branch}", held_agents))
        changes = []
        if lower is not None and not held_agents:
            changes.append(self.host.team_role_change(repo, org, slug, title, lower, agents))
        return Settings(tuple(lines), tuple(unread), tuple(changes), tuple(faults), tuple(steps))

    def team_setup(
        self, repo: str, branch: str, org: str, team: Team, accounts: Sequence[str]
    ) -> Settings:
        """The changes making team the one whose approval repo's branch asks:
        its role up to Write, then the ruleset.
        A team that cannot approve for a person gives the whole of it as one step."""
        step = self.host.team_step(repo, branch, org, team.name)
        found = self.team_problems(repo, branch, org, team.number, accounts, "")
        if found.faults or found.unread or found.differs and not found.changes:
            return Settings((), (), steps=(step,))
        entry = self.host.approval_change(repo, branch, org, team, accounts)
        roles = [replace(change, step=step) for change in found.changes]
        if roles:
            entry = replace(entry, needs=roles[0])
        return Settings((), (), (*roles, entry))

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
            teams.append(Team(number, slug, entry.get("name") or slug))
        return teams

    def team_logins(self, org: str, slug: str) -> list[str] | Unread:
        found = self.listed(self.host.team_members_url(org, slug))
        return found if isinstance(found, Unread) else [login(member) for member in found]

    def active_member(self, org: str, account: str) -> bool:
        """Whether account is a member of org now; an invitation not yet taken is none."""
        return self.current(self.host.membership_url(org, account)).get("state") == "active"

    def make_team(
        self, org: str, name: str, members: Sequence[str]
    ) -> tuple[Team | None, list[str]]:
        """Makes the team, visible to the organization's members, with the token's login,
        which GitHub makes its maintainer, and members, read anew.
        Returns (the team, or None where none is made; a step per part not made)."""
        url = self.host.new_team_url(org)
        step = (
            f"at https://github.com/orgs/{org}/new-team make the new team {name}: "
            f"{', '.join(['you', *members])}; every member of {org} can see it"
        )
        try:
            gone = [member for member in members if not self.active_member(org, member)]
            if gone:
                return None, [f"{step}; not made, as {', '.join(gone)} is no member of {org}"]
            data = self.get(url, "POST", {"name": name, "privacy": "closed"})[0]
        except HostError as error:
            return None, [f"{step}; the change was refused: {error}"]
        number = data.get("id") if isinstance(data, dict) else None
        slug = data.get("slug") if isinstance(data, dict) else None
        if not isinstance(number, int) or not isinstance(slug, str):
            return None, [f"{step}; the team is unread after the change: malformed answer"]
        steps = []
        for member in members:
            step = f"add {member} to the team {name} at {self.host.team_page(org, slug)}"
            try:
                # A PUT of a login outside the organization invites it.
                if not self.active_member(org, member):
                    steps.append(f"{step}; not made, as {member} is no member of {org}")
                    continue
                url = self.host.team_membership_url(org, slug, member)
                self.get(url, "PUT", {"role": "member"})
            except HostError as error:
                steps.append(f"{step}; the change was refused: {error}")
        return Team(number, slug, name), steps

    def organization_access(self, org: str, accounts: Sequence[str]) -> Settings:
        """Reads only: the organization's settings that reach the accounts that are members."""
        differs, unread, steps, owners, member = [], [], [], [], False
        privileges = self.host.settings_page(org, True, "member_privileges")
        people = self.host.people_page(org)
        for account in accounts:
            found = self.membership(org, account)
            if isinstance(found, Unread):
                unread.append(("agent accounts' membership", found.reason))
                steps.append(
                    self.host.unread_step(
                        f"check at {people} that {account} is no owner of {org}; where it is a "
                        "member, set the base permission to Write or less and let members create "
                        f"no repos at {privileges}"
                    )
                )
                continue
            member = member or found is not None
            if found == "owner":
                differs.append(
                    f"{org} counts the agent account {account} as an owner; make it a member at "
                    f"{people}"
                )
                owners.append(self.host.owner_change(org, account))
        if not member:
            return Settings(tuple(differs), tuple(unread), steps=tuple(steps))
        url = self.host.organization_url(org)
        data = self.lookup(url)
        if isinstance(data, Unread) or not isinstance(data, dict):
            reason = data.reason if isinstance(data, Unread) else f"{url}: malformed answer"
            unread.append(("base permission, repository creation", reason))
            steps.append(
                self.host.unread_step(
                    f"set {org}'s base permission to Write or less and let its members create no "
                    f"repos at {privileges}"
                )
            )
            return Settings(tuple(differs), tuple(unread), tuple(owners), steps=tuple(steps))
        changes = []
        base = data.get("default_repository_permission")
        if not isinstance(base, str):
            unread.append(("base permission", self.host.OWNER_READ))
            steps.append(
                self.host.unread_step(
                    f"set {org}'s base permission to Write or less at {privileges}"
                )
            )
        elif base == "admin":
            differs.append(
                f"{org} gives its members the base permission admin; set Write or less in "
                f"{privileges}"
            )
            changes.append(
                self.host.organization_change(
                    org,
                    "set the base permission to Write",
                    {"default_repository_permission": "write"},
                    "base permission",
                    "admin",
                    "write",
                    f"every member, in each repo of {org}",
                    f"set {org}'s base permission to Write",
                )
            )
        created, unknown = [], []
        for kind in ("public", "private", "internal"):
            field = f"members_can_create_{kind}_repositories"
            held = data.get(field)
            # An organization without internal repos answers no field for them.
            if (
                kind == "internal"
                and field not in data
                and all(
                    isinstance(data.get(f"members_can_create_{other}_repositories"), bool)
                    for other in ("public", "private")
                )
            ):
                continue
            if not isinstance(held, bool):
                unread.append((f"{kind} repository creation", self.host.OWNER_READ))
                unknown.append(kind)
            elif held:
                created.append(kind)
        if unknown:
            steps.append(
                self.host.unread_step(
                    f"let {org}'s members create no {' or '.join(unknown)} repos at {privileges}"
                )
            )
        if created:
            kinds = " and ".join(created)
            differs.append(
                f"{org} lets its members create {kinds} repos; allow none in {privileges}"
            )
            changes.append(
                self.host.organization_change(
                    org,
                    f"let members create no {kinds} repos",
                    {f"members_can_create_{kind}_repositories": False for kind in created},
                    f"members create {kinds} repos",
                    "on",
                    "off",
                    f"every member of {org}",
                    f"let {org}'s members create no {kinds} repos",
                )
            )
        return Settings(tuple(differs), tuple(unread), tuple(changes + owners), steps=tuple(steps))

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
                found, _ = self.read(
                    lambda: self.get(self.host.ruleset_url(repo, entry["id"]))[0], url
                )
                named[entry["name"]] = dict(entry, **found) if isinstance(found, dict) else entry
        return named

    def apply(self, repo: str, changes: Sequence[Change]) -> tuple[list[str], list[str]]:
        """Applies changes: the repo fields in one PATCH, each new ruleset by a POST,
        each existing one by a PUT of it merged, each other one by its request.
        A failed change leaves the rest to run.
        Returns (a line per change made, a ruleset's naming its id;
        a line per failed change with its error)."""
        done, failed = [], []
        fields = [change for change in changes if change.fields]
        if fields:
            try:
                self.get(
                    self.host.repo_url(repo),
                    "PATCH",
                    {field: value for change in fields for field, value in change.fields.items()},
                )
                done += [change.line for change in fields]
            except HostError as error:
                failed += [f"{change.line}: {error}" for change in fields]
        for change in changes:
            if change.request:
                method, url, data = change.request
                try:
                    self.get(url, method, data)
                    done.append(change.line)
                except HostError as error:
                    failed.append(f"{change.line}: {error}")
                continue
            if not change.ruleset:
                continue
            try:
                if change.existing is None:
                    answer = self.get(self.host.rulesets_url(repo), "POST", change.ruleset)[0]
                else:
                    url = self.host.ruleset_url(repo, change.existing)
                    existing = self.get(url)[0]
                    if not isinstance(existing, dict):
                        raise HostError(f"{url}: malformed answer", 200)
                    answer = self.get(
                        url, "PUT", self.host.merged_ruleset(existing, change.ruleset)
                    )[0]
            except HostError as error:
                failed.append(f"{change.line}: {error}")
                continue
            number = answer.get("id") if isinstance(answer, dict) else None
            done.append(f"{change.line}: ruleset {number}")
        return done, failed

    def current(self, url: str, accept: str | None = None) -> dict[str, Any]:
        """The answer of url read anew, empty for a 404."""
        try:
            data = self.get(url, accept=accept)[0]
        except HostError as error:
            if error.status == 404:
                return {}
            raise
        if not isinstance(data, dict):
            raise HostError(f"{url}: malformed answer", 200)
        return data

    def has_role(self, repo: str, account: str, role: str) -> bool:
        return self.host.role(self.current(self.host.permission_url(repo, account))) == role

    def owns(self, org: str, account: str) -> bool:
        return self.current(self.host.membership_url(org, account)).get("role") == "admin"

    def in_team(self, org: str, slug: str, account: str) -> bool:
        return bool(self.current(self.host.team_membership_url(org, slug, account)))

    def team_below(self, repo: str, org: str, slug: str, role: str, agents: frozenset[str]) -> bool:
        """Whether the team still has role on repo and holds none of agents, in lower case."""
        url = self.host.team_repo_url(org, slug, repo)
        held = self.current(url, self.host.REPOSITORY_TYPE)
        now = str(held.get("role_name") or "below write") if held else "none"
        members = self.pages(self.host.team_members_url(org, slug))
        return now == role and not any(login(member).lower() in agents for member in members)

    def team_sound(self, repo: str, org: str, slug: str, accounts: Sequence[str]) -> bool:
        """Whether the team has Write on repo, holds a person and none of accounts."""
        members = [login(member) for member in self.pages(self.host.team_members_url(org, slug))]
        agents = {account.lower() for account in accounts}
        if not members or any(member.lower() in agents for member in members):
            return False
        url = self.host.team_repo_url(org, slug, repo)
        return self.host.team_writes(self.current(url, self.host.REPOSITORY_TYPE)) is True

    def approval_request(self, repo: str, team: int) -> tuple[str, str, dict[str, Any]]:
        """The request giving the agent limits' ruleset, read anew, team's entry.
        Raises Unfit where the write would do more than add the entry, or the approval
        would not count: the rest of the ruleset is the user's.
        A change of the ruleset the user agreed to is made before this read."""
        wanted = self.host.approval_ruleset(team)
        listed = self.pages(self.host.rulesets_list_url(repo))
        held = next(
            (
                entry
                for entry in listed
                if self.host.own_ruleset(entry) and entry.get("name") == wanted["name"]
            ),
            None,
        )
        if held is None:
            return "POST", self.host.rulesets_url(repo), wanted
        url = self.host.ruleset_url(repo, held["id"])
        existing = self.current(url)
        name = f"the ruleset {wanted['name']}"
        only = self.host.only_admins(existing)
        if only is None:
            raise Unfit(f"{name}'s bypass list is unread")
        if not only:
            raise Unfit(f"{name} lets more than admins bypass it")
        needed = self.host.ruleset_fixes(existing)
        rules = existing.get("rules") or ()
        if any(
            rule.get("type") == "pull_request" and not self.host.approves(rule) for rule in rules
        ):
            needed.append("change its approval settings")
        if needed:
            raise Unfit(f"{name} first needs you to {' and '.join(needed)}")
        return "PUT", url, self.host.merged_ruleset(existing, wanted)

    def left(self, change: Change) -> str | None:
        """Why --fix leaves a change that lowers or removes an account:
        the account is the token's own login, or that login is unread."""
        if not change.account:
            return None
        try:
            own = self.token_user.get("login")
        except HostError:
            own = None
        if not own:
            return f"{change.step}; not made, as your own login is unread"
        if own.lower() == change.account.lower():
            return f"{change.step}; {own} is your own login, so another owner or admin has to do it"
        return None

    def settle(self, change: Change) -> str | None:
        """Makes a change that holds a step, by its request.
        Returns None, or the step where the state changed since the question,
        the host refuses or does not take the change, or a lowered role stays."""
        assert (change.request or change.build) and change.step
        try:
            if change.unchanged and not change.unchanged(self):
                return f"{change.step}; not made, as it changed since it was read"
            request = change.build(self) if change.build else change.request
        except Unfit as error:
            return f"{change.step}; not made, as {error}"
        except HostError as error:
            return f"{change.step}; not made, as reading it again failed: {error}"
        assert request
        method, url, data = request
        try:
            answer = self.get(url, method, data)[0]
        except HostError as error:
            return f"{change.step}; the change was refused: {error}"
        if method == "PATCH" and not (
            isinstance(answer, dict)
            and all(answer.get(field) == value for field, value in (data or {}).items())
        ):
            return f"{change.step}; the host did not take the change"
        if change.team and not self.host.asks_team(answer, change.team):
            return f"{change.step}; the host did not take the change"
        if not change.lowers:
            return None
        try:
            role = self.host.role(self.get(change.lowers)[0])
        except HostError as error:
            return f"{change.step}; the role is unread after the change: {error}"
        if role is None:
            return f"{change.step}; the role is unread after the change: malformed answer"
        if role in ("admin", "maintain"):
            return f"{change.step}; another grant keeps the role {role}"
        return None

    def read(
        self, call: Callable[[], object], url: str, admin: bool = False, unprotected: bool = False
    ) -> tuple[Any, Unread | None]:
        """(call's answer, None), or (an Unread, the Unread) where it fails:
        a 403 or 404 asks for admin access where admin;
        a 404 Branch not protected answers {} where unprotected."""
        try:
            return call(), None
        except HostError as error:
            if unprotected and error.status == 404 and "not protected" in error.detail.lower():
                return {}, None
            if self.host.plan_lacks(error):
                unread = Unread(self.host.PLAN_LACKS)
                return unread, unread
            unread = Unread(
                self.host.ADMIN_READ if admin and error.status in (403, 404) else str(error)
            )
            return unread, unread
        except (KeyError, TypeError, AttributeError):
            unread = Unread(f"{url}: malformed answer")
            return unread, unread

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
            data, failed = self.read(lambda: self.get(url)[0], url, admin=True)
            answers[number] = None if failed else data
        admins = {number for number in approving if self.host.admins_alone(answers[number])}
        skipped = admins | {
            number
            for number in answers
            if self.host.admins_alone(answers[number])
            and self.host.own_ruleset(answers[number])
            and (answers[number] or {}).get("name") == self.host.AGENT_RULESET
        }

        def bypassed(number: int) -> bool | Unread:
            held = self.host.bypassed(answers[number])
            return Unread(self.host.ADMIN_READ) if held is None else held

        found = {
            kind: tuple(bypassed(number) for number in ids if number not in skipped)
            for kind, ids in given.items()
        }
        if any(number in admins or bypassed(number) is False for number in approving):
            return found, True
        return found, next(
            (held for held in map(bypassed, sorted(approving)) if isinstance(held, Unread)), False
        )

    def merged_checks(self, repo: str, branch: str) -> set[str] | Unread:
        """Reads one page: the 100 closed PRs into branch most recently updated."""
        sha = self.host.last_merged(self.get(self.host.merged_pulls_url(repo, branch))[0])
        if sha is None:
            return Unread(f"no PR merged into {branch}")
        return {run.name for run in self.commit_checks(repo, sha)}

    def commit_checks(
        self, repo: str, sha: str, status: dict[str, Any] | None = None
    ) -> tuple[Check, ...]:
        """status: the host's combined status of sha, where already read."""
        runs = tuple(
            self.host.check_run(data)
            for data in self.pages(self.host.check_runs_url(repo, sha), "check_runs")
        )
        if status is None:
            status = self.get(self.host.statuses_url(repo, sha))[0]
        return runs + tuple(self.host.status(data) for data in status.get("statuses") or ())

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
        another writer's body written in between takes edit and is written again,
        at most WRITES writes in all, past which a warning names the item.
        Where edit refuses, that body is written back and the error raised.
        With the agents' app, a body another bot owns raises tracking.Owned;
        claim, the write of an Owner line, passes.
        Returns whether it wrote."""
        from epicycle import tracking

        url = self.host.item_url(repo, number)
        item = self.host.details(repo, self.get(url)[0], None)
        before = item.body
        written = edit(before)
        if normalised(written) == normalised(before):
            return False
        refusal = None if claim else tracking.owned_body(self, item)
        if refusal:
            raise tracking.Owned(refusal)
        for count in range(1, WRITES + 1):
            self.get(url, "PATCH", {"body": written})
            other = self.other_body(repo, number, before, written)
            if other is None:
                break
            if count == WRITES:
                print(
                    f"epc: {item.reference}: another writer's last change stands overwritten after {WRITES} writes; "
                    f"check {item.reference}",
                    flush=True,
                )
                break
            try:
                refusal = None if claim else tracking.owned_body(self, replace(item, body=other))
                if refusal:
                    raise tracking.Owned(refusal)
                repaired = edit(other)
            except Exception:
                self.write_back(url, item.reference, other)
                raise
            if normalised(repaired) == normalised(written):
                break
            before, written = written, repaired
        return True

    def write_back(self, url: str, reference: str, other: str) -> None:
        try:
            self.get(url, "PATCH", {"body": other})
        except HostError as error:
            print(
                f"epc: {reference}: another writer's change stands overwritten: its write-back failed: {error}; "
                f"check {reference}",
                flush=True,
            )

    def other_body(self, repo: str, number: int, before: str, written: str) -> str | None:
        """The body another writer wrote ahead of the write of written over before;
        None where the edit history holds none, or goes unread."""
        reference = f"{repo}#{number}"
        try:
            edits = self.host.history_page(
                self.graphql(repo, self.host.body_history(repo, number))
            )[1]
        except HostError as error:
            print(f"epc: {reference}: its body's write stands unchecked: {error}", flush=True)
            return None
        held = [normalised(edit.body) == normalised(written) for edit in edits]
        if True not in held:
            print(
                f"epc: {reference}: its body's write stands unchecked: the edit history's first page lacks the write",
                flush=True,
            )
            return None
        newest = held.index(True)
        below = next((index for index in range(newest, len(edits)) if not held[index]), len(edits))
        if below == len(edits) or normalised(edits[below].body) == normalised(before):
            return None
        if newest > 0:
            print(
                f"epc: {reference}: another writer's change may be lost: it fell between this edit's read and its "
                f"write, and a newer edit follows; check {reference}",
                flush=True,
            )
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
            self.graphql(details.repo, self.host.ready_mutation(details.node, False))
        except HostError as error:
            if not self.host.refuses_drafts(error.detail):
                raise
            self.set_title(details.repo, details.number, DRAFT_PREFIX + details.title)
            return True
        return False

    def ready(self, repo: str, number: int) -> bool:
        """Whether the title lost the prefix."""
        data = self.get(self.host.pull_url(repo, number))[0]
        if data.get("draft"):
            self.graphql(repo, self.host.ready_mutation(data.get("node_id") or "", True))
        if drafted(data):
            self.set_title(repo, number, data["title"][len(DRAFT_PREFIX) :])
            return True
        return False

    def set_milestone(self, repo: str, number: int, milestone: int) -> None:
        self.get(self.host.item_url(repo, number), "PATCH", {"milestone": milestone})

    def clear_milestone(self, repo: str, number: int) -> None:
        self.get(self.host.item_url(repo, number), "PATCH", {"milestone": None})

    def set_title(self, repo: str, number: int, title: str) -> None:
        self.get(self.host.item_url(repo, number), "PATCH", {"title": title})

    def assign(self, repo: str, number: int, login: str) -> None:
        self.get(self.host.assignees_url(repo, number), "POST", {"assignees": [login]})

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
        milestone: int | None = None,
    ) -> Details:
        """A type the host refuses gives way to none."""
        offered = kind is not None and kind in self.issue_types(repo)
        url = self.host.new_issue_url(repo)
        try:
            data = self.get(
                url, "POST", self.host.issue_data(title, body, kind if offered else None, milestone)
            )[0]
        except HostError as error:
            if not (offered and error.status == 422):
                raise
            data = self.get(url, "POST", self.host.issue_data(title, body, None, milestone))[0]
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
        self.get(self.host.sub_issues_base(repo, number), "POST", {"sub_issue_id": sub.id})
        if before is not None:
            self.get(
                self.host.sub_issue_priority_url(repo, number),
                "PATCH",
                {"sub_issue_id": sub.id, "before_id": before.id},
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

    def reopen(self, issue: Details, status: str) -> bool:
        """Best effort for the status: a refused write passes.
        Whether the status wrote."""
        self.get(
            self.host.item_url(issue.repo, issue.number),
            "PATCH",
            {"state": "open", "state_reason": "reopened"},
        )
        try:
            self.get(self.host.item_url(issue.repo, issue.number), "PATCH", {"status": status})
        except HostError:
            return False
        return True

    def close_pull(self, repo: str, number: int) -> None:
        self.get(self.host.pull_url(repo, number), "PATCH", {"state": "closed"})

    def close_issue(self, repo: str, number: int, reason: str = "completed") -> None:
        self.get(
            self.host.item_url(repo, number), "PATCH", {"state": "closed", "state_reason": reason}
        )

    def sub_issues(self, repo: str, number: int) -> list[Details]:
        return [
            self.host.details(self.host.entry_repo(data), data, None)
            for data in self.pages(self.host.sub_issues_url(repo, number))
        ]

    def milestones(self, repo: str, state: str = "all") -> list[Milestone]:
        return [
            self.host.milestone(data) for data in self.pages(self.host.milestones_url(repo, state))
        ]

    def milestone_issues(self, repo: str, number: int) -> list[Details]:
        return [
            self.host.details(repo, data, None)
            for data in self.pages(self.host.milestone_issues_url(repo, number))
            if "pull_request" not in data
        ]

    def open_issues(self, repo: str) -> list[Details]:
        return [
            self.host.details(repo, data, None)
            for data in self.pages(self.host.open_issues_url(repo))
            if "pull_request" not in data
        ]

    def head_pulls(self, repo: str, branch: str, state: str = "all") -> list[Details]:
        found = (
            self.host.pull_details(repo, data)
            for data in self.pages(self.host.head_pulls_url(repo, branch, state))
        )
        return sorted(
            (pull for pull in found if not pull.fork and pull.head == branch),
            key=lambda pull: pull.number,
        )

    def merged_pulls(self, repo: str, branch: str, tip: str, since: str) -> list[Details]:
        """The merged PRs into branch, fetched at the commit tip,
        updated at since or later (MERGED)."""
        first = self.host.merged_pulls_url(repo, branch)
        entries, url = MERGED.get((first, tip), ([], first))
        # The newest updated come first.
        while url and (not entries or entries[-1].get("updated_at", "") >= since):
            data, url = self.get(url, repo=repo)
            entries = entries + data
            MERGED[first, tip] = entries, url
        recent = (entry for entry in entries if entry.get("updated_at", "") >= since)
        found = (self.host.pull_details(repo, entry) for entry in recent)
        return [pull for pull in found if pull.state == "merged"]

    def open_pulls(self, repo: str) -> list[Details]:
        return [
            self.host.pull_details(repo, data)
            for data in self.pages(self.host.open_pulls_url(repo))
        ]

    def trusted_open(self, pull: Details) -> bool:
        return pull.state in ("open", "draft") and self.trusted(pull.repo, pull.author)

    def public(self, repo: str) -> bool:
        return self.host.public(self.repo(repo))

    def default_branch(self, repo: str) -> str:
        return self.host.default_branch(self.repo(repo))

    def parent(self, repo: str) -> str | None:
        return self.host.parent(self.repo(repo))

    def sync_fork(self, repo: str, branch: str) -> None:
        self.get(self.host.merge_upstream_url(repo), "POST", {"branch": branch})

    def user_fork(self, upstream: str) -> str | None:
        login = self.token_user.get("login")
        if not login:
            raise HostError(f"{self.host.user_url()}: the token names no user", 200)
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

    def serves(self, repo: str, branch: str) -> bool:
        try:
            self.get(self.host.branch_url(repo, branch))
        except HostError as error:
            if error.status in (404, 409):
                return False
            raise
        return True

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
            self.repos[repo.lower()] = self.get(self.host.repo_url(repo))[0]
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
        only the user and the token's login are core."""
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
        if name.endswith("[bot]"):
            if name == self.own_login() or (
                self.app() and self.tokens is not None and name == self.tokens.bot().lower()
            ):
                return True
            owner = self.app_owner(author[: -len("[bot]")], repo)
            return (
                owner is not None
                and owner.lower() != self.host.HOST_APPS
                and self.trusted(repo, owner)
            )
        url = self.host.permission_url(repo, author)
        try:
            data = self.get(url)[0]
        except HostError as error:
            if error.status != 404 and not self.unpushed(repo, error):
                raise
            data = {}
        if not isinstance(data, dict):
            raise HostError(f"{url}: malformed answer", 200)
        return (
            self.host.writes(data) or name == self.own_login() or name == (self.user or "").lower()
        )

    def unpushed(self, repo: str, error: HostError) -> bool:
        """False for a 403 naming a rate limit, with or without rate-limit headers."""
        if error.status != 403 or not self.host.refused(error):
            return False
        return self.host.push_refusal(error.detail) or self.host.unpushable(self.repo(repo))

    def app(self) -> bool:
        return self.tokens is not None and self.tokens.app is not None

    def own_login(self) -> str | None:
        if self.app():
            return None
        return (self.token_user.get("login") or "").lower()

    def app_owner(self, slug: str, repo: str) -> str | None:
        if slug.lower() not in self.apps:
            url = self.host.app_url(slug)
            try:
                data = self.get(url, repo=repo)[0]
            except HostError as error:
                if error.status != 404:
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
    def user(self) -> str | None:
        held = environment.USER.read().strip()
        owner = None if held or self.tokens is None else self.tokens.owner()
        return held or owner or self.host.person(self.token_user)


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
    run = subprocess.run(
        ["git", "remote", "get-url", "origin"], cwd=root, capture_output=True, text=True
    )
    return run.stdout.strip() if run.returncode == 0 else ""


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
