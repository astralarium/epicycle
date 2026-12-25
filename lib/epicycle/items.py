"""epc pr and issue commands: view, needs, decide, edit, body, ready, reply and draft."""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import TextIO

from epicycle import body
from epicycle import config
from epicycle import fields
from epicycle import layout
from epicycle import provider
from epicycle.git import Failure as WorkspaceRefusal
from epicycle.git import git
from epicycle.git import has_commit
from epicycle.git import has_ref
from epicycle.git import is_ancestor
from epicycle.git import merge_tree

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Sequence

NO_USER = "the token belongs to a bot or has no login; set EPICYCLE_USER=<login>"
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# The Needs attention line of a draft that waits for another PR, which epc autopilot reads.
WAITS = "- Ready once #{} merges"
WAITING = re.compile(r"\d+".join(map(re.escape, WAITS.split("{}"))))


class Failure(WorkspaceRefusal):
    """A refusal or host failure; the command exits 1."""


def default_repo(cwd: str | Path) -> tuple[provider.GitHub, str]:
    """(host, owner/repo) of a bare number: the checkout's origin, else the workspace's one repo."""
    root = layout.checkout_root(Path(cwd))
    if root is not None:
        url = provider.origin_url(root)
        host, repo = provider.provider(url)
        if host is None:
            raise Failure(
                f"the origin of {root}, {url or 'unset'}, is on a host epc has no provider for; "
                "name the issue or PR as <owner>/<repo>#<n>"
            )
        assert repo is not None
        return host, repo
    held = layout.find_workspace(Path(cwd))
    if held is None:
        raise Failure(
            "a bare number names an issue or PR of the current checkout or workspace; "
            "pass -R <owner>/<repo> or name <owner>/<repo>#<n>"
        )
    origins = [
        (name, provider.provider(config.origin(entry)))
        for name, entry in config.load_workspace(held).repos.items()
    ]
    if len(origins) == 1:
        name, (host, repo) = origins[0]
        if host is None:
            raise Failure(f"the origin of the repo {name} is on a host epc has no provider for")
        assert repo is not None
        return host, repo
    listed = ", ".join(repo or name for name, (_, repo) in origins) or "none"
    raise Failure(f"the workspace holds several repos, {listed}; pass -R <owner>/<repo>")


def resolve(
    text: str, repo_option: str | None, cwd: str | Path
) -> tuple[provider.GitHub, str, int]:
    """(host, owner/repo, number) of the item text names."""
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


def render(
    details: provider.Details, parts: list[provider.Part], trust: Callable[[str, str], str]
) -> list[str]:
    """trust(author, association) gives an author's trust level.
    A core author's text prints as written, the others' fenced.
    A review comment's file and line, which the head branch's pushers chose,
    go in the heading where the opener and the commenter are core and
    the head is in the repo itself,
    else in the fence."""
    kind = "pr (fork)" if details.fork else details.kind
    opener = trust(details.author, details.association)
    lines = [
        f"{details.reference} {kind} {details.state}",
        f"author: {labelled(details.author, opener)}",
        f"assignees: {', '.join(details.assignees) or 'none'}",
        f"milestone: {details.milestone or 'none'}",
    ]
    head = [f"head: {details.head}"] if details.kind == "pr" and not details.fork else []
    base = [f"base: {details.base}"] if details.kind == "pr" and not details.fork else []
    if opener == provider.CORE:
        lines += [f"title: {details.title}", *base, *head]
        if details.body.strip():
            lines += ["", *details.body.rstrip("\n").split("\n")]
    else:
        opening = [f"title: {details.title}", *head, "", details.body]
        lines += [
            *base,
            "",
            f"title and body by {labelled(details.author, opener)}:",
            *fence("\n".join(opening)),
        ]
    for part in threaded(parts):
        held = trust(part.author, part.association)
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


def view(
    kind: str,
    text: str,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    host, repo, number = resolve(text, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        details = session.details(repo, number)
        if details.kind != kind:
            raise Failure(
                f"{details.reference} is {'a PR' if details.kind == 'pr' else 'an issue'}; "
                f"run `epc {details.kind} view {details.reference}`"
            )
        parts = session.parts(details)
        lines = render(
            details,
            parts,
            lambda author, association: session.trust_level(repo, author, association),
        )
    except provider.HostError as error:
        raise Failure(str(error)) from None
    print("\n".join(lines), file=out)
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
        raise Failure(f"{flag} takes {what}, one line: {value!r}")
    return held


def read_file(path: str | Path, flag: str) -> str:
    """Refuses an unreadable file. flag: the option that takes path, after any refusal prefix."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Failure(
            f"{flag} {path} went unread: {getattr(error, 'strerror', None) or error}; "
            "pass a readable text file"
        ) from None


def file_text(path: str | Path, what: str) -> str:
    """Refuses an unreadable or blank file. what: what the file holds."""
    text = read_file(path, "--file")
    if not text.strip():
        raise Failure(f"--file {path} is empty; write {what} into {path}")
    return text


def comment_reason(
    session: provider.Session, item: provider.Details, reason: str, rerun: str, out: TextIO
) -> None:
    """Comments reason on item unless a core author's comment holds it; prints which.
    rerun: the command a host failure tells the user to run."""
    try:
        held = any(
            (comment.get("body") or "").strip() == reason
            and session.trusted(item.repo, provider.login(comment.get("user")))
            for comment in session.pages(session.host.comments_url(item.repo, item.number))
        )
    except provider.HostError as error:
        raise Failure(
            f"the comments of {item.reference} went unread: {error}; run `{rerun}` again"
        ) from None
    try:
        if not held:
            session.comment(item.repo, item.number, reason)
    except provider.HostError as error:
        raise Failure(
            f"{item.reference}: its reason went unwritten: {error}; run `{rerun}` again"
        ) from None
    print(
        f"{item.reference}: {'holds the comment' if held else 'commented'} {reason}",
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
        raise Failure(f"{flag} takes a name of one line without **: {name!r}")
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
    """The `epc worktree merge` of details' head, taking base where given."""
    taken = [base] if base else []
    return worktree_command("merge", details, cwd, *taken)


def worktree_command(verb: str, details: provider.Details, cwd: str | Path, *args: str) -> str:
    """The `epc worktree <verb>` of details' head, with --repo in a workspace of several repos."""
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
    return "`" + shlex.join(["epc", "worktree", verb, details.head, *args, *named]) + "`"


def opened(
    session: provider.Session,
    kind: str,
    repo: str,
    number: int,
    command: str,
    cwd: str | Path,
    on_pr: Callable[[provider.Details], str] | None = None,
    usage: str | None = None,
) -> provider.Details:
    """Refuses another kind (a PR names on_pr(details) where given, an issue names usage)
    and an item opened by an author outside the core trust level."""
    details = session.details(repo, number)
    if details.kind != kind and command == "needs":
        raise Failure(
            f"{details.reference} is {'a PR' if details.kind == 'pr' else 'an issue'}; "
            f"run `epc {details.kind} needs {fix_item(details, cwd)}`"
        )
    if details.kind != kind and kind == "pr":
        raise Failure(
            f"{details.reference} is an issue; epc pr {command} takes a PR: run `{usage}`"
        )
    if details.kind != kind:
        raise Failure(
            f"{details.reference} is a PR; epc issue {command} takes an issue"
            + (f"; {on_pr(details)}" if on_pr else "")
        )
    if not session.trusted(repo, details.author):
        shown = "pr (fork)" if details.fork else details.kind
        raise Failure(
            f"{details.reference} {shown} {details.state} {details.author}: opened by an author "
            "outside the core trust level; epc writes nothing there"
        )
    return details


def decision_holder(session: provider.Session, details: provider.Details) -> provider.Details:
    """The item whose Decisions hold an answer given on details:
    for a feature's PR, its feature issue, as review finds it;
    for a patch's PR or an issue, itself."""
    if details.kind != "pr":
        return details
    from epicycle import membership
    from epicycle import tracking

    try:
        found = tracking.named_feature(session, membership.feature_named(details), details.head)
        return (
            found
            or tracking.Issues(session, [details.repo]).feature(details.head, details.repo)
            or details
        )
    except WorkspaceRefusal as error:
        raise Failure(str(error)) from None


def write_decision(
    session: provider.Session,
    holder: provider.Details,
    name: str,
    text: str,
    topic: str | None,
    out: TextIO,
) -> None:
    from epicycle import epic

    feature = holder.kind == "issue" and bool(epic.FEATURE_TITLE.match(holder.title))
    written = session.edit_body(
        holder.repo,
        holder.number,
        Edit(holder.reference, body.put_decision, name, text, topic, feature),
    )
    print(f"{holder.reference} {'decided' if written else 'already decided'}: {name}", file=out)


def needs(
    kind: str,
    item: str,
    ask: str | None = None,
    done: str | None = None,
    text: str | None = None,
    topic: str | None = None,
    repo_option: str | None = None,
    assign: bool = False,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """Refuses, before any write, an item whose body tracking.owned_body refuses.
    ask: lists text as the item named ask, unchecked, under Needs attention of the PR or issue
    (kind) named item: the first line after the bold name, each further line a sub-bullet.
    Keeps the assignment and the PR's state; refuses a ready PR, naming epc pr draft.
    Refuses before any write where the token names no user, as assign does.
    A rerun with the same text writes nothing and redoes the rest.
    assign: alone or with ask, assigns the user to an item whose Needs attention holds an
    unchecked item; refuses an item holding none.
    done: writes text, the answer, as the Decision of that name on decision_holder's item,
    then checks the item named done and unassigns the user once no item is unchecked."""
    if ask is not None and done is not None:
        raise Failure("pass --ask <name> <text> or --done <name>, not both")
    if assign and done is not None:
        raise Failure(
            "--assign hands open items to the user; pass it alone or with --ask, not with --done"
        )
    if ask is None and done is None and not assign:
        raise Failure(
            "pass --ask <name> <text>: the item's name, then its text"
            if text is not None
            else "pass --ask <name> <text>, --assign, or --done <name>"
        )
    if text is not None and not text.strip():
        text = None
    if ask is None and done is None and text is not None:
        raise Failure("pass --ask <name> <text>: the item's name, then its text")
    if topic is not None and (ask is not None or text is None):
        raise Failure("--topic places an answer's Decision; pass it with --done <name> <answer>")
    name = (
        item_name(ask, "--ask", "--ask <name> <text>")
        if ask is not None
        else item_name(done, "--done", "--done <name>")
        if done is not None
        else None
    )
    if ask is not None:
        if text is None:
            raise Failure("the item's text is empty; pass --ask <name> <text>")
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    from epicycle import tracking

    host, repo, number = resolve(item, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        details = opened(session, kind, repo, number, "needs", cwd)
        if details.state not in ("open", "draft"):
            raise Failure(
                f"{details.reference} is {details.state}; epc lists items only on open ones"
            )
        refusal = tracking.owned_body(session, details)
        if refusal:
            raise tracking.Owned(refusal)
        if ask is not None and details.kind == "pr" and details.state == "open":
            number = fix_item(details, cwd)
            raise Failure(
                f"{details.reference} is ready; run `epc pr draft {number}`, then "
                f"`epc pr needs {number} --ask <name> <text>` again"
            )
        if done is not None:
            probe = Edit(details.reference, body.check_need, name)
            probe(details.body)
            if probe.result[1] == 0:
                needed_user(session)
            if text is not None:
                assert name is not None
                write_decision(session, decision_holder(session, details), name, text, topic, out)
            edit = Edit(details.reference, body.check_need, name)
            session.edit_body(repo, number, edit)
            before, left = edit.result
            print(f"{details.reference} {'already done' if before else 'done'}: {name}", file=out)
            if left == 0:
                user = needed_user(session)
                if assigned(details, user):
                    session.unassign(repo, number, user)
                    print(f"{details.reference} unassigned {user}", file=out)
        elif ask is None:
            if not body.pending(details.body):
                raise Failure(
                    f"{details.reference} holds no unchecked item under {body.NEEDS_ATTENTION}; raise "
                    f"one first: epc {kind} needs {fix_item(details, cwd)} --ask <name> <text> --assign"
                )
            needed_user(session)
            hand(session, details, out)
        else:
            if assign:
                needed_user(session)
            written = session.edit_body(
                repo, number, Edit(details.reference, body.put_need, name, text)
            )
            print(
                f"{details.reference} {'needs attention' if written else 'already needs attention'}: {name}",
                file=out,
            )
            if assign:
                hand(session, details, out)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    return 0


def needed_user(session: provider.Session) -> str:
    """The user's login; refuses where the token names none."""
    user = session.user
    if user is None:
        raise Failure(NO_USER)
    return user


def hand(session: provider.Session, details: provider.Details, out: TextIO) -> None:
    """Writes nothing where the user is assigned already."""
    user = needed_user(session)
    if assigned(details, user):
        print(f"{details.reference} already assigned {user}", file=out)
        return
    session.assign(details.repo, details.number, user)
    print(f"{details.reference} assigned {user}", file=out)


def decide(
    item: str,
    name: str,
    path: str | Path,
    topic: str | None = None,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    name = item_name(name, "<name>", "epc issue decide <issue> <name> --file <file>")
    text = file_text(path, "the Decision's text")
    host, repo, number = resolve(item, repo_option, cwd)

    def on_pr(pull: provider.Details) -> str:
        holder = decision_holder(session, pull)
        rest = shlex.join(
            [name, "--file", str(path), *(["--topic", topic] if topic is not None else [])]
        )
        if holder is pull:
            return f"run `epc plan add <epic> --pr {fix_item(pull, cwd)}`, then `epc issue decide <issue> {rest}`"
        return f"run `epc issue decide {fix_item(holder, cwd)} {rest}`"

    try:
        session = provider.session_of(host, cwd)
        write_decision(
            session,
            opened(session, "issue", repo, number, "decide", cwd, on_pr),
            name,
            text,
            topic,
            out,
        )
    except provider.HostError as error:
        raise Failure(str(error)) from None
    return 0


def edit(
    item: str,
    old_path: str | Path,
    new_path: str | Path,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    host, repo, number = resolve(item, repo_option, cwd)
    reference = f"{repo}#{number}"
    old = read_file(old_path, f"{reference}: --old").removesuffix("\n")
    new = read_file(new_path, f"{reference}: --new").removesuffix("\n")
    if body.normalised(old) == body.normalised(new):
        raise Failure(
            f"{reference}: --old and --new differ at most in trailing whitespace; "
            "change the text of --new"
        )

    def on_pr(pull: provider.Details) -> str:
        return f"run `epc pr body {fix_item(pull, cwd)} --file <sections>`"

    try:
        session = provider.session_of(host, cwd)
        details = opened(session, "issue", repo, number, "edit", cwd, on_pr)
        session.edit_body(repo, number, Edit(details.reference, body.replaced, old, new))
    except provider.HostError as error:
        raise Failure(str(error)) from None
    print(f"{details.reference} edited", file=out)
    return 0


# The PR body sections an agent writes, in order; epc writes Needs attention.
WRITTEN = ("Delivers", body.DECISIONS)


class Sections:
    """The sections of a PR body in the file at path:
    Delivers and named Decisions, after any further `- Closes #<n>` lines.
    Refuses a section epc writes, an unknown or repeated section, other text ahead of them
    and a Decision with no name or a repeated name."""

    def __init__(self, path: str | Path) -> None:
        flag = f"--file {path}"
        lines = body.trimmed(
            body.lines_of(file_text(path, "the PR's sections: ## Delivers, ## Decisions"))[0]
        )
        outside = body.unfenced(lines)
        starts = [index for index in outside if body.HEADING.match(lines[index])]
        ahead = [line.strip() for line in lines[: starts[0] if starts else 0] if line.strip()]
        if not starts or not all(map(fields.closes_in, ahead)):
            raise Failure(
                f"{flag} holds text ahead of its first section; put the text under ## Delivers, "
                "or write `- Closes #<n>`"
            )
        self.closes = ahead
        self.sections = {}
        for at, start in enumerate(starts):
            name = lines[start].lstrip("#").strip()
            if name == body.NEEDS_ATTENTION:
                raise Failure(
                    f"{flag} holds the section {name}, which epc writes; drop the section"
                )
            if name not in WRITTEN:
                raise Failure(
                    f"{flag} holds the section {name!r}; rename the section to {' or '.join(WRITTEN)}, "
                    "or drop the section"
                )
            if name in self.sections:
                raise Failure(f"{flag} holds the section {name} twice; merge the two sections")
            self.sections[name] = body.trimmed(
                lines[start + 1 : starts[at + 1] if at + 1 < len(starts) else len(lines)]
            )
        try:
            self.decisions, unnamed = body.held_decisions("\n".join(lines))
            for name, held in self.decisions.items():
                body.decision_lines(name, held)
            span = body.section(lines, body.DECISIONS)
            names = [name for name, _, _ in body.decisions(lines, span)[1] if name] if span else []
        except ValueError as error:
            raise Failure(f"{flag}: {error}") from None
        twice = next((name for name in names if names.count(name) > 1), None)
        if twice is not None:
            raise Failure(f"{flag} holds the Decision {twice} twice; merge the two Decisions")
        if unnamed:
            raise Failure(
                f"{flag} holds the Decision {unnamed[0].splitlines()[0]!r} without a name; open it "
                "- **<name>.** <text>"
            )

    def __call__(self, text: str, topic: str | None = None, draft: bool = False) -> str:
        """text with these sections, and for a draft Needs attention where text lacks one.
        These Decisions replace those of their names;
        a new one goes in the topic group topic names.
        Further Closes lines replace those of text."""
        if self.closes:
            text = with_closes(text, self.closes)
        if draft and body.section(body.lines_of(text)[0], body.NEEDS_ATTENTION) is None:
            text = body.put_first(text, [body.EMPTY_NEEDS])
        if "Delivers" in self.sections:
            text = body.with_section(text, "Delivers", self.sections["Delivers"])
        for name, held in self.decisions.items():
            text = body.put_decision(text, name, held, topic)
        return text

    def names(self) -> list[str]:
        return [
            *(["Delivers"] if "Delivers" in self.sections else []),
            *(f"Decision {name}" for name in self.decisions),
            *(line.lstrip("- ") for line in self.closes),
        ]


def with_closes(text: str, closes: list[str]) -> str:
    """text with the further Closes lines of closes, under its first line,
    in place of those of its preamble; unchanged where closes names the first line's issue alone.
    Raises ValueError where that line is no Closes or Epic line:
    a Closes line there would name the PR's feature issue."""
    lines, newline = body.lines_of(text)
    if not (fields.closes_in(lines[0]) or fields.epic_in(lines[0])):
        raise ValueError(
            "the PR opens with no Closes or Epic line to hold further Closes lines under; "
            "drop them from the file"
        )
    first = fields.closes_in(lines[0])
    further = [line for line in dict.fromkeys(closes) if fields.closes_in(line) != first]
    if not further:
        return text
    old = {index for index in body.preamble(lines)[1:] if fields.closes_in(lines[index])}
    rest = [line for index, line in enumerate(lines) if index and index not in old]
    return newline.join([lines[0], *further, *rest])


def pr_body(
    item: str,
    path: str | Path,
    topic: str | None = None,
    repo_option: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """Refuses Decisions for a feature's PR; its issue holds them."""
    sections = Sections(path)
    host, repo, number = resolve(item, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        pull = opened(
            session,
            "pr",
            repo,
            number,
            "body",
            cwd,
            usage=f"epc pr body <pr> --file {shlex.quote(str(path))}",
        )
        holder = decision_holder(session, pull) if sections.decisions else pull
        if holder is not pull:
            raise Failure(
                f"{pull.reference} is the PR of {holder.reference}, whose Decisions sit on the issue; drop "
                f"## Decisions from {path}, then run `epc issue decide {fix_item(holder, cwd)} "
                "<name> --file <file>` for each"
            )
        edit = Edit(pull.reference, sections, topic, pull.state == "draft")
        written = session.edit_body(repo, number, edit)
    except provider.HostError as error:
        again = shlex.join(
            [
                "epc",
                "pr",
                "body",
                item,
                "--file",
                str(path),
                *(["--topic", topic] if topic is not None else []),
                *(["-R", repo_option] if repo_option else []),
            ]
        )
        raise Failure(f"{error}; run `{again}` again once the host answers") from None
    print(
        f"{pull.reference} {'wrote' if written else 'already holds'}: "
        f"{', '.join(sections.names()) or 'no section'}",
        file=out,
    )
    return 0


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


def unopened_base(session: provider.Session, pull: provider.Details) -> str:
    from epicycle import tracking

    feature = tracking.Issues(session, [pull.repo]).feature(pull.base, pull.repo)
    if feature is None:
        return (
            f"its base {pull.base} has no open PR and no feature issue; run `gh pr edit {pull.number} "
            f"-R {pull.repo} --base {session.default_branch(pull.repo)}`"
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
    as epc worktree merge merges them, past squashed parents,
    a PR based on its branch aside.
    A ready PR takes none of the latter: of two that conflict, the one marked first stays ready.
    A commit the primary lacks conflicts with nothing."""
    from epicycle import worktree

    held = placed(pull, cwd)
    primary = layout.path(*held) if held else None

    def paths(ref: str, env: dict[str, str] | None = None) -> str:
        if primary is None or not has_commit(primary, pull.sha) or not has_commit(primary, ref):
            return ""
        return ", ".join(merge_tree(primary, pull.sha, ref, env=env)[1])

    def beside(other: provider.Details) -> str:
        if held is None or primary is None:
            return ""
        squashes = worktree.counted_squashes(*held, pull.sha, other.sha)
        with worktree.replacing(primary, squashes) as env:
            return paths(other.sha, env)

    found = paths(f"refs/remotes/origin/{pull.base}")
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
    session: provider.Session, pull: provider.Details, cwd: str | Path
) -> list[provider.Details]:
    """The open PRs of pull's repo that pull waits for, by number:
    the PR of its base branch, and each PR it holds a commit of.
    A PR's own commits are those on its first-parent chain past the default branch and its base,
    which leaves out what it merged from another branch.
    Of two that hold each other, the descendant waits, else the higher number.
    A fork's PR, one by an author outside the core trust level
    and one whose head the primary lacks hold nothing back."""
    from epicycle import worktree

    others = other_pulls(session, pull)
    held = placed(pull, cwd)
    if not others or held is None:
        return []
    ws, repo = held
    primary = layout.path(ws, repo)
    default = session.default_branch(pull.repo)
    sides = [pull.sha, *(other.sha for other in others), f"refs/remotes/origin/{default}"]
    squashes = worktree.counted_squashes(ws, repo, *sides)

    def commits(found: provider.Details, own: bool = False) -> set[str]:
        if not has_commit(primary, found.sha):
            return set()
        args = [found.sha, f"^refs/remotes/origin/{default}"]
        base = f"refs/remotes/origin/{found.base}"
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

    with worktree.replacing(primary, squashes) as env:
        return [other for other in others if waits_for(other)]


def awaited(body_text: str) -> list[int]:
    """The PR numbers the waiting lines of a PR's Needs attention name."""
    lines = body.lines_of(body_text)[0]
    span = body.section(lines, body.NEEDS_ATTENTION)
    found = lines[span[0] : span[1]] if span else []
    return [
        int(line.split("#")[1].split()[0]) for line in found if WAITING.fullmatch(line.rstrip())
    ]


def put_waiting(text: str, numbers: Sequence[int]) -> str:
    """text with one waiting line for each of numbers closing Needs attention,
    in place of those it held."""
    lines, newline = body.lines_of(text)
    rest = newline.join(line for line in lines if not WAITING.fullmatch(line.rstrip()))
    return body.put_first(rest, [], [WAITS.format(number) for number in numbers])


def put_working(text: str) -> str:
    """text with body.EMPTY_NEEDS closing Needs attention, without its waiting lines."""
    lines, newline = body.lines_of(text)
    rest = newline.join(line for line in lines if not WAITING.fullmatch(line.rstrip()))
    return body.put_first(rest, [], [body.EMPTY_NEEDS])


def unchecked(text: str) -> list[str]:
    """The unchecked items under Needs attention of text."""
    found = body.needs(body.lines_of(text)[0]) or ()
    return [held.rstrip() for _, checked, held in found if not checked]


def drop_needs(text: str, again: str) -> str:
    """text without Needs attention; raises ValueError where it holds an unchecked item,
    naming again, the command to run once each is checked."""
    if found := unchecked(text):
        raise ValueError(
            f"keeps {body.NEEDS_ATTENTION}, unchecked: {'; '.join(found)}; "
            f"run `{again}` again once each is checked"
        )
    return body.with_section(text, body.NEEDS_ATTENTION, [])


def held(
    session: provider.Session, pull: provider.Details, cwd: str | Path
) -> tuple[list[str], provider.Checks]:
    """(gates, checks): the gates epc pr ready refuses pull on, each naming its fix,
    and pull's head checks.
    The gates: a finished head or base (worktree.finished), alone, since it takes no fix of another;
    review.ready_gates, read in the workspace holding cwd;
    an open PR for a base branch other than the default;
    no unchecked item in Needs attention;
    no failed check, pending ones passing;
    no conflict that conflict_gates names;
    no task worktree of the PR's feature in the workspace, a merge under way included."""
    from epicycle import review
    from epicycle import worktree

    checks, default = session.checks(pull.repo, pull), session.default_branch(pull.repo)
    if place := placed(pull, cwd):
        base = f"refs/remotes/origin/{pull.base}"
        fix = f"run `gh pr edit {pull.number} -R {pull.repo} --base {default}`"
        why = None if pull.fork else worktree.finished(*place, pull.head, pull.sha)
        if why := why or worktree.finished(*place, pull.base, base, fix):
            return [why], checks
    gates = review.ready_gates(session, pull, cwd) + task_gates(pull, cwd)
    base = base_pull(session, pull)
    if base is None and default and pull.base != default:
        gates.append(unopened_base(session, pull))
    open_items = unchecked(pull.body)
    gates += (
        [f"unchecked under {body.NEEDS_ATTENTION}: {'; '.join(open_items)}"] if open_items else []
    )
    failed = [run for run in checks.runs if run.result in provider.FAILED]
    if failed:
        gates.append(f"checks failed: {provider.listed(failed)}")
    judged = bool(pull.conflicts) or checks.verdict == "conflicting"
    gates += conflict_gates(session, pull, cwd, judged)
    return gates, checks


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
            f"{named} of {pull.head} stands in {place.root}: {worktree.task_fixes(task, pull.head)}"
        )
    return out


def ready(
    item: str, repo_option: str | None = None, cwd: str | Path = ".", out: TextIO = sys.stdout
) -> int:
    """Marks the PR named item ready.
    Fetches origin first.
    Needs: a body passing tracking.owned_body, a recorded base that is current
    and the gates held names.
    A draft that holders names a PR for stays a draft: Needs attention gets a waiting line
    for each, and nothing else changes.
    Then one body edit drops Needs attention, as drop_needs does;
    the user is unassigned;
    a draft or DRAFT_PREFIX title becomes ready where its head is still the one judged;
    the waiting lines return where either of these two fails;
    the feature issue's status turns In review, best effort;
    then the user's review is requested, as request_review does."""
    host, repo, number = resolve(item, repo_option, cwd)
    again = shlex.join(["epc", "pr", "ready", item, *(["-R", repo_option] if repo_option else [])])
    try:
        session = provider.session_of(host, cwd)
        details = session.details(repo, number)
        if details.kind != "pr":
            raise Failure(f"{details.reference} is an issue; epc pr ready takes a PR")
        if details.state not in ("open", "draft"):
            raise Failure(f"{details.reference} is {details.state}; epc marks only open PRs ready")
        if not session.trusted(repo, details.author):
            shown = "pr (fork)" if details.fork else details.kind
            raise Failure(
                f"{details.reference} {shown} {details.state} {details.author}: opened by an author "
                "outside the core trust level; epc writes nothing there"
            )
        from epicycle import tracking

        refusal = tracking.owned_body(session, details)
        if refusal:
            raise tracking.Owned(refusal)
        held_in = placed(details, cwd)
        if held_in is not None:
            from epicycle import worktree

            try:
                git("fetch", "-q", "origin", cwd=layout.path(*held_in))
            except WorkspaceRefusal as error:
                raise Failure(
                    f"{details.reference} stays as it is: {' '.join(str(error).split())}; "
                    f"run `{again}` again once origin answers"
                ) from None
            if worktree.stale(*held_in, details):
                # epc sync sets the base of a PR with a feature worktree only.
                add = (
                    ""
                    if has_worktree(details, cwd)
                    else f"{worktree_command('add', details, cwd)}, then "
                )
                raise Failure(
                    f"{details.reference} stays as it is: {host.name} records a stale base for "
                    f"the PR; run {add}`epc sync`, then `{again}`"
                )
        gates, checks = held(session, details, cwd)
        if gates:
            raise Failure(
                f"{details.reference} stays as it is: {'; '.join(gates)}; run `{again}` "
                "again once these clear"
            )
        if checks.verdict == "pending":
            running = [run for run in checks.runs if run.result in provider.PENDING]
            print(
                f"{details.reference} checks pending ({provider.listed(running) if running else checks.described()})",
                file=out,
            )
        else:
            print(f"{details.reference} checks passed ({checks.described()})", file=out)
        if details.state == "draft" and (waits := holders(session, details, cwd)):
            numbers = [found.number for found in waits]
            session.edit_body(repo, number, Edit(details.reference, put_waiting, numbers))
            print(
                f"{details.reference} stays a draft: it holds the commits of "
                f"{', '.join(found.reference for found in waits)}; "
                "epc autopilot marks it ready after the merge",
                file=out,
            )
            return 0
        drop = Edit(details.reference, drop_needs, again)
        if session.edit_body(repo, number, drop):
            print(f"{details.reference} removed {body.NEEDS_ATTENTION}", file=out)
        user = session.user
        if user is None:
            print(
                f"{details.reference} left assignment and review request alone: {NO_USER}", file=out
            )
        try:
            if user is not None and assigned(details, user):
                session.unassign(repo, number, user)
                print(f"{details.reference} unassigned {user}", file=out)
            # The user merges on the mark alone, so it follows each write that can refuse.
            unprefixed = session.ready(repo, number, details.sha)
        except provider.HostError:
            # epc next names the rerun of a waiting PR by these lines.
            if numbers := awaited(details.body):
                session.edit_body(repo, number, Edit(details.reference, put_waiting, numbers))
            raise
        print(
            f"{details.reference} ready"
            + (f", its title without {provider.DRAFT_PREFIX.strip()}" if unprefixed else ""),
            file=out,
        )
        in_review(session, details)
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
            f"{pull.reference} is ready; its review request of {user} failed: {error}; run `{rerun}` again"
        ) from None
    print(f"{pull.reference} requested the review of {user}", file=out)


def feature_of(session: provider.Session, pull: provider.Details) -> provider.Details | None:
    """The feature issue of pull: the one its Closes line names,
    else its branch's in its repo;
    None for a patch's PR."""
    from epicycle import membership
    from epicycle import tracking

    found = tracking.named_feature(session, membership.feature_named(pull), pull.head)
    return found or tracking.Issues(session, [pull.repo]).feature(pull.head, pull.repo)


def in_review(session: provider.Session, pull: provider.Details) -> None:
    """Moves the status of pull's feature issue to In review, best effort."""
    try:
        found = feature_of(session, pull)
        if found is not None:
            session.advance(found, "In review")
    except (provider.HostError, WorkspaceRefusal):
        pass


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
    Refuses an id naming no review comment of that PR."""
    if (text is None) == (file is None):
        raise Failure("pass the reply's <text> or --file <file>, not both or neither")
    text = file_text(file, "the reply") if file is not None else text
    assert text is not None
    if not text.strip():
        raise Failure("the reply's text is empty; pass <text> or --file <file>")
    host, repo, number = resolve(item, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        details = opened(session, "pr", repo, number, "reply", cwd, usage="epc issue view <issue>")
        thread = session.review_thread(repo, number, comment)
        if thread is None:
            raise Failure(
                f"{details.reference} holds no review comment {comment}; "
                f"run `epc pr view {fix_item(details, cwd)}` for the ids"
            )
        print(session.reply_review(repo, number, thread, text), file=out)
    except provider.HostError as error:
        raise Failure(str(error)) from None
    return 0


def draft(
    item: str, repo_option: str | None = None, cwd: str | Path = ".", out: TextIO = sys.stdout
) -> int:
    """Returns the open PR named item to draft.
    Refuses a PR that is merged or closed, opened outside the core trust level,
    or whose body fails tracking.owned_body.
    A draft PR loses its waiting lines and gains Needs attention where it lacks one,
    else passes unchanged.
    Ends Needs attention with body.EMPTY_NEEDS, keeping its items;
    unassigns the user and removes the user's review request,
    printing one line where the host refuses the second;
    turns the feature issue's status to In progress, best effort: a refused write prints one line.
    A patch's PR has no feature issue.
    Leaves the epic's lists alone.
    Returns the PR to draft last, so a failed write leaves it ready and a rerun redoes the rest."""
    host, repo, number = resolve(item, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        details = session.details(repo, number)
        if details.kind != "pr":
            raise Failure(f"{details.reference} is an issue; epc pr draft takes a PR")
        if details.state not in ("open", "draft"):
            raise Failure(
                f"{details.reference} is {details.state}; epc returns only open PRs to draft"
            )
        if not session.trusted(repo, details.author):
            shown = "pr (fork)" if details.fork else details.kind
            raise Failure(
                f"{details.reference} {shown} {details.state} {details.author}: opened by an author "
                "outside the core trust level; epc writes nothing there"
            )
        from epicycle import tracking

        refusal = tracking.owned_body(session, details)
        if refusal:
            raise tracking.Owned(refusal)
        drafted = details.state == "draft"
        feature = None if drafted else feature_of(session, details)
        lines = body.lines_of(details.body)[0]
        lacks = body.section(lines, body.NEEDS_ATTENTION) is None
        if not drafted or lacks or awaited(details.body):
            if session.edit_body(repo, number, Edit(details.reference, put_working)):
                shown = body.unmarked(body.EMPTY_NEEDS)
                print(f"{details.reference} needs attention: {shown}", file=out)
        if drafted:
            print(f"{details.reference} is a draft already", file=out)
            return 0
        user = session.user
        if user is None:
            print(
                f"{details.reference} left assignment and review request alone: {NO_USER}", file=out
            )
        else:
            if assigned(details, user):
                session.unassign(repo, number, user)
                print(f"{details.reference} unassigned {user}", file=out)
            if user.lower() in (
                login.lower() for login in session.requested_reviewers(repo, number)
            ):
                # GitHub refuses to withdraw a review request
                # where the PR also asks a team that the app cannot see.
                try:
                    session.unrequest_review(repo, number, user)
                    print(f"{details.reference} removed the review request of {user}", file=out)
                except provider.HostError as error:
                    if error.status != 422:
                        raise
                    print(
                        f"{details.reference} left the review request of {user} as it was: {error}",
                        file=out,
                    )
        if feature is not None and feature.state == "open" and feature.status in provider.STATUSES:
            try:
                if session.set_status(feature, "In progress"):
                    print(f"{feature.reference} In progress", file=out)
            except provider.HostError as error:
                print(f"{feature.reference} left its status as it was: {error}", file=out)
        prefixed = session.to_draft(details)
        print(
            f"{details.reference} returned to draft"
            + (f", its title opening with {provider.DRAFT_PREFIX.strip()}" if prefixed else ""),
            file=out,
        )
    except provider.HostError as error:
        raise Failure(str(error)) from None
    return 0


def check_assignees(
    session: provider.Session, repos: list[str], out: TextIO = sys.stdout
) -> list[str]:
    """Prints each open issue and PR of repos, opened by a core author,
    whose Needs attention holds no unchecked item while the user is assigned, with its fix.
    An item without a list stays unnamed; so does one with an unchecked item and the user
    unassigned, which waits.
    Returns the host failures."""
    try:
        user = session.user
    except provider.HostError as error:
        return [f"the user's login went unread: {error}; run `epc sync` again"]
    if user is None:
        print(f"epc: left assignment unchecked: {NO_USER}", file=out, flush=True)
        return []
    failed = []
    for repo in repos:
        try:
            found = session.open_items(repo)
        except provider.HostError as error:
            failed.append(
                f"the open issues and PRs of {repo} went unread: {error}; run `epc sync` again"
            )
            continue
        for item in found:
            try:
                if (
                    body.pending(item.body) is not False
                    or not assigned(item, user)
                    or not session.trusted(repo, item.author)
                ):
                    continue
            except provider.HostError as error:
                failed.append(
                    f"{item.reference}: its author went unread: {error}; run `epc sync` again"
                )
                continue
            print(
                f"{item.reference} lists no unchecked item and {user} is assigned; run "
                f"`gh {item.kind} edit {item.number} -R {repo} --remove-assignee {user}`",
                file=out,
                flush=True,
            )
    return failed
