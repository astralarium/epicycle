"""The code host, reached through its REST API and its CLI.

The seam rests on what GitHub, GitLab and Codeberg/Forgejo share: a PR or MR, its draft state,
labels, issues, comments, reviews, an author's permission and a CLI. GitHub is the one provider.

Environment: EPICYCLE_GITHUB_API (the GitHub API's base URL; default https://api.github.com),
GH_TOKEN (the GitHub token; default: `gh auth token`), EPICYCLE_USER (the user's login; default: the
token's).
"""

import functools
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
# The title prefix of a PR epc reads as a draft: a ready PR on a host refusing drafts.
DRAFT_PREFIX = "Draft: "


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
    created: str = ""  # ISO 8601 UTC

    @property
    def reference(self):
        return f"{self.repo}#{self.number}"

    @property
    def key(self):
        return self.repo.lower(), self.number


@dataclass(frozen=True)
class Milestone:
    number: int
    title: str
    description: str


@dataclass(frozen=True)
class Part:
    """A comment, review or inline review comment of an item."""

    kind: str  # comment, review or review comment
    author: str
    time: str  # ISO 8601 UTC
    body: str
    note: str  # a review's verdict, a review comment's file and line; else empty


class HostError(Exception):
    """A request the host failed or refused; status is the HTTP status, None without one; detail
    the answer's body."""

    def __init__(self, message, status=None, detail=""):
        super().__init__(message)
        self.status, self.detail = status, detail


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

    def draft_command(self, repo, number):
        """Returns the open PR to draft."""
        return ["gh", "pr", "ready", "--undo", str(number), "--repo", repo]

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

    def assignees_url(self, repo, number):
        return f"{self.api(repo)}/issues/{number}/assignees"

    def user_url(self):
        """The token's user."""
        return os.environ.get("EPICYCLE_GITHUB_API", "https://api.github.com").rstrip("/") + "/user"

    def pull_url(self, repo, number):
        return f"{self.api(repo)}/pulls/{number}"

    def pulls_url(self, repo):
        return f"{self.api(repo)}/pulls"

    def refuses_drafts(self, detail):
        """Whether a failure's detail, an API answer or gh's output, is the host refusing a draft
        in the repo. gh's wording for draft_command is unconfirmed on a repo refusing drafts."""
        detail = detail.lower()
        return "draft" in detail and "not supported" in detail

    def parts_urls(self, repo, number, pr):
        """kind -> the list of the item's parts of that kind."""
        urls = {"comment": f"{self.api(repo)}/issues/{number}/comments?per_page=100"}
        if pr:
            urls["review"] = f"{self.api(repo)}/pulls/{number}/reviews?per_page=100"
            urls["review comment"] = f"{self.api(repo)}/pulls/{number}/comments?per_page=100"
        return urls

    def permission_url(self, repo, login):
        return f"{self.api(repo)}/collaborators/{login}/permission"

    def sub_issues_url(self, repo, number):
        return f"{self.api(repo)}/issues/{number}/sub_issues?per_page=100"

    def milestones_url(self, repo, state):
        """The repo's milestones; state: open, closed or all."""
        return f"{self.api(repo)}/milestones?state={state}&per_page=100"

    def open_issues_url(self, repo):
        """The repo's open PRs and issues."""
        return f"{self.api(repo)}/issues?state=open&per_page=100"

    def milestone_issues_url(self, repo, number):
        """The open PRs and issues of the repo's milestone number."""
        return f"{self.api(repo)}/issues?milestone={number}&state=open&per_page=100"

    def head_pulls_url(self, repo, branch):
        """The PRs of every state whose head is branch of repo."""
        import urllib.parse
        head = urllib.parse.quote(f"{repo.split('/')[0]}:{branch}", safe="")
        return f"{self.api(repo)}/pulls?state=all&head={head}&per_page=100"

    def open_pulls_url(self, repo):
        return f"{self.api(repo)}/pulls?state=open&per_page=100"

    def repo_url(self, repo):
        return self.api(repo)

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
        elif data["state"] == "open" and (data.get("draft") or drafted(data)):
            state = "draft"
        else:
            state = data["state"]
        return Item(kind="issue" if pull is None else "pr", number=data["number"], state=state,
                    labels=tuple(sorted(label["name"] for label in data.get("labels", ()))),
                    comments=data.get("comments", 0), updated=data.get("updated_at", ""),
                    title=data.get("title", ""))

    def details(self, repo, issue, pull):
        """The Details of an issues entry and, for a PR, its pulls entry; a PR without its pulls
        entry holds no base, head or fork."""
        head = (pull or {}).get("head") or {}
        fork = pull is not None and (head.get("repo") or {}).get("full_name", "").lower() != repo.lower()
        milestone = issue.get("milestone") or {}
        return Details(repo=repo, number=issue["number"], kind="issue" if "pull_request" not in issue else "pr",
                       state=self.item(issue).state, author=login(issue.get("user")),
                       title=issue.get("title") or "", body=issue.get("body") or "",
                       assignees=tuple(login(user) for user in issue.get("assignees") or ()),
                       milestone=milestone.get("title") or "",
                       base=((pull or {}).get("base") or {}).get("ref", ""), head=head.get("ref", ""), fork=fork,
                       created=issue.get("created_at") or "")

    def pull_details(self, repo, pull):
        """The Details of a pulls entry."""
        state = "merged" if pull.get("merged_at") else pull.get("state", "open")
        if state == "open" and (pull.get("draft") or drafted(pull)):
            state = "draft"
        head = pull.get("head") or {}
        return Details(repo=repo, number=pull["number"], kind="pr", state=state, author=login(pull.get("user")),
                       title=pull.get("title") or "", body=pull.get("body") or "",
                       assignees=tuple(login(user) for user in pull.get("assignees") or ()),
                       milestone=(pull.get("milestone") or {}).get("title") or "",
                       base=(pull.get("base") or {}).get("ref", ""), head=head.get("ref", ""),
                       fork=(head.get("repo") or {}).get("full_name", "").lower() != repo.lower(),
                       created=pull.get("created_at") or "")

    def entry_repo(self, data):
        """The owner/repo of an issues entry."""
        return "/".join(data["repository_url"].rstrip("/").split("/")[-2:])

    def milestone(self, data):
        return Milestone(data["number"], data.get("title") or "", data.get("description") or "")

    def public(self, data):
        """Whether a repo answer is public; an internal repo is not."""
        return (data.get("visibility") or ("private" if data.get("private") else "public")) == "public"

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

    def person(self, data):
        """The login of a user answer; None for a bot."""
        found = data.get("login") or ""
        return None if data.get("type") == "Bot" or found.endswith("[bot]") or not found else found


def drafted(data):
    """Whether an API PR's title marks it a draft."""
    return (data.get("title") or "").startswith(DRAFT_PREFIX)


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
    """Calls of one host's API with one token; each author's permission and each repo's
    visibility is asked once."""

    def __init__(self, host, token):
        self.host, self.headers, self.permissions, self.visibility = host, host.headers(token), {}, {}

    def get(self, url, method="GET", data=None):
        """The decoded answer and its next page's URL, or None; data goes as the JSON body."""
        # Loaded at the first request: importers of this module stay off the network modules.
        import urllib.error
        import urllib.request
        headers = dict(self.headers, **({"Content-Type": "application/json"} if data is not None else {}))
        request = urllib.request.Request(url, headers=headers, method=method,
                                         data=None if data is None else json.dumps(data).encode())
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                data = json.load(response)
                link = re.search(r'<([^>]+)>;\s*rel="next"', response.headers.get("Link") or "")
        except urllib.error.HTTPError as error:
            try:
                detail = error.read().decode(errors="replace")
            except OSError:
                detail = ""
            error.close()
            raise HostError(f"{error.code} {error.reason} from {url}", error.code, detail) from error
        except (OSError, ValueError) as error:
            raise HostError(f"{url}: {error}") from error
        return data, link.group(1) if link else None

    def cli(self, command):
        """Runs the provider's CLI; raises HostError, its output the detail, where it fails."""
        try:
            run = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=TIMEOUT)
        except OSError as error:
            raise HostError(f"{command[0]} cannot run ({error.strerror})") from error
        except subprocess.TimeoutExpired as error:
            raise HostError(f"{command[0]} ran past {TIMEOUT}s") from error
        if run.returncode != 0:
            output = (run.stderr or run.stdout).strip()
            last = output.splitlines()[-1] if output else f"exited {run.returncode}"
            raise HostError(f"{shlex.join(command)}: {last}", detail=output)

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

    def edit_body(self, repo, number, edit):
        """Reads the item's body right before the write, writes edit(body) where it differs;
        whether it wrote."""
        issue = self.get(self.host.item_url(repo, number))[0]
        body = issue.get("body") or ""
        changed = edit(body)
        if changed == body:
            return False
        self.get(self.host.item_url(repo, number), "PATCH", {"body": changed})
        return True

    def create_pull(self, repo, head, base, title, body):
        """The Details of a new draft PR of head into base. A host refusing drafts gets a ready PR,
        its title opening with DRAFT_PREFIX."""
        data = {"head": head, "base": base, "title": title, "body": body, "draft": True}
        try:
            answer = self.get(self.host.pulls_url(repo), "POST", data)[0]
        except HostError as error:
            if not (error.status == 422 and self.host.refuses_drafts(error.detail)):
                raise
            answer = self.get(self.host.pulls_url(repo), "POST",
                              dict(data, draft=False, title=DRAFT_PREFIX + title))[0]
        return self.host.pull_details(repo, answer)

    def to_draft(self, details):
        """Returns the open PR to draft; a host refusing drafts gets DRAFT_PREFIX on its title.
        Whether the title took the prefix."""
        try:
            self.cli(self.host.draft_command(details.repo, details.number))
        except HostError as error:
            if not self.host.refuses_drafts(error.detail):
                raise
            self.set_title(details.repo, details.number, DRAFT_PREFIX + details.title)
            return True
        return False

    def set_milestone(self, repo, number, milestone):
        """Puts the PR or issue in the repo's milestone number."""
        self.get(self.host.item_url(repo, number), "PATCH", {"milestone": milestone})

    def set_title(self, repo, number, title):
        self.get(self.host.item_url(repo, number), "PATCH", {"title": title})

    def assign(self, repo, number, login):
        self.get(self.host.assignees_url(repo, number), "POST", {"assignees": [login]})

    def unassign(self, repo, number, login):
        self.get(self.host.assignees_url(repo, number), "DELETE", {"assignees": [login]})

    def set_base(self, repo, number, base):
        """Points the PR's base at the branch base."""
        self.get(self.host.pull_url(repo, number), "PATCH", {"base": base})

    def close_issue(self, repo, number):
        """Closes the issue as completed."""
        self.get(self.host.item_url(repo, number), "PATCH", {"state": "closed", "state_reason": "completed"})

    def sub_issues(self, repo, number):
        """The Details of the issue's sub-issues in their order."""
        return [self.host.details(self.host.entry_repo(data), data, None)
                for data in self.pages(self.host.sub_issues_url(repo, number))]

    def milestones(self, repo, state="all"):
        return [self.host.milestone(data) for data in self.pages(self.host.milestones_url(repo, state))]

    def milestone_issues(self, repo, number):
        """The Details of the open issues, no PR, of the repo's milestone number."""
        return [self.host.details(repo, data, None) for data in self.pages(self.host.milestone_issues_url(repo, number))
                if "pull_request" not in data]

    def open_issues(self, repo):
        """The Details of the repo's open issues, no PR."""
        return [self.host.details(repo, data, None) for data in self.pages(self.host.open_issues_url(repo))
                if "pull_request" not in data]

    def open_items(self, repo):
        """The Details of the repo's open issues and PRs; a PR's without its pulls entry."""
        return [self.host.details(repo, data, None) for data in self.pages(self.host.open_issues_url(repo))]

    def head_pulls(self, repo, branch):
        """The Details of the PRs of every state whose head is branch of repo itself, by number."""
        found = (self.host.pull_details(repo, data) for data in self.pages(self.host.head_pulls_url(repo, branch)))
        return sorted((pull for pull in found if not pull.fork and pull.head == branch), key=lambda pull: pull.number)

    def open_pulls(self, repo):
        """The Details of the repo's open PRs, forks' included."""
        return [self.host.pull_details(repo, data) for data in self.pages(self.host.open_pulls_url(repo))]

    def public(self, repo):
        """Whether repo is public."""
        if repo.lower() not in self.visibility:
            self.visibility[repo.lower()] = self.host.public(self.get(self.host.repo_url(repo))[0])
        return self.visibility[repo.lower()]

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

    @functools.cached_property
    def token_user(self):
        """The user answer of the token; {} for a token with no login."""
        try:
            return self.get(self.host.user_url())[0]
        except HostError as error:
            if error.status not in (403, 404):
                raise
            return {}

    @functools.cached_property
    def user(self):
        """The user's login: EPICYCLE_USER, else the token's; None for a bot's token and one with
        no login."""
        held = os.environ.get("EPICYCLE_USER", "").strip()
        return held or self.host.person(self.token_user)

    def opener_trusted(self, repo, author):
        """Whether author has write access in repo or is the token's own login, a bot's included."""
        return self.trusted(repo, author) or author.lower() == (self.token_user.get("login") or "").lower()


PROVIDERS = (GitHub(),)


def session_of(host):
    """A Session of host with its token; raises HostError without one."""
    token = host.token()
    if token is None:
        raise HostError(f"no {host.name} token; set GH_TOKEN or run gh auth login")
    return Session(host, token)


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
