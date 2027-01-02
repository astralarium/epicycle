"""epc review record and epc review view: a review's rounds, findings, rulings."""

from __future__ import annotations

import contextlib
import itertools
import json
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import NamedTuple
from typing import TextIO
from typing import TypeGuard

from . import body
from . import config
from . import epic
from . import fields
from . import history
from . import items
from . import layout
from . import lock
from . import provider
from . import style
from . import tasks
from . import tracking
from . import worktree
from .feature import CHECKED_KEY
from .feature import change_id
from .feature import diverged
from .feature import pushed
from .feature import takes_host_checks
from .git import Failure as WorkspaceRefusal
from .git import branch_config
from .git import default_base
from .git import git
from .git import has_commit
from .git import has_origin
from .git import has_ref
from .git import is_ancestor
from .git import merge_tree
from .git import same_files
from .git import task_branch
from .items import Failure
from .items import file_text

if TYPE_CHECKING:
    from collections.abc import Collection
    from collections.abc import Sequence

RECORD = re.compile(r"<!-- epc-review (\{.*\}) -->")
MARK = "<!-- epc-review"
# The reviews that a record can be of.
KEY = re.compile(r"feature|epic|#[0-9]+\.[0-9]+")
# A finding's opening line: number, kind, then its place and text.
OPENER = re.compile(r"([0-9]+)\.\s+(defect|suggestion)(?:\s+(.*))?")
CLAIM = re.compile(r"(?:^|\s)\**Claim:")
FORM = "`<n>. defect <place> <text>` or `<n>. suggestion <place> <text>`"
COUNTS = re.compile(r"Defects:\s*([0-9]+),\s*suggestions:\s*([0-9]+)\.?")
KINDS = ("defect", "suggestion")
SIZES = ("xl", "lg", "md")
# A rulings line: finding number, ruling, reason.
RULING = re.compile(r"([0-9]+)\.\s+([^:]*?)\s*(?::\s*(.*))?")
RULING_FORM = "`<n>. <ruling>[: <reason>]`"
RULES = Path(__file__).with_name("review.md")
TITLES = {"feature": "Feature review", "epic": "Epic review"}
# Rulings that pass a defect through epc pr ready and a finished task's gate;
# a suggestion passes with any ruling.
REASONED = ("refuted", "answered")
PASSING = (*REASONED, "confirmed")
RULINGS = ("fixed", *PASSING)
# GitHub's closing words ahead of an issue: its number, a task's name, which GitHub reads as
# its issue's, its GH- form or its URL.
CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?):?\s+"
    rf"(?:(?:{fields.OWNER_REPO})?(?:{fields.NAME}|#[0-9]+)"
    rf"|GH-[0-9]+|https?://github\.com/{fields.OWNER_REPO}/issues/[0-9]+)",
    re.IGNORECASE,
)
# The longest comment the host takes, in characters.
LIMIT = 65536


@dataclass
class Span:
    """A review's commits in one repo, from start to head in the checkout primary."""

    repo: str  # owner/repo
    primary: Path
    start: str
    head: str
    tip: str = ""  # the item's head, once head is the commit a round names


@dataclass
class Review:
    session: provider.Session
    holder: provider.Details
    key: str  # a task's #<n>.<k>, "feature" or "epic"
    item: str  # the item as a fix names it
    spans: list[Span] = field(default_factory=list)  # empty when only rulings change
    task: layout.Task | None = None
    branch: str | None = None  # the task's feature branch
    fix: str | None = None  # the feature issue as a fix names it
    comments: list[dict[str, Any]] | None = None  # the holder's, where one read serves; None reads

    @property
    def title(self) -> str:
        return f"Task review of {self.key}" if self.task else TITLES[self.key]

    @property
    def name(self) -> str:
        """The item in the name of a finding, `<name> R<round>F<number>`."""
        return self.task.name if self.task else f"#{self.holder.number}"

    @property
    def label(self) -> str:
        if self.task:
            return f"task review of {self.task}"
        return self.title[0].lower() + self.title[1:]


@dataclass
class Record:
    """A comment holding a review's rounds; empty for a review without one."""

    comment: int | None = None
    rounds: list[dict[str, Any]] = field(default_factory=list)


class Unknown(Failure):
    """A record that this epc does not know how to read."""


def flags(kind: str, rounds: Sequence[dict[str, Any]] = (), needed: Collection[str] = ()) -> str:
    """The flags of a task, feature or epic review round: --commit, then an output per size.
    Once rounds exist, the size is round 1's alone; else needed, where given, names the sizes,
    of which the two largest cover the rest."""
    sizes = {"task": ("md",), "feature": ("lg", "md"), "epic": ("xl", "lg")}[kind]
    if rounds:
        sizes = (rounds[0]["size"],)
    elif needed:
        sizes = tuple(size for size in SIZES if size in needed)[:2]
    commit = "--commit <sha> [--commit <sha>...]" if kind == "epic" else "--commit <sha>"
    return " ".join([commit, *(f"--{size} <file>" for size in sizes)])


def either(words: Sequence[str]) -> str:
    return f"{', '.join(words[:-1])} or {words[-1]}"


def short(commit: str) -> str:
    return commit[:12]


def rev(primary: Path, ref: str) -> str:
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=primary)


def findings(size: str, path: str | Path) -> list[dict[str, Any]]:
    """The findings of the reviewer output at path, a numbered list, each a dict with its text:
    all but its opening line, up to the next finding or the closing counts.
    A line in another form is text, so the counts tell of a finding that did not open."""
    flag = f"--{size} {path}"
    lines = body.lines_of(file_text(path, "the reviewer's output"))[0]
    outside = body.unfenced(lines)
    closings = [(index, COUNTS.fullmatch(lines[index].strip())) for index in outside]
    closing, end = next(
        ((match, index) for index, match in reversed(closings) if match), (None, len(lines))
    )
    if closing is None:
        raise Failure(
            f"{flag} has no closing line `Defects: n, suggestions: m` outside a fence; "
            f"pass the reviewer's whole output, each finding as {FORM}"
        )
    matches = [(index, OPENER.fullmatch(lines[index].rstrip())) for index in outside]
    openers = [(index, match) for index, match in matches if match]
    out = []
    for at, (start, match) in enumerate(openers):
        number = int(match.group(1))
        if number != len(out) + 1:
            raise Failure(
                f"{flag}: line {start + 1} `{lines[start].strip()}` is numbered {number}, not "
                f"{len(out) + 1}; number the findings 1, 2, … in order, each as {FORM}"
            )
        stop = openers[at + 1][0] if at + 1 < len(openers) else end
        # The text loses the indentation of the list item, and keeps its own.
        width = len(f"{number}. ")
        text = [
            line[min(width, len(line) - len(line.lstrip(" "))) :]
            for line in lines[start + 1 : stop]
        ]
        out.append(
            {
                "kind": match.group(2),
                "size": size,
                "own": number,
                "at": (match.group(3) or "").strip(),
                "text": "\n".join(body.trimmed(text)),
            }
        )
    counted = tuple(map(int, closing.groups()))
    held = tuple(sum(finding["kind"] == kind for finding in out) for kind in KINDS)
    if counted != held or openers and openers[-1][0] > end:
        raise Failure(
            f"{flag} counts {counted[0]} defect and {counted[1]} suggestion, and has {held[0]} and "
            f"{held[1]}; write each finding above that line as {FORM}, unindented and outside a fence"
        )
    return out


def rulings(paths: Sequence[str | Path]) -> dict[int, tuple[str, str]]:
    """finding number -> (ruling, reason) from the files at paths.
    Refuses a line not shaped RULING_FORM, a ruling outside RULINGS,
    one but fixed without a reason, and a finding ruled twice."""
    out = {}
    for path in paths:
        for at, line in enumerate(file_text(path, f"lines {RULING_FORM}").splitlines(), 1):
            if not line.strip():
                continue
            where = f"--file {path}: line {at}"
            match = RULING.fullmatch(line.strip())
            if not match:
                raise Failure(f"{where} `{line.strip()}` is not a ruling; write {RULING_FORM}")
            number, ruling = int(match.group(1)), match.group(2)
            if ruling not in RULINGS:
                raise Failure(
                    f"{where} rules finding {number} {ruling!r}; a ruling is {either(RULINGS)}"
                )
            if ruling != "fixed" and not (match.group(3) or "").strip():
                needs = {"confirmed": "test or command", "answered": "user's answer"}
                why = needs.get(ruling, "reason")
                raise Failure(
                    f"{where} rules finding {number} {ruling} without the {why}; "
                    f"write `{number}. {ruling}: <{why}>`"
                )
            if number in out:
                raise Failure(f"{where} rules finding {number} a second time; give it one line")
            out[number] = ruling, (match.group(3) or "").strip()
    return out


def valid(data: object) -> TypeGuard[dict[str, Any]]:
    if not isinstance(data, dict) or not KEY.fullmatch(str(data.get("review"))):
        return False
    rounds = data.get("rounds")
    if not isinstance(rounds, list):
        return False
    return all(
        isinstance(held, dict)
        and (at > 0 or held.get("size") in SIZES)
        and isinstance(held.get("ranges"), list)
        and isinstance(held.get("findings"), list)
        and all(
            isinstance(span, dict)
            and all(isinstance(span.get(name), str) for name in ("repo", "from", "to"))
            for span in held["ranges"]
        )
        and all(
            isinstance(found, dict) and found.get("kind") in KINDS for found in held["findings"]
        )
        for at, held in enumerate(rounds)
    )


def comments_of(session: provider.Session, holder: provider.Details) -> list[dict[str, Any]]:
    return session.pages(session.host.comments_url(holder.repo, holder.number))


def is_record(text: str) -> bool:
    """Whether a comment of text, as Session.host.text reads it, is a review record."""
    return text.lstrip().startswith(MARK)


def held_records(review: Review) -> list[Record]:
    """The records of review by core authors, oldest first: more than one
    where two machines each posted the first round.
    Raises Unknown for a core author's record of any review that this epc does not know."""
    session, holder = review.session, review.holder
    found = []
    comments = review.comments
    if comments is None:
        comments = comments_of(session, holder)
    for comment in comments:
        text = session.host.text(comment)
        if not is_record(text):
            continue
        if not session.trusted(holder.repo, provider.login(comment.get("user"))):
            continue
        match = RECORD.match(text.lstrip())
        try:
            data = json.loads(match.group(1)) if match else None
        except ValueError:
            data = None
        if not valid(data):
            raise Unknown(
                f"comment {comment.get('id')} of {holder.reference} is a review record written by "
                "another release of epc; update epc, or ask the user to delete the comment"
            )
        if data["review"] == review.key:
            found.append(Record(comment.get("id"), data["rounds"]))
    return found


def held_record(review: Review) -> Record:
    """The one record of review, for a command that writes it or judges by it; refuses two."""
    found = held_records(review)
    if len(found) > 1:
        raise Failure(
            f"{review.holder.reference} has {len(found)} records of the {review.label}, comments "
            f"{', '.join(str(record.comment) for record in found)}; "
            "ask the user to delete all but one"
        )
    return found[0] if found else Record()


def record_lines(label: str, name: str, records: list[Record]) -> list[list[str]]:
    """The lines of each of records: its count of rounds, then the rounds.
    name: the item in the names of its findings.
    Two or more also name their comments."""
    return [
        [
            f"{label}: {items.plural(len(record.rounds), 'round')} recorded"
            + (f" in comment {record.comment}" if len(records) > 1 else ""),
            *round_lines(record.rounds, name),
        ]
        for record in records or [Record()]
    ]


def ruling_text(finding: dict[str, Any]) -> str:
    ruling = finding.get("ruling")
    return (
        f": {ruling}" + (f": {finding['reason']}" if finding.get("reason") else "")
        if ruling
        else ""
    )


def source_of(finding: dict[str, Any]) -> str:
    """The reviewer's size and number of finding, where its record holds them."""
    return f" ({finding['size']}'s finding {finding['own']})" if finding.get("size") else ""


def finding_line(number: int, finding: dict[str, Any], mark: str = "", source: str = "") -> str:
    """The list item of finding; mark surrounds its kind."""
    where = f" {finding['at']}" if finding.get("at") else ""
    return f"{number}. {mark}{finding['kind']}{mark}{where}{source}{ruling_text(finding)}"


def ranges(held: dict[str, Any]) -> str:
    spans = held["ranges"]
    if len(spans) == 1:
        return f"`{short(spans[0]['from'])}..{short(spans[0]['to'])}`"
    return ", ".join(
        f"{span['repo']} `{short(span['from'])}..{short(span['to'])}`" for span in spans
    )


def marker(data: dict[str, Any]) -> str:
    """The first line of a record's comment, which RECORD matches."""
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    encoded = encoded.replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<!-- epc-review {encoded} -->"


def rendered(review: Review, rounds: list[dict[str, Any]]) -> str:
    """The comment of review's record holding rounds, its data the last round whole.
    Past the host's LIMIT, cuts the earlier ones to each finding's place and ruling,
    the oldest first and one round at a time until it fits, then the last one in the Markdown alone;
    refuses a record that still does not fit."""
    rounds, view = list(rounds), ""
    for number in range(len(rounds) + 1):
        if number == len(rounds):
            view = f"epc review view {review.item}"
        elif number:
            rounds[number - 1] = placed(rounds[number - 1])
        head = [marker({"review": review.key, "rounds": rounds}), f"### {review.title}"]
        text = "\n".join(body.trimmed(head + round_blocks(rounds, view))) + "\n"
        if len(text) <= LIMIT:
            return text
    raise Failure(
        f"the record of the {review.label} would have {len(text)} characters, over the host's "
        f"{LIMIT}; shorten the findings or the rulings"
    )


def placed(held: dict[str, Any]) -> dict[str, Any]:
    """The round held, the opening line of each finding cut at its claim."""
    return {
        **held,
        "findings": [
            {**finding, "at": CLAIM.split(finding.get("at", ""), maxsplit=1)[0].strip()}
            for finding in held["findings"]
        ],
    }


def round_blocks(rounds: list[dict[str, Any]], view: str = "") -> list[str]:
    """The Markdown of rounds.
    view: the command that prints the last round whole, which then shows places and rulings."""
    lines = []
    for number, held in enumerate(rounds, 1):
        lines += ["", f"Round {number}, {ranges(held)}:", ""]
        brief = view and number == len(rounds)
        if brief:
            held = placed(held)
            lines += [
                f"The findings are too long for this comment; to read them, run `{view}`.",
                "",
            ]
        if not held["findings"]:
            lines.append("No findings.")
        for at, finding in enumerate(held["findings"], 1):
            lines.append(finding_line(at, finding, "**", source_of(finding)))
            if finding.get("text") and not brief:
                pad = " " * len(f"{at}. ")
                fence = items.fence(finding["text"])
                lines += ["", *(f"{pad}{line}" if line else "" for line in fence), ""]
    return lines


def write(review: Review, comment: int | None, text: str) -> None:
    session, holder = review.session, review.holder
    if comment is None:
        session.post_comment(holder.repo, holder.number, text)
    else:
        session.edit_comment(holder.repo, comment, text)


def listed_repo(ws: layout.Workspace, own: str) -> str | None:
    """The name of own in ws, its primary checkout there or not; None for a repo ws lacks."""
    names = (name for name in ws.repos if tracking.served(ws, name)[1].lower() == own.lower())
    return next(names, None)


def repo_of(ws: layout.Workspace, own: str) -> str:
    held = listed_repo(ws, own)
    if held is None:
        raise Failure(f"{worktree.NO_ORIGIN.format(own=own)}; {worktree.ADD_REPO}")
    return worktree.chosen_repos(ws, [held], ws.root)[0]


def finished_refusal(review: Review) -> str:
    """The refusal of a round on the finished task of review:
    rulings on its last round with a finding, else the feature review."""
    read = held_record(review).rounds
    if number := ruled_round(read):
        return (
            f"{review.task} is finished; its task review takes only rulings: "
            f"run `{ruling_command(review.item, number)}`"
        )
    rounds = held_record(Review(review.session, review.holder, "feature", "")).rounds
    state = ", and its task review has no findings to rule on" if read else " without a task review"
    return (
        f"{review.task} is finished{state}; its feature review covers the task: "
        f"run `epc review record {review.fix} {flags('feature', rounds)}`"
    )


def held_line(review: Review) -> fields.TaskLine:
    """The task line of review, a task review."""
    assert review.task is not None and review.fix is not None
    try:
        return tasks.entry(review.holder.body, review.holder.reference, review.task, review.fix)[1]
    except ValueError as error:
        raise Failure(str(error)) from None


def refuse_closed(review: Review) -> None:
    """Refuses a new round of review, a task review, where the task line in its holder says
    that the task is finished or cancelled."""
    assert review.task is not None and review.fix is not None
    if held_line(review).rank == fields.DONE:
        raise Failure(finished_refusal(review))
    try:
        tasks.open_entry(review.holder.body, review.holder.reference, review.task, review.fix)
    except ValueError as error:
        raise Failure(str(error)) from None


def task_review(
    ws: layout.Workspace,
    task: layout.Task,
    ranged: bool,
    again: str | None = None,
) -> Review:
    """The Review of task, read from its feature issue.
    ranged adds its open line and task branch, else the commit the feature has for it.
    again: the command a failed read tells the user to run again."""
    session, issue, titled = worktree.task_issue(ws, task, again or f"epc review record {task}")
    fix = tracking.fix_item(ws, issue)
    review = Review(
        session,
        issue,
        task.name,
        task,
        task=task,
        branch=titled,
        fix=fix,
    )
    if not ranged:
        return review
    refuse_closed(review)
    span = task_span(ws, task, titled)
    if span is None:
        named = task_branch(titled, task)
        raise Failure(f"{task.repo} has no task branch {named}; run `epc task start {task}`")
    review.spans = [Span(issue.repo, layout.path(ws, task.repo), *span)]
    return review


def feature_review(
    ws: layout.Workspace,
    session: provider.Session,
    issue: provider.Details,
    branch: str,
    item: str,
    ranged: bool,
) -> Review:
    """The Review of the feature of issue, whose title names branch."""
    review = Review(session, issue, "feature", item)
    if not ranged:
        return review
    repo = repo_of(ws, issue.repo)
    primary = layout.path(ws, repo)
    refs = (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
    head = next((ref for ref in refs if has_ref(primary, ref)), None)
    if head is None:
        fix = (
            f"git -C {shlex.quote(str(primary))} fetch origin"
            if epic.feature_pulls(session, issue)
            else f"epc feature start {item}"
        )
        raise Failure(f"{primary} has no branch {branch}; run `{fix}`")
    base = tracking.base_branch(tracking.Issues(session, [issue.repo]), issue, ws, repo)
    ref = history.listed_base(ws, repo, *worktree.base_of(primary, repo, base))[1]
    start = git("merge-base", head, ref, cwd=primary)
    review.spans = [Span(issue.repo, primary, start, rev(primary, head))]
    return review


def unbranched(completed: Sequence[provider.Details]) -> Gap | None:
    """What keeps the review of an epic from one of completed, its features that closed as
    completed: a title that does not name a branch, by which the review finds a feature's PRs."""
    for sub in completed:
        if tracking.title_branch(sub.title) is None:
            reason = f"the title of {sub.reference}, a closed feature, does not name a branch"
            return Gap(reason, f"run `{tracking.retitle_command(sub)}`")
    return None


def epic_merges(session: provider.Session, held: provider.Details) -> list[provider.Details]:
    """The merged PRs of the epic: those of its sub-issues' features.
    Refuses where unbranched names a feature, whose PRs would be left out."""
    subs = session.sub_issues(held.repo, held.number)
    if gap := unbranched(epic.completed(session, subs)):
        raise Failure(f"{gap.reason}: {gap.fix}")
    return list(
        {
            pull.key: pull
            for sub in subs
            for pull in epic.feature_pulls(session, sub)
            if pull.state == "merged"
        }.values()
    )


def position(primary: Path, commit: str) -> int:
    """The length of commit's first-parent chain: the earlier of two merges has the smaller."""
    return int(git("rev-list", "--count", "--first-parent", commit, cwd=primary))


def first_landed(primary: Path, pull: provider.Details, last: str) -> str:
    """The first commit that the merge of pull put on the default branch, last being its last.
    A rebase keeps the author, the author date and the subject of each commit of pull."""
    if len(git("rev-list", "--no-walk", "--parents", last, cwd=primary).split()) > 2:
        return last
    if not has_commit(primary, pull.sha):
        raise history.Unread(
            f"origin did not send the head {short(pull.sha)} of {pull.reference}, a merged PR"
        )

    def commits(*args: str) -> list[tuple[str, str]]:
        form = "--format=%H %an <%ae> %at %s"
        log = git("log", form, *args, cwd=primary)
        rows = [row.partition(" ") for row in log.split("\n") if row]
        return [(sha, kept) for sha, _, kept in rows]

    own = {kept for _, kept in commits(pull.sha, "--not", last)}
    first = last
    for sha, kept in commits("--first-parent", last, "--not", pull.sha):
        if kept not in own:
            break
        first = sha
    return first


def landings(
    ws: layout.Workspace, session: provider.Session, pull: provider.Details, name: str, ref: str
) -> list[str]:
    """The commits on the first-parent line of ref, the default branch name, that brought pull:
    its merge, the first commit of its rebase,
    else those of the PRs whose head holds it, any number of merges away."""
    repo = repo_of(ws, pull.repo)
    primary = layout.path(ws, repo)
    out, chain = [], [pull]
    for one in chain:
        with contextlib.suppress(WorkspaceRefusal):
            history.fetch_heads(primary, repo, [one])
        commits = {commit for commit in (one.merge_commit_sha, one.sha) if commit}
        landed = [commit for commit in commits if is_ancestor(primary, commit, ref)]
        for commit in landed:
            found = history.landing(primary, commit, ref)
            out.append(first_landed(primary, one, commit) if found == commit else found)
        if landed or one.base == name:
            continue
        for taker in session.head_pulls(pull.repo, one.base, "closed"):
            if taker.state == "merged" and taker.key not in [seen.key for seen in chain]:
                with contextlib.suppress(WorkspaceRefusal):
                    history.fetch_heads(primary, repo, [taker])
                if any(is_ancestor(primary, commit, taker.sha) for commit in commits):
                    chain.append(taker)
    return out


def epic_spans(
    ws: layout.Workspace, session: provider.Session, held: provider.Details
) -> list[Span]:
    """A Span per repo with a PR of the epic merged into origin's default branch;
    a PR merged through another's merge is covered by that one.
    Refuses a merged PR whose head the repo's checkout lacks or holds outside origin's default
    branch; names the route of its base into the default branch where the base is another branch."""
    merged = {}
    for pull in epic_merges(session, held):
        merged.setdefault(pull.repo.lower(), (pull.repo, []))[1].append(pull)
    out = []
    for repo, pulls in merged.values():
        primary = layout.path(ws, repo_of(ws, repo))
        name, ref = default_base(primary, repo)
        merges = []
        for pull in pulls:
            found = landings(ws, session, pull, name, ref)
            merges += [(position(primary, commit), commit) for commit in found]
            if found:
                continue
            if pull.base != name and pull.sha and has_commit(primary, pull.sha):
                raise Failure(
                    f"{primary} has no merge of {pull.reference}, its head {short(pull.sha)}, "
                    f"into origin/{name}: it merged into {pull.base}; bring {pull.base} into "
                    f"{name} through its PR, reopened if it is closed, or a new one that the "
                    f"user opens; once {pull.base} is in origin/{name}, run `epc sync`"
                )
            raise Failure(
                f"{primary} has no merge of {pull.reference}, its head {short(pull.sha or '')}, into "
                f"origin/{name}; run `epc sync`"
            )
        if merges:
            out.append(Span(repo, primary, rev(primary, f"{min(merges)[1]}^1"), rev(primary, ref)))
    if not out:
        raise Failure(
            f"{held.reference} has no PR merged into a default branch of the workspace's repos; once "
            "its features merge, run `epc sync`"
        )
    return out


def merged_refusal(
    ws: layout.Workspace,
    session: provider.Session,
    pull: provider.Details,
    issue: provider.Details,
    cwd: str | Path,
) -> str:
    closed = f"{pull.reference} is merged, so its feature review is closed"
    epic_issue = tracking.epic_of(session, issue)
    if epic_issue and session.trusted(epic_issue.repo, epic_issue.author):
        rounds = held_record(Review(session, epic_issue, "epic", "")).rounds
        return (
            f"{closed}; review it in the epic review: run "
            f"`epc review record {items.fix_item(epic_issue, cwd)} {flags('epic', rounds)}`"
        )
    try:
        repo = repo_of(ws, pull.repo)
    except Failure:
        repo = "<repo>"
    return (
        f"{closed}; further work on it is a patch: run "
        f"`epc feature start <type>/<slug> --title <title>`, then `epc task start {repo}#<n>.1`"
    )


def item_review(
    ws: layout.Workspace,
    text: str,
    cwd: str | Path,
    command: str,
    ranged: bool = True,
    rest: str = "",
) -> Review:
    """The Review of the item text names, a feature issue or an epic.
    rest: the command's words after the item.
    A round (ranged, from epc review record) refuses a merged feature, whose view has no range."""
    host, own, number = items.resolve(text, None, cwd)
    session = provider.session_of(host, ws.root)
    held = session.details(own, number)
    item = items.fix_item(held, cwd)
    if not session.trusted(own, held.author):
        shown = "pr (fork)" if held.fork else held.kind
        raise Failure(
            f"{held.reference} {shown} {held.state} {held.author}: opened by an author outside the "
            f"core trust level; epc does not read a review there: run `epc review {command} (<issue> | <epic>)`, "
            f"naming a feature issue or an epic you or a writer opened"
        )
    if held.kind == "pr":
        raise items.takes_issue(session, held, cwd, f"epc review {command}", rest)
    branch = tracking.title_branch(held.title)
    if branch is not None:
        merged = tracking.merged_pull(session, held) if ranged else None
        if merged and command == "record":
            raise Failure(merged_refusal(ws, session, merged, held, cwd))
        return feature_review(ws, session, held, branch, item, ranged and not merged)
    if epic.subs_of(session, held):
        spans = epic_spans(ws, session, held) if ranged else []
        return Review(session, held, "epic", item, spans)
    raise Failure(
        f"{held.reference} is neither a feature issue nor an epic with a feature among its "
        f"sub-issues; run `epc review {command} (<issue> | <epic>)`. The title of a feature issue "
        f'is "`<type>/<slug>`: <summary>", the type {epic.TYPES}'
    )


def located(
    ws: layout.Workspace,
    item: str,
    cwd: str | Path,
    ranged: bool,
    again: str,
    rest: str,
) -> Review:
    if isinstance(item, layout.Task):
        return task_review(ws, item, ranged, again)
    return item_review(ws, item, cwd, "record", ranged, rest)


def counts(found: Sequence[dict[str, Any]]) -> str:
    return ", ".join(
        f"{sum(finding['kind'] == kind for finding in found)} {kind}" for kind in KINDS
    )


def last_heads(rounds: Sequence[dict[str, Any]]) -> dict[str, str]:
    """owner/repo, lowered -> the head of its last recorded range."""
    return {span["repo"].lower(): span["to"] for held in rounds for span in held["ranges"]}


def reached(primary: Path, reviewed: str | None, head: str) -> str | None:
    """reviewed, the head of a recorded range, where head holds it in the repo of primary;
    else None, as for a task from another workspace."""
    return reviewed if reviewed and is_ancestor(primary, reviewed, head) else None


def since(span: Span, heads: dict[str, str]) -> str:
    """Where span's range starts: the head in heads, from last_heads, for its repo where span's head
    holds it; else span's start."""
    return reached(span.primary, heads.get(span.repo.lower()), span.head) or span.start


def record(
    item: str,
    outputs: Sequence[tuple[str, str | Path]] = (),
    files: Sequence[str | Path] = (),
    round_number: int | None = None,
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
    commits: Sequence[str] = (),
) -> int:
    """Records a review round of item from the reviewer outputs, each (size, path),
    on commits, the commit its reviewers read in each repo;
    with round_number, the rulings of files on that round."""
    cwd = Path(cwd or Path.cwd())
    ws = worktree.load(cwd)
    if layout.TYPED_TASK.fullmatch(item):
        item = worktree.task_named(ws, item, cwd)
    if round_number is not None and (outputs or commits or not files):
        raise Failure(
            f"--round takes only the rulings: run `epc review record {item} --round {round_number} "
            "--file <rulings>`"
        )
    if round_number is None and (not commits or files or not outputs):
        raise Failure(
            "a round takes the commit reviewed and its result: "
            f"run `epc review record {item} --commit <sha> --<size> <file>...`, "
            "a size being xl, lg or md"
            + ("; --file takes rulings with --round <n>" if files else "")
        )
    read = [Path(path).resolve() for _, path in outputs]
    if twice := next((path for path in read if read.count(path) > 1), None):
        raise Failure(f"{twice} is named twice; name each reviewer's own output file")
    rest = shlex.join(
        [
            *(["--round", str(round_number)] if round_number is not None else []),
            *[arg for commit in commits for arg in ("--commit", commit)],
            *[arg for size, path in outputs for arg in (f"--{size}", str(path))],
            *[arg for path in files for arg in ("--file", str(path))],
        ]
    )
    again = f"{shlex.join(['epc', 'review', 'record', item])} {rest}"
    ruled = rulings(files) if round_number is not None else None
    found = (
        None
        if ruled is not None
        else [finding for size, path in outputs for finding in findings(size, path)]
    )
    try:
        review = located(ws, item, cwd, ranged=ruled is None, again=again, rest=rest)
        if ruled is None:
            review.spans = ending(review, commits)
        with lock.alone("item", review.holder.reference):
            # Another command may have changed the item since its first read.
            holder = review.session.details(review.holder.repo, review.holder.number)
            refusal = tracking.owned_body(review.session, holder)
            if refusal:
                raise Failure(refusal)
            review.holder = holder
            if ruled is None and review.task:
                refuse_closed(review)
            return recorded(ws, review, outputs, found, ruled, round_number, out, again)
    except (provider.HostError, history.Unread) as error:
        raise Failure(f"{error}; run `{again}` again") from None


def ending(review: Review, commits: Sequence[str]) -> list[Span]:
    """review's spans, each ending at the one of commits its repo holds.
    Refuses a span without exactly one, a commit of no span, a value other than a sha,
    and a commit outside the span's range or at its start."""
    out, left = [], list(commits)
    for span in review.spans:
        held = [sha for sha in left if has_ref(span.primary, f"{sha}^{{commit}}")]
        if len(held) != 1:
            break
        left.remove(held[0])
        commit = rev(span.primary, held[0])
        if (
            not commit.startswith(held[0])
            or not is_ancestor(span.primary, commit, span.head)
            or is_ancestor(span.primary, commit, span.start)
        ):
            break
        # A base merged since the review moves the start past the commit.
        start = git("merge-base", span.start, commit, cwd=span.primary)
        out.append(replace(span, start=start, head=commit, tip=span.head))
    if len(out) < len(review.spans) or left:
        held = ", ".join(
            f"{span.repo} {short(span.start)}..{short(span.head)}" for span in review.spans
        )
        raise Failure(
            f"the {review.label} takes one --commit in each of {held}, after the start, not "
            f"{', '.join(commits)}; name a commit of that range"
        )
    return out


def recorded(
    ws: layout.Workspace,
    review: Review,
    outputs: Sequence[tuple[str, str | Path]],
    found: list[dict[str, Any]] | None,
    ruled: dict[int, tuple[str, str]] | None,
    round_number: int | None,
    out: TextIO,
    again: str,
) -> int:
    """Records in review's record the round of found, the findings of outputs;
    or the rulings ruled on round round_number.
    Refuses a round while a finding of the last one is unruled,
    since the gates read the last round alone,
    and what holds the gate of the feature's PR while that PR is ready.
    The caller holds review's item, so each round and ruling reads the one before."""
    record = held_record(review)
    comment, rounds = record.comment, record.rounds
    where = review.holder.reference

    if ruled is not None:
        assert round_number is not None
        rule(review, rounds, round_number, ruled)
        covered = ""
        if review.task and (held := ruled_change(ws, review, rounds, again)):
            rounds[-1]["change"], covered = held
        text = rendered(review, rounds)
        if any(number in ruled for number, _ in findings_left(rounds)):
            refuse_holding(ws, review, comment, text, again)
        write(review, comment, text)
        listed = ", ".join(
            f"finding {number} {ruling}" for number, (ruling, _) in sorted(ruled.items())
        )
        print(f"{where} {review.label}, round {round_number}: {listed}", file=out)
        if covered:
            print(f"the ruling covers {covered}: read it", file=out)
        return 0
    assert found is not None
    heads = last_heads(rounds)
    spans = [
        {"repo": span.repo, "from": since(span, heads), "to": span.head} for span in review.spans
    ]
    moved = [span for span in spans if span["from"] != span["to"]]
    if rounds and unchanged(review, rounds, found, out, bool(moved)):
        return 0
    if rounds and (left := [held for held in findings_left(rounds) if held[1] is None]):
        raise Failure(
            f"round {len(rounds)} of the {review.label} has {left_words(left)}; rule on it first: "
            f"run `{ruling_command(review.item, len(rounds))}`"
        )
    if review.key == "feature" and found:
        items.refuse_ready(review.session, review.holder, ws.root, again)
    # A ruling moves "change" alone, so "read" stays what this round's reviewers read.
    made = span_change(review.spans[0]) if review.task else None
    held = {
        "ranges": moved or spans,
        **({"change": made, "read": made} if review.task else {}),
        **(
            {}
            if rounds
            else {
                "size": next(size for size in SIZES if size in {size for size, _ in outputs}),
            }
        ),
        "findings": found,
    }
    rounds = [
        {
            **past,
            "findings": [
                {
                    name: finding[name]
                    for name in ("kind", "at", "ruling", "reason")
                    if name in finding
                }
                for finding in past["findings"]
            ],
        }
        for past in rounds
    ] + [held]
    write(review, comment, rendered(review, rounds))
    print(
        f"{where} {review.label}, round {len(rounds)} ({ranges(held).replace('`', '')}): "
        + counts(found)
        + (f", {finding_names(review.name, len(rounds))}" if found else ""),
        file=out,
    )
    if found:
        ruling = ruling_command(review.item, len(rounds))
        style.next_step(f"settle the findings, then rule on each: run `{ruling}`")
    return 0


def refuse_holding(
    ws: layout.Workspace, review: Review, comment: int | None, text: str, again: str
) -> None:
    """Refuses to write text as comment, a record of review's holder, where the review gate
    of the holder's ready PR would then hold more than it does now."""
    session, holder = review.session, review.holder
    pulls = epic.feature_pulls(session, holder)
    ready = next((pull for pull in pulls if pull.state == "open"), None)
    if ready is None:
        return
    primary = layout.path(ws, repo_of(ws, ready.repo))
    if lacked := unread_range(primary, ready.head, ready.sha):
        raise Failure(f"{lacked}, then `{again}` again")
    item = items.fix_item(holder, ws.root)
    held = comments_of(session, holder)
    ruled = [{**found, "body": text} if found["id"] == comment else found for found in held]
    before, after = (
        review_gates(
            ws,
            Review(session, holder, "feature", holder.reference, comments=comments),
            ready,
            primary,
            item,
        )
        for comments in (held, ruled)
    )
    if set(after) - set(before):
        items.refuse_ready(session, holder, ws.root, again)


def unchanged(
    review: Review,
    rounds: list[dict[str, Any]],
    found: list[dict[str, Any]],
    out: TextIO,
    moved: bool,
) -> bool:
    """Prints a rerun of the last round as recorded and returns True;
    returns False where a new round records,
    also on the head of a task whose last round holds another change, or none.
    Refuses a commit older than the last one read in its repo. Where no range moved,
    refuses that commit once the item's head is past it, and other findings on the head,
    unless a new round confirms: each finding ruled, at least one defect fixed."""
    heads = last_heads(rounds)
    lasts = [
        (span, reached(span.primary, heads.get(span.repo.lower()), span.tip))
        for span in review.spans
    ]
    older = any(
        last and last != span.head and is_ancestor(span.primary, span.head, last)
        for span, last in lasts
    )
    if moved and not older:
        return False
    if review.task and not older:
        (span,) = review.spans
        if span.head == span.tip and rounds[-1].get("change") != span_change(span):
            return False
    last = rounds[-1]["findings"]
    names = ("kind", "size", "at", "text")
    if [[finding[name] for name in names] for finding in found] == [
        [finding.get(name) for name in names] for finding in last
    ]:
        print(
            f"{review.holder.reference} {review.label}, round {len(rounds)}: already recorded",
            file=out,
        )
        return True
    if older or any(span.head != span.tip for span in review.spans):
        read = ", ".join(short(commit) for _, commit in lasts if commit)
        raise Failure(
            f"the {review.label} has read up to {read}; name the commit the reviewers read since then"
        )
    fixed = any(
        finding["kind"] == "defect" and finding.get("ruling") == "fixed" for finding in last
    )
    if fixed and all(finding.get("ruling") for finding in last):
        return False
    heads = ", ".join(short(span.head) for span in review.spans)
    way = (
        f"commit the fixes first, or run `{ruling_command(review.item, len(rounds))}`"
        if last
        else "a new round takes a new commit"
    )
    raise Failure(f"round {len(rounds)} of the {review.label} already reviews {heads}; {way}")


def rule(
    review: Review,
    rounds: list[dict[str, Any]],
    number: int,
    ruled: dict[int, tuple[str, str]],
) -> None:
    if not 1 <= number <= len(rounds):
        if not rounds and review.task and held_line(review).rank == fields.DONE:
            raise Failure(finished_refusal(review))
        if not rounds:
            raise Failure(
                f"--round {number} does not name a round of the {review.label}, which has none; run "
                f"`epc review record {review.item} {flags('task' if review.task else review.key)}`"
            )
        held = f"rounds 1 to {len(rounds)}" if len(rounds) > 1 else "round 1"
        ruled_at = ruled_round(rounds)
        way = f"; run `{ruling_command(review.item, ruled_at)}`" if ruled_at else ""
        raise Failure(
            f"--round {number} does not name a round of the {review.label}, which has {held}{way}"
        )
    held = rounds[number - 1]["findings"]
    for finding, (ruling, reason) in ruled.items():
        if not 1 <= finding <= len(held):
            if not held:
                raise Failure(f"round {number} of the {review.label} has no findings")
            listed = ", ".join(str(at) for at in range(1, len(held) + 1))
            noun = "findings" if len(held) > 1 else "finding"
            raise Failure(
                f"round {number} of the {review.label} has {noun} {listed}, not finding {finding}; run "
                f"`epc review record {review.item} --round {number} --file <rulings>`"
            )
        held[finding - 1].update(ruling=ruling, reason=reason)


def decisions(session: provider.Session, item: provider.Details) -> list[str]:
    if not session.trusted(item.repo, item.author):
        return [
            "",
            f"Decisions of {item.reference}: left out, by an author outside the core trust level",
        ]
    lines = body.lines_of(item.body)[0]
    span = body.section(lines, "Decisions")
    held = body.content(lines, span) if span else []
    return ["", f"Decisions of {item.reference}:" + ("" if held else " none"), *held]


def epic_decisions(session: provider.Session, item: provider.Details) -> list[str]:
    found = tracking.epic_of(session, item)
    return decisions(session, found) if found else []


def finding_names(name: str, number: int) -> str:
    """The words on how to name a finding of round number of the item name."""
    return f"its findings `{name} R{number}F<n>`"


def round_lines(rounds: list[dict[str, Any]], name: str) -> list[str]:
    """A line per round of the review of item name, each finding with its ruling and text
    indented under it."""
    out = []
    for number, held in enumerate(rounds, 1):
        out.append(
            f"round {number} ({ranges(held)})"
            + (f", {finding_names(name, number)}:" if held["findings"] else ": no findings")
        )
        # A merged round numbers on past its first reviewer's findings.
        merged = any(finding.get("own", at) != at for at, finding in enumerate(held["findings"], 1))
        for at, finding in enumerate(held["findings"], 1):
            out.append(
                f"  {finding_line(at, finding, source=source_of(finding) if merged else '')}"
            )
            pad = " " * len(f"  {at}. ")
            out += [f"{pad}{line}".rstrip() for line in finding.get("text", "").splitlines()]
    return out


def rules(name: str) -> list[str]:
    """The section name of RULES."""
    lines = body.lines_of(RULES.read_text(encoding="utf-8"))[0]
    span = body.section(lines, name)
    assert span
    return body.content(lines, span)


def opening(name: str) -> list[str]:
    """The lines ahead of the host's text in a view: the rules of the section name, then End,
    whose last line marks where that text begins."""
    return [*rules(name), "", *rules("End"), ""]


def view(
    named: Sequence[str],
    plan: bool = False,
    code: bool = False,
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
) -> int:
    """Prints the rules of the review of the one item named, then its context;
    with plan, those of a plan review and the text of each issue named;
    with code, the rules of a code review alone, from no workspace and no host."""
    if code:
        if named or plan:
            raise Failure("--code takes no item and no --plan: run `epc review view --code`")
        print("\n".join(rules("Code")), file=out)
        return 0
    if not named or len(named) > 1 and not plan:
        raise Failure(
            "a review takes one item: run `epc review view (<task> | <issue> | <epic>)`; "
            "a plan takes one or more: run `epc review view --plan <issue>...`"
        )
    cwd = Path(cwd or Path.cwd())
    ws = worktree.load(cwd)
    again = shlex.join(["epc", "review", "view", *(["--plan"] if plan else []), *named])
    try:
        if plan:
            lines = opening("Plan") + plan_lines(ws, named, cwd)
        elif layout.TYPED_TASK.fullmatch(named[0]):
            task = worktree.task_named(ws, named[0], cwd)
            lines = opening("Code") + tasks.feature_view(ws, task.repo, task, again)
        else:
            lines = item_view(ws, named[0], cwd)
    except (provider.HostError, history.Unread) as error:
        raise Failure(f"{error}; run `{again}` again") from None
    print("\n".join(lines), file=out)
    return 0


def item_view(ws: layout.Workspace, item: str, cwd: Path) -> list[str]:
    """The rules of the next review of item, a feature issue or an epic,
    the range since its last round in each repo, the rounds' findings and rulings,
    and the feature's and the epic's Decisions."""
    review = item_review(ws, item, cwd, "view")
    review.comments = comments_of(review.session, review.holder)
    records = held_records(review)
    heads = last_heads([held for record in records for held in record.rounds])
    ranged = []
    for span in review.spans:
        repo = "" if len(review.spans) == 1 else f" of {span.repo}"
        ranged.append(f"range{repo}: {short(since(span, heads))}..{short(span.head)}")
    (count, *rounds), *others = record_lines(review.label, review.name, records)
    if review.key == "feature" and not any(record.rounds for record in records):
        if found := only_task(review.holder, repo_of(ws, review.holder.repo)):
            gate = task_gate(ws, review, found[0])
            others += record_lines(gate.label, gate.name, held_records(gate))
    lines = [
        *opening("Code"),
        f"{review.holder.reference} {count}",
        *ranged,
        *rounds,
        *itertools.chain(*others),
        *decisions(review.session, review.holder),
    ]
    if review.key == "feature":
        lines += epic_decisions(review.session, review.holder)
    return lines


def plan_lines(ws: layout.Workspace, named: Sequence[str], cwd: Path) -> list[str]:
    """The title and body of each issue named, a feature issue or an epic,
    an epic's open sub-issues below its body,
    then the Decisions of each epic they belong to that is not named."""
    reviews = [item_review(ws, item, cwd, "view --plan", ranged=False) for item in named]
    held = {review.holder.key: review for review in reviews}
    lines, epics = [], {}
    for review in held.values():
        issue = review.holder
        text = body.trimmed(body.lines_of(issue.body)[0])
        lines += [f"{issue.reference} {issue.title}", "", *text, ""]
        if review.key == "epic":
            lines += sub_issue_lines(review.session, issue)
        found = tracking.epic_of(review.session, issue)
        if found and found.key not in held:
            epics.setdefault(found.key, (review.session, found))
    for session, found in epics.values():
        lines += decisions(session, found)[1:] + [""]
    return lines[:-1]


def sub_issue_lines(session: provider.Session, held: provider.Details) -> list[str]:
    """The epic held's open sub-issues in their order, each with its title,
    one by an author outside the core trust level with that author instead."""
    lines = [
        f"- {sub.reference} "
        + (
            sub.title
            if session.trusted(sub.repo, sub.author)
            else f"by {sub.author}, outside the core trust level"
        )
        for sub in session.sub_issues(held.repo, held.number)
        if sub.state == "open"
    ]
    return [f"Open sub-issues of {held.reference}, in order:", *lines, ""] if lines else []


def findings_left(rounds: list[dict[str, Any]]) -> list[tuple[int, str | None]]:
    """(finding number, ruling or None) of each finding of the last round without a ruling,
    and of each defect there ruled outside PASSING."""
    return [
        (number, finding.get("ruling"))
        for number, finding in enumerate(rounds[-1]["findings"], 1)
        if not finding.get("ruling")
        or (finding["kind"] == "defect" and finding["ruling"] not in PASSING)
    ]


def left_words(left: list[tuple[int, str | None]]) -> str:
    return ", ".join(
        f"finding {number} " + (f"ruled {ruling}" if ruling else "unruled")
        for number, ruling in left
    )


def ruling_command(item: str, number: int) -> str:
    return f"epc review record {item} --round {number} --file <rulings>"


class Gap(NamedTuple):
    """Why a commit still needs a review or a ruling."""

    reason: str
    fix: str = ""  # the way on, with its command; empty where that is a feature review round
    sizes: tuple[str, ...] = ("lg", "md")  # of that round, where it is the first


def ruled_round(rounds: list[dict[str, Any]]) -> int:
    """The number of the last round with a finding, which alone takes rulings; 0 without one."""
    return max((at for at, held in enumerate(rounds, 1) if held["findings"]), default=0)


def finding_gap(label: str, item: str, rounds: list[dict[str, Any]], again: str = "") -> Gap | None:
    """What the findings of the last round of rounds, the review label of item, still need.
    again: the command that records another round; empty where none is taken."""
    left = findings_left(rounds)
    if not left:
        return None
    number = len(rounds)
    unruled = [at for at, ruling in left if ruling is None]
    them = "it" if len(unruled or left) == 1 else "each"
    write = f"write a line {RULING_FORM} for each, then run `{ruling_command(item, number)}`"
    confirm = (
        f"`confirmed` by a test or command; or rule {them} {either(REASONED)}, "
        f"`answered` with the user's answer: {write}"
    )
    if unruled:
        noun = "finding" if them == "it" else "findings"
        has = "has" if them == "it" else "have"
        words = f"{noun} {', '.join(map(str, unruled))} {has} no ruling"
        if all(rounds[-1]["findings"][at - 1]["kind"] == "suggestion" for at in unruled):
            fix = (
                f"fix {them}, then rule {them} `fixed`, "
                f"or rule {them} `refuted` with the reason: {write}"
            )
        else:
            fixed = "`fixed` for a fix review or " if again else ""
            fix = f"fix {them}, then rule {them} {fixed}{confirm}"
    else:
        words = left_words(left)
        fix = f"rule {them} {confirm}"
        if again:
            fix = f"review the fixes in a round: run `{again}`, or {fix}"
    return Gap(f"round {number} of {label}: {words}", fix)


def task_gap(task: str, rounds: list[dict[str, Any]], made: str, again: str = "") -> Gap | None:
    """Why the change of task, whose patch id (change_id) is made, is not the one rounds reviewed.
    None where the last round leaves no finding (findings_left)
    and it, or the last ruling on it, was recorded on that change.
    again: the command that records another round; empty for a finished task, which takes none."""
    number = len(rounds)
    if gap := finding_gap("its task review", task, rounds, again):
        return gap
    if rounds[-1].get("change") == made:
        return None
    fixes = [f"have the change reviewed in a round: run `{again}`"] if again else []
    if ruled := ruled_round(rounds):
        fixes.append(
            f"read the change, then rule on a finding again: run `{ruling_command(task, ruled)}`"
        )
    return Gap(f"changed since round {number} of its task review", ", or ".join(fixes))


def commit_change(primary: Path, commit: str) -> str:
    return change_id(primary, f"{commit}^", commit)


def span_change(span: Span) -> str:
    return change_id(span.primary, span.start, span.head)


def task_span(
    ws: layout.Workspace, task: layout.Task, feature: str, ref: str | None = None
) -> tuple[str, str] | None:
    """(start, head) of the change of task that a finish, a round and a ruling judge:
    of the commit the local feature has for it, while its push waits or its branch is gone,
    else of its branch; None where neither.
    ref: the feature's ref the branch is read against; None for worktree.feature_ref."""
    primary, branch = layout.path(ws, task.repo), task_branch(feature, task)
    commit = worktree.task_commit(ws, task.repo, feature, task, local=True)
    waits = commit and has_origin(primary) and not pushed(primary, feature, commit)
    if not waits and has_ref(primary, f"refs/heads/{branch}"):
        ref = ref or worktree.feature_ref(primary, feature)
        start = worktree.task_start(primary, feature, branch, ref)
        return start, rev(primary, f"refs/heads/{branch}")
    return (rev(primary, f"{commit}^"), commit) if commit else None


def ruled_change(
    ws: layout.Workspace, review: Review, rounds: list[dict[str, Any]], again: str
) -> tuple[str, str] | None:
    """(patch id, range) of the change a ruling on the task review speaks of:
    of the finished commit, else the one task_span gives; None where it gives none.
    The range opens at the commit the last round of rounds read,
    else, where the change's tip does not hold it, at the change's start.
    Empty where that round read the tip, or already holds the patch id of the finished commit."""
    assert review.task is not None and review.branch is not None
    primary = layout.path(ws, review.task.repo)
    line = held_line(review)
    if line.rank == fields.DONE:
        if not has_commit(primary, line.status):
            raise Failure(
                f"{primary} does not have {line.status}, the commit of {review.task}: run "
                f"`git -C {shlex.quote(str(primary))} fetch origin`, then `{again}` again"
            )
        start, tip = rev(primary, f"{line.status}^"), rev(primary, line.status)
    elif span := task_span(ws, review.task, review.branch):
        start, tip = span
    else:
        return None
    made = change_id(primary, start, tip)
    read = reached(primary, last_heads(rounds).get(review.holder.repo.lower()), tip)
    if read == tip or read is None and made == rounds[-1].get("change"):
        return made, ""
    return made, f"{short(read or start)}..{short(tip)}"


def check_finish(
    ws: layout.Workspace,
    task: layout.Task,
    feature: str,
    ref: str | None,
    rerun: str,
    going: str | None = None,
    made: str | None = None,
) -> Review | None:
    """Refuses the finish of a task that its issue has as blocked or cancelled (check_going),
    or with a review record that task_gap holds against its change.
    Returns the review, None without a record.
    ref: as for task_span.
    made: the patch id of that change; None for the one task_span gives.
    Refuses an issue or a record left unread; with going, the review is None,
    as in a repo without a provider."""
    if made is None:
        span = task_span(ws, task, feature, ref)
        assert span is not None  # the task has its branch or its commit
        made = change_id(layout.path(ws, task.repo), *span)
    try:
        review = task_review(ws, task, ranged=False, again=rerun)
        tasks.check_going(ws, review.holder, task)
        rounds = held_record(review).rounds
    except tracking.Unread as error:
        if error.host:
            tracking.failed_read(error.reference, error.reason, rerun, going, "line and review")
        return None
    except provider.HostError as error:
        tracking.failed_read(f"the review of {task}", error, rerun, going, "review")
        return None
    except (layout.LayoutError, config.ConfigError) as error:
        raise Failure(tracking.then_rerun(error, rerun)) from None
    again = f"epc review record {task} {flags('task', rounds)}"
    gap = task_gap(task, rounds, made, again) if rounds else None
    if gap:
        raise Failure(f"{task}, {gap.reason}: {gap.fix}; then run `{rerun}` again")
    return review if rounds else None


def keep_change(passed: tuple[Review, str], primary: Path, built: str) -> None:
    """Stores the patch id of built, the commit a finish made of a task's change,
    on the review that check_finish passed: the feature may have changed the lines around it.
    passed: (that review, the patch id of the change that passed).
    Leaves the record where another command stored one since.
    A failure prints one line: the commit stands,
    and the ready command asks for a ruling or a round."""
    review, stored = passed
    try:
        made = commit_change(primary, built)
        if made == stored:
            return
        with lock.alone("item", review.holder.reference):
            record = held_record(review)
            if not record.rounds or record.rounds[-1].get("change") != stored:
                return
            if record.rounds[-1].get("read") == stored:
                record.rounds[-1]["read"] = made
            record.rounds[-1]["change"] = made
            write(review, record.comment, rendered(review, record.rounds))
    except (provider.HostError, WorkspaceRefusal, lock.Refusal, OSError) as error:
        upstream = tracking.goes_upstream(review.session, review.holder.repo)
        print(
            f"epc: cannot update the {review.label} to the new base: {error}; "
            f"`epc {'feature' if upstream else 'pr'} ready` names the ruling or the round it asks for",
            flush=True,
        )


def clean_merge(
    primary: Path, commit: str, parents: Sequence[str], env: dict[str, str] | None = None
) -> bool:
    """Whether the tree of commit is the one git merges parents to, cleanly.
    A git error raises Failure (git.merge_tree)."""
    try:
        tree, paths = merge_tree(primary, *parents, env=env)
    except WorkspaceRefusal as error:
        raise Failure(str(error)) from None
    return not paths and tree == git("rev-parse", f"{commit}^{{tree}}", cwd=primary)


def finished_task(
    ws: layout.Workspace,
    gated: Review,
    task: layout.Task,
    primary: Path,
    commit: str,
    host: bool = True,
) -> Gap | None:
    """Why the finished task, committed as commit in primary,
    whose feature review is gated, fails the gate of epc pr ready:
    the task's line names another commit, its task review is unrecorded,
    or task_gap holds against commit.
    host: whether to read the issue of another feature's task, for the branch it names.
    None where it passes."""
    if task.number == gated.holder.number:
        review = task_gate(ws, gated, task)
    elif not host:
        return Gap(f"{task}, a task of another feature")
    else:
        try:
            other = task_review(ws, task, ranged=False)
        except WorkspaceRefusal as error:
            # The text of Unread names a rerun of epc review record.
            reason = error.reason if isinstance(error, tracking.Unread) else error
            return Gap(f"{task}, cannot read its task review: {reason}")
        return Gap(f"{task}, a task of {other.branch}")
    try:
        if held_line(review).status != short(commit):
            return Gap(f"{task}, not the finish its line on the issue names")
        rounds = held_record(review).rounds
    except Failure as error:
        return Gap(f"{task}, cannot read its record: {error}")
    if not rounds:
        return Gap(f"{task}, no task review recorded")
    gap = task_gap(task, rounds, commit_change(primary, commit))
    return gap and gap._replace(reason=f"{task}, {gap.reason}")


def unreviewed(
    ws: layout.Workspace,
    gated: Review,
    pull: provider.Details,
    primary: Path,
    start: str,
    host: bool = True,
) -> list[Gap]:
    """The Gap of each first-parent commit of start..the head of pull,
    except the commit of a finished task of its feature that finished_task passes
    and a merge of its base that clean_merge passes.
    git reads the commits of a merged PR as start's where start holds its graft.
    host: whether to ask the host for those PRs; else git reads the commits as they are."""
    repo = repo_of(ws, pull.repo)
    try:
        base = [worktree.base_of(primary, pull.repo, pull.base)[1]]
    except WorkspaceRefusal:
        base = []
    known = history.grafts(ws, repo, pull.sha, start, *base) if host else []
    with history.replacing(primary, known) as env:
        outside = git("rev-list", pull.sha, "--not", *base, cwd=primary, env=env).split()
        past = ("--reverse", "--first-parent", f"{start}..{pull.sha}")
        log = tracking.task_log(primary, repo, *past, env=env)
    out = []
    for commit, parents, named, _ in log:
        if len(parents) == 2:
            if parents[1] in outside:
                out.append(Gap(f"{short(commit)} (a merge of a branch other than {pull.base})"))
            elif not replayed(ws, pull, primary, commit, parents, host):
                out.append(
                    Gap(
                        f"{short(commit)} (a merge of {pull.base} that differs from git merge-tree's)"
                    )
                )
        elif len(named) == 1:
            gap = finished_task(ws, gated, named[0], primary, commit, host)
            if gap:
                out.append(gap._replace(reason=f"{short(commit)} ({gap.reason})"))
        else:
            out.append(Gap(f"{short(commit)} (neither a task commit nor a merge of {pull.base})"))
    return out


def replayed(
    ws: layout.Workspace,
    pull: provider.Details,
    primary: Path,
    commit: str,
    parents: Sequence[str],
    host: bool = True,
) -> bool:
    """Whether the merge commit holds what epc feature merge makes of its parents, cleanly."""
    known = history.grafts(ws, repo_of(ws, pull.repo), *parents) if host else []
    with history.replacing(primary, known) as env:
        return clean_merge(primary, commit, parents, env)


def task_gate(ws: layout.Workspace, gated: Review, task: layout.Task) -> Review:
    """The Review of task, on the issue and the comments that gated, its feature's, holds."""
    fix = tracking.fix_item(ws, gated.holder)
    return replace(gated, key=task.name, task=task, fix=fix)


def only_task(holder: provider.Details, repo: str) -> tuple[layout.Task, fields.TaskLine] | None:
    """The one task of the feature issue holder, of repo, that is not cancelled, with its line.
    None for any other count."""
    lines = tracking.task_lines(body.lines_of(holder.body)[0], repo)
    left = [(task, line) for task, (_, line) in lines.items() if line.rank != fields.CANCELLED]
    return left[0] if len(left) == 1 else None


def patch_gaps(
    ws: layout.Workspace,
    gated: Review,
    repo: str,
    branch: str,
    pull: provider.Details | None,
    item: str,
    host: bool,
) -> list[str] | None:
    """What holds a feature of one task without a review round, whose task review counts for it:
    a line for each gap with its way on, of each commit past its base that no round covers,
    the task's finish among them, and of a fix that no round read.
    None for a feature of another count of tasks. Raises where git or a record cannot be read.
    pull: its PR; None reads branch here, past the base this clone holds for it.
    host: as unreviewed takes it; without it, only a gap found so asks the host."""
    found = only_task(gated.holder, repo)
    if found is None:
        return None
    task, line = found
    done = line.rank == fields.DONE
    rounds = held_record(task_gate(ws, gated, task)).rounds if done else []
    primary = layout.path(ws, repo)
    if pull is None:
        named = tracking.held_base(primary, branch) or default_base(primary, repo)[0]
        base = history.listed_base(ws, repo, *worktree.base_of(primary, repo, named))[0]
        ref = f"refs/heads/{branch}"
        sha = rev(primary, ref) if has_ref(primary, ref) else ""
        pull = replace(gated.holder, head=branch, base=base, sha=sha)
    # The PR merges into origin's branch: a local base can hold commits no review read.
    start = history.host_base(primary, pull.base)
    if lacked := unread_range(primary, pull.head, pull.sha, start):
        raise Failure(lacked)
    gaps = unreviewed(ws, gated, pull, primary, start, host)
    if gaps and not host:
        gaps = unreviewed(ws, gated, pull, primary, start)
    # A ruling moves "change" past "read": a fix that no reviewer saw.
    if rounds and rounds[-1].get("read") not in (None, rounds[-1].get("change")):
        reason = f"{task}, changed since round {len(rounds)} of its task review read it"
        gaps.insert(0, Gap(f"{line.status} ({reason})", sizes=(rounds[0]["size"],)))
    return worded(gaps, item, ahead=f"commits past {pull.base}: ")


def unread_range(primary: Path, branch: str, head: str, start: str = "") -> str:
    """What says that primary lacks head, the head of branch, or start, the ref of its base,
    where given; else empty."""
    fetch = f"run `git -C {shlex.quote(str(primary))} fetch origin`"
    if not head or not has_commit(primary, head):
        return f"{primary} has no head of {branch}, {short(head)}: {fetch}"
    if start and not has_ref(primary, start):
        return f"{primary} has no {start.removeprefix('refs/remotes/')}: {fetch}"
    return ""


def worded(
    gaps: Sequence[Gap], item: str, rounds: Sequence[dict[str, Any]] = (), ahead: str = ""
) -> list[str]:
    """A line for each gap with its own way on, then one for those that a feature review round of
    item covers, with its command. rounds: that review's. ahead opens each line."""
    out = [f"{ahead}{gap.reason}: {gap.fix}" for gap in gaps if gap.fix]
    if rest := [gap for gap in gaps if not gap.fix]:
        command = flags("feature", rounds, {size for gap in rest for size in gap.sizes})
        reasons = ", ".join(gap.reason for gap in rest)
        out.append(f"{ahead}{reasons}: run `epc review record {item} {command}`")
    return out


def head_blob(primary: Path, pull: provider.Details) -> bytes | None:
    """The bytes of the epicycle.json that pull's head commit holds; None without one,
    and for a head primary lacks, as one head_checks could not fetch.
    A link leads to the file of the same commit, as it does in a checkout."""
    if not pull.sha:
        return None
    run = subprocess.run(
        ["git", "cat-file", "--batch", "--follow-symlinks"],
        cwd=primary,
        env=config.project_env(),
        input=f"{pull.sha}:{layout.CONFIG}\n".encode(),
        capture_output=True,
    )
    found, _, text = run.stdout.partition(b"\n")
    return None if found.endswith(b" missing") else text


def head_config(primary: Path, pull: provider.Details) -> dict[str, Any] | None:
    """The fields of head_blob; None without one."""
    text = head_blob(primary, pull)
    return None if text is None else config.as_object(config.parse(text))


def config_gate(primary: Path, pull: provider.Details) -> list[str]:
    try:
        found = [f"{layout.CONFIG}: {p}" for p in config.problems(head_config(primary, pull) or {})]
    except config.ConfigError as error:
        found = [str(error)]
    return [f"the head {short(pull.sha)}: {problem}" for problem in found]


def unfetched(ws: layout.Workspace, repo: str, pull: provider.Details) -> str:
    """Empty once the primary checkout of repo has the head of pull, fetched where it lacked it;
    else why it does not."""
    primary = layout.path(ws, repo)
    if not pull.sha or has_commit(primary, pull.sha):
        return ""
    try:
        history.fetch_head(ws, repo, pull)
    except history.Unread as error:
        return str(error)
    if has_commit(primary, pull.sha):
        return ""
    return f"pull/{pull.number}/head does not bring it to {primary}"


def full_check_source(pull: provider.Details, cwd: str | Path) -> tuple[bool, bool, str]:
    """(counted, local, unread) of pull's head, as Checks holds them.
    Counted where the workspace holding cwd takes the host's checks as the full check:
    by the config of the head, else the repo's entry.
    Fetches a head that the primary checkout lacks; unread says why where that fails.
    None count for a config with problems, which config_gate names,
    and for a repo without its primary checkout."""
    not_counted = False, True, ""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        return not_counted
    ws = config.load_workspace(root)
    repo = listed_repo(ws, pull.repo)
    if repo is None or not layout.has_checkout(primary := layout.path(ws, repo)):
        return not_counted
    if why := unfetched(ws, repo, pull):
        return False, True, f"cannot read the configuration of the head {short(pull.sha)}: {why}"
    try:
        held = head_config(primary, pull)
        commands = config.entry_commands(ws, repo) if held is None else config.Config(held)
    except config.ConfigError:
        return not_counted
    if not takes_host_checks(ws, repo, commands, pull.sha):
        return not_counted
    return True, commands.check_feature is not None, ""


def whole_checks(
    read: Callable[..., provider.Checks], sha: str, unread: str = ""
) -> provider.Checks:
    """read(whole=True): the checks of sha, with the workflow runs that have no check.
    Where GitHub refuses to list the runs, read() and why, after unread.
    Checks of which something is unread are never passed."""
    try:
        found = read(whole=True)
    except provider.HostError as error:
        if error.status not in (403, 404):
            raise
        # A refusal of another read repeats here and raises.
        why = f"cannot read the workflow runs of {short(sha)} on GitHub: {error}"
        found, unread = read(), "; ".join(filter(None, (unread, why)))
    if unread and found.verdict == "passed":
        found = replace(found, verdict="pending", finished="")
    return replace(found, unread=unread)


def head_checks(
    session: provider.Session, pull: provider.Details, cwd: str | Path
) -> provider.Checks:
    """The whole_checks of pull's head, its fields as full_check_source gives them."""
    counted, local, unread = full_check_source(pull, cwd)
    found = whole_checks(partial(session.checks, pull.repo, pull), pull.sha, unread)
    return replace(found, counted=counted, local=local, unconfigured=bool(unread))


def draft_checks(
    session: provider.Session, pull: provider.Details, cwd: str | Path
) -> provider.Checks | None:
    """head_checks of a draft, whose checks only inform: None where the host refuses them."""
    try:
        return head_checks(session, pull, cwd)
    except provider.HostError as error:
        if error.status not in (403, 404):
            raise
        return None


def full_check(passed: bool, checks: provider.Checks | None) -> bool:
    """Whether the full check of a PR's head lets the PR be ready:
    epc recorded a pass of the head's files (passed), or the host's checks count and still run
    or hold a success. Failed and conflicting checks are gates of their own (items.gates).
    checks: the head's, as head_checks gives them; None for a feature without a PR."""
    if passed:
        return True
    if checks is None or not checks.counted or checks.unread:
        return False
    return checks.verdict != "passed" or any(run.result == "success" for run in checks.runs)


def closing_words(text: str) -> list[str]:
    """Each closing word with the issue after it in text,
    code included: GitHub's docs do not say that it is left out."""
    return [" ".join(found[0].split()) for found in CLOSING.finditer(text)]


def message_gates(
    pull: provider.Details,
    primary: Path,
    item: str,
) -> list[str]:
    """Why pull's title or description closes an issue by words outside a Closes line;
    each names the edit.
    None for a head without epicycle.json: such a repo keeps its own PR conventions,
    which may close issues by these words."""
    if head_blob(primary, pull) is None:
        return []
    title = f"run `epc pr edit {item} --title <old> <new>`"
    description = f"run `epc pr edit {item} --old <file> --new <file>`"
    out = []
    held_lines = body.lines_of(pull.body)[0]
    closes = {index for index in body.unfenced(held_lines) if fields.closes_in(held_lines[index])}
    rest = "\n".join("" if index in closes else line for index, line in enumerate(held_lines))
    for place, text, fix in (
        ("title", pull.title, title),
        ("description", rest, description),
    ):
        if words := closing_words(text):
            named = ", ".join(f'"{word}"' for word in words)
            out.append(
                f"the {place} has {named}, which closes an issue at the merge; reword it: {fix}"
            )
    return out


def ready_gates(
    session: provider.Session,
    pull: provider.Details,
    issue: provider.Details | None,
    cwd: str | Path,
    checks: provider.Checks | None = None,
) -> list[str]:
    """The unmet gates on pull, as items.gates takes it, each naming its fix.
    issue: its feature issue; without one no review is read.
    checks: as full_check takes them."""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        raise Failure(
            f"not in a workspace; run `epc pr ready {shlex.quote(pull.reference)}` in the workspace that has {pull.repo}"
        )
    ws = config.load_workspace(root)
    repo = repo_of(ws, pull.repo)
    primary = layout.path(ws, repo)
    item = items.fix_item(pull, cwd)
    held = config_gate(primary, pull)
    if pull.kind == "pr" and pull.state == "draft":
        held += message_gates(pull, primary, item)
    checked = branch_config(primary, pull.head, CHECKED_KEY)
    branch = f"refs/heads/{pull.head}"
    local = rev(primary, branch) if has_ref(primary, branch) else ""
    fetched = pull.sha and local and has_commit(primary, pull.sha)
    counted = checks is not None and checks.counted
    # GitHub's checks say nothing of a local commit, so any that origin lacks holds the PR there.
    unpushed = (
        (counted or checked == local) and fetched and not is_ancestor(primary, local, pull.sha)
    )
    pushable = unpushed and is_ancestor(primary, pull.sha, local)
    stands = full_check(same_files(primary, checked, pull.sha), checks)
    behind = fetched and local != pull.sha and is_ancestor(primary, local, pull.sha)
    feature = layout.path(ws, repo, pull.head)
    at = feature if (feature / ".git").exists() else None
    named = shlex.quote(pull.head)
    if checks and checks.unconfigured:
        # Nothing says what the full check of this head is.
        held.append(checks.unread)
    elif pushable:
        ahead = (
            f"the local check passed on {short(checked)}, the head of {pull.head} here, not origin's "
            f"{short(pull.sha)}"
            if checked == local
            else f"{short(local)}, the head of {pull.head} here, is ahead of origin's {short(pull.sha)}"
        )
        held.append(f"{ahead}: run `git -C {shlex.quote(str(at or primary))} push origin {named}`")
    elif unpushed and counted:
        held.append(diverged(primary, pull.head, at))
    elif not stands and checks and not checks.local:
        place = (
            layout.CONFIG
            if head_config(primary, pull) is not None
            else f"the entry for {repo} in the workspace's {layout.CONFIG}"
        )
        fix = f"name a check.feature in {place}"
        held.append(
            f"{checks.unread}; {fix}"
            if checks.unread
            else f"GitHub has no passed check on {short(pull.sha)} ({checks.described()}): "
            f"a check must pass there, or {fix}"
        )
    elif not stands and behind:
        tracked = f"origin/{pull.head}"
        source = (
            tracked
            if has_ref(primary, f"refs/remotes/{tracked}")
            and rev(primary, f"refs/remotes/{tracked}") == pull.sha
            else pull.sha
        )
        forward = (
            [f"git -C {shlex.quote(str(at))} merge --ff-only {shlex.quote(source)}"]
            if at
            else [
                f"git -C {shlex.quote(str(primary))} fetch origin {named}:{named}",
                *worktree.add_steps(ws, repo, pull.head, f"{named} --repo {repo}"),
            ]
        )
        held.append(
            f"origin's {short(pull.sha)} is ahead of {short(local)}, the head of {pull.head} here: "
            "run "
            + ", then ".join(f"`{command}`" for command in [*forward, f"epc feature check {named}"])
        )
    elif not stands:
        passed = (
            f"the local check passed on {short(checked)}, not the head {short(pull.sha or '')}"
            if checked
            else f"no local check passed on the head {short(pull.sha or '')}"
        )
        if checks and counted:
            passed += (
                f", and the checks on GitHub do not count: {checks.unread}"
                if checks.unread
                else f", and GitHub has no passed check on {short(pull.sha)}"
            )
        held.append(f"{passed}: run `epc feature check {shlex.quote(pull.head)}`")
    if lacked := history.lacked_grafts(ws, repo, pull):
        held.append(
            f"the head {short(pull.sha)} does not have {', '.join(map(short, lacked))}: "
            f"run {items.merge_command(pull, cwd)}"
        )
    if issue is None:
        return held
    # The one read of the comments: a gate writes nothing.
    comments = comments_of(session, issue)
    gated = Review(session, issue, "feature", issue.reference, comments=comments)
    try:
        return held + review_gates(ws, gated, pull, primary, items.fix_item(issue, cwd))
    except Failure as error:
        return [*held, str(error)]


def review_gates(
    ws: layout.Workspace, gated: Review, pull: provider.Details, primary: Path, item: str
) -> list[str]:
    """What the reviews of the feature gated, whose PR is pull, hold against it,
    each with its way on. item: the feature issue as a fix names it."""
    repo = repo_of(ws, pull.repo)
    rounds = held_record(gated).rounds
    if not rounds:
        patch = patch_gaps(ws, gated, repo, pull.head, pull, item, host=True)
        if patch is None:
            return [f"no feature review round: run `epc review record {item} {flags('feature')}`"]
        return patch
    record = f"epc review record {item} {flags('feature', rounds)}"
    last = f"round {len(rounds)} of the feature review"
    held = []
    if gap := finding_gap("the feature review", item, rounds, record):
        held.append(f"{gap.reason}: {gap.fix}")
    reviewed = last_heads(rounds).get(pull.repo.lower())
    if lacked := unread_range(primary, pull.head, pull.sha):
        held.append(lacked)
    elif reviewed is None or not is_ancestor(primary, reviewed, pull.sha):
        held.append(f"the head {short(pull.sha)} has none of {last}'s range: run `{record}`")
    else:
        found = unreviewed(ws, gated, pull, primary, reviewed)
        held += worded(found, item, rounds, f"commits past {last}: ")
    return held
