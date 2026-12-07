"""The code host behind the status board, reached through its CLI.

The board, and `epc worktree list`'s PR column, rest on what GitHub, GitLab and Codeberg/Forgejo
share: a PR or MR, its draft state, labels, issues and a CLI. GitHub through `gh` is the one
provider.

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
# Seconds each call of the provider's CLI gets.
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


class GitHub:
    name = "GitHub"
    # An origin URL on github.com, https, ssh or scp-like, any user; the group is owner/repo.
    URL = re.compile(r"^(?:https://|ssh://)?(?:[^/@]+@)?github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")
    # API statuses meaning the token or the repo is wrong; a rate-limited 403 is none of them.
    FATAL = (401, 403, 404, 410, 422)

    def repo(self, url):
        """The owner/repo of a GitHub origin URL, or None."""
        match = self.URL.match(url)
        return match.group(1) if match else None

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
