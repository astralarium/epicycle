"""The commands on one issue or PR, `epc issue` and `epc pr`, and their lists."""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import sys
from dataclasses import dataclass
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal
from typing import NamedTuple
from typing import TextIO

from epicycle import body
from epicycle import config
from epicycle import environment
from epicycle import fields
from epicycle import layout
from epicycle import lock
from epicycle import privacy
from epicycle import provider
from epicycle import style
from epicycle.git import Failure as WorkspaceRefusal
from epicycle.git import git
from epicycle.git import has_commit
from epicycle.git import has_ref
from epicycle.git import is_ancestor
from epicycle.git import merge_tree

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from collections.abc import Mapping
    from collections.abc import Sequence

    from epicycle import tracking

REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# The start of a URL, and the repo that a path of the host's REST API names.
API_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
API_REPO = re.compile(rf"repos/({REPO.pattern})(?=[/?#]|$)")
# A commit's SHA, whole or short.
COMMIT = re.compile(r"[0-9a-fA-F]{4,64}")
# The Needs attention line of a feature whose draft waits for another PR,
# which epc autopilot reads.
WAITS = "- Ready once #{} merges"
WAITING = re.compile(r"(\d+)".join(map(re.escape, WAITS.split("{}"))))
# The item that asks the user to send a feature upstream, which only epc feature ready puts.
SEND = "Send"


class Failure(WorkspaceRefusal):
    """A refusal or host failure; the command exits 1."""


def default_repo(
    cwd: str | Path, step: str = "name the issue or PR as <owner>/<repo>#<n>"
) -> tuple[provider.GitHub, str]:
    """(host, owner/repo) of a bare number: the checkout's origin, else the workspace's one repo.
    step: what each refusal ends with."""
    root = layout.checkout_root(Path(cwd))
    if root is not None:
        url = provider.origin_url(root)
        host, repo = provider.provider(url)
        if host is None:
            raise Failure(f"the origin of {root}, {url or 'unset'}, is not on GitHub; {step}")
        assert repo is not None
        return host, repo
    held = layout.find_workspace(Path(cwd))
    if held is None:
        raise Failure(f"this folder is not in a checkout or workspace; {step}")
    origins = [
        (name, provider.provider(config.origin(entry)))
        for name, entry in config.load_workspace(held).repos.items()
    ]
    if len(origins) == 1:
        name, (host, repo) = origins[0]
        if host is None:
            raise Failure(f"the origin of {name} is not on GitHub; {step}")
        assert repo is not None
        return host, repo
    listed = ", ".join(repo or name for name, (_, repo) in origins)
    several = f"several repos, {listed}" if origins else "no repos"
    raise Failure(f"the workspace has {several}; {step}")


def resolve(
    text: str, repo_option: str | None, cwd: str | Path, keeps: bool = False
) -> tuple[provider.GitHub, str, int]:
    """(host, owner/repo, number) of the item text names.
    keeps: a text that names its repo keeps it, whatever repo_option names."""
    try:
        host, repo, number = provider.parse_name(text)
    except ValueError as error:
        raise Failure(str(error)) from None
    if keeps and repo is not None:
        repo_option = None
    if repo is not None and repo_option is not None and repo.lower() != repo_option.lower():
        raise Failure(f"{text} names {repo} but -R names {repo_option}; drop one")
    if repo is None:
        host, repo = chosen_repo(repo_option, cwd)
    return host or provider.PROVIDERS[0], repo, number


def chosen_repo(
    repo_option: str | None, cwd: str | Path, *step: str
) -> tuple[provider.GitHub, str]:
    """(host, owner/repo) that repo_option, the value of -R, names; default_repo without one.
    step: as for default_repo."""
    if repo_option is None:
        return default_repo(cwd, *step)
    if not REPO.fullmatch(repo_option):
        raise Failure(f"-R takes <owner>/<repo>, not {repo_option!r}")
    return provider.PROVIDERS[0], repo_option


def fence(text: str) -> list[str]:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    mark = "`" * max(3, longest + 1)
    return [mark, *text.rstrip("\n").split("\n"), mark]


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def labelled(author: str, trust: str) -> str:
    return f"{author} ({trust})"


def located(part: provider.Part) -> bool:
    return part.kind == "review comment" and bool(part.note)


def heading(part: provider.Part, trust: str, shown: bool = False) -> str:
    if part.id:
        note = f" {part.id}" + (f" replying to {part.reply_to}" if part.reply_to else "")
    else:
        note = f" {part.note}" if part.kind == "review" and part.note else ""
    where = f" on {part.note}" if shown and located(part) else ""
    return f"{part.kind}{note} by {labelled(part.author, trust)} at {part.time}{where}"


def threaded(parts: list[provider.Part]) -> list[provider.Part]:
    """parts with each reply after the last part of its thread,
    where the thread's first comment is among them."""
    firsts = {part.id for part in parts if part.id and not part.reply_to}
    replies = {}
    for part in parts:
        if part.reply_to in firsts:
            replies.setdefault(part.reply_to, []).append(part)
    return [
        held
        for part in parts
        if part.reply_to not in firsts
        for held in [part, *replies.get(part.id, [])]
    ]


def last_edits(
    session: provider.Session, item: provider.Details
) -> tuple[dict[str, provider.TextEdit], bool]:
    """(the newest edit of item's title and of its description, by its field,
    leaving out the agents' login's: its later edit hides nobody else's;
    whether the host refused to give the description's edits)."""
    from epicycle import tracking

    own = tracking.agents_login(session).lower() if session.identified() else None
    history = session.body_history(item)[1]
    edits = session.text_edits(item, history)
    return {edit.field: edit for edit in edits if edit.editor.lower() != own}, history is None


UNREAD_EDITS = (
    "cannot read the edits of the description: the host refused; "
    "someone other than the author may have changed the text"
)
# The reviews that decide a reviewer's word on a PR; a dismissed one takes it back.
DECIDING = ("approved", "changes requested", "dismissed")


@dataclass(frozen=True)
class Viewed:
    """One issue or PR with all that epc reads of it for a view."""

    details: provider.Details
    # trust(author, association, repo) gives a trust level; repo is the item's by default.
    trust: Callable[..., str]
    edits: Mapping[str, provider.TextEdit]  # as last_edits gives them
    unread_edits: bool  # whether the host refused to give the description's edits
    parts: Sequence[provider.Part] = ()
    subs: Sequence[provider.Details] = ()  # an issue's sub-issues, in their order

    @property
    def opener(self) -> str:
        return self.trust(self.details.author, self.details.association)

    def editor_level(self, edit: provider.TextEdit) -> str:
        own = edit.editor == self.details.author
        return self.trust(edit.editor, self.details.association if own else "")


def verdicts(parts: Sequence[provider.Part]) -> list[provider.Part]:
    """Each reviewer's last approval or request for changes that still stands."""
    last = {part.author: part for part in parts if part.kind == "review" and part.note in DECIDING}
    return [part for part in last.values() if part.note != "dismissed"]


def edit_lines(viewed: Viewed, fields: Iterable[str]) -> tuple[list[str], dict[str, str]]:
    """(a line naming the last editor of each of fields that was edited,
    {field: the editor as a heading names it} of those whose editor is outside core)."""
    lines, outside = [], {}
    for name in fields:
        if (edit := viewed.edits.get(name)) is None:
            continue
        level = viewed.editor_level(edit)
        named = edit.editor if level == provider.CORE else labelled(edit.editor, level)
        lines.append(f"{name} last edited by {named}, {edit.time}")
        if level != provider.CORE:
            outside[name] = named
    return lines, outside


def pull_facts(viewed: Viewed) -> list[str]:
    details = viewed.details
    lines = [f"head commit: {details.sha}"]
    if details.merge_commit_sha:
        lines.append(f"merge commit: {details.merge_commit_sha}")
    if details.state in ("open", "draft"):
        said = {True: "yes", False: "no", None: "GitHub has not said"}
        lines.append(f"conflicts with its base: {said[details.conflicts]}")
    for part in verdicts(viewed.parts):
        reviewer = labelled(part.author, viewed.trust(part.author, part.association))
        lines.append(f"review: {reviewer} {part.note} at {part.time}")
    if details.asked:
        lines.append(f"asked to review: {', '.join(details.asked)}")
    if details.commits is not None:
        lines.append(
            f"size: {plural(details.commits, 'commit')}, "
            f"{plural(details.changed_files or 0, 'file')}, "
            f"{plural(details.added or 0, 'line')} added, {details.removed or 0} removed"
        )
    lines.append(f"checks: run `epc pr checks {details.reference}`")
    return lines


def sub_line(viewed: Viewed, sub: provider.Details) -> str:
    level = viewed.trust(sub.author, sub.association, sub.repo)
    by = "" if level == provider.CORE else f" by {labelled(sub.author, level)}"
    return f"sub-issue: {sub.reference} {sub.state}{by}: {style.escaped(sub.title)}"


def facts(viewed: Viewed) -> list[str]:
    """The head's lines on the item's state and relations, each only where there is a value."""
    details = viewed.details
    lines = []
    if details.type:
        lines.append(f"type: {style.escaped(details.type)}")
    if details.labels:
        lines.append(f"labels: {', '.join(map(style.escaped, details.labels))}")
    if details.closed:
        word = "merged" if details.state == "merged" else "closed"
        dropped = ", not planned" if details.dropped else ""
        lines.append(f"{word}: {details.closed}{dropped}")
    if details.kind == "pr":
        lines += pull_facts(viewed)
    return lines + [sub_line(viewed, sub) for sub in viewed.subs]


def render(viewed: Viewed) -> list[str]:
    """The lines of a view.
    A core author's text prints as written, the others' fenced.
    A title or description of a core author's item counts as its last editor's.
    A review comment's file and line, which the head branch's pushers chose,
    go in the heading where the opener and the commenter are core and
    the head is in the repo itself,
    else in the fence."""
    details = viewed.details
    kind = "pr (fork)" if details.fork else details.kind
    opener = viewed.opener
    lines = [
        f"{details.reference} {kind} {details.state}",
        f"author: {labelled(details.author, opener)}",
        f"assignees: {', '.join(details.assignees) or 'none'}",
    ]
    if details.parent:
        lines.append(f"epic: {provider.Ref(*details.parent)}")
    head = [f"head: {details.head}"] if details.kind == "pr" and not details.fork else []
    base = [f"base: {details.base}"] if details.kind == "pr" and not details.fork else []
    edited, outside = edit_lines(viewed, viewed.edits)
    lines += edited
    if viewed.unread_edits:
        lines.append(UNREAD_EDITS)
    if opener == provider.CORE:
        lines += [] if "title" in outside else [f"title: {details.title}"]
        lines += [*base, *head, *facts(viewed)]
        if "title" in outside:
            lines += ["", f"title by {outside['title']}:", *fence(style.escaped(details.title))]
        if details.body.strip():
            lines += (
                ["", f"description by {outside['description']}:", *fence(details.body)]
                if "description" in outside
                else ["", *details.body.rstrip("\n").split("\n")]
            )
    else:
        opening = [f"title: {style.escaped(details.title)}", *head, "", details.body]
        lines += [
            *base,
            *facts(viewed),
            "",
            f"title and body by {labelled(details.author, opener)}:",
            *fence("\n".join(opening)),
        ]
    for part in threaded(list(viewed.parts)):
        held = viewed.trust(part.author, part.association)
        shown = held == opener == provider.CORE and not details.fork
        if held == provider.CORE:
            where = (
                [f"{heading(part, held)}:", *fence(f"on {part.note}")]
                if located(part) and not shown
                else [heading(part, held, shown)]
            )
            lines += (
                ["", *where, *part.body.rstrip("\n").split("\n")]
                if part.body.strip()
                else ["", *where]
            )
        else:
            text = f"on {part.note}\n\n{part.body}" if located(part) else part.body
            lines += ["", f"{heading(part, held)}:", *fence(text)]
    return lines


def description(viewed: Viewed) -> str:
    """What --body prints: the description as it is, where its author and last editor are core
    and the host gave its edits; else fenced under the name of whom it is by."""
    details = viewed.details
    lines, outside = edit_lines(viewed, ["description"])
    opener = viewed.opener
    if not outside and opener == provider.CORE and not viewed.unread_edits:
        return details.body
    if viewed.unread_edits:
        lines.append(UNREAD_EDITS)
    named = outside.get("description") or labelled(details.author, opener)
    lines += [f"description by {named}:", *fence(details.body)]
    return "\n".join(lines) + "\n"


def entry_object(details: provider.Details, trust: str) -> dict[str, Any]:
    """The part of --json's object that a list's entry gives, so that it takes no request
    of its own; trust is the author's level."""
    held: dict[str, Any] = {
        "ref": details.reference,
        "url": details.url or None,
        "kind": details.kind,
        "title": details.title,
        "state": "open" if details.state == "draft" else details.state,
        "draft": details.state == "draft",
        "author": details.author,
        "trust": trust,
        "assignees": list(details.assignees),
        "labels": list(details.labels),
        "parent": str(provider.Ref(*details.parent)) if details.parent else None,
        "created": details.created or None,
        "updated": details.updated or None,
        "closed": details.closed or None,
        "body": details.body,
    }
    if details.kind == "issue":
        held["type"] = details.type or None
        held["dropped"] = details.dropped
    else:
        held.update(
            base=details.base,
            head=details.head,
            sha=details.sha,
            fork=details.fork,
            merge_commit=details.merge_commit_sha or None,
            asked=list(details.asked),
        )
    return held


def as_object(viewed: Viewed, files: list[dict[str, Any]]) -> dict[str, Any]:
    """The object that --json of a view prints. files: a PR's changed files."""
    details = viewed.details

    def by(author: str, association: str, repo: str = details.repo) -> dict[str, str]:
        return {"author": author, "trust": viewed.trust(author, association, repo)}

    edits = {
        name: None
        if (edit := viewed.edits.get(name)) is None
        else {"editor": edit.editor, "trust": viewed.editor_level(edit), "time": edit.time}
        for name in ("title", "description")
    }
    unread = ["edits.description"] if viewed.unread_edits else []
    held = entry_object(details, viewed.opener)
    held.update(
        edits=edits,
        comments=[
            {
                "kind": part.kind,
                "id": part.host_id,
                "reply_to": part.reply_to or None,
                "state": part.note if part.kind == "review" else None,
                **by(part.author, part.association),
                "time": part.time,
                "place": part.note if located(part) else None,
                "text": part.body,
            }
            for part in threaded(list(viewed.parts))
        ],
    )
    if details.kind == "issue":
        held["subs"] = [
            {
                "ref": sub.reference,
                "state": sub.state,
                **by(sub.author, sub.association, sub.repo),
                "title": sub.title,
            }
            for sub in viewed.subs
        ]
    else:
        if details.changed_files is not None and len(files) < details.changed_files:
            unread.append("files")
        held.update(
            conflicts=details.conflicts if details.state in ("open", "draft") else None,
            reviews=[
                {**by(part.author, part.association), "state": part.note, "time": part.time}
                for part in verdicts(viewed.parts)
            ],
            commits=details.commits,
            added=details.added,
            removed=details.removed,
            changed_files=details.changed_files,
            files=files,
        )
    held["unread"] = unread
    return held


def shown_item(
    kind: str,
    text: str,
    repo_option: str | None,
    cwd: str | Path,
    shape: Literal["text", "body", "json"],
) -> str:
    """What the view of the item that text names prints, reading only what shape shows."""
    host, repo, number = resolve(text, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        details = session.details(repo, number)
        if details.kind != kind:
            raise Failure(
                f"{details.reference} is {'a PR' if details.kind == 'pr' else 'an issue'}; "
                f"run `epc {details.kind} view {details.reference}`"
            )

        def trust(author: str, association: str, at: str = repo) -> str:
            return session.trust_level(at, author, association)

        viewed = Viewed(details, trust, *last_edits(session, details))
        if shape == "body":
            return description(viewed)
        viewed = replace(
            viewed,
            parts=session.parts(details),
            subs=session.sub_issues(repo, number) if details.subs else (),
        )
        if shape == "text":
            return "\n".join(render(viewed)) + "\n"
        files = session.changed_files(repo, number) if kind == "pr" else []
        return json.dumps(as_object(viewed, files)) + "\n"
    except provider.HostError as error:
        raise Failure(str(error)) from None


def view(
    kind: str,
    items: Sequence[str],
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
    body_only: bool = False,
    as_json: bool = False,
) -> int:
    """Prints each item of items.
    Of several, one that cannot be read is named on stderr and makes the result 1."""
    if body_only and as_json:
        raise Failure("pass --body or --json, not both")
    if body_only and len(items) > 1:
        raise Failure("--body takes one item; run it once for each")
    shape: Literal["text", "body", "json"] = "body" if body_only else "json" if as_json else "text"
    status, between = 0, ""
    for text in items:
        try:
            shown = shown_item(kind, text, repo_option, cwd, shape)
        except Failure as error:
            if len(items) == 1:
                raise
            message = str(error)
            # A message that starts with a whole reference names the item already;
            # a bare number could be the start of an HTTP status.
            named = "#" in text and message.startswith(f"{text} ")
            style.error(f"epc {kind} view", message if named else f"{text}: {message}")
            status = 1
            continue
        out.write(between + shown)
        out.flush()
        between = "\n" if shape == "text" else ""
    return status


def print_objects(objects: Iterable[Mapping[str, object]], out: TextIO) -> None:
    """Prints one JSON object a line, as --json of a read does."""
    for held in objects:
        print(json.dumps(held), file=out)


def list_line(details: provider.Details, trust: str) -> str:
    branch = ""
    if details.kind == "pr":
        branch = f", {'fork ' if details.fork else ''}head {style.escaped(details.head)}"
    by = labelled(details.author, trust)
    return f"{details.reference} {details.state} by {by}{branch}: {style.escaped(details.title)}"


def show_list(
    filters: provider.Filters,
    limit: int,
    as_json: bool = False,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """Prints the newest limit items that meet filters, each once it is read,
    and reads no page past them.
    Says on stderr that none does, or that there are or may be more."""
    host, repo = chosen_repo(repo_option, cwd, "pass -R <owner>/<repo>")
    seen: set[int] = set()
    more = ""
    try:
        session = provider.session_of(host, cwd)
        for items, following in session.listed(repo, filters):
            # An item that opens while the list is read moves others to the next page.
            found = [item for item in items if item.number not in seen and filters.meets(item)]
            for item in found[: limit - len(seen)]:
                seen.add(item.number)
                level = session.trust_level(repo, item.author, item.association)
                if as_json:
                    print_objects([entry_object(item, level)], out)
                else:
                    print(list_line(item, level), file=out)
            out.flush()
            if len(seen) == limit:
                # An unread page can have nothing that meets the filters.
                more = "are" if found[-1].number not in seen else "may be" if following else ""
                break
    except provider.HostError as error:
        raise Failure(str(error)) from None
    if not seen:
        state = "" if filters.state == "all" else f"{filters.state} "
        noun = "PR" if filters.kind == "pr" else "issue"
        print(f"no {state}{noun} of {repo} matches", file=sys.stderr)
    elif more:
        print(f"there {more} more; pass a higher --limit", file=sys.stderr)
    return 0


def answer_text(body: bytes) -> str:
    return body.decode(errors="replace")


def joined_pages(session: provider.Session, url: str, path: str) -> str:
    """The pages of the list at url as one JSON answer:
    a list, or the first page's object with its one list taking the entries of every page.
    path: what a refusal names."""
    refusal = f"the answer of {path} has no one list to join; run it without --pages"
    entries: list[Any] = []
    first, key = None, None
    following: str | None = url
    while following:
        text, following = session.get(following, read=answer_text)
        try:
            data = json.loads(text or "")
        except (ValueError, RecursionError):
            raise Failure(refusal) from None
        if first is None:
            first = data
            if isinstance(data, dict):
                lists = [name for name, value in data.items() if isinstance(value, list)]
                key = lists[0] if len(lists) == 1 else None
        page = data if key is None else data.get(key) if isinstance(data, dict) else None
        if not isinstance(page, list):
            raise Failure(refusal)
        entries += page
    joined = entries if key is None else {**(first or {}), key: entries}
    # A lone surrogate, which UTF-8 cannot hold, stays as its JSON escape.
    return json.dumps(joined, ensure_ascii=False).encode(errors="backslashreplace").decode()


def show_api(
    path: str, pages: bool = False, cwd: str | Path = ".", out: TextIO = sys.stdout
) -> int:
    """Prints what the host's REST API answers to a GET of path, without escape sequences,
    as the agents' login reads it. pages: as joined_pages gives it."""
    from epicycle import agent

    bare = path.removeprefix("/")
    if "\n" in path or "\r" in path:
        raise Failure(f"<path> has a line break: {path!r}")
    if bare.startswith("/") or API_URL.match(bare):
        raise Failure(f"{path!r} is not a path of GitHub's REST API, such as repos/<owner>/<repo>")
    if re.split("[?#]", bare)[0].strip("/").lower() == "graphql":
        raise Failure("GraphQL is not a path of GitHub's REST API")
    host = provider.PROVIDERS[0]
    named = API_REPO.match(bare)
    url = f"{host.base()}/{bare}"
    try:
        tokens = agent.ReadingTokens(host, cwd, named[1] if named else None)
        session = provider.Session(host, tokens=tokens)
        text = joined_pages(session, url, path) if pages else session.read_text(url)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    text = style.ESCAPES.sub("", text)
    if text:
        print(text.removesuffix("\n"), file=out)
    return 0


def check_line(run: provider.Check) -> str:
    """One check on one line: state, name, GitHub's word where it differs, link."""
    word = f"({run.shown})" if run.shown != run.state else ""
    return style.escaped(" ".join(filter(None, (run.state, run.name, word, run.link))))


def job_log(session: provider.Session, repo: str, run: provider.Check) -> str:
    """The failing part of run's log, or why there is none, with the check's page."""
    if run.job:
        try:
            log = session.read_text(session.host.log_url(repo, run.job))
        except provider.HostError as error:
            why = f"cannot read the log: {error}"
        else:
            left, lines = session.host.log_excerpt(log)
            whole = f"`epc api repos/{repo}/actions/jobs/{run.job}/logs` gives the whole log"
            note = [f"[{plural(left, 'line')} of the log left out; {whole}]"] if left else []
            return "\n".join(note + lines)
    elif run.run:
        why = "no log: the workflow run has no job of this check"
    else:
        why = "no log: the check is not of GitHub Actions"
    return f"{why}; see {style.escaped(run.link)}" if run.link else why


def show_checks(
    item: str | None = None,
    commit: str | None = None,
    as_json: bool = False,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
    log: bool = False,
) -> int:
    """Prints the checks of the PR that item names, or of commit, with their verdict.
    log: also the job_log of each failed check.
    The checks of a PR are those review.head_checks gives."""
    from epicycle import review

    if (item is None) == (commit is None):
        raise Failure("pass <pr> or --commit <sha>")
    if commit is not None and not COMMIT.fullmatch(commit):
        raise Failure(f"--commit takes a commit's SHA, not {commit!r}")
    if item is not None:
        host, repo, number = resolve(item, repo_option, cwd)
    else:
        host, repo = chosen_repo(repo_option, cwd, "pass -R <owner>/<repo>")
    try:
        session = provider.session_of(host, cwd)
        if item is None:
            assert commit is not None
            try:
                sha = session.commit_sha(repo, commit)
            except provider.HostError as error:
                if error.status != 422:
                    raise
                raise Failure(f"GitHub has no commit {commit} in {repo}; push it") from None
            ref, fenced = None, True
            named = f"{repo} commit {sha}"
            checks = session.commit_verdict(repo, sha)
        else:
            details = session.details(repo, number)
            ref = str(provider.Ref(details.repo, details.number))
            if details.kind != "pr":
                raise Failure(f"{ref} is an issue; run `epc issue view {ref}`")
            named, sha = ref, details.sha
            fenced = details.fork or not session.trusted(repo, details.author)
            checks = review.head_checks(session, details, cwd)
        logs = {
            at: job_log(session, repo, run)
            for at, run in enumerate(checks.runs)
            if log and run.state == provider.State.FAILED
        }
    except provider.HostError as error:
        raise Failure(str(error)) from None
    if checks.unread:
        print(style.escaped(checks.unread), file=sys.stderr)
    if as_json:
        held = {
            "ref": ref,
            "sha": sha,
            "verdict": checks.verdict,
            "checks": [
                {
                    "name": run.name,
                    "state": run.state,
                    "word": run.result,
                    "link": run.link,
                    "finished": run.time,
                    **({"log": logs[at]} if at in logs else {}),
                }
                for at, run in enumerate(checks.runs)
            ],
        }
        print_objects([held], out)
        return 0
    verdict = (
        "conflicts with its base" if checks.verdict == "conflicting" else f"checks {checks.verdict}"
    )
    print(f"{named} {verdict}", file=out)
    lines = [check_line(run) for run in checks.runs] or [checks.described()]
    blocks = [
        lines,
        *([check_line(checks.runs[at]), *text.split("\n")] for at, text in logs.items()),
    ]
    print("\n\n".join("\n".join(fence("\n".join(b)) if fenced else b) for b in blocks), file=out)
    return 0


def rerun(
    item: str,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """Asks GitHub to run again the failed jobs of each workflow run of the PR's head
    that has a failed or a cancelled check.
    Refuses, after it asked for each run, with a line for each that GitHub refused."""
    from epicycle import review
    from epicycle import tracking

    host, repo, number = resolve(item, repo_option, cwd)
    refusals = []
    try:
        session = provider.session_of(host, cwd)
        pull = opened(session, "pr", repo, number)
        ref = str(provider.Ref(pull.repo, pull.number))
        if pull.state not in ("open", "draft"):
            raise Failure(f"{ref} is {pull.state}; only the checks of an open PR run again")
        tracking.check_owner(session, pull)
        checks = review.head_checks(session, pull, cwd)
        if checks.unread:
            raise Failure(style.escaped(checks.unread))
        held = [run for run in checks.runs if run.holds]
        runs = session.runs_of(pull.repo, pull.sha, held)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    others = [run for run in held if not (run.job or run.run)]
    if not held:
        print(f"{ref} has no failed or cancelled check; nothing runs again", file=out)
    if others:
        print(
            f"{ref} checks not of GitHub Actions, which do not run again: {provider.listed(others)}",
            file=out,
        )
    for run_id, found in runs.items():
        try:
            session.rerun_failed(pull.repo, run_id)
        except provider.HostError as error:
            if session.host.lacks_right(error):
                step = style.ask(f"run `gh run rerun {run_id} --failed -R {pull.repo}`")
                refusals.append(f"this login has no right to rerun run {run_id}; {step}")
            else:
                refusals.append(f"cannot rerun run {run_id} of {ref}: {error}")
        else:
            print(f"{ref} runs again: {provider.listed(found)}", file=out)
    if refusals:
        raise Failure("\n".join(refusals))
    return 0


def create(
    title: str,
    path: str | Path,
    parent: str | None = None,
    kind: str | None = None,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """Opens an issue that is no feature, then puts it into the epic that parent names.
    An open issue by a core author with this title and text is taken as posted by an earlier run.
    kind: the issue type, left out where the repo does not offer it."""
    from epicycle import plan
    from epicycle import tracking

    title = one_line(title, "--title", "<title>")
    text = file_text(path, "the issue's text")
    if tracking.makes_feature(title, text):
        raise Failure(
            "the title names a branch or the text has task lines; post a feature with "
            "`epc plan add --epic <epic> <file>` or `epc plan add --backlog <file>`"
        )
    host, repo = chosen_repo(repo_option, cwd, "pass -R <owner>/<repo>")
    try:
        session = provider.session_of(host, cwd)
        epic, place, subs = None, None, []
        if parent is not None:
            _, held_in, number = resolve(parent, repo_option, cwd, keeps=True)
            epic = plan.open_epic(session, (held_in, number))
            place = epic.repo, epic.number
            subs = session.sub_issues(*place)
        found = next(
            (
                other
                for other in session.open_issues(repo)
                if session.trusted(repo, other.author) and plan.posted_as(other, title, text, place)
            ),
            None,
        )
        if place is not None and (found is None or found.key not in {sub.key for sub in subs}):
            plan.check_room(place, session.host.epic_room(subs), (), [None])
        issue = found or session.create_issue(repo, title, text, kind)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    posted = "already posted" if found else "posted"
    print(f"{issue.reference} {posted}: {title}", file=out, flush=True)
    if epic is not None and found is not None and found.key in {sub.key for sub in subs}:
        print(f"{issue.reference} is already a sub-issue of {epic.reference}", file=out)
    elif epic is not None:
        try:
            session.add_sub_issue(epic.repo, epic.number, issue)
        except (provider.HostError, WorkspaceRefusal) as error:
            again = f"epc issue edit {fix_item(issue, cwd)} --parent {fix_item(epic, cwd)}"
            raise Failure(f"{error}; run `{again}`") from None
        print(f"{issue.reference} is a sub-issue of {epic.reference}", file=out)
    return 0


def comment(
    item: str,
    text: str | None = None,
    file: str | Path | None = None,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """Posts text, or the text of file, on the issue or PR item, open or closed,
    whichever orchestrator owns it; prints the comment's URL."""
    text = given_text(text, file, "comment")
    host, repo, number = resolve(item, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        details = opened(session, None, repo, number)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    try:
        print(session.comment(repo, number, text), file=out)
    except provider.HostError as error:
        if not error.unanswered:
            raise Failure(str(error)) from None
        view = f"epc {details.kind} view {fix_item(details, cwd)}"
        raise Failure(
            f"{error}; the comment may be posted: look with `{view}` "
            "before you run the command again"
        ) from None
    return 0


class Edit:
    """The body edit edit(text, *args); its ValueError becomes a refusal,
    naming reference where given.
    result: what the last call returned past the text."""

    def __init__(
        self, reference: str | None, edit: Callable[..., str | tuple[Any, ...]], *args: object
    ) -> None:
        self.reference, self.edit, self.args = reference, edit, args
        self.result: Sequence[Any] = ()

    def __call__(self, text: str) -> str:
        try:
            out = self.edit(text, *self.args)
        except ValueError as error:
            raise Failure(f"{self.reference}: {error}" if self.reference else str(error)) from None
        if isinstance(out, tuple):
            out, *self.result = out
        return out


def one_line(value: str | None, flag: str, what: str) -> str:
    """Refuses an empty value or several lines. what: what flag takes."""
    held = (value or "").strip()
    if not held or "\n" in held:
        raise Failure(f"{flag} takes one line, {what}, not {value!r}")
    return held


def read_file(path: str | Path, flag: str) -> str:
    """Refuses an unreadable file. flag: the option that takes path, after any refusal prefix."""
    try:
        return privacy.read_given(path)
    except (OSError, UnicodeDecodeError) as error:
        raise Failure(
            f"{flag} {path}: cannot read the file: {getattr(error, 'strerror', None) or error}; "
            "pass a readable text file"
        ) from None


def file_text(path: str | Path, what: str) -> str:
    """Refuses an unreadable or blank file. what: what the file holds."""
    text = read_file(path, "--file")
    if not text.strip():
        raise Failure(f"--file {path} is empty; write {what} into {path}")
    return text


def given_text(text: str | None, file: str | Path | None, what: str) -> str:
    """The text a command takes as <text> or from --file. what: what the text is."""
    if (text is None) == (file is None):
        raise Failure(f"pass the {what}'s <text> or --file <file>, not both or neither")
    if file is not None:
        return file_text(file, f"the {what}")
    assert text is not None
    if not text.strip():
        raise Failure(f"the {what}'s text is empty; pass <text> or --file <file>")
    return text


def comment_reason(
    session: provider.Session, item: provider.Details, reason: str, rerun: str, out: TextIO
) -> None:
    """Comments reason on item unless a core author's comment holds it; prints which.
    rerun: the command a host failure tells the user to run."""
    try:
        held = any(
            session.host.text(comment).strip() == reason
            and session.trusted(item.repo, provider.login(comment.get("user")))
            for comment in session.pages(session.host.comments_url(item.repo, item.number))
        )
    except provider.HostError as error:
        raise Failure(
            f"cannot read the comments of {item.reference}: {error}; run `{rerun}` again"
        ) from None
    try:
        if not held:
            session.comment(item.repo, item.number, reason)
    except provider.HostError as error:
        again = "" if error.lasting else f"; run `{rerun}` again"
        raise Failure(
            f"{item.reference}: cannot post the reason as a comment: {error}{again}"
        ) from None
    print(
        f"{item.reference}: {'already has the comment' if held else 'commented'} {reason}",
        file=out,
        flush=True,
    )


def assigned(details: provider.Details, login: str) -> bool:
    return login.lower() in (held.lower() for held in details.assignees)


def item_name(name: str | None, flag: str, usage: str) -> str:
    """Refuses an empty name, several lines, a name holding ** and a name ending in . or :."""
    name = (name or "").strip()
    if not name:
        raise Failure(f"{flag} takes a name; pass {usage}")
    if "\n" in name or "**" in name:
        raise Failure(f"{flag} takes a one-line name without **, not {name!r}")
    if name.endswith((".", ":")):
        raise Failure(f"{flag} takes the name without its trailing {name[-1]}: {name[:-1]!r}")
    return name


def fix_item(details: provider.Details, cwd: str | Path) -> str:
    """The name of details a fix's epc command takes, as tracking.fix_item gives it:
    a bare number in a workspace of one repo whose origin holds it, else <owner>/<repo>#<n>."""
    from epicycle import tracking

    root = layout.find_workspace(Path(cwd))
    ws = config.load_workspace(root) if root is not None else None
    served = [tracking.served(ws, name)[1] for name in ws.repos] if ws else []
    if ws is not None and len(served) == 1 and served[0].lower() == details.repo.lower():
        return tracking.fix_item(ws, details)
    return details.reference


def merge_command(details: provider.Details, cwd: str | Path, base: str | None = None) -> str:
    """The `epc feature merge` of details' head, taking base where given."""
    taken = [base] if base else []
    return feature_command("merge", details, cwd, *taken)


def feature_command(verb: str, details: provider.Details, cwd: str | Path, *args: str) -> str:
    """The `epc feature <verb>` of details' head, with --repo in a workspace of several repos."""
    from epicycle import tracking

    root = layout.find_workspace(Path(cwd))
    ws = config.load_workspace(root) if root is not None else None
    named = []
    if ws and len(ws.repos) > 1:
        named = [
            name
            for name in ws.repos
            if tracking.served(ws, name)[1].lower() == details.repo.lower()
        ]
        named = ["--repo", named[0]] if named else []
    return "`" + shlex.join(["epc", "feature", verb, details.head, *args, *named]) + "`"


def opened(
    session: provider.Session,
    kind: str | None,
    repo: str,
    number: int,
    other: Callable[[provider.Details], Failure] | None = None,
) -> provider.Details:
    """Refuses an item of another kind than kind, as other gives or else saying which it is,
    and an item opened by an author outside the core trust level. kind None takes either."""
    details = session.details(repo, number)
    if kind is not None and details.kind != kind:
        if other is not None:
            raise other(details)
        named = "a PR" if details.kind == "pr" else "an issue"
        raise Failure(f"{details.reference} is {named}")
    if not session.trusted(repo, details.author):
        shown = "pr (fork)" if details.fork else details.kind
        raise Failure(
            f"{details.reference} {shown} {details.state} {details.author}: opened by an author "
            "outside the core trust level; ask the user to do it"
        )
    return details


def takes_issue(
    session: provider.Session,
    pull: provider.Details,
    cwd: str | Path,
    command: str,
    rest: str = "",
    issues: tracking.Issues | None = None,
    check: Callable[[provider.Details], None] | None = None,
) -> Failure:
    """The refusal of a PR's number, naming command with the PR's feature issue, then rest.
    issues: as for tracking.pull_feature.
    check: raises where that command would refuse the feature issue."""
    from epicycle import tracking

    issues = issues or tracking.Issues(session, [pull.repo])
    issue = tracking.pull_feature(session, pull, issues)
    if issue is None:
        lacked = tracking.no_feature(issues, pull, f"{command} <issue> {rest}".rstrip())
        return Failure(f"{pull.reference} {lacked}")
    if check:
        check(issue)
    named = f"{command} {fix_item(issue, cwd)} {rest}".rstrip()
    return Failure(f"{pull.reference} is a PR; run `{named}`")


def write_decision(
    session: provider.Session,
    holder: provider.Details,
    name: str,
    text: str,
    out: TextIO,
    correction: bool = False,
) -> None:
    from epicycle import epic

    feature = holder.kind == "issue" and bool(epic.FEATURE_TITLE.match(holder.title))
    written = session.edit_body(
        holder.repo,
        holder.number,
        Edit(holder.reference, body.put_decision, name, text, feature),
        correction=correction,
    )
    print(f"{holder.reference} {'decided' if written else 'already decided'}: {name}", file=out)


def check_correction(session: provider.Session, issue: provider.Details) -> None:
    """Refuses a correction of the text of issue, ahead of its write,
    where another orchestrator owns the issue and tracking.corrects does not let it through."""
    from epicycle import tracking

    if not tracking.corrects(issue):
        tracking.check_owner(session, issue)


def sends(text: str) -> list[str]:
    """The open items SEND under Needs attention of text."""
    return [held for held in unchecked(text) if body.name_of(held) == SEND]


def without_send(
    text: str,
    details: provider.Details,
    cwd: str | Path,
    write: Callable[..., str],
    *args: object,
) -> str:
    """write(text, *args); raises ValueError where that puts an open item SEND on details
    and the workspace holding cwd lists an upstream for the repo of details."""
    from epicycle import tracking
    from epicycle import worktree

    out = write(text, *args)
    root = layout.find_workspace(Path(cwd))
    if root is None or not set(sends(out)) - set(sends(text)):
        return out
    ws = config.load_workspace(root)
    repo = worktree.origin_repo(ws, details.repo)
    if repo is not None and tracking.upstream_of(ws, repo) is not None:
        branch = tracking.title_branch(details.title) or "<branch>"
        raise ValueError(f"only epc adds the item {SEND}; run `epc feature ready {branch}`")
    return out


def refuse_ready(
    session: provider.Session, issue: provider.Details, cwd: str | Path, again: str
) -> None:
    """For a write that would hold the gate of the PR of issue: refuses it while that PR is ready.
    again: the command to run after the draft."""
    from epicycle import epic
    from epicycle import feature

    feature.check_draft(epic.feature_pulls(session, issue), again, cwd)


def needs(
    item: str,
    ask: str | None = None,
    done: str | None = None,
    text: str | None = None,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """Refuses, before any write, an item whose body tracking.owned_body refuses.
    ask: lists text as the item named ask, unchecked, under Needs attention of the issue item:
    the first line after the bold name, each further line a sub-bullet.
    Then assigns the user, also where somebody else is assigned.
    Refuses before any write where the workspace names no user,
    and while the issue's PR is ready, naming epc pr draft.
    A rerun with the same text writes no item and redoes the rest.
    done: writes text, the answer, as the Decision of that name,
    then checks the item named done and unassigns the user once no item is unchecked;
    where the workspace names no user, says so in place of the last step."""
    if ask is not None and done is not None:
        raise Failure("pass --ask <name> <text> or --done <name>, not both")
    if ask is None and done is None:
        raise Failure(
            "pass --ask <name> <text>: the item's name, then its text"
            if text is not None
            else "pass --ask <name> <text> or --done <name>"
        )
    if text is not None and not text.strip():
        text = None
    name = (
        item_name(ask, "--ask", "--ask <name> <text>")
        if ask is not None
        else item_name(done, "--done", "--done <name>")
    )
    if ask is not None:
        if text is None:
            raise Failure("the item's text is empty; pass --ask <name> <text>")
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    from epicycle import tracking

    given = shlex.join(["--ask" if ask is not None else "--done", name])
    rest = " ".join([given, *["<text>"] * bool(text)])
    host, repo, number = resolve(item, repo_option, cwd)

    def other(pull: provider.Details) -> Failure:
        issues = tracking.Issues(session, [repo])
        if session.trusted(repo, pull.author):
            tracking.check_owner(session, pull, issues)
        return takes_issue(session, pull, cwd, "epc issue needs", rest, issues)

    try:
        session = provider.session_of(host, cwd)
        details = opened(session, "issue", repo, number, other)
        if details.state != "open":
            raise Failure(f"{details.reference} is {details.state}")
        tracking.check_owner(session, details)
        if ask is not None:
            again = f"epc issue needs {fix_item(details, cwd)} {rest}"
            refuse_ready(session, details, cwd, again)
        if done is not None:
            Edit(details.reference, body.check_need, name)(details.body)
            user = session.user
            if text is not None:
                write_decision(session, details, name, text, out)
            edit = Edit(details.reference, body.check_need, name)
            session.edit_body(repo, number, edit)
            before, left = edit.result
            print(f"{details.reference} {'already done' if before else 'done'}: {name}", file=out)
            if left:
                return 0
            if user is None:
                print(
                    f"{details.reference} left the assignment as it is: {session.no_user()}",
                    file=out,
                )
            elif assigned(details, user):
                session.unassign(repo, number, user)
                print(f"{details.reference} unassigned {user}", file=out)
        else:
            user = session.user
            if user is None:
                raise Failure(session.no_user())
            edit = Edit(details.reference, without_send, details, cwd, body.put_need, name, text)
            written = session.edit_body(repo, number, edit)
            print(
                f"{details.reference} {'needs attention' if written else 'already needs attention'}: {name}",
                file=out,
            )
            hand(session, details, user, out)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    return 0


def hand(session: provider.Session, details: provider.Details, user: str, out: TextIO) -> None:
    """Assigns user to details, where they are not assigned yet."""
    if assigned(details, user):
        print(f"{details.reference} already assigned {user}", file=out)
        return
    session.assign(details.repo, details.number, user)
    print(f"{details.reference} assigned {user}", file=out)


def decide(
    item: str,
    name: str,
    path: str | Path,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    name = item_name(name, "<name>", "epc issue decide <issue> <name> --file <file>")
    text = file_text(path, "the Decision's text")
    host, repo, number = resolve(item, repo_option, cwd)

    def other(pull: provider.Details) -> Failure:
        rest = shlex.join([name, "--file", str(path)])
        check = partial(check_correction, session)
        return takes_issue(session, pull, cwd, "epc issue decide", rest, check=check)

    try:
        session = provider.session_of(host, cwd)
        holder = opened(session, "issue", repo, number, other)
        check_correction(session, holder)
        write_decision(session, holder, name, text, out, correction=True)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    return 0


def edit(
    kind: str,
    item: str,
    old_path: str | Path,
    new_path: str | Path,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """Replaces a passage of the body of an item of kind.
    Of a PR it takes a draft alone: epc pr ready checks the text, and nothing after it does."""
    from epicycle import tracking

    host, repo, number = resolve(item, repo_option, cwd)
    reference = f"{repo}#{number}"
    old = read_file(old_path, f"{reference}: --old").removesuffix("\n")
    new = read_file(new_path, f"{reference}: --new").removesuffix("\n")
    if body.normalised(old) == body.normalised(new):
        raise Failure(
            f"{reference}: --old and --new are the same apart from trailing whitespace; "
            "change the text of --new"
        )
    options = ["--old", str(old_path), "--new", str(new_path)]
    other = "issue" if kind == "pr" else "pr"
    moved = f"epc {other} edit {reference} {shlex.join(options)}"
    held = "an issue" if kind == "pr" else "a PR"
    try:
        session = provider.session_of(host, cwd)
        details = opened(
            session, kind, repo, number, lambda _: Failure(f"{reference} is {held}; run `{moved}`")
        )
        if kind == "pr":
            issues = tracking.Issues(session, [repo])
            tracking.check_owner(session, details, issues)
            again = ["epc", "pr", "edit", fix_item(details, cwd), *options]
            check_draft(session, details, cwd, shlex.join(again), issues)
        else:
            check_correction(session, details)
        edited = Edit(details.reference, without_send, details, cwd, replaced_closed, old, new)
        session.edit_body(repo, number, edited, correction=kind == "issue")
    except provider.HostError as error:
        raise Failure(str(error)) from None
    print(f"{details.reference} edited", file=out)
    return 0


class Changed(NamedTuple):
    """What a function of CHANGES works on: item, which change has read and let through."""

    session: provider.Session
    item: provider.Details
    issues: tracking.Issues
    cwd: str | Path
    repo_option: str | None
    out: TextIO


def change(
    kind: str,
    item: str,
    options: Sequence[str],
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """The one way from a command to a change of an item of kind.
    options: an option of CHANGES as typed, then its values.
    Refuses an item of the other kind, one opened by an author outside the core trust level
    and one of another orchestrator. The reopening of an issue asks for no owner:
    its work has ended, and epc feature take follows it.
    A title that gives a branch back to an issue whose title lost it replaces nothing,
    so on a closed issue it is a correction (check_correction)."""
    from epicycle import tracking

    option, *values = options
    host, repo, number = resolve(item, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        details = opened(session, kind, repo, number)
        issues = tracking.Issues(session, [repo])
        if (kind, option) == ("issue", "--title") and tracking.title_branch(details.title) is None:
            check_correction(session, details)
        elif (kind, option) != ("issue", "--reopen"):
            tracking.check_owner(session, details, issues)
        held = Changed(session, details, issues, cwd, repo_option, out)
        done = CHANGES[option](held, *values)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    print(f"{details.reference} {done}", file=out)
    return 0


def retitle(held: Changed, old: str, new: str) -> str:
    """Gives the item the title new in place of old. A PR takes it as a draft alone.
    Reads the title last, right ahead of the write."""
    session, item = held.session, held.item
    old, new = (one_line(title, "--title", "<old> <new>") for title in (old, new))
    name = fix_item(item, held.cwd)
    if item.kind == "pr":
        again = shlex.join(["epc", "pr", "edit", name, "--title", old, new])
        check_draft(session, item, held.cwd, again, held.issues)
    # The lock of epc plan add, so that no other command takes the branch meanwhile.
    with lock.alone("repo", item.repo):
        found = session.details(item.repo, item.number)
        if found.title != old:
            raise Failure(
                f"{item.reference} has another title than <old>; read it with "
                f"`epc {item.kind} view {name}` and pass it as <old>"
            )
        if item.kind == "issue":
            check_title(held, found, new)
        session.change(found, title=new)
    return "edited"


def check_title(held: Changed, issue: provider.Details, new: str) -> None:
    """Refuses the title new for issue where it drops the branch of a feature,
    moves a feature that has an owner to a branch without a task folder of it here,
    leaves a Base line naming no branch, gives an open issue the branch of another open one,
    or gives a feature a PR that is not of its own work."""
    from epicycle import tracking

    branch, to = tracking.title_branch(issue.title), tracking.title_branch(new)
    if to is None:
        if tracking.is_feature(issue):
            raise Failure(
                f"{issue.reference} is a feature; start <new> with `{branch or '<type>/<slug>'}`:"
            )
        return
    if to == branch:
        return
    place = tracking.repo_of(held.session, issue.repo)
    tasks = tracking.tasks_here(*place, to) if place else []
    works_there = any(task.number == issue.number for task in tasks)
    if branch is not None:
        if not works_there and tracking.owner_of(issue.body) is not None:
            raise Failure(
                f"{issue.reference} has an owner, so its title keeps the branch {branch}; "
                f"start <new> with `{branch}`:"
            )
        check_unstacked(held, issue, branch)
    if issue.state == "open":
        check_free(held, issue, to, "name another branch in <new>")
    if works_there:
        return
    # The PR of other work would end the feature without its own.
    own = fields.closes_line(issue.number)
    for pull in tracking.feature_pulls(held.session, replace(issue, title=new), needed=True):
        if own not in (pull.body or "").splitlines():
            raise Failure(
                f"{pull.reference}, a PR of {to}, does not have the line `{own}`, so it is not "
                f"the work of {issue.reference}; name another branch in <new>"
            )


def check_unstacked(held: Changed, issue: provider.Details, branch: str) -> None:
    """Refuses to take branch from issue while a feature's Base line names the branch."""
    from epicycle import plan
    from epicycle import tracking

    # With another open issue of the branch, those lines still name one.
    if plan.twin_of(held.issues, issue, branch):
        return
    named = [
        other
        for other in plan.dependents_of(held.issues, issue, branch)
        if plan.base_branch(other.body) == branch
    ]
    if named:
        refused = (tracking.owned_body(held.session, other) for other in named)
        step = next(filter(None, refused), None) or (
            f"write that line as {fields.base_line(issue.number)} with "
            "`epc issue edit <issue> --old <file> --new <file>`, then run "
            f"`epc issue edit {fix_item(issue, held.cwd)} --title <old> <new>` again"
        )
        names = ", ".join(other.reference for other in named)
        raise Failure(
            f"{issue.reference} keeps the branch {branch}, which the Base line of "
            f"{names} names; {step}"
        )


def check_free(held: Changed, issue: provider.Details, branch: str, fix: str) -> None:
    """Refuses to give branch to issue while another open issue has it.
    Raises HostError where an issue cannot be read."""
    from epicycle import plan

    if found := plan.twin_of(held.issues, issue, branch):
        raise Failure(
            f"{issue.reference}: {branch} has the open feature issue {found.reference}; {fix}"
        )


def close(held: Changed) -> str:
    """Closes the item: a PR whether draft or ready, an issue once open_work is empty."""
    item = held.item
    if item.state not in ("open", "draft"):
        return f"is already {item.state}"
    if item.kind == "pr":
        held.session.change(item, state="closed")
        return "closed"
    if found := open_work(held.session, item, held.cwd):
        raise Failure(f"{item.reference} stays open: {'; '.join(found)}")
    held.session.change(item, state="closed", state_reason="completed")
    return "closed"


def need_fixes(name: str, open_items: Sequence[str]) -> list[str]:
    """For each of open_items under Needs attention of the issue that name names:
    its text, then the step that checks it once the user has answered."""
    out = []
    for held in open_items:
        done = f"epc issue needs {name} --done"
        if need := body.name_of(held):
            step = f"run `{done} {shlex.quote(need)} <answer>`"
        else:
            step = (
                f"give it a name with `epc issue edit {name} --old <file> --new <file>`, "
                f"then run `{done} <name> <answer>`"
            )
        out.append(
            f"unchecked under {body.NEEDS_ATTENTION}: {' '.join(held.split())}; "
            f"once the user has answered, {step}"
        )
    return out


def open_work(session: provider.Session, issue: provider.Details, cwd: str | Path) -> list[str]:
    """What keeps the issue open, each with what settles it:
    its open items (tracking.unanswered);
    for a feature, that no PR of it merged;
    for another issue, its open sub-issues
    and, once the features among them are closed, what the epic's review asks.
    Raises HostError or Failure where one of these cannot be read."""
    from epicycle import epic
    from epicycle import steps
    from epicycle import tracking

    name = fix_item(issue, cwd)
    out = need_fixes(name, tracking.unanswered(session, issue))
    if tracking.is_feature(issue):
        if tracking.title_branch(issue.title) is None:
            # Its PR is found by the branch.
            out.append(f"its title does not name a branch; run `{tracking.retitle_command(issue)}`")
        elif tracking.merged_pull(session, issue, needed=True) is None:
            pulls = tracking.feature_pulls(session, issue, needed=True)
            if pull := next((pull for pull in pulls if pull.state in tracking.OPEN), None):
                out.append(
                    f"{pull.reference}, the PR of the feature, is open; "
                    "the issue can close once that PR merges"
                )
            else:
                out.append(
                    "no PR of the feature merged; to drop its work, run "
                    f"`epc plan cancel {name} --reason <text>`"
                )
        return out
    subs = session.sub_issues(issue.repo, issue.number)
    if left := [sub for sub in subs if sub.state == "open"]:
        named = ", ".join(tracking.short(sub.repo, sub.number, issue.repo) for sub in left)
        out.append(f"open sub-issues: {named}")
    features = [sub for sub in subs if tracking.is_feature(sub)]
    if features and not any(sub.state == "open" for sub in features):
        asks_review, gap = steps.epic_review(session, issue, epic.completed(session, features))
        if asks_review:
            out.append(f"the epic has no review; run `epc review view {issue.reference}`")
        if gap:
            out.append(steps.gap_words(gap))
    return out


def reopen(held: Changed) -> str:
    from epicycle import tracking

    item = held.item
    if item.kind == "pr":
        return reopen_pull(held)
    if item.state == "open":
        return "is already open"
    with lock.alone("repo", item.repo):
        if branch := tracking.title_branch(item.title):
            check_free(held, item, branch, "go on with that one")
        held.session.change(item, state="open")
    return "reopened"


def reopen_pull(held: Changed) -> str:
    """Opens a closed PR and makes it a draft: its branch may hold commits that no review read."""
    item = held.item
    if item.state == "merged":
        raise Failure(f"{item.reference} is merged, and a merged PR cannot be reopened")
    if item.state == "draft":
        return "is already open"
    name = fix_item(item, held.cwd)
    repo_option = ["-R", held.repo_option] if held.repo_option else []
    to_draft = shlex.join(["epc", "pr", "draft", name, *repo_option])
    if item.state == "open":
        raise Failure(f"{item.reference} is open and ready; run `{to_draft}`")
    try:
        opened_again = held.session.change(item, state="open")
    except provider.HostError as error:
        if not error.unanswered:
            raise
        raise Failure(f"{error}; if the PR is open now, run `{to_draft}`") from None
    return_to_draft(held.session, opened_again, held.issues, held.out, to_draft)
    return "reopened as a draft"


def retarget(held: Changed, base: str) -> str:
    """Sets the base of a draft, then the one that the primary checkout holds for its branch
    and the Base line of its issue.
    The PR goes first, as the host refuses a branch that it lacks; a rerun does the rest."""
    from epicycle import tracking

    session, pull = held.session, held.item
    base = one_line(base, "--base", "<branch>")
    again = shlex.join(["epc", "pr", "edit", fix_item(pull, held.cwd), "--base", base])
    issue = check_draft(session, pull, held.cwd, again, held.issues)
    if leads_back(session, pull, base):
        raise Failure(
            f"{pull.reference} cannot take the base {base}, which leads back to {pull.head}, "
            "the PR's own branch; name another base"
        )
    line = tracking.base_line(held.issues, issue.repo, base)
    primary = holding(session, pull.repo, pull.head)
    written = ""
    try:
        if base != pull.base:
            session.change(pull, base=base)
        written = f"{pull.reference} has the base {base}, but a later write failed: "
        if primary:
            tracking.hold_base(primary, pull.head, base)
        session.edit_body(issue.repo, issue.number, Edit(issue.reference, tracking.set_base, line))
    except (provider.HostError, WorkspaceRefusal) as error:
        # The host refuses a base that it lacks, each time.
        refused = (
            not written
            and isinstance(error, provider.HostError)
            and (error.lasting or error.status == 422)
        )
        rerun = "" if refused else f"; run `{again}` again"
        raise Failure(f"{written}{error}{rerun}") from None
    return f"has the base {base}"


def holding(session: provider.Session, repo: str, branch: str) -> Path | None:
    """The primary checkout of owner/repo that has the branch; None without one."""
    from epicycle import tracking

    place = tracking.repo_of(session, repo)
    if place is None:
        return None
    primary = layout.path(*place)
    held = (primary / ".git").exists() and has_ref(primary, f"refs/heads/{branch}")
    return primary if held else None


def adopt(held: Changed, epic_text: str) -> str:
    """Makes the issue a sub-issue of the epic that epic_text names."""
    from epicycle import plan
    from epicycle import tracking

    item = held.item
    epic_text = one_line(epic_text, "--parent", "<epic>")
    _, repo, number = resolve(epic_text, held.repo_option, held.cwd, keeps=True)
    if plan.is_at(item, (repo, number)):
        return f"is already a sub-issue of {repo}#{number}"
    if tracking.is_feature(item):
        if tracking.title_branch(item.title) is None:
            raise Failure(
                f"the title of {item.reference} does not name a branch; "
                f"run `{tracking.retitle_command(item)}`"
            )
        raise Failure(
            f"{item.reference} is a feature; run "
            f"`epc plan move {fix_item(item, held.cwd)} --epic {repo}#{number}`"
        )
    found = plan.open_epic(held.session, (repo, number))
    held.session.add_sub_issue(found.repo, found.number, item)
    return f"is a sub-issue of {found.reference}"


# The option of `epc issue edit` and `epc pr edit` -> the change it makes,
# which takes the option's values and returns what to say of the item.
CHANGES: dict[str, Callable[..., str]] = {
    "--title": retitle,
    "--close": close,
    "--reopen": reopen,
    "--parent": adopt,
    "--base": retarget,
}


def replaced_closed(text: str, old: str, new: str) -> str:
    """body.replaced, raising ValueError where the edit leaves a fenced block open,
    at the end of the line in which the passage ends or at the end of the body,
    where the body had none open there, or puts into a block a heading below the passage
    that epc reads."""
    out = body.replaced(text, old, new)
    held, result = ("\n".join(body.lines_of(part)[0]) for part in (text, out))
    at = held.find(old)
    head, tail = held[:at], held[at + len(old) :]
    # The whole lines below the passage; an empty new drops the blank ones above them.
    below = tail.lstrip("\n").count("\n") + tail.startswith("\n")
    pairs = (
        (through(held, head + old), through(result, head + new)),
        (held.split("\n"), result.split("\n")),
    )
    advice = "add or remove the two fences of a block together, in --old and --new"
    before = headings(held, below)
    if hidden := before.keys() - headings(result, below).keys():
        raise ValueError(
            f'the edit puts the heading "{before[max(hidden)]}" into a fenced block; {advice}'
        )
    if any(body.ends_open(b) and not body.ends_open(a) for a, b in pairs):
        raise ValueError(f"the edit leaves a fenced block open; {advice}")
    return out


def headings(text: str, last: int) -> dict[int, str]:
    """The headings epc reads outside a fence among the last lines of text,
    each under its place from the end."""
    from epicycle import tracking

    named = (tracking.TASKS, body.NEEDS_ATTENTION, body.DECISIONS)
    lines = text.split("\n")
    return {
        len(lines) - i: lines[i].strip()
        for i in body.unfenced(lines)
        if len(lines) - i <= last
        and body.HEADING.match(lines[i])
        and (body.title(lines[i]) in named or fields.opening_task(lines[i]))
    }


def through(text: str, passage: str) -> list[str]:
    """The lines of text through the one in which passage, a start of text, ends."""
    passage = passage.rstrip("\n")
    return text.split("\n")[: passage.count("\n") + 1] if passage else []


def check_draft(
    session: provider.Session,
    pull: provider.Details,
    cwd: str | Path,
    again: str,
    issues: tracking.Issues,
) -> provider.Details:
    """The feature issue of pull; refuses a PR that is no draft or has not its one open issue."""
    from epicycle import tracking

    if pull.state == "open":
        raise Failure(
            f"{pull.reference} is ready; run `epc pr draft {fix_item(pull, cwd)}`, "
            f"then `{again}` again"
        )
    if pull.state != "draft":
        raise Failure(f"{pull.reference} is {pull.state}")
    issue = tracking.pull_feature(session, pull, issues)
    if issue is None:
        raise Failure(f"{pull.reference} {tracking.no_feature(issues, pull, again)}")
    return issue


def base_pull(session: provider.Session, pull: provider.Details) -> provider.Details | None:
    """The open PR of the base branch of pull; None for a PR into the default branch."""
    if not pull.base or pull.base == session.default_branch(pull.repo):
        return None
    return next(
        (
            found
            for found in session.head_pulls(pull.repo, pull.base, "open")
            if session.trusted_open(found)
        ),
        None,
    )


def leads_back(session: provider.Session, pull: provider.Details, base: str) -> bool:
    """Whether the branch base builds on the branch of pull, by the bases of the other open PRs.
    A PR based on such a branch and pull would each merge into the other."""
    default, pulls = session.default_branch(pull.repo), other_pulls(session, pull)
    queue, seen = [base], set()
    while queue:
        at = queue.pop()
        if at == pull.head:
            return True
        # The default branch builds on no other, whatever PR merges it back.
        if at != default and at not in seen:
            seen.add(at)
            queue += [found.base for found in pulls if found.head == at]
    return False


def unopened_base(issues: tracking.Issues, pull: provider.Details) -> str:
    from epicycle import tracking

    try:
        feature = issues.feature(pull.base, pull.repo)
    except tracking.Doubled as error:
        return f"its base {pull.base} has no open PR: {error}"
    if feature is None:
        return (
            f"its base {pull.base} has no open PR and no feature issue; "
            f"{tracking.base_command(issues.session, pull, issues.session.default_branch(pull.repo))}"
        )
    return f"its base {pull.base} has no open PR: finish a task of {feature.reference} to open the PR of {pull.base}"


def other_pulls(session: provider.Session, pull: provider.Details) -> list[provider.Details]:
    """The other open PRs of pull's repo by a core author, not from a fork, by number."""
    return sorted(
        (
            found
            for found in session.open_pulls(pull.repo)
            if found.number != pull.number and not found.fork and session.trusted_open(found)
        ),
        key=lambda found: found.number,
    )


def placed(pull: provider.Details, cwd: str | Path) -> tuple[layout.Workspace, str] | None:
    """(the workspace holding cwd, its name of pull's repo); None outside a workspace."""
    from epicycle import review

    root = layout.find_workspace(Path(cwd))
    if root is None:
        return None
    ws = config.load_workspace(root)
    return ws, review.repo_of(ws, pull.repo)


def conflict_gates(
    session: provider.Session, pull: provider.Details, cwd: str | Path, judged: bool
) -> list[str]:
    """A gate for pull's conflict with its base, which the host judged or git finds in text;
    without one, for a draft, a gate for each ready PR it conflicts with in text
    as epc feature merge merges them, past merged parents,
    a PR based on its branch aside.
    A ready PR takes none of the latter: of two that conflict, the one marked first stays ready.
    A commit the primary lacks conflicts with nothing."""
    from epicycle import history

    held = placed(pull, cwd)
    primary = layout.path(*held) if held else None

    def paths(ours: str, theirs: str, env: dict[str, str] | None = None) -> str:
        if primary is None or not has_commit(primary, ours) or not has_commit(primary, theirs):
            return ""
        return ", ".join(merge_tree(primary, ours, theirs, env=env)[1])

    def beside(other: provider.Details) -> str:
        if held is None or primary is None:
            return ""
        known = history.grafts(*held, pull.sha, other.sha)
        with history.replacing(primary, known) as env:
            return paths(pull.sha, other.sha, env)

    # The PR merges into its base, as on the host: the base's .gitattributes count.
    found = paths(history.host_base(primary, pull.base), pull.sha) if primary else ""
    if judged or found:
        where = f" in {found}" if found else ""
        return [f"conflicts with {pull.base}{where}: run {merge_command(pull, cwd)}"]
    if pull.state != "draft":
        return []
    return [
        f"conflicts with {other.reference}, a ready PR, in {found}: "
        f"run {merge_command(pull, cwd, other.head)}"
        for other in other_pulls(session, pull)
        if other.state == "open" and other.base != pull.head and (found := beside(other))
    ]


def holders(
    session: provider.Session,
    pull: provider.Details,
    cwd: str | Path,
    others: Sequence[provider.Details] | None = None,
    default: str | None = None,
) -> list[provider.Details]:
    """The open PRs of pull's repo that pull waits for, by number:
    the PR of its base branch, and each PR it holds a commit of.
    A PR's own commits are those on its first-parent chain past the default branch and its base,
    which leaves out what it merged from another branch.
    Of two that hold each other, the descendant waits, else the higher number.
    A fork's PR, one by an author outside the core trust level
    and one whose head the primary lacks hold nothing back.
    For a feature without a PR, others gives the others and default the default branch,
    each as feature.change does."""
    from epicycle import history

    others = other_pulls(session, pull) if others is None else others
    held = placed(pull, cwd)
    if not others or held is None:
        return []
    ws, repo = held
    primary = layout.path(ws, repo)
    default = default or session.default_branch(pull.repo)
    last = history.host_base(primary, default)
    sides = [pull.sha, *(other.sha for other in others), last]
    known = history.grafts(ws, repo, *sides)

    def commits(found: provider.Details, own: bool = False) -> set[str]:
        if not has_commit(primary, found.sha):
            return set()
        args = [found.sha, f"^{last}"]
        base = history.host_base(primary, found.base)
        if own and has_ref(primary, base):
            args = ["--first-parent", *args, f"^{base}"]
        return set(git("rev-list", *args, cwd=primary, env=env).split())

    def holds(one: provider.Details, other: provider.Details) -> bool:
        stacked = one.base != default and one.base == other.head
        return stacked or bool(commits(one) & commits(other, own=True))

    def descends(one: provider.Details, other: provider.Details) -> bool:
        return one.sha != other.sha and is_ancestor(primary, other.sha, one.sha)

    def waits_for(other: provider.Details) -> bool:
        if not holds(pull, other):
            return False
        if descends(pull, other):
            return True
        if descends(other, pull):
            return False
        return pull.number > other.number or not holds(other, pull)

    with history.replacing(primary, known) as env:
        return [other for other in others if waits_for(other)]


def waiting(lines: list[str]) -> dict[int, int]:
    """The waiting lines under Needs attention: index -> the number of the PR it names."""
    start, end = body.section(lines, body.NEEDS_ATTENTION) or (0, 0)
    found = {
        index: WAITING.fullmatch(lines[index].rstrip())
        for index in body.unfenced(lines)
        if start <= index < end
    }
    return {index: int(held[1]) for index, held in found.items() if held}


def waits(body_text: str) -> bool:
    """Whether an issue's Needs attention has a waiting line."""
    return bool(waiting(body.lines_of(body_text)[0]))


def awaited(body_text: str) -> list[int]:
    """The PR numbers the waiting lines of an issue's Needs attention name."""
    return list(waiting(body.lines_of(body_text)[0]).values())


def put_waiting(text: str, numbers: Sequence[int]) -> str:
    """text with one waiting line for each of numbers, closing Needs attention,
    in place of those it held."""
    lines, newline = body.lines_of(text)
    dropped = waiting(lines)
    put = [WAITS.format(number) for number in numbers]
    if not put and not dropped:
        return text
    rest = newline.join(line for index, line in enumerate(lines) if index not in dropped)
    return body.put_first(rest, [], put)


def unchecked(text: str) -> list[str]:
    """The unchecked items under Needs attention of text."""
    found = body.needs(body.lines_of(text)[0]) or ()
    return [held.rstrip() for _, checked, held in found if not checked]


def settled(text: str, again: str) -> str:
    """text without its waiting lines; raises ValueError where it holds an unchecked item,
    naming again, the command to run once each is checked."""
    if found := unchecked(text):
        raise ValueError(
            f"unchecked under {body.NEEDS_ATTENTION}: {'; '.join(found)}; "
            f"run `{again}` again once each is checked"
        )
    return put_waiting(text, [])


def unfinished(issue: provider.Details, repo: str) -> list[str]:
    """The gates of the tasks of a feature issue of the workspace's repo:
    one for the tasks neither finished nor cancelled,
    one for what the issue shows of a task and epc cannot read."""
    from epicycle import tracking

    lines = body.lines_of(issue.body)[0]
    ended = (fields.DONE, fields.CANCELLED)
    left = ", ".join(
        f"{task} {line.status}"
        for task, (_, line) in tracking.task_lines(lines, repo).items()
        if line.rank not in ended
    )
    out = []
    if left:
        out.append(
            f"{issue.reference} has unfinished tasks ({left}): finish each, "
            "or run `epc task cancel <task> --reason <text>`"
        )
    if unread := tracking.unreadable(lines, issue.number):
        out.append(
            f"{issue.reference}: cannot read {'; '.join(unread)}; with `epc issue edit "
            f"{issue.reference}`, write each task's line once under ## {tracking.TASKS} as "
            f"{tracking.line_form('#<n>.<k>')}, move other text out of {tracking.TASKS} "
            "or indent it below a task, and close an open fence"
        )
    return out


def waited_issues(
    issue: provider.Details, elsewhere: bool = False
) -> dict[tuple[str, int], tuple[str, int]]:
    """membership.key -> (owner/repo, number) of each issue that a task of issue waits for,
    cancelled tasks aside. elsewhere: only the issues of other repos."""
    from epicycle import membership
    from epicycle import tasks
    from epicycle import tracking

    lines = body.lines_of(issue.body)[0]
    return {
        membership.key(ref): ref
        for task, (_, line) in tracking.task_lines(lines, issue.repo.split("/")[1]).items()
        if line.rank != fields.CANCELLED
        for ref, _ in tasks.wait_items(lines, task, issue.repo)
        if not (elsewhere and ref[0].lower() == issue.repo.lower())
    }


def feature_waits(
    session: provider.Session, issue: provider.Details
) -> tuple[list[str], list[provider.Details]]:
    """(gates, together) of issue's waits for other repos.
    The group: issue and each open issue that it waits for and that waits back, through any number.
    A group of three or more is a circle, refused.
    Else a gate is each open or unreadable issue of another repo, outside the group,
    that the group waits for. together: the other issue of a group of two.
    Waits are read of an issue whose author is core in its repo."""
    from epicycle import membership

    here = membership.key((issue.repo, issue.number))
    queue, found = list(waited_issues(issue, elsewhere=True).items()), {}
    waits = {}  # those of each open issue of found
    for key, ref in queue:
        if key == here or key in found:
            continue
        try:
            found[key] = session.details(*ref)
        except provider.HostError as error:
            if not error.lasting:
                raise
            found[key] = error
        else:
            other = found[key]
            if other.state == "open":
                core = session.trusted(other.repo, other.author)
                waits[key] = waited_issues(other) if core else {}
                queue += waits[key].items()
    group = {here}
    while more := {key for key, theirs in waits.items() if theirs.keys() & group} - group:
        group |= more
    partners = [found[key] for key in waits if key in group]
    if len(partners) > 1:
        names = ", ".join(member.reference for member in (issue, *partners))
        return [
            f"{names} wait for each other in a circle: "
            "ask the user which wait to drop, then drop it with `epc issue edit`"
        ], []
    gates = {}
    for waiter in (issue, *partners):
        for key, (own, number) in waited_issues(waiter, elsewhere=True).items():
            other = found.get(key)
            if key in group:
                continue
            if isinstance(other, provider.HostError):
                gates[key] = (
                    f"cannot read {own}#{number} ({other}): correct the Waits for with "
                    f"`epc issue edit {waiter.reference}`, or give the token access"
                )
            elif key in waits:
                gates[key] = (
                    f"{found[key].reference} is open and a task of {waiter.reference} waits for it"
                )
    return list(gates.values()), partners


def gates(
    session: provider.Session,
    pull: provider.Details,
    issue: provider.Details | None,
    cwd: str | Path,
    own: Sequence[str] = (),
    checks: provider.Checks | None = None,
) -> tuple[list[str], list[provider.Details]]:
    """(gates, together): the gates that refuse pull, each naming its fix.
    pull: a PR, or a feature without one (feature.change); issue: its feature issue.
    together: as feature_waits gives it.
    own: the gates of a PR beside these; checks: a PR's, as review.head_checks gives them.
    The gates: a finished head or base (history.finished), alone, since it takes no fix of another;
    each task of the issue finished or cancelled;
    no gate that feature_waits names;
    review.ready_gates, read in the workspace holding cwd;
    no unchecked item on the issue;
    no failed check, pending ones passing;
    no conflict that conflict_gates names;
    no task worktree of the feature in the workspace, a merge under way included."""
    from epicycle import history
    from epicycle import review
    from epicycle import tracking

    if place := placed(pull, cwd):
        base = history.host_base(layout.path(*place), pull.base)
        if not pull.fork and (why := history.finished(*place, pull.head, pull.sha)):
            return [why], []
        if merged := history.ending_pull(*place, pull.base, base):
            fix = tracking.base_command(session, pull, session.default_branch(pull.repo))
            return [history.ended_reason(pull.base, merged, fix)], []
    out = list(own)
    if issue and place:
        out += unfinished(issue, place[1])
    waited, together = feature_waits(session, issue) if issue else ([], [])
    out += waited
    out += review.ready_gates(session, pull, issue, cwd, checks) + task_gates(pull, cwd)
    if issue is not None and (found := unchecked(issue.body)):
        out.append(
            f"unchecked under {body.NEEDS_ATTENTION} of {issue.reference}: {'; '.join(found)}"
        )
    failed = [run for run in checks.runs if run.holds] if checks else []
    if failed:
        out.append(f"checks failed: {provider.listed(failed)}")
    judged = bool(pull.conflicts) or (checks is not None and checks.verdict == "conflicting")
    return out + conflict_gates(session, pull, cwd, judged), together


def held(
    issues: tracking.Issues, pull: provider.Details, cwd: str | Path
) -> tuple[list[str], provider.Checks, provider.Details | None, list[provider.Details]]:
    """(gates, checks, issue, together): the gates that epc pr ready refuses pull on,
    each naming its fix, pull's head checks, and its feature issue, never None without a gate.
    issues: as for tracking.pull_feature.
    together: as feature_waits gives it.
    The gates: a base that epc sync sets (tracking.moves_base), alone;
    else those that gates names, and the PR's own:
    one open feature issue (tracking.pull_feature);
    an open PR for a base branch other than the default."""
    from epicycle import review
    from epicycle import tracking

    session = issues.session
    checks, default = review.head_checks(session, pull, cwd), session.default_branch(pull.repo)
    # A host failure raises: an issue left unread never passes.
    issue = tracking.pull_feature(session, pull, issues)
    if tracking.moves_base(issues, pull):
        return [f"its base {pull.base} merged; run `epc sync`"], checks, issue, []
    own = [] if issue else [f"the PR {tracking.no_feature(issues, pull, '')}"]
    if default and pull.base != default and base_pull(session, pull) is None:
        own.append(unopened_base(issues, pull))
    found, together = gates(session, pull, issue, cwd, own, checks)
    return found, checks, issue, together


def has_worktree(pull: provider.Details, cwd: str | Path) -> bool:
    """Whether the feature worktree of pull's head stands in the workspace holding cwd."""
    from epicycle import review

    root = layout.find_workspace(Path(cwd))
    if root is None:
        return False
    ws = config.load_workspace(root)
    return (layout.path(ws, review.repo_of(ws, pull.repo), pull.head) / ".git").exists()


def task_gates(pull: provider.Details, cwd: str | Path) -> list[str]:
    """One gate for each task worktree of pull's feature standing in the workspace holding cwd,
    naming the finish and the cancel that clear it,
    or for a merge under way the continue and the abort.
    None where the workspace lacks the feature."""
    from epicycle import review
    from epicycle import worktree

    root = layout.find_workspace(Path(cwd))
    if root is None or not has_worktree(pull, cwd):
        return []
    ws = config.load_workspace(root)
    repo = review.repo_of(ws, pull.repo)
    out = []
    for place in layout.checkouts(ws):
        if place.kind != "task" or place.repo != repo or place.folder != pull.head:
            continue
        # A task checkout in a branch folder has its task folder.
        assert place.task is not None
        task = (
            worktree.MERGE_TASK
            if place.task == worktree.MERGE_TASK
            else layout.folder_task(place.task)
        )
        if task is None:
            continue
        named = "a merge" if task == worktree.MERGE_TASK else f"task {task}"
        out.append(
            f"{named} of {pull.head} has a worktree at {place.root}: {worktree.task_fixes(task, pull.head)}"
        )
    return out


def ready(
    item: str, repo_option: str | None = None, cwd: str | Path = ".", out: TextIO = sys.stdout
) -> int:
    """Marks the PR named item ready.
    Fetches origin first.
    Needs: a body passing tracking.owned_body, a recorded base that is current
    and the gates held names.
    A draft that holders names a PR for stays a draft:
    its issue gets a waiting line for each, and nothing else changes.
    Then, outside a cloud session, the PR's description loses the footers of such a session;
    the issue loses its waiting lines, as settled does;
    a draft becomes ready where its head is still the one judged;
    the waiting lines return where either of these two fails;
    the feature issue's status turns In review, best effort;
    then the user's review is requested, as request_review does."""
    host, repo, number = resolve(item, repo_option, cwd)
    again = shlex.join(["epc", "pr", "ready", item, *(["-R", repo_option] if repo_option else [])])
    try:
        session = provider.session_of(host, cwd)
        details = opened(session, "pr", repo, number)
        if details.state not in ("open", "draft"):
            raise Failure(f"{details.reference} is {details.state}")
        from epicycle import tracking

        issues = tracking.Issues(session, [repo])
        tracking.check_owner(session, details, issues)
        held_in = placed(details, cwd)
        if held_in is not None:
            from epicycle import history

            try:
                git("fetch", "-q", "origin", cwd=layout.path(*held_in))
            except WorkspaceRefusal as error:
                raise Failure(
                    f"{details.reference} stays as it is: {error}; "
                    f"run `{again}` again once origin is reachable"
                ) from None
            if history.stale(*held_in, details):
                # epc sync sets the base of a PR with a feature worktree only.
                add = (
                    ""
                    if has_worktree(details, cwd)
                    else f"{feature_command('start', details, cwd)}, then "
                )
                raise Failure(
                    f"{details.reference} stays as it is: {host.name} records a stale base for "
                    f"the PR; run {add}`epc sync`, then `{again}`"
                )
        gates, checks, issue, together = held(issues, details, cwd)
        if gates:
            raise Failure(f"{details.reference} stays as it is: {'; '.join(gates)}")
        assert issue is not None
        for found in together:
            print(
                f"{found.reference}, whose tasks wait for {issue.reference}, goes upstream on its own"
                if tracking.goes_upstream(session, found.repo)
                else f"{details.reference} merges together with {found.reference}, "
                f"whose tasks wait for {issue.reference}",
                file=out,
            )
        if checks.verdict == "pending":
            running = [run for run in checks.runs if run.state == provider.State.PENDING]
            print(
                f"{details.reference} checks pending ({provider.listed(running) if running else checks.described()})",
                file=out,
            )
        else:
            print(f"{details.reference} checks passed ({checks.described()})", file=out)
        others = holders(session, details, cwd) if details.state == "draft" else []
        if others:
            numbers = [found.number for found in others]
            edit = Edit(issue.reference, put_waiting, numbers)
            session.edit_body(repo, issue.number, edit)
            names = ", ".join(found.reference for found in others)
            print(
                f"{details.reference} stays a draft: it has the commits of {names}; "
                "epc autopilot marks it ready after the merge",
                file=out,
            )
            return 0
        if not environment.REMOTE_SESSION.read():
            session.drop_footer(repo, number)
        session.edit_body(repo, issue.number, Edit(issue.reference, settled, again))
        user = session.user
        if user is None:
            print(
                f"{details.reference} left the review request alone: {session.no_user()}", file=out
            )
        try:
            # The user merges on the mark alone, so it follows each write that can refuse.
            session.ready(repo, number, details.sha)
        except provider.HostError:
            # epc next names the rerun of a waiting PR by these lines.
            if waits(issue.body):
                edit = Edit(issue.reference, put_waiting, awaited(issue.body))
                session.edit_body(repo, issue.number, edit)
            raise
        print(f"{details.reference} ready", file=out)
        # The status is best effort.
        with contextlib.suppress(provider.HostError, WorkspaceRefusal):
            session.advance(issue, "In review")
        if user is not None:
            request_review(session, details, user, cwd, out)
    except provider.HostError as error:
        raise Failure(f"{error}; run `{again}` again") from None
    return 0


def request_review(
    session: provider.Session, pull: provider.Details, user: str, cwd: str | Path, out: TextIO
) -> None:
    """Requests user's review of the ready PR pull;
    writes nothing where the request is pending or user opened pull.
    A failed request refuses and names the command to run again."""
    rerun = f"epc pr ready {fix_item(pull, cwd)}"
    if pull.author.lower() == user.lower():
        print(f"{pull.reference} requests no review: {user} opened the PR", file=out)
        return
    try:
        if user.lower() in (
            login.lower() for login in session.requested_reviewers(pull.repo, pull.number)
        ):
            print(f"{pull.reference} already requests the review of {user}", file=out)
            return
        session.request_review(pull.repo, pull.number, user)
    except provider.HostError as error:
        raise Failure(
            f"{pull.reference} is ready, but requesting the review of {user} failed: {error}; "
            f"run `{rerun}` again"
        ) from None
    print(f"{pull.reference} requested the review of {user}", file=out)


def reply(
    item: str,
    comment: int,
    text: str | None = None,
    file: str | Path | None = None,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """Posts text, or the text of file, in the thread of review comment `comment` of the PR item;
    prints the reply's URL.
    Refuses an id naming no review comment of that PR,
    and a PR whose body fails tracking.owned_body."""
    text = given_text(text, file, "reply")
    host, repo, number = resolve(item, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        details = opened(
            session,
            "pr",
            repo,
            number,
            lambda held: Failure(f"{held.reference} is an issue; run `epc issue view <issue>`"),
        )
        from epicycle import tracking

        tracking.check_owner(session, details)
        thread = session.review_thread(repo, number, comment)
        if thread is None:
            raise Failure(
                f"{details.reference} has no review comment {comment}; "
                f"run `epc pr view {fix_item(details, cwd)}`"
            )
        print(session.reply_review(repo, number, thread, text), file=out)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    return 0


def resume(session: provider.Session, issue: provider.Details, out: TextIO) -> None:
    """Turns the status of the open issue to In progress; a refused write prints one line."""
    if issue.state != "open" or issue.status not in provider.STATUSES:
        return
    try:
        if session.set_status(issue, "In progress"):
            print(f"{issue.reference} In progress", file=out)
    except provider.HostError as error:
        print(f"{issue.reference}: cannot set its status: {error}", file=out)


def draft(
    item: str, repo_option: str | None = None, cwd: str | Path = ".", out: TextIO = sys.stdout
) -> int:
    """Returns the open PR named item to draft (return_to_draft).
    Refuses a PR that is merged or closed, opened outside the core trust level,
    or whose body fails tracking.owned_body."""
    from epicycle import tracking

    host, repo, number = resolve(item, repo_option, cwd)
    again = shlex.join(["epc", "pr", "draft", item, *(["-R", repo_option] if repo_option else [])])
    try:
        session = provider.session_of(host, cwd)
        details = opened(session, "pr", repo, number)
        if details.state not in ("open", "draft"):
            raise Failure(f"{details.reference} is {details.state}")
        issues = tracking.Issues(session, [repo])
        tracking.check_owner(session, details, issues)
    except provider.HostError as error:
        raise Failure(f"{error}; run `{again}` again") from None
    return_to_draft(session, details, issues, out, again)
    return 0


def return_to_draft(
    session: provider.Session,
    pull: provider.Details,
    issues: tracking.Issues,
    out: TextIO,
    again: str,
) -> None:
    """The PR turns draft first, so a failed write leaves it a draft; a rerun does the rest.
    The feature issue loses its waiting lines.
    Removes the user's review request, which stays where the PR also asks a team
    that the app cannot see;
    turns the feature issue's status to In progress, best effort:
    a refused write prints one line.
    again: the command a host failure tells the user to run."""
    from epicycle import tracking

    repo, number = pull.repo, pull.number
    try:
        feature = tracking.pull_feature(session, pull, issues)
        if pull.state == "draft":
            print(f"{pull.reference} is a draft already", file=out)
        else:
            session.mark(repo, number, pull.node, False)
            print(f"{pull.reference} returned to draft", file=out)
        if feature is not None and waits(feature.body):
            session.edit_body(repo, feature.number, Edit(feature.reference, put_waiting, []))
            print(f"{feature.reference} no longer waits for another PR", file=out)
        user = session.user
        if user is None:
            print(f"{pull.reference} left the review request alone: {session.no_user()}", file=out)
        elif user.lower() in (login.lower() for login in session.requested_reviewers(repo, number)):
            # GitHub refuses the removal with 422
            # where the PR also asks a team that the app cannot see.
            try:
                session.unrequest_review(repo, number, user)
                print(f"{pull.reference} removed the review request of {user}", file=out)
            except provider.HostError as error:
                if error.status != 422:
                    raise
        if feature is not None:
            resume(session, feature, out)
    except provider.HostError as error:
        raise Failure(f"{error}; run `{again}` again") from None


def wrong_assignee(
    session: provider.Session, issue: provider.Details
) -> Literal["assign", "unassign"] | None:
    """What epc sync does with the user's assignment to issue, by its Needs attention:
    assigns the user where an item is unchecked, nobody is assigned
    and no other orchestrator owns the feature, whose own user the item is for;
    unassigns them where none is unchecked."""
    from epicycle import tracking

    user, pending = session.user, body.pending(issue.body)
    if issue.state != "open" or user is None or pending is None:
        return None
    wrong = not issue.assignees if pending else assigned(issue, user)
    if not wrong or (pending and tracking.owned_body(session, issue)):
        return None
    # The author's trust comes last, since it can take a request.
    if not session.trusted(issue.repo, issue.author):
        return None
    return "assign" if pending else "unassign"


def correct_assignees(issues: tracking.Issues, out: TextIO = sys.stdout) -> list[str]:
    """Assigns or unassigns the user on each of issues, as wrong_assignee says.
    Judges an issue on a new read, since the list can be older than another command's write.
    Returns the host failures."""
    session = issues.session
    user = session.user
    if user is None:
        print(f"epc: left assignments as they are: {session.no_user()}", file=out, flush=True)
        return []
    failed = []
    for repo in issues.repos:
        try:
            found = issues.opened(repo)
        except provider.HostError as error:
            failed.append(f"cannot read the open issues of {repo}: {error}; run `epc sync` again")
            continue
        for issue in found:
            try:
                if wrong_assignee(session, issue) is None:
                    continue
                change = wrong_assignee(session, session.details(repo, issue.number))
                if change == "assign":
                    session.assign(repo, issue.number, user)
                    done = f"assigned {user} to {issue.reference}, which has an unchecked item"
                elif change == "unassign":
                    session.unassign(repo, issue.number, user)
                    done = f"unassigned {user} from {issue.reference}, which has no unchecked item"
                else:
                    continue
            except provider.HostError as error:
                failed.append(
                    f"{issue.reference}: cannot correct the assignment of {user}: {error}; "
                    "run `epc sync` again"
                )
                if isinstance(error, provider.NotAssigned):
                    break
                continue
            print(f"epc: {done}", file=out, flush=True)
    return failed
