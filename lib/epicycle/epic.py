"""epc epic refresh: rewrites an epic issue's lists, Features and Open items, between its two
`<!-- epc-lists -->` lines, keeping the rest of its body.

Features: the epic's sub-issues in order, each with its repo's PRs of its branch, the PRs it
already lists staying; then the patches, features without an issue: each open PR of a core author whose
body holds the line `Epic: #<n>`, `Epic: <owner>/<repo>#<n>` in another repo, naming the epic and
that belongs to no sub-issue and holds no Closes or Feature line (membership.feature_named). A
line naming a repo the host cannot find counts for none. An entry naming a branch in place of an
issue, or a patch's PR, keeps its ordinal and its lines; a patch's PR belonging to a sub-issue is
listed under it alone, its entry dropped with a note. A ready PR reads
`<PR> ready after <base PR>` while the PR of the branch it merges into is open.
Open items: the other open issues of the epic's milestones, those whose description holds the
line `Epic: <owner>/<repo>#<n>`. A public epic lists no item of a private repo.
An empty Features reads `Nothing yet.`; an empty Open items `Nothing open.`.

Statuses, best effort: an epic turns In progress once a feature started, its Backlog features
then Todo; once every feature merged and no patch is open, the epic issue closes as completed,
which the host shows as Done; a Done epic holding an open feature reopens In progress.

Usage: epc epic refresh <item> [-R <owner>/<repo>]
       sync_host(session, repos, touched, out) refreshes the epics a merge touched, naming each
       other one whose lists differ.

Environment: those of epicycle.provider.
"""

import re
import sys
from pathlib import Path

from epicycle import body, config, items, layout, provider
from epicycle.membership import belongs, feature_named, key, reference

MARKER = "<!-- epc-lists -->"
EPIC_LINE = re.compile(r"\s*Epic:\s*(\S+)\s*")
# A patch's PR body line naming its epic.
PULL_EPIC_LINE = re.compile(r"\s*(?:-\s+)?Epic:\s*(\S+).*")
# A feature issue's title: `<branch>`: summary.
FEATURE_TITLE = re.compile(r"`([^`]+)`:")
ENTRY = re.compile(r"([0-9]+)\.\s+(.*)")
NESTED = re.compile(r"(\s+)-\s+(.*)")
# Text opening with an item, #<n>, <owner>/<repo>#<n> or its URL, then the end, a space or
# punctuation besides # and /; then the rest.
HEAD_ITEM = re.compile(r"((?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[0-9]+|https://\S+?/(?:pull|issues)/[0-9]+)"
                       r"(?![\w#/])(.*)")
# The rest of a PR's line the lists write: its status, a ready PR's.
STATUS = re.compile(r"\s+ready(?:\s+after\s+\S+)?\s*")
# Statuses of an item the host has gone or never had.
GONE = (404, 410)
# The statuses of a feature started; of one ended.
STARTED = ("In progress", "In review", "Done")
ENDED = ("Done", "Not planned", "Duplicate")


def epics_named(description):
    """The (owner/repo, number) of each epic a milestone's description names."""
    found = (EPIC_LINE.fullmatch(line) for line in description.replace("\r\n", "\n").split("\n"))
    refs = (reference(match.group(1), None) for match in found if match)
    return [ref for ref in refs if ref and ref[0]]


def pull_lines(session, pull):
    """The (owner/repo, number) each line `Epic:` of pull's body names, pull a core author's PR of its
    repo's own branch; else none."""
    if pull.kind != "pr" or pull.fork or not session.trusted(pull.repo, pull.author):
        return []
    found = (PULL_EPIC_LINE.fullmatch(line) for line in pull.body.replace("\r\n", "\n").split("\n"))
    return [ref for ref in (reference(match.group(1), pull.repo) for match in found if match) if ref]


def milestone_epics(session, repos):
    """Yields the key of each epic the open milestones of repos name, repo by repo, so a test for one
    key reads no repo past the first naming it; a repo the host cannot find names none."""
    for repo in {repo.lower(): repo for repo in repos}.values():
        try:
            milestones = session.milestones(repo, "open")
        except provider.HostError as error:
            if error.status not in GONE:
                raise
            continue
        for milestone in milestones:
            yield from map(key, epics_named(milestone.description))


def pull_epics(session, pull):
    """The epics pull_lines names that an open milestone of the epic's repo or of pull's repo names."""
    refs = pull_lines(session, pull)
    if not refs:
        return []
    named = set(milestone_epics(session, [pull.repo, *(ref[0] for ref in refs)]))
    return [ref for ref in refs if key(ref) in named]


def names_epic(session, pull, epic):
    """Whether pull is a patch of epic: a line of pull_lines names it."""
    return epic.key in map(key, pull_lines(session, pull))


def start(session, epic, subs, out=sys.stdout):
    """Moves the epic, an issue's Details, to In progress, reopening a Done one and printing the
    reopen, then its sub-issues subs at Backlog to Todo. Best effort: a refused reopen retries at
    the next refresh."""
    if epic.status == "Done":
        try:
            started = session.reopen(epic, "In progress")
        except provider.HostError:
            return
        if epic.state == "closed":
            print(f"{epic.reference} reopened: a feature of it is open", file=out)
    else:
        started = session.advance(epic, "In progress") or epic.status == "In progress"
    if started:
        for sub in subs:
            if sub.status == "Backlog":
                session.advance(sub, "Todo")


def advance(session, epic, subs, patches, out=sys.stdout):
    """Moves the epic's status by its sub-issues subs and its open patches: closed as completed,
    which the host shows as Done, once each sub-issue ended and one merged, no patch open,
    printing the close; else In progress once one started or a patch is open, a Done epic
    reopening (epic.start). Best effort: a refused close retries at the next refresh."""
    if not epic.status:
        return
    if subs and not patches and all(sub.status in ENDED for sub in subs) and any(sub.status == "Done" for sub in subs):
        if epic.state == "open":
            try:
                session.close_issue(epic.repo, epic.number)
            except provider.HostError:
                return
            print(f"{epic.reference} closed: its features merged", file=out)
    elif patches or any(sub.status in STARTED for sub in subs):
        start(session, epic, subs, out)


def feature_pulls(session, issue):
    """The PRs of issue's branch in its repo belonging to it, as membership.belongs gives."""
    match = FEATURE_TITLE.match(issue.title)
    if not match or not session.trusted(issue.repo, issue.author):
        return []
    return [pull for pull in session.head_pulls(issue.repo, match.group(1)) if belongs(session, pull, issue)]


class Refresh:
    """The lists of one epic: the host's items, and the edit putting them in its body."""

    def __init__(self, session, epic, repos):
        self.session, self.epic, self.notes = session, epic, []
        self.public = session.public(epic.repo)
        self.known = {}
        subs = [sub for sub in session.sub_issues(epic.repo, epic.number) if sub.key != epic.key]
        self.subs, self.sub_items = [sub.key for sub in subs], subs
        self.pulls = {}
        for sub in subs:
            pulls = feature_pulls(session, sub)
            self.pulls[sub.key] = [pull.key for pull in pulls]
            self.remember(pulls)
        self.remember(subs)
        listed = {epic.key, *self.subs}
        self.patches, self.claimed = [], {pull for pulls in self.pulls.values() for pull in pulls}
        for repo in repos:
            patches = [pull for pull in session.open_pulls(repo) if pull.key not in self.claimed
                       and feature_named(pull) is None and names_epic(session, pull, epic)]
            self.patches += [pull.key for pull in patches]
            self.remember(patches)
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
        """ref as the epic's body names it, then rest."""
        item = self.item(ref)
        name = f"#{item.number}" if item.repo.lower() == self.epic.repo.lower() else item.reference
        return name + rest

    def status(self, ref):
        """The status a ready PR's line ends in: ` ready after <base PR>` while the PR of the branch
        it merges into is open, else empty; the host shows each PR's draft or ready state."""
        item = self.item(ref)
        if item is None or item.kind != "pr" or item.state != "open":
            return ""
        base = items.base_pull(self.session, item)
        if base is None:
            return ""
        self.remember([base])
        return f" ready after {self.line(base.key)}"

    def nested(self, lines, width, added=()):
        """The nested lines of an entry, each PR named again with its status and shown or left out,
        then added."""
        out, held = [], set()
        for line in lines:
            match = NESTED.fullmatch(line)
            named = match and HEAD_ITEM.fullmatch(match.group(2).strip())
            ref = named and (not named.group(2) or STATUS.fullmatch(named.group(2))) \
                and reference(named.group(1), self.epic.repo)
            if not ref or self.item(ref) is None:
                out.append(line)
            elif key(ref) not in held:
                held.add(key(ref))
                if self.shown(ref):
                    out.append(" " * width + "- " + self.line(ref, self.status(ref)))
        for ref in added:
            if key(ref) not in held and self.shown(ref):
                held.add(key(ref))
                out.append(" " * width + "- " + self.line(ref, self.status(ref)))
        return out

    def features(self, text):
        """The Features list, from the one text holds and the host's items."""
        fixed, listed = [], {}
        for ordinal, head, lines in entries(text):
            match = HEAD_ITEM.match(head)
            ref = match and reference(match.group(1), self.epic.repo)
            if not ref:
                fixed.append((ordinal, head, lines))
            elif key(ref) not in listed:
                listed[key(ref)] = match.group(2).rstrip(), lines
                if key(ref) in self.claimed:
                    self.note(ref, "listed under its feature issue")
                if key(ref) in self.subs or key(ref) in self.claimed:
                    continue
                found = self.item(ref)
                if found is not None and found.kind == "pr" and names_epic(self.session, found, self.epic):
                    rest = match.group(2).rstrip()
                    fixed.append((ordinal, self.line(ref, self.status(ref)) if not rest or STATUS.fullmatch(rest)
                                  else head, lines))
                elif found is not None and found.kind == "pr" and found.fork:
                    self.note(ref, "a fork's PR")
                elif found is not None and found.kind == "pr" and not self.session.trusted(found.repo, found.author):
                    self.note(ref, "a PR by an author outside the core trust level")
                elif found is not None and found.kind == "pr":
                    self.note(ref, "a PR with no Epic line naming the epic")
                else:
                    self.note(ref, "no longer a sub-issue")
        queue = [ref for ref in self.subs + [patch for patch in self.patches if patch not in listed]
                 if self.shown(ref)]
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
                out += [f"{ordinal}. {self.line(ref, rest + self.status(ref))}",
                        *self.nested(lines, width, self.pulls.get(ref, ()))]
        return out

    def edit(self, text):
        """The body text with the epic's lists between its markers."""
        try:
            inside = body.marked(text, MARKER) or ""
            features = self.features(inside)
            opened = ["- " + self.line(ref) for ref in self.open_items if self.shown(ref)]
            lists = ["## Features", "", *(features or [body.EMPTY_LIST]), "", "## Open items", "",
                     *(opened or [body.EMPTY_AGAIN])]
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


class Misdirected(items.Failure):
    """A refusal of the item a milestone's Epic line names: a PR, or an issue an author outside the
    core trust level opened. The message ends in its one fix."""


def epic_issue(session, repo, number):
    """The Details of the epic repo#number; refuses a PR and an issue an author outside the core
    trust level opened."""
    epic = session.details(repo, number)
    if epic.kind != "issue":
        raise Misdirected(f"{epic.reference} is a PR; an epic is an issue; name an issue as the epic")
    if not session.trusted(repo, epic.author):
        raise Misdirected(f"{epic.reference} {epic.kind} {epic.state} {epic.author}: opened by an author "
                          "outside the core trust level; name an issue you or a writer opened as the epic")
    return epic


def refresh(session, repo, number, repos, out=sys.stdout):
    """Rewrites the lists of the epic issue repo#number; repos: those whose PRs and milestones
    count. Prints a line saying whether it wrote."""
    epic = epic_issue(session, repo, number)
    lists = Refresh(session, epic, [repo, *(other for other in repos if other.lower() != repo.lower())])
    written = session.edit_body(repo, number, lists.edit)
    for note in lists.notes:
        print(note, file=out)
    print(f"{epic.reference} {'refreshed' if written else 'already current'}", file=out)
    advance(session, epic, lists.sub_items, lists.patches, out)


def workspace_repos(root, host):
    """The owner/repo of each repo of the workspace at root that host serves."""
    return served_repos(workspace_names(root, host))


def served_repos(names):
    """The owner/repo of each repo of names, a workspace_names result, on its host."""
    return [repo for repo in (names or {}).values() if repo]


def workspace_names(root, host):
    """name -> owner/repo of each repo of the workspace at root, None for one on another host; None
    outside a workspace."""
    if root is None:
        return None
    found = ((name, provider.provider(config.origin(entry)))
             for name, entry in config.load_workspace(root).repos.items())
    return {name: served[1] if served[0] is host else None for name, served in found}


def main(text, repo_option=None, cwd=".", out=sys.stdout):
    """epc epic refresh; the exit status."""
    host, repo, number = items.resolve(text, repo_option, cwd)
    try:
        session = provider.session_of(host)
        refresh(session, repo, number, workspace_repos(layout.find_workspace(Path(cwd)), host), out)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    return 0


def stale(session, repo, number, repos):
    """Whether the lists of the epic issue repo#number differ from the host's items, writing nothing;
    repos as for refresh."""
    epic = epic_issue(session, repo, number)
    lists = Refresh(session, epic, [repo, *(other for other in repos if other.lower() != repo.lower())])
    return body.normalised(lists.edit(epic.body)) != body.normalised(epic.body)


def sync_host(session, repos, touched, out):
    """Refreshes, once each, the epics of touched, (owner/repo, number) each, then names each other
    epic an open milestone of repos names whose lists differ, with its refresh; the failures."""
    failed, epics = [], [ref for index, ref in enumerate(touched) if key(ref) not in map(key, touched[:index])]
    for repo in repos:
        try:
            for milestone in session.milestones(repo, "open"):
                epics += [ref for ref in epics_named(milestone.description) if key(ref) not in map(key, epics)]
        except provider.HostError as error:
            failed.append(f"the milestones of {repo}: {error}; run `epc sync` again")
    refreshed = set(map(key, touched))
    for epic_repo, number in epics:
        rerun = f"epc epic refresh {epic_repo}#{number}"
        try:
            if key((epic_repo, number)) in refreshed:
                refresh(session, epic_repo, number, repos, out)
            elif stale(session, epic_repo, number, repos):
                print(f"{epic_repo}#{number}: its lists differ from the host's items; run `{rerun}`",
                      file=out, flush=True)
        except provider.HostError as error:
            failed.append(f"{epic_repo}#{number}: {error}; run `{rerun}` again")
        except items.Failure as error:
            failed.append(str(error))
    return failed
