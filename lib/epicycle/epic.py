"""epc epic refresh: rewrites an epic issue's lists, Features and Open items, between its two
`<!-- epc-lists -->` lines, keeping the rest of its body.

Features: the epic's sub-issues in order, each with the PRs of its branch, the PRs it already
lists staying; an entry naming a branch in place of an issue keeps its ordinal and its lines.
Open items: the other open issues of the epic's milestones, those whose description holds the
line `Epic: <owner>/<repo>#<n>`. An open item with an assignee ends in ` · needs you`. A public
epic lists no item of a private repo.

Usage: epc epic refresh <item> [-R <owner>/<repo>]
       sync_epics(ws) refreshes each epic an open milestone of ws's repos names.

Environment: those of epicycle.provider.
"""

import re
import sys
from pathlib import Path

from epicycle import body, config, items, layout, provider

MARKER = "<!-- epc-lists -->"
NEEDS_YOU = " · needs you"
EPIC_LINE = re.compile(r"\s*Epic:\s*(\S+)\s*")
FEATURE_LINE = re.compile(r"\s*-\s+Feature:\s*(\S+).*")
# A feature issue's title: `<branch>`: summary.
FEATURE_TITLE = re.compile(r"`([^`]+)`:")
ENTRY = re.compile(r"([0-9]+)\.\s+(.*)")
NESTED = re.compile(r"(\s+)-\s+(.*)")
# Text opening with an item, #<n>, <owner>/<repo>#<n> or its URL, then the end, a space or
# punctuation besides # and /; then the rest.
HEAD_ITEM = re.compile(r"((?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[0-9]+|https://\S+?/(?:pull|issues)/[0-9]+)"
                       r"(?![\w#/])(.*)")
# Statuses of an item the host has gone or never had.
GONE = (404, 410)


def reference(text, repo):
    """(owner/repo, number) of an item's name, a bare number of repo; None for other text."""
    try:
        _, named, number = provider.parse_name(text)
    except ValueError:
        return None
    return named or repo, number


def key(ref):
    return ref[0].lower(), ref[1]


def epics_named(description):
    """The (owner/repo, number) of each epic a milestone's description names."""
    found = (EPIC_LINE.fullmatch(line) for line in description.replace("\r\n", "\n").split("\n"))
    refs = (reference(match.group(1), None) for match in found if match)
    return [ref for ref in refs if ref and ref[0]]


def feature_names(pull, issue):
    """Whether the PR's Feature line names issue."""
    for line in pull.body.replace("\r\n", "\n").split("\n"):
        match = FEATURE_LINE.fullmatch(line)
        if match:
            ref = reference(match.group(1), pull.repo)
            return ref is not None and key(ref) == issue.key
    return False


def feature_pulls(session, issue, repos):
    """The PRs of issue's branch belonging to it: an open PR while the issue is open, any PR
    whose Feature line names it."""
    match = FEATURE_TITLE.match(issue.title)
    if not match or not session.trusted(issue.repo, issue.author):
        return []
    found = []
    for repo in repos:
        for pull in session.head_pulls(repo, match.group(1)):
            if (pull.state in ("open", "draft") and issue.state == "open"
                    or session.trusted(repo, pull.author) and feature_names(pull, issue)):
                found.append(pull)
    return found


class Refresh:
    """The lists of one epic: the host's items, and the edit putting them in its body."""

    def __init__(self, session, epic, repos):
        self.session, self.epic, self.notes = session, epic, []
        self.public = session.public(epic.repo)
        self.known = {}
        subs = [sub for sub in session.sub_issues(epic.repo, epic.number) if sub.key != epic.key]
        self.subs = [sub.key for sub in subs]
        self.pulls = {}
        for sub in subs:
            pulls = feature_pulls(session, sub, repos)
            self.pulls[sub.key] = [pull.key for pull in pulls]
            self.remember(pulls)
        self.remember(subs)
        listed = {epic.key, *self.subs}
        self.open_items = []
        for repo in repos:
            for milestone in session.milestones(repo):
                if epic.key not in map(key, epics_named(milestone.description)):
                    continue
                for issue in sorted(session.milestone_issues(repo, milestone.number), key=lambda item: item.number):
                    if issue.key not in listed:
                        listed.add(issue.key)
                        self.open_items.append(issue.key)
                        self.remember([issue])

    def remember(self, found):
        for item in found:
            self.known[item.key] = item

    def item(self, ref):
        """The Details of ref; None for one the host has gone or never had."""
        if key(ref) not in self.known:
            try:
                self.known[key(ref)] = self.session.details(*ref)
            except provider.HostError as error:
                if error.status not in GONE:
                    raise
                self.known[key(ref)] = None
        return self.known[key(ref)]

    def note(self, ref, why):
        name = self.known[key(ref)].reference if self.known.get(key(ref)) else f"{ref[0]}#{ref[1]}"
        note = f"{name} left out of {self.epic.reference}: {why}"
        if note not in self.notes:
            self.notes.append(note)

    def shown(self, ref):
        """Whether the epic may list ref; notes one it leaves out."""
        if not self.public or self.session.public(ref[0]):
            return True
        self.note(ref, "an item of a private repo in a public issue")
        return False

    def line(self, ref, rest=""):
        """ref as the epic's body names it, then rest, marked where it needs the user."""
        item = self.item(ref)
        name = f"#{item.number}" if item.repo.lower() == self.epic.repo.lower() else item.reference
        return name + rest + (NEEDS_YOU if item.state in ("open", "draft") and item.assignees else "")

    def nested(self, lines, width, added=()):
        """The nested lines of an entry, each PR named again and shown or left out, then added."""
        out, held = [], set()
        for line in lines:
            match = NESTED.fullmatch(line)
            named = match and HEAD_ITEM.fullmatch(match.group(2).replace(NEEDS_YOU, "").strip())
            ref = named and not named.group(2) and reference(named.group(1), self.epic.repo)
            if not ref or self.item(ref) is None:
                out.append(line)
            elif key(ref) not in held:
                held.add(key(ref))
                if self.shown(ref):
                    out.append(" " * width + "- " + self.line(ref))
        for ref in added:
            if key(ref) not in held and self.shown(ref):
                held.add(key(ref))
                out.append(" " * width + "- " + self.line(ref))
        return out

    def features(self, text):
        """The Features list, from the one text holds and the host's items."""
        fixed, listed = [], {}
        for ordinal, head, lines in entries(text):
            match = HEAD_ITEM.match(head.replace(NEEDS_YOU, ""))
            ref = match and reference(match.group(1), self.epic.repo)
            if not ref:
                fixed.append((ordinal, head, lines))
            elif key(ref) not in listed:
                listed[key(ref)] = match.group(2).rstrip(), lines
                if key(ref) not in self.subs:
                    self.note(ref, "no longer a sub-issue")
        queue = [ref for ref in self.subs if self.shown(ref)]
        out, ordinal = [], 0
        while queue or fixed:
            ordinal += 1
            width = len(f"{ordinal}. ")
            due = next((entry for entry in fixed if entry[0] <= ordinal), None)
            if due or not queue:
                entry = due or fixed[0]
                fixed.remove(entry)
                out += [f"{ordinal}. {entry[1]}", *self.nested(entry[2], width)]
            else:
                ref = queue.pop(0)
                rest, lines = listed.get(ref, ("", []))
                out += [f"{ordinal}. {self.line(ref, rest)}", *self.nested(lines, width, self.pulls[ref])]
        return out

    def edit(self, text):
        """The body text with the epic's lists between its markers."""
        try:
            inside = body.marked(text, MARKER) or ""
            features = self.features(inside)
            opened = ["- " + self.line(ref) for ref in self.open_items if self.shown(ref)]
            lists = ["## Features", "", *features, *([""] if features else []), "## Open items", "", *opened]
            return body.put_marked(text, MARKER, "\n".join(body.trimmed(lists)))
        except ValueError as error:
            raise items.Failure(f"{self.epic.reference}: {error}") from None


def entries(text):
    """(ordinal, head, nested lines) of each entry of the Features section of text."""
    out, inside = [], False
    for line in text.replace("\r\n", "\n").split("\n"):
        if body.HEADING.match(line):
            inside = line.lstrip("#").strip() == "Features"
            continue
        if not inside:
            continue
        match = ENTRY.fullmatch(line)
        if match:
            out.append((int(match.group(1)), match.group(2).rstrip(), []))
        elif out and line.strip() and line[:1].isspace():
            out[-1][2].append(line.rstrip())
    return out


def refresh(session, repo, number, repos, out=sys.stdout):
    """Rewrites the lists of the epic issue repo#number; repos: those whose PRs and milestones
    count. Prints a line saying whether it wrote."""
    epic = session.details(repo, number)
    if epic.kind != "issue":
        raise items.Failure(f"{epic.reference} is a PR; an epic is an issue")
    lists = Refresh(session, epic, [repo, *(other for other in repos if other.lower() != repo.lower())])
    written = session.edit_body(repo, number, lists.edit)
    for note in lists.notes:
        print(note, file=out)
    print(f"{epic.reference} {'refreshed' if written else 'already current'}", file=out)


def workspace_repos(root, host):
    """The owner/repo of each repo of the workspace at root that host serves."""
    if root is None:
        return []
    found = (provider.provider(config.origin(entry)) for entry in config.load_workspace(root).repos.values())
    return [repo for served, repo in found if served is host]


def session_of(host):
    token = host.token()
    if token is None:
        raise items.Failure(f"no {host.name} token; set GH_TOKEN or run gh auth login")
    return provider.Session(host, token)


def main(text, repo_option=None, cwd=".", out=sys.stdout):
    """epc epic refresh; the exit status."""
    host, repo, number = items.resolve(text, repo_option, cwd)
    session = session_of(host)
    try:
        refresh(session, repo, number, workspace_repos(layout.find_workspace(Path(cwd)), host), out)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    return 0


def sync_epics(ws, out=sys.stdout):
    """Refreshes, once each, the epic each open milestone of ws's repos names; the failures."""
    failed = []
    for host in provider.PROVIDERS:
        repos = workspace_repos(ws.root, host)
        if not repos:
            continue
        try:
            session = session_of(host)
        except items.Failure as error:
            print(f"epc: skipped the epics' lists of {host.name}: {error}", file=out)
            continue
        failed += sync_host(session, repos, out)
    return failed


def sync_host(session, repos, out):
    """Refreshes, once each, the epic each open milestone of repos names; the failures."""
    failed, epics = [], []
    for repo in repos:
        try:
            for milestone in session.milestones(repo, "open"):
                epics += [ref for ref in epics_named(milestone.description) if key(ref) not in map(key, epics)]
        except provider.HostError as error:
            failed.append(f"the milestones of {repo}: {error}; rerun epc sync")
    for epic_repo, number in epics:
        try:
            refresh(session, epic_repo, number, repos, out)
        except (provider.HostError, items.Failure) as error:
            failed.append(f"{epic_repo}#{number}: {error}; rerun epc epic refresh {epic_repo}#{number}")
    return failed
