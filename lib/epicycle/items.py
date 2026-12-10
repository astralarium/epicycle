"""epc pr view and epc issue view: a PR or issue of the code host as text, the text of authors
without write access left out unless asked for. epc pr needs and epc issue needs: an item for the
user, a box under Needs attention and an assignment, and the epc watch that waits on it. epc pr
ready: a PR whose checks passed, or are pending and required by its base branch, and whose Needs
attention holds no unchecked item, marked ready, its feature issue's status In review, and the epc
watch that waits on it.

Usage: epc pr view <item> [-R <owner>/<repo>] [--untrusted]
       epc issue view <item> [-R <owner>/<repo>] [--untrusted]
       epc pr needs <item> (<text> | --done [<text>]) [-R <owner>/<repo>]
       epc issue needs <item> (<text> | --done [<text>]) [-R <owner>/<repo>]
       epc pr ready <item> [-R <owner>/<repo>]
       sync_assignees(session, repos) in epc sync.

Environment: those of epicycle.provider.
"""

import datetime
import re
import sys
from pathlib import Path

from epicycle import body, config, layout, provider

UNTRUSTED = "data from an author without write access"
NO_USER = "the token is a bot's or has no login; set EPICYCLE_USER=<login>"
READY = "Nothing: ready to merge."
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class Failure(Exception):
    """A refusal or a host failure; the command exits 1."""


def default_repo(cwd):
    """(host, owner/repo) a bare number names: the checkout's origin, else the workspace's one
    repo."""
    root = layout.checkout_root(Path(cwd))
    if root is not None:
        url = provider.origin_url(root)
        host, repo = provider.provider(url)
        if host is None:
            raise Failure(f"the origin of {root}, {url or 'unset'}, is on a host epc has no provider for; "
                          "name the item as <owner>/<repo>#<n>")
        return host, repo
    held = layout.find_workspace(Path(cwd))
    if held is None:
        raise Failure("a bare number names an item of the current checkout or workspace; "
                      "pass -R <owner>/<repo> or name <owner>/<repo>#<n>")
    origins = [(name, provider.provider(config.origin(entry)))
               for name, entry in config.load_workspace(held).repos.items()]
    if len(origins) == 1:
        name, (host, repo) = origins[0]
        if host is None:
            raise Failure(f"the origin of the repo {name} is on a host epc has no provider for")
        return host, repo
    listed = ", ".join(repo or name for name, (_, repo) in origins) or "none"
    raise Failure(f"the workspace holds several repos, {listed}; pass -R <owner>/<repo>")


def resolve(text, repo_option, cwd):
    """(host, owner/repo, number) of the item named text; see provider.parse_name."""
    try:
        host, repo, number = provider.parse_name(text)
    except ValueError as error:
        raise Failure(str(error)) from None
    if repo is not None and repo_option is not None and repo.lower() != repo_option.lower():
        raise Failure(f"{text} names {repo}, and -R {repo_option}; drop one")
    if repo is None and repo_option is not None:
        if not REPO.fullmatch(repo_option):
            raise Failure(f"-R takes <owner>/<repo>: {repo_option!r}")
        host, repo = provider.PROVIDERS[0], repo_option
    elif repo is None:
        host, repo = default_repo(cwd)
    return host or provider.PROVIDERS[0], repo, number


def fence(text):
    """text in a fenced block, its fence longer than every run of backticks inside."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    mark = "`" * max(3, longest + 1)
    return [mark, *text.rstrip("\n").split("\n"), mark]


def plural(count, noun):
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def tally(parts, kinds):
    """The count of parts of each of kinds, as words."""
    return ", ".join(plural(sum(part.kind == kind for part in parts), kind) for kind in kinds)


def heading(part, trusted=True):
    """The line over a part; a review comment's file and line only for a trusted author."""
    note = f" {part.note}" if part.kind == "review" and part.note else ""
    where = f" on {part.note}" if part.kind == "review comment" and part.note and trusted else ""
    return f"{part.kind}{note} by {part.author} at {part.time}{where}"


def render(details, parts, trusted, untrusted):
    """The lines of an item; trusted(author) says whether an author has write access; untrusted
    prints the text of the others fenced."""
    kind = "pr (fork)" if details.fork else details.kind
    lines = [f"{details.reference} {kind} {details.state}"]
    kinds = ("comment", "review", "review comment") if details.kind == "pr" else ("comment",)
    opener = trusted(details.author)
    if not opener and not untrusted:
        return lines + [f"author: {details.author}, without write access",
                        f"left out: its title, body and {tally(parts, kinds)}; --untrusted prints them"]
    lines += [f"author: {details.author}" + ("" if opener else ", without write access"),
              f"assignees: {', '.join(details.assignees) or 'none'}",
              f"milestone: {details.milestone or 'none'}"]
    head = [] if details.fork else [f"head: {details.head}"]
    base = [f"base: {details.base}"] if details.kind == "pr" and not details.fork else []
    if opener:
        lines += [f"title: {details.title}", *base, *(head if details.kind == "pr" else [])]
        if details.body.strip():
            lines += ["", *details.body.rstrip("\n").split("\n")]
    else:
        lines += base
        opening = [f"title: {details.title}", *(head if details.kind == "pr" else []), "", details.body]
        lines += ["", f"title and body by {details.author}, {UNTRUSTED}:", *fence("\n".join(opening))]
    left = []
    for part in parts:
        if trusted(part.author):
            lines += ["", heading(part), *part.body.rstrip("\n").split("\n")] if part.body.strip() \
                else ["", heading(part)]
        elif untrusted:
            text = f"on {part.note}\n\n{part.body}" if part.kind == "review comment" and part.note else part.body
            lines += ["", f"{heading(part, trusted=False)}, {UNTRUSTED}:", *fence(text)]
        else:
            left.append(part)
    if left:
        lines += ["", f"left out: {tally(left, sorted({p.kind for p in left}, key=kinds.index))} "
                      "by authors without write access; --untrusted prints them"]
    return lines


def view(kind, text, repo_option=None, untrusted=False, cwd=".", out=sys.stdout):
    """Prints the PR or issue (kind) named text; the exit status."""
    host, repo, number = resolve(text, repo_option, cwd)
    try:
        session = provider.session_of(host)
        details = session.details(repo, number)
        if details.kind != kind:
            raise Failure(f"{details.reference} is {'a PR' if details.kind == 'pr' else 'an issue'}; "
                          f"run epc {details.kind} view {details.reference}")
        parts = session.parts(details)
        lines = render(details, parts, lambda author: session.trusted(repo, author), untrusted)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    print("\n".join(lines), file=out)
    return 0


class Done:
    """The edit of epc ... needs --done: checks the item wanted names; item and left: the item
    its last call checked and the count left unchecked."""

    def __init__(self, reference, wanted):
        self.reference, self.wanted, self.item, self.left = reference, wanted, None, 0

    def __call__(self, text):
        try:
            text, self.item, self.left = body.check_need(text, self.wanted)
        except ValueError as error:
            raise Failure(f"{self.reference}: {error}") from None
        return text


def assigned(details, login):
    return login.lower() in (held.lower() for held in details.assignees)


def needs(kind, text, item, done=False, repo_option=None, cwd=".", out=sys.stdout):
    """Lists text unchecked under Needs attention of the PR or issue (kind) named item, its first
    line the item and each further line a sub-bullet, and assigns the user, a ready PR returning to
    draft; with done, checks the item the first line of text names, the user
    unassigned once none is left unchecked, at once where none was; refuses a body without items.
    Refreshes the lists of the item's epic; without done, prints the epc watch that waits on the
    item from before the writes once its Needs attention is written, last, a later failure included.
    The exit status."""
    if done and text is not None and not text.strip():
        text = None
    if not done and text is None:
        raise Failure("pass the text of the item, or --done")
    if text is not None and not text.strip():
        raise Failure("the item's text is empty; pass its text")
    if text is not None:
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
        first = text.split("\n")[0]
    host, repo, number = resolve(item, repo_option, cwd)
    begun = now()
    armed = False
    try:
        session = provider.session_of(host)
        details = session.details(repo, number)
        if details.kind != kind:
            raise Failure(f"{details.reference} is {'a PR' if details.kind == 'pr' else 'an issue'}; "
                          f"run epc {details.kind} needs {details.reference}")
        if details.state not in ("open", "draft"):
            raise Failure(f"{details.reference} is {details.state}; epc lists items on open ones alone")
        if not session.trusted(repo, details.author):
            shown = "pr (fork)" if details.fork else details.kind
            raise Failure(f"{details.reference} {shown} {details.state} {details.author}: opened by an author "
                          "without write access; epc writes nothing there")
        user = session.user
        if user is None:
            raise Failure(NO_USER)
        if done:
            edit = Done(details.reference, text and first)
            session.edit_body(repo, number, edit)
            print(f"{details.reference} done: {edit.item or f'nothing unchecked under {body.NEEDS_ATTENTION}'}",
                  file=out)
            if edit.left == 0 and assigned(details, user):
                session.unassign(repo, number, user)
                print(f"{details.reference} unassigned {user}", file=out)
        else:
            written = session.edit_body(repo, number, lambda held: body.put_need(held, text))
            armed = True
            print(f"{details.reference} {'needs attention' if written else 'already needs attention'}: {first}",
                  file=out)
            if not assigned(details, user):
                session.assign(repo, number, user)
                print(f"{details.reference} assigned {user}", file=out)
            if details.kind == "pr" and details.state == "open":
                prefixed = session.to_draft(details)
                print(f"{details.reference} returned to draft" + (f", its title opening with "
                                                                  f"{provider.DRAFT_PREFIX.strip()}" if prefixed else ""),
                      file=out)
        refresh_epic(session, details, cwd, out)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    finally:
        if armed:
            print(watch_line(details, repo, session.started or begun), file=out)
    return 0


def now():
    """The local time in the host's format, UTC."""
    return datetime.datetime.now(datetime.timezone.utc).strftime(provider.STAMP)


def watch_line(details, repo, since):
    """The line naming the epc watch that waits on the item from since: its PR alone, an issue's
    whole repo."""
    named = f"--pr {details.number} " if details.kind == "pr" else ""
    return f"{details.reference} watch: epc watch {named}-R {repo} --since {since}"


def put_ready(text):
    """text with READY as Needs attention's placeholder; unchanged where the section holds a list."""
    return text if body.needs(body.lines_of(text)[0]) else body.put_first(text, [READY])


def ready(item, repo_option=None, cwd=".", out=sys.stdout):
    """Marks the PR named item ready, where its head's checks passed, or none failed and each
    pending one is a required check of its base branch, and its Needs attention holds no unchecked
    item: a draft or DRAFT_PREFIX title is made ready, then a Needs attention without a list reads
    READY and the user is unassigned; its feature issue's status turns In review, best effort; then
    refreshes the lists of its epic. Once the PR is ready, prints the epc watch that waits on it
    from before the writes, last, a later failure included. The exit status."""
    host, repo, number = resolve(item, repo_option, cwd)
    begun = now()
    try:
        session = provider.session_of(host)
        details = session.details(repo, number)
        if details.kind != "pr":
            raise Failure(f"{details.reference} is an issue; epc pr ready takes a PR")
        if details.state not in ("open", "draft"):
            raise Failure(f"{details.reference} is {details.state}; epc marks open PRs ready alone")
        if not session.trusted(repo, details.author):
            shown = "pr (fork)" if details.fork else details.kind
            raise Failure(f"{details.reference} {shown} {details.state} {details.author}: opened by an author "
                          "without write access; epc writes nothing there")
        unchecked = [text.rstrip() for _, checked, text in body.needs(body.lines_of(details.body)[0]) or ()
                     if not checked]
        checks = session.checks(repo, details)
        held = [f"unchecked under {body.NEEDS_ATTENTION}: {'; '.join(unchecked)}"] if unchecked else []
        failed = [run for run in checks.runs if run.result in provider.FAILED]
        if failed:
            held.append(f"checks failed: {provider.listed(failed)}")
        running = [run for run in checks.runs if run.result in provider.PENDING]
        guarded = (checks.verdict == "pending" and running and not failed
                   and {run.name for run in running} <= session.required_checks(repo, details.base))
        if checks.verdict == "pending" and not guarded:
            held.append(f"checks pending: {provider.listed(running) if running else checks.described()}")
        if held:
            raise Failure(f"{details.reference} stays as it is: {'; '.join(held)}; rerun once these clear")
        if guarded:
            print(f"{details.reference} checks pending ({provider.listed(running)}), each required by "
                  f"{details.base}: the host holds the merge until they pass", file=out)
        else:
            print(f"{details.reference} checks passed ({checks.described()})", file=out)
        unprefixed = session.ready(repo, number)
        print(f"{details.reference} ready" + (f", its title without {provider.DRAFT_PREFIX.strip()}"
                                              if unprefixed else ""), file=out)
        try:
            if session.edit_body(repo, number, put_ready):
                print(f"{details.reference} needs attention: {READY}", file=out)
            user = session.user
            if user is None:
                print(f"{details.reference} left assignment alone: {NO_USER}", file=out)
            elif assigned(details, user):
                session.unassign(repo, number, user)
                print(f"{details.reference} unassigned {user}", file=out)
            review(session, details, cwd)
            refresh_epic(session, details, cwd, out)
        finally:
            print(watch_line(details, repo, session.started or begun), file=out)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    return 0


def review(session, pull, cwd):
    """Moves the status of the feature issue of pull, the one its Feature line names, else its
    branch's, to In review; best effort."""
    from epicycle import epic, membership, tracking, workspace
    try:
        found = tracking.named_feature(session, membership.feature_named(pull), pull.head)
        if found is None:
            repos = epic.workspace_repos(layout.find_workspace(Path(cwd)), session.host)
            found = tracking.Issues(session, repos or [pull.repo]).feature(pull.head)
        if found is not None:
            session.advance(found, "In review")
    except (provider.HostError, workspace.Failure, config.ConfigError):
        pass


def refresh_epic(session, details, cwd, out):
    """Refreshes the lists of the epic of details, as tracking.epic_of gives; prints a refusal of
    the item named as epic as a note."""
    from epicycle import epic, tracking
    found = tracking.epic_of(session, details)
    if found:
        try:
            epic.refresh(session, *found, epic.workspace_repos(layout.find_workspace(Path(cwd)), session.host), out)
        except epic.Misdirected as error:
            print(error, file=out)


def sync_assignees(session, repos, out=sys.stdout):
    """Assigns the user to each open issue and PR of repos, opened by an author with write access,
    whose Needs attention holds an unchecked item, and unassigns them where its list holds none; an
    item without a list keeps its assignees. Returns the failures."""
    try:
        user = session.user
    except provider.HostError as error:
        return [f"the user's login went unread: {error}; rerun epc sync"]
    if user is None:
        print(f"epc: left assignment alone: {NO_USER}", file=out, flush=True)
        return []
    failed = []
    for repo in repos:
        try:
            found = session.open_items(repo)
        except provider.HostError as error:
            failed.append(f"the open items of {repo} went unread: {error}; rerun epc sync")
            continue
        for item in found:
            try:
                waiting = body.pending(item.body)
                if waiting is None or waiting == assigned(item, user) or not session.trusted(repo, item.author):
                    continue
                if waiting:
                    session.assign(repo, item.number, user)
                else:
                    session.unassign(repo, item.number, user)
                print(f"{item.reference} {'assigned' if waiting else 'unassigned'} {user}", file=out, flush=True)
            except provider.HostError as error:
                failed.append(f"{item.reference}: its assignees went unchanged: {error}; rerun epc sync")
    return failed
