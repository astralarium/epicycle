"""The code host behind the status board, reached through its CLI.

The board rests on what GitHub, GitLab and Codeberg/Forgejo share: a PR or MR, its draft
state, labels, issues and a CLI. GitHub through `gh` is the one provider.
"""

import re
import shlex
import subprocess

LABEL = "action-needed"
LABEL_COLOR = "d93f0b"
LABEL_DESCRIPTION = "An item of the user's is pending"
# Seconds the provider's CLI gets to create the label.
TIMEOUT = 30


class GitHub:
    name = "GitHub"
    # An origin URL on github.com, https, ssh or scp-like, any user; the group is owner/repo.
    URL = re.compile(r"^(?:https://|ssh://)?(?:[^/@]+@)?github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")

    def repo(self, url):
        """The owner/repo of a GitHub origin URL, or None."""
        match = self.URL.match(url)
        return match.group(1) if match else None

    def label_command(self, repo):
        return ["gh", "label", "create", LABEL, "--force", "--repo", repo,
                "--color", LABEL_COLOR, "--description", LABEL_DESCRIPTION]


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
