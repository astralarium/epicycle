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

Usage: epc watch --pr <n> [--pr <n> …] [--since <time>]   in the checkout whose origin holds
the PRs; <time> is ISO 8601, UTC unless it names an offset

Environment: those of epicycle.provider.
"""

import datetime
import http.client
import json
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


def watch(host, repo, headers, prs, window, *, since=None, sleep=time.sleep, clock=time.monotonic,
          schedule=interval, err=sys.stderr):
    """Polls repo's items updated at or after window until an item of prs, or an issue labelled
    provider.LABEL, changes or is updated at or after since; returns the changed items."""
    began = clock()
    errors = 0

    def get(url, etag=None):
        nonlocal errors
        failing = False
        while True:
            try:
                return fetch(host, url, headers, etag)
            except (OSError, http.client.HTTPException, ValueError) as error:
                if not failing:
                    print(f"epc watch: retrying after {error}", file=err)
                failing = True
                errors += 1
                sleep(schedule(clock() - began))

    def read_labelled():
        return [item for item in map(host.item, get(host.labelled_url(repo))[0]) if item.kind == "issue"]

    # A read at or after the first retry may postdate a change: its items keep no start state, so
    # any in-scope answer holding them is a change.
    labelled = read_labelled()
    issues = {item.number for item in labelled}
    # The label may have left an issue while the list was failing: every issue is in scope.
    every_issue = bool(errors)
    start = {item.number: item for item in labelled} if not errors else {}
    for number in sorted(prs):
        item = host.item(get(host.item_url(repo, number))[0])
        if not errors:
            start[item.number] = item

    def scoped(item):
        if item.kind == "pr":
            return item.number in prs
        return every_issue or provider.LABEL in item.labels or item.number in issues

    def changed(item):
        return (since is not None and item.updated >= since) or start.get(item.number) != item

    url = host.issues_url(repo, window)
    etag = None
    while True:
        if every_issue:
            # The poll after this read holds every issue whose label left before it.
            fresh = {item.number for item in read_labelled()}
        body, etag = get(url, etag)
        if body is not None:
            found = [item for item in map(host.item, body) if scoped(item) and changed(item)]
            if found:
                return found
        if every_issue:
            issues, every_issue = fresh, False
        sleep(schedule(clock() - began))


def main(root, prs, since=None, out=sys.stdout, err=sys.stderr, **options):
    """Watches the PRs prs and the labelled issues of root's origin, counting each updated at or
    after since (the host's format) as changed; the exit status. options go to watch."""
    url = provider.origin_url(root)
    host, repo = provider.provider(url)
    if host is None:
        print(f"epc watch: the origin, {url or 'unset'}, is on a host epc has no watcher for; "
              "read the PRs and issues at the session's start", file=err)
        return 1
    token = host.token()
    if token is None:
        print(f"epc watch: no {host.name} token; set GH_TOKEN or run gh auth login", file=err)
        return 1
    window = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=MARGIN)).strftime(STAMP)
    if since is not None:
        window = min(window, since)
    try:
        changed = watch(host, repo, host.headers(token), set(prs), window, since=since, err=err, **options)
    except Refused as error:
        print(f"epc watch: {error}", file=err)
        return 1
    for item in changed:
        print(item, file=out)
    return 0
