"""Waits for a change to a feature's PRs or the action-needed issues on the code host, prints one
line per changed item and exits 0.

At the start it reads the open action-needed issues, then the PRs: the issues set the scope,
every issue when that read retried, and each read before the first retry sets its items' start
state. After a retried start read, it reads the labelled issues again before the first poll and
narrows the scope to them once that poll succeeds. It polls the repo's PRs and issues the host
stamped (updated_at) at or after the window's start, a minute before the start or --since if
earlier, sending the last ETag; a 304 costs no rate limit. An in-scope item in an answer counts
as changed when it was updated at or after --since, or when its content differs from its start
state: state, draft, labels, comment count, title or updated_at. The interval starts at 30 s
and lengthens while nothing changes, to 5 min after an hour; there is no time limit. Network
errors, server errors and rate limits are retried; a refused token or an unknown repo exits 1.

Usage: epc watch --pr [<repo>#]<n>... [--since <time>]   a bare <n> names a PR of the checkout
holding the current directory, <repo>#<n> one of the workspace's repo <repo>; each repo named
is polled, a line of several naming its repo; <time> is ISO 8601, UTC unless it names an offset

Environment: those of epicycle.provider.
"""

import datetime
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.request

from epicycle import provider

START = 30
CEILING = 300
# Seconds without a change until the interval reaches CEILING.
RAMP = 3600
# Seconds one request gets.
TIMEOUT = 20
# Seconds the poll reaches back before the start: a local clock running ahead of the host's.
MARGIN = 60
# The host's time format.
STAMP = "%Y-%m-%dT%H:%M:%SZ"


class Refused(Exception):
    """The host refused the request for good."""


def interval(idle):
    """Seconds to the next poll after idle seconds without a change: START rising linearly to
    CEILING at RAMP."""
    return min(CEILING, START + (CEILING - START) * idle / RAMP)


def stamp(text):
    """The ISO 8601 time text in the host's format, UTC; a time without an offset is UTC."""
    moment = datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.astimezone(datetime.timezone.utc).strftime(STAMP)


def fetch(host, url, headers, etag=None):
    """The decoded answer and its ETag; None for the answer on a 304."""
    request = urllib.request.Request(url, headers=headers)
    if etag:
        request.add_header("If-None-Match", etag)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return json.load(response), response.headers.get("ETag")
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 304:
            return None, etag
        if host.refused(error.code, error.headers):
            raise Refused(f"{error.code} {error.reason} from {url}") from error
        raise


class Watched:
    """A repo the watcher polls.

    host, repo, headers  its provider, its name there and the request headers
    prs                  the numbers of its PRs in scope
    issues               the labelled issues in scope; every_issue: every issue is
    start                number -> the item's start state
    """

    def __init__(self, host, repo, headers, prs):
        self.host, self.repo, self.headers, self.prs = host, repo, headers, set(prs)
        self.issues, self.every_issue, self.start, self.etag, self.fresh = set(), False, {}, None, None

    def scoped(self, item):
        if item.kind == "pr":
            return item.number in self.prs
        return self.every_issue or provider.LABEL in item.labels or item.number in self.issues


def watch(host, repo, headers, prs, window, **options):
    """Polls repo's items updated at or after window until an item of prs, or an issue labelled
    provider.LABEL, changes or is updated at or after since; returns the changed items. options go
    to watch_repos."""
    return [item for _, item in watch_repos([Watched(host, repo, headers, prs)], window, **options)]


def watch_repos(watched, window, *, since=None, sleep=time.sleep, clock=time.monotonic, schedule=interval,
                err=sys.stderr):
    """Polls each Watched repo's items updated at or after window until an item of its prs, or an
    issue labelled provider.LABEL, changes or is updated at or after since; returns (Watched, item)
    of each changed item."""
    began = clock()
    errors = 0

    def get(target, url, etag=None):
        nonlocal errors
        failing = False
        while True:
            try:
                return fetch(target.host, url, target.headers, etag)
            except (OSError, http.client.HTTPException, ValueError) as error:
                if not failing:
                    print(f"epc watch: retrying after {error}", file=err)
                failing = True
                errors += 1
                sleep(schedule(clock() - began))

    def read_labelled(target):
        return [item for item in map(target.host.item, get(target, target.host.labelled_url(target.repo))[0])
                if item.kind == "issue"]

    for target in watched:
        # A read at or after the first retry may postdate a change: its items keep no start state, so
        # any in-scope answer holding them is a change.
        before = errors
        labelled = read_labelled(target)
        target.issues = {item.number for item in labelled}
        # The label may have left an issue while the list was failing: every issue is in scope.
        target.every_issue = errors > before
        target.start = {item.number: item for item in labelled} if errors == before else {}
        for number in sorted(target.prs):
            item = target.host.item(get(target, target.host.item_url(target.repo, number))[0])
            if errors == before:
                target.start[item.number] = item

    def changed(target, item):
        return (since is not None and item.updated >= since) or target.start.get(item.number) != item

    while True:
        found = []
        for target in watched:
            if target.every_issue:
                # The poll after this read holds every issue whose label left before it.
                target.fresh = {item.number for item in read_labelled(target)}
            body, target.etag = get(target, target.host.issues_url(target.repo, window), target.etag)
            if body is not None:
                found += [(target, item) for item in map(target.host.item, body)
                          if target.scoped(item) and changed(target, item)]
            if target.every_issue:
                target.issues, target.every_issue = target.fresh, False
        if found:
            return found
        sleep(schedule(clock() - began))


# A --pr value: [<repo>#]<n>.
PR = re.compile(r"(?:([^#\s]+)#)?([0-9]+)")


def origins(prs, checkout, workspace):
    """origin URL -> the PR numbers of each repo the --pr values prs name: a bare number the
    checkout's, at checkout; <repo># the workspace's repo, workspace a layout.Workspace."""
    out = {}
    for text in prs:
        match = PR.fullmatch(text.strip())
        if not match:
            raise ValueError(f"--pr takes [<repo>#]<n>: {text!r}")
        name, number = match.group(1), int(match.group(2))
        if name is None:
            if checkout is None:
                raise ValueError(f"the bare number {number} names the PR of the checkout holding the current "
                                 f"directory; run in a checkout, or name the repo: <repo>#{number}")
            url = provider.origin_url(checkout)
        elif workspace is None:
            raise ValueError(f"{text} names a repo of a workspace; run in one")
        elif name not in workspace.repos:
            raise ValueError(f"the workspace holds no repo {name}; it holds {', '.join(workspace.repos) or 'none'}")
        else:
            url = workspace.repos[name].get("remotes", {}).get("origin", "")
        out.setdefault(url, set()).add(number)
    return out


def main(prs, checkout=None, workspace=None, since=None, out=sys.stdout, err=sys.stderr, **options):
    """Watches the PRs the --pr values prs name and the labelled issues of each of their repos (see
    origins), counting each updated at or after since (the host's format) as changed; the exit
    status. options go to watch_repos."""
    try:
        named = origins(prs, checkout, workspace)
    except ValueError as error:
        print(f"epc watch: {error}", file=err)
        return 1
    watched = []
    for url, numbers in named.items():
        host, repo = provider.provider(url)
        if host is None:
            print(f"epc watch: the origin, {url or 'unset'}, is on a host epc has no watcher for; "
                  "read the PRs and issues at the session's start", file=err)
            return 1
        token = host.token()
        if token is None:
            print(f"epc watch: no {host.name} token; set GH_TOKEN or run gh auth login", file=err)
            return 1
        watched.append(Watched(host, repo, host.headers(token), numbers))
    window = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=MARGIN)).strftime(STAMP)
    if since is not None:
        window = min(window, since)
    try:
        changed = watch_repos(watched, window, since=since, err=err, **options)
    except Refused as error:
        print(f"epc watch: {error}", file=err)
        return 1
    for target, item in changed:
        print(f"{target.repo} {item}" if len(watched) > 1 else item, file=out)
    return 0
