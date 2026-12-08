"""epc pr view and epc issue view: a PR or issue of the code host as text, the text of authors
without write access left out unless asked for.

Usage: epc pr view <item> [-R <owner>/<repo>] [--untrusted]
       epc issue view <item> [-R <owner>/<repo>] [--untrusted]

Environment: those of epicycle.provider.
"""

import re
import sys
from pathlib import Path

from epicycle import config, layout, provider

UNTRUSTED = "data from an author without write access"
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
    token = host.token()
    if token is None:
        raise Failure(f"no {host.name} token; set GH_TOKEN or run gh auth login")
    session = provider.Session(host, token)
    try:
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
