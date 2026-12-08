"""The code host, reached through its REST API and its CLI.

The seam rests on what GitHub, GitLab and Codeberg/Forgejo share: a PR or MR, its draft state,
labels, issues, comments, reviews, an author's permission and a CLI. GitHub is the one provider.

Environment: EPICYCLE_GITHUB_API (the GitHub API's base URL; default https://api.github.com),
GH_TOKEN (the GitHub token; default: `gh auth token`).
"""

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass

LABEL = "action-needed"
LABEL_COLOR = "d93f0b"
LABEL_DESCRIPTION = "An item of the user's is pending"
# Seconds each call of the provider's CLI, and each API request, gets.
TIMEOUT = 30


@dataclass(frozen=True)
class Item:
    """A PR or issue as the watcher compares it: equal items hold equal content."""

    kind: str  # pr or issue
    number: int
    state: str  # open, draft, closed or merged
    labels: tuple
    comments: int
    updated: str
    title: str

    def __str__(self):
        return (f"{self.kind} #{self.number} {self.state} comments={self.comments} "
                f"labels={','.join(self.labels)}: {self.title}")


@dataclass(frozen=True)
class PullRequest:
    """A branch's open PR."""

    number: int
    draft: bool
    base: str

    def __str__(self):
        return f"PR #{self.number} {'draft' if self.draft else 'ready'} into {self.base}"


@dataclass(frozen=True)
class Details:
    """A PR or issue as epc pr view and epc issue view print it."""

    repo: str  # owner/repo
    number: int
    kind: str  # pr or issue
    state: str  # open, draft, closed or merged
    author: str
    title: str
    body: str
    assignees: tuple
    milestone: str  # empty without one
    base: str  # a PR's base branch; empty for an issue
    head: str  # a PR's head branch; empty for an issue
    fork: bool  # a PR whose head lives in another repo

    @property
    def reference(self):
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class Part:
    """A comment, review or inline review comment of an item."""

    kind: str  # comment, review or review comment
    author: str
    time: str  # ISO 8601 UTC
    body: str
    note: str  # a review's verdict, a review comment's file and line; else empty


class HostError(Exception):
    """A request the host failed or refused; status is the HTTP status, None without one."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class GitHub:
    name = "GitHub"
    # An origin URL on github.com, https, ssh or scp-like, any user; the group is owner/repo.
    URL = re.compile(r"^(?:https://|ssh://)?(?:[^/@]+@)?github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")
    # API statuses meaning the token or the repo is wrong; a rate-limited 403 is none of them.
    FATAL = (401, 403, 404, 410, 422)

    # A PR's or issue's page: its repo and number.
    ITEM_URL = re.compile(r"^https://github\.com/([^/]+/[^/]+)/(?:pull|issues)/([0-9]+)(?:[/?#].*)?$")
    # Permissions granting write access: role names, then the legacy permission field.
    WRITE_ROLES = ("admin", "maintain", "write")
    # A review's state -> its verdict.
    VERDICTS = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested", "COMMENTED": "comment",
                "DISMISSED": "dismissed"}

    def repo(self, url):
        """The owner/repo of a GitHub origin URL, or None."""
        match = self.URL.match(url)
        return match.group(1) if match else None

    def item_page(self, url):
        """(owner/repo, number) of a PR's or issue's URL, or None."""
        match = self.ITEM_URL.match(url)
        return (match.group(1), int(match.group(2))) if match else None

    def label_command(self, repo):
        return ["gh", "label", "create", LABEL, "--force", "--repo", repo,
                "--color", LABEL_COLOR, "--description", LABEL_DESCRIPTION]

    def pr_command(self, repo, branch):
        """Lists the open PR of branch as JSON."""
        return ["gh", "pr", "list", "--repo", repo, "--head", branch, "--state", "open", "--limit", "1",
                "--json", "number,isDraft,baseRefName"]

    def pull_request(self, output):
        """The PullRequest of pr_command's output; None where it lists none."""
        data = json.loads(output)
        if not data:
            return None
        return PullRequest(int(data[0]["number"]), bool(data[0].get("isDraft")), data[0].get("baseRefName", ""))

    def issues_url(self, repo, since):
        """The repo's PRs and issues updated at or after since (ISO 8601 UTC), newest first."""
        return f"{self.api(repo)}/issues?state=all&sort=updated&direction=desc&per_page=100&since={since}"

    def labelled_url(self, repo):
        """The repo's open PRs and issues carrying LABEL."""
        return f"{self.api(repo)}/issues?state=open&labels={LABEL}&per_page=100"

    def item_url(self, repo, number):
        """The PR or issue number, in the shape of an entry of the issues list."""
        return f"{self.api(repo)}/issues/{number}"

    def pull_url(self, repo, number):
        return f"{self.api(repo)}/pulls/{number}"

    def parts_urls(self, repo, number, pr):
        """kind -> the list of the item's parts of that kind."""
        urls = {"comment": f"{self.api(repo)}/issues/{number}/comments?per_page=100"}
        if pr:
            urls["review"] = f"{self.api(repo)}/pulls/{number}/reviews?per_page=100"
            urls["review comment"] = f"{self.api(repo)}/pulls/{number}/comments?per_page=100"
        return urls

    def permission_url(self, repo, login):
        return f"{self.api(repo)}/collaborators/{login}/permission"

    def api(self, repo):
        base = os.environ.get("EPICYCLE_GITHUB_API", "https://api.github.com").rstrip("/")
        return f"{base}/repos/{repo}"

    def token(self):
        """The API token, or None."""
        if os.environ.get("GH_TOKEN"):
            return os.environ["GH_TOKEN"]
        try:
            run = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, timeout=TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return None
        token = run.stdout.strip() if run.returncode == 0 else ""
        return token or None

    def headers(self, token):
        return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    def refused(self, status, headers):
        """Whether an API error answer with status and headers is final: a wrong token or repo.
        A rate limit and a server error pass in time."""
        limited = headers.get("X-RateLimit-Remaining") == "0" or "Retry-After" in headers
        return status in self.FATAL and not (status == 403 and limited)

    def item(self, data):
        """The Item of one entry of the issues list."""
        pull = data.get("pull_request")
        if pull is None:
            state = data["state"]
        elif pull.get("merged_at"):
            state = "merged"
        elif data["state"] == "open" and data.get("draft"):
            state = "draft"
        else:
            state = data["state"]
        return Item(kind="issue" if pull is None else "pr", number=data["number"], state=state,
                    labels=tuple(sorted(label["name"] for label in data.get("labels", ()))),
                    comments=data.get("comments", 0), updated=data.get("updated_at", ""),
                    title=data.get("title", ""))

    def details(self, repo, issue, pull):
        """The Details of an issues entry and, for a PR, its pulls entry."""
        head = (pull or {}).get("head") or {}
        fork = pull is not None and (head.get("repo") or {}).get("full_name", "").lower() != repo.lower()
        milestone = issue.get("milestone") or {}
        return Details(repo=repo, number=issue["number"], kind="issue" if pull is None else "pr",
                       state=self.item(issue).state, author=login(issue.get("user")),
                       title=issue.get("title") or "", body=issue.get("body") or "",
                       assignees=tuple(login(user) for user in issue.get("assignees") or ()),
                       milestone=milestone.get("title") or "",
                       base=((pull or {}).get("base") or {}).get("ref", ""), head=head.get("ref", ""), fork=fork)

    def part(self, kind, data):
        """The Part of kind of one entry of its list; None for a review not yet submitted."""
        if kind == "review":
            if not data.get("submitted_at"):
                return None
            return Part(kind, login(data.get("user")), data["submitted_at"], data.get("body") or "",
                        self.VERDICTS.get(data.get("state"), (data.get("state") or "").lower()))
        note = ""
        if kind == "review comment":
            line = data.get("line") or data.get("original_line")
            note = f"{data.get('path', '')}:{line}" if line else data.get("path", "")
        return Part(kind, login(data.get("user")), data.get("created_at", ""), data.get("body") or "", note)

    def writes(self, data):
        """Whether a permission answer grants write access or more."""
        return data.get("role_name") in self.WRITE_ROLES or data.get("permission") in self.WRITE_ROLES


def login(user):
    """The login of an API user object; ghost for a deleted account."""
    return (user or {}).get("login") or "ghost"


# An item's name besides a URL: <n>, #<n> or <owner>/<repo>#<n>.
NAME = re.compile(r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#|#)?([0-9]+)")


def parse_name(text):
    """(host, owner/repo, number) of an item's name; host and repo are None for a bare number,
    host None for <owner>/<repo>#<n>. Raises ValueError for any other text."""
    match = NAME.fullmatch(text.strip())
    if match:
        return None, match.group(1), int(match.group(2))
    for host in PROVIDERS:
        found = host.item_page(text.strip())
        if found:
            return (host, *found)
    raise ValueError(f"{text!r} names no item: give <n>, #<n>, <owner>/<repo>#<n> or the item's URL")


class Session:
    """Reads of one host's API with one token; each author's permission is asked once per repo."""

    def __init__(self, host, token):
        self.host, self.headers, self.permissions = host, host.headers(token), {}

    def get(self, url):
        """The decoded answer and its next page's URL, or None."""
        # Loaded at the first request: importers of this module stay off the network modules.
        import urllib.error
        import urllib.request
        request = urllib.request.Request(url, headers=self.headers)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                data = json.load(response)
                link = re.search(r'<([^>]+)>;\s*rel="next"', response.headers.get("Link") or "")
        except urllib.error.HTTPError as error:
            error.close()
            raise HostError(f"{error.code} {error.reason} from {url}", error.code) from error
        except (OSError, ValueError) as error:
            raise HostError(f"{url}: {error}") from error
        return data, link.group(1) if link else None

    def pages(self, url):
        """Every entry of a paged list."""
        out = []
        while url:
            data, url = self.get(url)
            out += data
        return out

    def details(self, repo, number):
        issue = self.get(self.host.item_url(repo, number))[0]
        pull = self.get(self.host.pull_url(repo, number))[0] if "pull_request" in issue else None
        return self.host.details(repo, issue, pull)

    def parts(self, details):
        """The item's comments, reviews and review comments in time order."""
        found = [self.host.part(kind, data)
                 for kind, url in self.host.parts_urls(details.repo, details.number, details.kind == "pr").items()
                 for data in self.pages(url)]
        return sorted((part for part in found if part is not None), key=lambda part: part.time)

    def trusted(self, repo, author):
        """Whether the host gives author write access or more in repo."""
        key = (repo.lower(), author.lower())
        if key not in self.permissions:
            try:
                data = self.get(self.host.permission_url(repo, author))[0]
            except HostError as error:
                if error.status != 404:
                    raise
                data = {}
            self.permissions[key] = self.host.writes(data)
        return self.permissions[key]


PROVIDERS = (GitHub(),)


def origin_url(root):
    run = subprocess.run(["git", "remote", "get-url", "origin"], cwd=root, capture_output=True, text=True)
    return run.stdout.strip() if run.returncode == 0 else ""


def provider(url):
    """The provider serving url and the repo it names there, or (None, None)."""
    for host in PROVIDERS:
        repo = host.repo(url)
        if repo:
            return host, repo
    return None, None


def create_label(root):
    """Creates LABEL on the checkout's origin; returns a line naming what happened or what to do."""
    url = origin_url(root)
    host, repo = provider(url)
    if not url:
        return f"create the label {LABEL} on the repo's code host once it has an origin"
    if host is None:
        return (f"create the label {LABEL} on the repo's code host: its origin, {url}, "
                "is on a host epc has no provider for")
    command = host.label_command(repo)
    try:
        run = subprocess.run(command, cwd=root, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                             timeout=TIMEOUT)
    except OSError as error:
        reason = f"{command[0]} cannot run ({error.strerror})"
    except subprocess.TimeoutExpired:
        reason = f"{command[0]} ran past {TIMEOUT}s"
    else:
        if run.returncode == 0:
            return f"created the label {LABEL} on {host.name} ({repo})"
        output = (run.stderr or run.stdout).strip().splitlines()
        reason = output[-1] if output else f"{command[0]} exited {run.returncode}"
    return f"create the label {LABEL} on {host.name}: {reason}; run {shlex.join(command)}"


def pull_request(root, branch):
    """The open PR of branch on the code host of the checkout's origin; None without one, a
    provider for its host or a working CLI."""
    host, repo = provider(origin_url(root))
    if host is None:
        return None
    try:
        run = subprocess.run(host.pr_command(repo, branch), cwd=root, capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if run.returncode != 0:
        return None
    try:
        return host.pull_request(run.stdout)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
