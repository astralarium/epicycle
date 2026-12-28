"""epc review record and epc review view: a review's rounds, findings, rulings."""

from __future__ import annotations

import contextlib
import itertools
import json
import re
import shlex
import sys
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import NamedTuple
from typing import TextIO

from . import body
from . import check
from . import commit_message
from . import config
from . import epic
from . import fields
from . import items
from . import layout
from . import lock
from . import membership
from . import provider
from . import style
from . import tasks
from . import tracking
from . import worktree
from .feature import CHECKED_KEY
from .feature import change
from .feature import change_id
from .git import Failure as WorkspaceRefusal
from .git import branch_config
from .git import default_base
from .git import git
from .git import has_commit
from .git import has_ref
from .git import is_ancestor
from .git import merge_tree
from .git import read_git
from .git import same_files
from .git import task_branch
from .items import Failure
from .items import file_text

if TYPE_CHECKING:
    from collections.abc import Sequence

RECORD = re.compile(r"<!-- epc-review (\{.*\}) -->")
# A finding's opening line: number, kind, then its place and text.
OPENER = re.compile(r"([0-9]+)\.\s+(defect|suggestion)(?:\s+(.*))?")
CLAIM = re.compile(r"(?:^|\s)\**Claim:")
# An unindented numbered line is a finding's opener or text by its position. Ahead of the first
# finding it is text, unless it holds Claim:. From then on, one with the next number must open a
# finding.
NUMBERED = re.compile(r"([0-9]+)\.(?:\s|$)")
# A line reaching for an opener in another form, such as an F number, `1)` or bold.
NEAR = re.compile(
    r"\s*(?:[#>*+-]+\s*)*(?:F[0-9]+\**[.):]?|[0-9]+\**[.)])\s*\**(?:defect|suggestion)\b",
    re.IGNORECASE,
)
FORM = "`<n>. defect <place> <text>` or `<n>. suggestion <place> <text>`"
COUNTS = re.compile(r"Defects:\s*([0-9]+),\s*suggestions:\s*([0-9]+)\.?")
KINDS = ("defect", "suggestion")
SIZES = ("xl", "lg", "md")
# A rulings line: finding number, ruling, reason.
RULING = re.compile(r"([0-9]+)\.\s+([^:]*?)\s*(?::\s*(.*))?")
RULING_FORM = "`<n>. <ruling>[: <reason>]`"
RULINGS = ("fixed", "refuted", "documented", "answered", "confirmed")
RULES = Path(__file__).with_name("review.md")
TITLES = {"feature": "Feature review", "epic": "Epic review"}
# Rulings that pass a defect through epc pr ready and a finished task's gate.
PASSING = ("refuted", "documented", "answered", "confirmed")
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
    text: str = ""
    rounds: list[dict[str, Any]] = field(default_factory=list)


def flags(kind: str, rounds: Sequence[dict[str, Any]] = ()) -> str:
    """The flags of a task, feature or epic review round: --commit, then an output per size.
    Once rounds exist, the flag is round 1's recorded size where SIZES holds it,
    else the kind's strongest size."""
    sizes = {"task": ("md",), "feature": ("lg", "md"), "epic": ("xl", "lg")}[kind]
    if rounds:
        sizes = (rounds[0]["size"],) if rounds[0].get("size") in SIZES else sizes[:1]
    commit = "--commit <sha> [--commit <sha>...]" if kind == "epic" else "--commit <sha>"
    return " ".join([commit, *(f"--{size} <file>" for size in sizes)])


def short(commit: str) -> str:
    return commit[:12]


def rev(primary: Path, ref: str) -> str:
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=primary)


def fenced(flag: str, lines: list[str], index: int) -> Failure:
    """The refusal of a line inside a fence; names the fence's opening line."""
    opening = next(
        at
        for at in range(index - 1, -1, -1)
        if body.FENCE.match(lines[at]) and at in body.unfenced(lines[:at] + [""])
    )
    return Failure(
        f"{flag} holds `{lines[index].strip()}` inside the fence {lines[opening].strip()} on line "
        f"{opening + 1}; pass the reviewer's output unfenced"
    )


def named_line(lines: list[str], index: int) -> str:
    return f"line {index + 1} `{lines[index].strip()}`"


def findings(size: str, path: str | Path) -> list[dict[str, Any]]:
    """The findings of the reviewer output at path, a numbered list, each a dict with its text.
    Refuses a finding numbered out of order, a line opening one in another form,
    counts that are missing or differ from the findings, and a finding inside a fence."""
    flag = f"--{size} {path}"
    lines = body.lines_of(file_text(path, "the reviewer's output"))[0]
    outside = body.unfenced(lines)
    ends = [index for index in outside if COUNTS.fullmatch(lines[index].strip())]
    if not ends:
        inside = [
            index
            for index in range(len(lines))
            if index not in set(outside) and COUNTS.fullmatch(lines[index].strip())
        ]
        if inside:
            raise fenced(flag, lines, inside[-1])
        raise Failure(
            f"{flag} holds no closing line `Defects: n, suggestions: m`; pass the reviewer's whole output"
        )
    end = ends[-1]
    openers = [(index, OPENER.fullmatch(lines[index].rstrip())) for index in outside if index < end]
    openers = [(index, match) for index, match in openers if match]
    opening = {index for index, _ in openers}
    count = 0  # findings opened so far
    for index in (index for index in outside if index < end):
        line = lines[index]
        if index in opening:
            count += 1
            continue
        if numbered := NUMBERED.match(line):
            stray = int(numbered[1]) == count + 1 if count else CLAIM.search(line)
        else:
            # An indented line may belong to a list in a finding's text; the counts decide on it.
            stray = not line[:1].isspace() and NEAR.match(line)
        if stray:
            raise Failure(
                f"{flag}: {named_line(lines, index)} opens no finding; write it {FORM}, unindented"
            )
    out = []
    for at, (start, match) in enumerate(openers):
        number = int(match.group(1))
        if number != len(out) + 1:
            raise Failure(
                f"{flag}: {named_line(lines, start)} is numbered {number} where {len(out) + 1} goes; "
                "number the findings 1, 2, … in order"
            )
        stop = openers[at + 1][0] if at + 1 < len(openers) else end
        rest = (match.group(3) or "").strip()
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
                "at": rest,
                "text": "\n".join(body.trimmed(text)),
            }
        )
    closing = COUNTS.fullmatch(lines[end].strip())
    assert closing
    counted = tuple(map(int, closing.groups()))
    held = tuple(sum(finding["kind"] == kind for finding in out) for kind in KINDS)
    if counted != held:
        inside = [
            (index, OPENER.fullmatch(lines[index].rstrip()))
            for index in range(end)
            if index not in set(outside)
        ]
        inside = [(index, match) for index, match in inside if match]
        if inside and counted == tuple(
            count + sum(match.group(2) == kind for _, match in inside)
            for count, kind in zip(held, KINDS)
        ):
            raise fenced(flag, lines, inside[0][0])
        others = [index for index in outside if index < end and index not in opening]
        other = next((index for index in others if NEAR.match(lines[index])), None)
        if other is None and not openers:
            other = next((index for index in others if NUMBERED.match(lines[index])), None)
        raise Failure(
            f"{flag} counts {counted[0]} defect and {counted[1]} suggestion, and holds {held[0]} and "
            f"{held[1]}; "
            + ("" if other is None else f"{named_line(lines, other)} opens no finding; ")
            + f"write each finding {FORM}, unindented"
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
            match = RULING.fullmatch(line.strip().replace("\u2019", "'"))
            if not match:
                raise Failure(f"{where} `{line.strip()}` is no ruling; write {RULING_FORM}")
            number, ruling = int(match.group(1)), match.group(2)
            if ruling not in RULINGS:
                raise Failure(
                    f"{where} rules finding {number} {ruling!r}; a ruling is fixed, refuted, "
                    "documented, answered or confirmed"
                )
            if ruling != "fixed" and not (match.group(3) or "").strip():
                why = "test or command" if ruling == "confirmed" else "reason"
                raise Failure(
                    f"{where} rules finding {number} {ruling} without its {why}; "
                    f"write `{number}. {ruling}: <{why}>`"
                )
            if number in out:
                raise Failure(f"{where} rules finding {number} a second time; give it one line")
            out[number] = ruling, (match.group(3) or "").strip()
    return out


def valid(data: object) -> bool:
    rounds = data.get("rounds") if isinstance(data, dict) else None
    return isinstance(rounds, list) and all(
        isinstance(held, dict)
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
        for held in rounds
    )


def comments_of(session: provider.Session, holder: provider.Details) -> list[dict[str, Any]]:
    return session.pages(session.host.comments_url(holder.repo, holder.number))


def held_records(review: Review) -> list[Record]:
    """The records of review by core authors, oldest first: more than one
    where two machines each posted the first round."""
    session, holder = review.session, review.holder
    found = []
    comments = review.comments
    if comments is None:
        comments = comments_of(session, holder)
    for comment in comments:
        match = RECORD.match(comment.get("body") or "")
        if not match or not session.trusted(holder.repo, provider.login(comment.get("user"))):
            continue
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        if valid(data) and data.get("review") == review.key:
            text = comment.get("body") or ""
            read_openings(text, data["rounds"])
            found.append(Record(comment.get("id"), text, data["rounds"]))
    return found


def held_record(review: Review) -> Record:
    """The one record of review, for a command that writes it or judges by it; refuses two."""
    found = held_records(review)
    if len(found) > 1:
        raise Failure(
            f"{review.holder.reference} holds {len(found)} records of the {review.label}, comments "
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
            *round_lines(record.rounds, name, record.text),
        ]
        for record in records or [Record()]
    ]


def item_lines(lines: list[str], rounds: list[dict[str, Any]]) -> list[list[int | None]]:
    """The line of each finding's list item in a record's lines, by round, each sought between its
    round's heading and the next; None for none."""
    headings = [i for i in body.unfenced(lines) if lines[i].startswith("Round ")]
    out = []
    for number, held in enumerate(rounds, 1):
        at = next((i for i in headings if lines[i].startswith(f"Round {number}, ")), None)
        end = next((i for i in headings if at is not None and i > at), len(lines))
        found: list[int | None] = []
        for item, finding in enumerate(held["findings"], 1):
            opener = f"{item}. **{finding['kind']}**"
            rest = range(end if at is None else at + 1, end)
            line = next((i for i in rest if lines[i].startswith(opener)), None)
            found.append(line)
            at = at if line is None else line
        out.append(found)
    return out


def read_openings(text: str, rounds: list[dict[str, Any]]) -> None:
    """Sets each finding's `at`, its opening line, from its list item in the record's comment:
    the record's JSON leaves it out."""
    lines = body.lines_of(text)[0]
    for held, items_at in zip(rounds, item_lines(lines, rounds)):
        for number, (finding, at) in enumerate(zip(held["findings"], items_at), 1):
            line = "" if at is None else lines[at]
            opener = f"{number}. **{finding['kind']}**"
            tail = source_of(finding) + ruling_text(finding)
            finding["at"] = line.removeprefix(opener).removesuffix(tail).strip()


def last_texts(text: str, rounds: list[dict[str, Any]]) -> tuple[list[str], list[int]]:
    """(texts, left) of the last round in the record's comment text: each finding's text, read from
    the fenced block in its list item, empty for none;
    and the number of each finding followed by lines the texts leave out."""
    lines = body.lines_of(text)[0]
    found = item_lines(lines, rounds)[-1]
    out, left = [], []
    for number, at in enumerate(found, 1):
        index = len(lines) if at is None else at + 1
        end = next((line for line in found[number:] if line is not None), len(lines))
        while index < end and not lines[index].strip():
            index += 1
        pad = " " * len(f"{number}. ")
        mark = lines[index][len(pad) :] if index < end else ""
        held, closed = [], True
        if mark.startswith("```") and lines[index] == pad + mark:
            closed = False
            for index in range(index + 1, end):
                closed = lines[index] == pad + mark
                if closed:
                    break
                held.append(lines[index].removeprefix(pad))
            index += 1
        out.append("\n".join(held))
        if not closed or any(line.strip() for line in lines[index:end]):
            left.append(number)
    return out, left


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
    encoded = json.dumps(data, separators=(",", ":"))
    encoded = encoded.replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<!-- epc-review {encoded} -->"


def rendered(
    review: Review,
    rounds: list[dict[str, Any]],
    texts: list[str],
    paths: Sequence[str | Path],
    rerun: str,
) -> str:
    """The comment of review's record holding rounds. texts: the last round's finding texts.
    Refuses one past the host's LIMIT; names the files at paths and the command to run again."""
    # Each finding's opening line sits in the comment's text alone.
    bare = [
        {
            **held,
            "findings": [
                {name: value for name, value in finding.items() if name != "at"}
                for finding in held["findings"]
            ],
        }
        for held in rounds
    ]
    head = [marker({"review": review.key, "rounds": bare}), f"### {review.title}"]
    # A record past LIMIT cuts its earlier rounds to each finding's place and ruling, the oldest
    # first and one round at a time until it fits, and keeps the last round whole.
    for cut in range(len(rounds) or 1):
        text = "\n".join(body.trimmed(head + round_blocks(rounds, texts, cut))) + "\n"
        if len(text) <= LIMIT:
            return text
    raise Failure(
        f"the record of the {review.label} would run to {len(text)} characters, past the host's {LIMIT}; "
        f"shorten {', '.join(map(str, paths))}, then run `{rerun}` again"
    )


def round_blocks(rounds: list[dict[str, Any]], texts: list[str], cut: int) -> list[str]:
    """The lines of a record's rounds, the first cut of them cut to places."""
    lines = []
    for number, held in enumerate(rounds, 1):
        lines += ["", f"Round {number}, {ranges(held)}:", ""]
        last = number == len(rounds)
        if not held["findings"]:
            lines.append("No findings.")
        for at, finding in enumerate(held["findings"], 1):
            if not last:
                if number <= cut:
                    place = CLAIM.split(finding.get("at", ""), maxsplit=1)[0].strip()
                    finding = {**finding, "at": place}
                lines.append(finding_line(at, finding, "**"))
                continue
            lines.append(finding_line(at, finding, "**", source_of(finding)))
            if texts[at - 1]:
                pad = " " * len(f"{at}. ")
                lines += [
                    "",
                    *(f"{pad}{line}" if line else "" for line in items.fence(texts[at - 1])),
                ]
                lines.append("")
    return lines


def write(review: Review, comment: int | None, text: str) -> None:
    session, holder = review.session, review.holder
    if comment is None:
        session.comment(holder.repo, holder.number, text)
    else:
        session.edit_comment(holder.repo, comment, text)


def repo_of(ws: layout.Workspace, own: str) -> str:
    held = [name for name in ws.repos if tracking.served(ws, name)[1].lower() == own.lower()]
    if not held:
        raise Failure(
            f"the workspace holds no repo whose origin is {own}; run `epc repo add <url>`"
        )
    return worktree.chosen_repos(ws, held[:1], ws.root)[0]


def finished_refusal(ws: layout.Workspace, review: Review) -> str:
    """The refusal of a round on the finished task of review: rulings on the last recorded round,
    else the feature review, else the merged PR's refusal."""
    read = held_record(review).rounds
    if read:
        return (
            f"{review.task} is finished; its task review takes only rulings: run `epc review record {review.task} "
            f"--round {len(read)} --file <rulings>`"
        )
    merged = merged_pull(review.session, review.holder)
    if merged:
        return merged_refusal(ws, review.session, merged, review.holder, ws.root)
    rounds = held_record(Review(review.session, review.holder, "feature", "")).rounds
    return (
        f"{review.task} is finished without a task review round; its feature review covers the task: "
        f"run `epc review record {review.fix} {flags('feature', rounds)}`"
    )


def merged_pull(session: provider.Session, issue: provider.Details) -> provider.Details | None:
    """The last merged PR of issue's feature; None while one is open, and without one."""
    pulls = tracking.feature_pulls(session, issue)
    if any(pull.state in ("open", "draft") for pull in pulls):
        return None
    return next((pull for pull in reversed(pulls) if pull.state == "merged"), None)


def held_line(review: Review) -> fields.TaskLine:
    """The task line of review, a task review."""
    assert review.task is not None and review.fix is not None
    try:
        return tasks.entry(review.holder.body, review.holder.reference, review.task, review.fix)[1]
    except ValueError as error:
        raise Failure(str(error)) from None


def task_review(
    ws: layout.Workspace,
    task: layout.Task,
    ranged: bool,
    again: str | None = None,
) -> Review:
    """The Review of task, read from its feature issue.
    ranged adds its open line and task branch.
    again: the command a failed read tells the user to run again."""
    session, issue, titled = tracking.feature_issue(
        ws, task.repo, task.number, command=None, rerun=again or f"epc review record {task}"
    )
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
    if held_line(review).rank == fields.DONE:
        raise Failure(finished_refusal(ws, review))
    try:
        tasks.open_entry(issue.body, issue.reference, task, fix, "review")
    except ValueError as error:
        raise Failure(str(error)) from None
    primary, named = layout.path(ws, task.repo), task_branch(titled, task)
    if not has_ref(primary, f"refs/heads/{named}"):
        raise Failure(f"{task.repo} holds no task branch {named}; run `epc task start {task}`")
    review.spans = [
        Span(
            issue.repo,
            primary,
            worktree.task_start(primary, titled, named),
            rev(primary, f"refs/heads/{named}"),
        )
    ]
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
        raise Failure(f"{primary} holds no branch {branch}; run `{fix}`")
    base = tracking.base_branch(tracking.Issues(session, [issue.repo]), issue, ws, repo)
    ref = worktree.listed_base(ws, repo, *worktree.base_of(primary, repo, base))[1]
    start = git("merge-base", head, ref, cwd=primary)
    review.spans = [Span(issue.repo, primary, start, rev(primary, head))]
    return review


def epic_merges(session: provider.Session, held: provider.Details) -> list[provider.Details]:
    """The merged PRs of the epic: those of its sub-issues' features."""
    return list(
        {
            pull.key: pull
            for sub in session.sub_issues(held.repo, held.number)
            for pull in epic.feature_pulls(session, sub)
            if pull.state == "merged"
        }.values()
    )


def position(primary: Path, commit: str) -> int:
    """The length of commit's first-parent chain: the earlier of two merges has the smaller."""
    return int(git("rev-list", "--count", "--first-parent", commit, cwd=primary))


def fetch_head(primary: Path, pull: provider.Details) -> None:
    """Fetches pull's head where the primary lacks it; a failure leaves it lacking."""
    if pull.sha and not has_commit(primary, pull.sha):
        with contextlib.suppress(WorkspaceRefusal):
            git(
                "fetch",
                "-q",
                "--no-write-fetch-head",
                "origin",
                f"pull/{pull.number}/head",
                cwd=primary,
            )


def first_landed(primary: Path, pull: provider.Details, last: str) -> str:
    """The first commit that the merge of pull put on the default branch, last being its last.
    A rebase keeps the author, the author date and the subject of each commit of pull."""
    if len(git("rev-list", "--no-walk", "--parents", last, cwd=primary).split()) > 2:
        return last
    if not has_commit(primary, pull.sha):
        raise worktree.Unread(
            f"origin gave no head {short(pull.sha)} of {pull.reference}, a merged PR"
        )

    def commits(*args: str) -> list[tuple[str, str]]:
        form = "--format=%H %an <%ae> %at %s"
        log = git("log", "--no-show-signature", form, *args, cwd=primary)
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
    primary = layout.path(ws, repo_of(ws, pull.repo))
    out, chain = [], [pull]
    for one in chain:
        fetch_head(primary, one)
        commits = {commit for commit in (one.merge_commit_sha, one.sha) if commit}
        landed = [commit for commit in commits if is_ancestor(primary, commit, ref)]
        for commit in landed:
            found = worktree.landing(primary, commit, ref)
            out.append(first_landed(primary, one, commit) if found == commit else found)
        if landed or one.base == name:
            continue
        for taker in session.head_pulls(pull.repo, one.base, "closed"):
            if taker.state == "merged" and taker.key not in [seen.key for seen in chain]:
                fetch_head(primary, taker)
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
                    f"{primary} holds no merge of {pull.reference}, its head {short(pull.sha)}, "
                    f"into origin/{name}: it merged into {pull.base}; bring {pull.base} into "
                    f"{name} through its PR, reopened where closed, or a new one: run `gh pr "
                    f"create --draft -R {pull.repo} -B {shlex.quote(name)} -H "
                    f"{shlex.quote(pull.base)} -t <title> -b <body>`; once {pull.base} is in "
                    f"origin/{name}, run `epc sync`"
                )
            raise Failure(
                f"{primary} holds no merge of {pull.reference}, its head {short(pull.sha or '')}, into "
                f"origin/{name}; run `epc sync`"
            )
        if merges:
            out.append(Span(repo, primary, rev(primary, f"{min(merges)[1]}^1"), rev(primary, ref)))
    if not out:
        raise Failure(
            f"{held.reference} has no PR merged into a default branch the workspace holds; once its "
            "features merge, run `epc sync`"
        )
    return out


def is_epic(
    session: provider.Session, ws: layout.Workspace, held: provider.Details, host: provider.GitHub
) -> bool:
    return held.key in epic.milestone_epics(
        session, [held.repo, *epic.workspace_repos(ws.root, host)]
    )


def merged_refusal(
    ws: layout.Workspace,
    session: provider.Session,
    pull: provider.Details,
    issue: provider.Details,
    cwd: str | Path,
) -> str:
    closed = f"{pull.reference} is merged, its feature review closed"
    found = tracking.epic_of(session, issue)
    if found:
        epic_issue = session.details(*found)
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
            f"core trust level; epc reads no review there: run `epc review {command} (<issue> | <epic>)`, "
            f"naming a feature issue or an epic you or a writer opened"
        )
    if held.kind == "pr":
        raise items.takes_issue(session, held, cwd, f"epc review {command}", rest)
    branch = tracking.title_branch(held.title)
    if branch is not None:
        merged = merged_pull(session, held) if ranged else None
        if merged and command == "record":
            raise Failure(merged_refusal(ws, session, merged, held, cwd))
        return feature_review(ws, session, held, branch, item, ranged and not merged)
    if is_epic(session, ws, held, host):
        spans = epic_spans(ws, session, held) if ranged else []
        return Review(session, held, "epic", item, spans)
    raise Failure(
        f'{held.reference} is neither a feature issue, titled "`<branch>`: <summary>", nor an epic '
        f"an open milestone's Epic line names; run `epc review {command} (<issue> | <epic>)`, "
        "naming a feature issue or an epic"
    )


def item_flags(ws: layout.Workspace, item: str, cwd: str | Path) -> str:
    """The flags of a round of the review item names;
    the feature review's where the host or the item leaves the kind unread."""
    if isinstance(item, layout.Task):
        return flags("task")
    try:
        review = item_review(ws, item, cwd, "record", False)
        rounds = held_record(review).rounds
    except (Failure, provider.HostError):
        return flags("feature")
    return flags(review.key, rounds)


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
            f"run `epc review record {item} {item_flags(ws, item, cwd)}`"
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
            return recorded(ws, review, outputs, files, found, ruled, round_number, out, again)
    except (provider.HostError, worktree.Unread) as error:
        raise Failure(f"{error}; run `{again}` again once the host answers") from None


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
            f"the {review.label} takes one --commit in each of {held}, past the start, not "
            f"{', '.join(commits)}; name a commit of that range"
        )
    return out


def recorded(
    ws: layout.Workspace,
    review: Review,
    outputs: Sequence[tuple[str, str | Path]],
    files: Sequence[str | Path],
    found: list[dict[str, Any]] | None,
    ruled: dict[int, tuple[str, str]] | None,
    round_number: int | None,
    out: TextIO,
    again: str,
) -> int:
    """Records in review's record the round of found, the findings of outputs;
    or the rulings ruled of files on round round_number.
    Refuses a round while a defect of the last one is unruled,
    since the gates read the last round alone.
    The caller holds review's item, so each round and ruling reads the one before."""
    record = held_record(review)
    comment, text = record.comment, record.text
    rounds: list[dict[str, Any]] = record.rounds
    texts, left = last_texts(text, rounds) if rounds else ([], [])
    # A record that does not read back whole is never written over.
    missing = [
        (number, item)
        for number, found_at in enumerate(item_lines(body.lines_of(text)[0], rounds), 1)
        for item, at in enumerate(found_at, 1)
        if at is None
    ]
    if missing or left:
        number, item = missing[0] if missing else (len(rounds), left[0])
        named = f"`{item}. **{rounds[number - 1]['findings'][item - 1]['kind']}**"
        what, form = (
            ("holds no line for", f"write it {named} <place>` under `Round {number}, `")
            if missing
            else ("does not read back the text of", f"put it in a fence indented under {named}`")
        )
        raise Failure(
            f"comment {comment} of {review.holder.reference} {what} finding {item} of round "
            f"{number}; {form}, then run `{again}` again"
        )
    where = review.holder.reference

    if ruled is not None:
        assert round_number is not None
        rule(ws, review, rounds, round_number, ruled)
        covered = ""
        if review.task and (held := ruled_change(ws, review, rounds, again)):
            rounds[-1]["change"], covered = held
        write(review, comment, rendered(review, rounds, texts, files, again))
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
    if rounds and unchanged(review, rounds, texts, found, out, bool(moved)):
        return 0
    if rounds and (left := [held for held in defects_left(rounds) if held[1] is None]):
        raise Failure(
            f"round {len(rounds)} of the {review.label} holds {left_words(left)}; rule on it first: "
            f"run `{ruling_command(review.item, len(rounds))}`"
        )
    held = {
        "ranges": moved or spans,
        **({"change": span_change(review.spans[0])} if review.task else {}),
        **(
            {}
            if rounds
            else {
                "size": next(size for size in SIZES if size in {size for size, _ in outputs}),
                "reviewers": len(outputs),
            }
        ),
        "findings": [
            {name: finding[name] for name in ("kind", "size", "own", "at")} for finding in found
        ],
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
    written = rendered(
        review,
        rounds,
        [finding["text"] for finding in found],
        [path for _, path in outputs],
        again,
    )
    if review.task:
        status = fields.review_status(len(rounds))
        edit = items.Edit(None, tasks.with_status, where, review.task, review.fix, status, "review")
        tasks.write(review.session, review.holder, edit, again)
        print(f"{where} task {review.task}: {status}", file=out)
    write(review, comment, written)
    print(
        f"{where} {review.label}, round {len(rounds)} ({ranges(held).replace('`', '')}): "
        + counts(found)
        + (f", {finding_names(review.name, len(rounds))}" if found else ""),
        file=out,
    )
    if found:
        ruling = ruling_command(review.item, len(rounds))
        style.next_step(
            "settle the findings, then rule on each defect and each suggestion you take: "
            f"run `{ruling}`"
        )
    return 0


def unchanged(
    review: Review,
    rounds: list[dict[str, Any]],
    texts: list[str],
    found: list[dict[str, Any]],
    out: TextIO,
    moved: bool,
) -> bool:
    """Prints a rerun of the last round as recorded and returns True;
    returns False where a new round records,
    also on the head of a task whose last round holds another change, or none.
    Refuses a commit older than the last one read in its repo. Where no range moved,
    refuses that commit once the item's head is past it, and other findings on the head,
    unless a new round confirms: a defect ruled fixed and each other defect ruled in PASSING."""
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
    if [
        (finding["kind"], finding["size"], finding["at"], finding["text"]) for finding in found
    ] == [
        (finding["kind"], finding.get("size"), finding.get("at"), text)
        for finding, text in zip(last, texts)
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
    defects = [finding for finding in last if finding["kind"] == "defect"]
    held = [finding.get("ruling") for finding in defects]
    if "fixed" in held and all(ruling in (*PASSING, "fixed") for ruling in held):
        return False
    heads = ", ".join(short(span.head) for span in review.spans)
    raise Failure(
        f"round {len(rounds)} of the {review.label} already reviews {heads}; commit the fixes first, or "
        f"run `epc review record {review.item} --round {len(rounds)} --file <rulings>`"
    )


def rule(
    ws: layout.Workspace,
    review: Review,
    rounds: list[dict[str, Any]],
    number: int,
    ruled: dict[int, tuple[str, str]],
) -> None:
    if not 1 <= number <= len(rounds):
        if not rounds and review.task and held_line(review).rank == fields.DONE:
            raise Failure(finished_refusal(ws, review))
        if not rounds:
            raise Failure(
                f"--round {number} names no round of the {review.label}, which records none; run "
                f"`epc review record {review.item} {flags('task' if review.task else review.key)}`"
            )
        held = f"rounds 1 to {len(rounds)}" if len(rounds) > 1 else "round 1"
        raise Failure(
            f"--round {number} names no round of the {review.label}, which records {held}; run "
            f"`epc review record {review.item} --round {len(rounds)} --file <rulings>`"
        )
    held = rounds[number - 1]["findings"]
    for finding, (ruling, reason) in ruled.items():
        if not 1 <= finding <= len(held):
            if not held:
                raise Failure(
                    f"round {number} of the {review.label} holds no findings; nothing to rule on"
                )
            listed = ", ".join(str(at) for at in range(1, len(held) + 1))
            noun = "findings" if len(held) > 1 else "finding"
            raise Failure(
                f"round {number} of the {review.label} holds {noun} {listed}, no finding {finding}; run "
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
    if not found:
        return []
    try:
        return decisions(session, epic.epic_issue(session, *found))
    except epic.Misdirected as error:
        return ["", str(error)]


def finding_names(name: str, number: int) -> str:
    """The words on how to name a finding of round number of the item name."""
    return f"its findings `{name} R{number}F<n>`"


def round_lines(rounds: list[dict[str, Any]], name: str, text: str | None = None) -> list[str]:
    """A line per round of the review of item name, each finding and its ruling indented under it.
    text, the record's comment, adds the last round's finding text."""
    texts = last_texts(text, rounds)[0] if rounds and text is not None else []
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
            if texts and number == len(rounds):
                pad = " " * len(f"  {at}. ")
                out += [f"{pad}{line}".rstrip() for line in texts[at - 1].splitlines()]
    return out


def kind(rounds: list[dict[str, Any]], unread: bool = False) -> str:
    """The section of RULES for the next review of an item with rounds.
    unread: whether its range holds a commit that is no fix and no review read."""
    fixed = rounds and any(ruling == "fixed" for _, ruling in defects_left(rounds))
    return "Fix" if fixed and not unread else "Code"


def kind_of(ws: layout.Workspace, review: Review, records: list[Record]) -> str:
    """The kind of review's next round:
    Fix only where each span holds the commit a round last read in its repo,
    and each commit past that one counts as a fix."""
    if len(records) != 1 or kind(records[0].rounds) == "Code":
        return "Code"
    heads = last_heads(records[0].rounds)
    reads = [
        (span, reached(span.primary, heads.get(span.repo.lower()), span.head))
        for span in review.spans
    ]
    fixes = reads and all(read and settled(ws, review, span, read) for span, read in reads)
    return kind(records[0].rounds, unread=not fixes)


def settled(ws: layout.Workspace, review: Review, span: Span, read: str) -> bool:
    """Whether each commit of span past read, the head of a round, counts as a fix.
    A feature's open PR, or its change in a repo with an upstream,
    tells its fixes from other commits;
    nothing tells more of a task's or an epic's commits, so each counts."""
    if review.key != "feature" or read == span.head:
        return True
    pulls = epic.feature_pulls(review.session, review.holder)
    # The range ends at the branch here, which may be ahead of the PR's head.
    pulls = [pull for pull in pulls if pull.state in ("open", "draft")]
    repo = repo_of(ws, review.holder.repo)
    if not pulls and tracking.upstream_of(ws, repo):
        pulls = [change(ws, repo, review.holder)]
    pulls = [replace(pull, sha=span.head) for pull in pulls]
    return bool(pulls) and not any(
        unreviewed(ws, review, pull, span.primary, read) for pull in pulls
    )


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
            held, review, records = tasks.feature_view(ws, task.repo, task, again)
            lines = opening(kind_of(ws, review, records)) + held
        else:
            lines = item_view(ws, named[0], cwd)
    except (provider.HostError, worktree.Unread) as error:
        raise Failure(f"{error}; run `{again}` again once the host answers") from None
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
    lines = [
        *opening(kind_of(ws, review, records)),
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
        if found and membership.key(found) not in held:
            epics.setdefault(membership.key(found), (review.session, issue))
    for session, issue in epics.values():
        lines += epic_decisions(session, issue)[1:] + [""]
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


def defects_left(rounds: list[dict[str, Any]]) -> list[tuple[int, str | None]]:
    """(finding number, ruling or None) of each defect of the last round ruled outside PASSING."""
    return [
        (number, finding.get("ruling"))
        for number, finding in enumerate(rounds[-1]["findings"], 1)
        if finding["kind"] == "defect" and finding.get("ruling") not in PASSING
    ]


def left_words(left: list[tuple[int, str | None]]) -> str:
    return ", ".join(
        f"finding {number} " + (f"ruled {ruling}" if ruling else "unruled")
        for number, ruling in left
    )


def confirming(left: list[tuple[int, str | None]]) -> str:
    """The words on the confirmed ruling, where left holds a defect ruled fixed."""
    if any(ruling == "fixed" for _, ruling in left):
        return "; a fix a test or command confirms is ruled `<n>. confirmed: <test or command>`"
    return ""


def ruling_command(item: str, number: int) -> str:
    return f"epc review record {item} --round {number} --file <rulings>"


def ruling_fix(item: str, number: int) -> str:
    return (
        "record its ruling, refuted by evidence, documented in the docs or answered by the user: "
        f"run `{ruling_command(item, number)}`"
    )


class Gap(NamedTuple):
    """Why a commit still needs a review or a ruling."""

    reason: str
    fix: str = ""  # the way on, with its command; empty where that is a feature review round


def task_gap(task: str, rounds: list[dict[str, Any]], made: str, again: str = "") -> Gap | None:
    """Why the change of task, whose patch id (change_id) is made, is not the one rounds reviewed.
    None where the last round leaves no defect outside PASSING
    and it, or the last ruling on it, was recorded on that change.
    again: the command that records another round; empty for a finished task, which takes none."""
    number = len(rounds)
    left = defects_left(rounds)
    if left:
        fix = ruling_fix(task, number) + confirming(left)
        if again and all(ruling for _, ruling in left):
            fix = f"review the fixes in a round: run `{again}`, or {fix}"
        words = left_words(left)
        return Gap(f"its task review's round {number} holding unpassed defects: {words}", fix)
    if rounds[-1].get("change") == made:
        return None
    fixes = [f"have the change reviewed in a round: run `{again}`"] if again else []
    ruled = [at for at, held in enumerate(rounds, 1) if held["findings"]]
    if ruled:
        fixes.append(
            f"read the change, then rule on a finding again: run `{ruling_command(task, ruled[-1])}`"
        )
    return Gap(f"changed since round {number} of its task review", ", or ".join(fixes))


def commit_change(primary: Path, commit: str) -> str:
    return change_id(primary, f"{commit}^", commit)


def span_change(span: Span) -> str:
    return change_id(span.primary, span.start, span.head)


def branch_span(primary: Path, feature: str, task: layout.Task) -> tuple[str, str]:
    """(the commit the branch of task started from, its head)."""
    branch = task_branch(feature, task)
    return worktree.task_start(primary, feature, branch), rev(primary, f"refs/heads/{branch}")


def ruled_change(
    ws: layout.Workspace, review: Review, rounds: list[dict[str, Any]], again: str
) -> tuple[str, str] | None:
    """(patch id, range) of the change a ruling on the task review speaks of:
    of the finished commit, else of the task's branch; None where this clone lacks that branch.
    The range opens at the commit the last round of rounds read,
    else, where the change's tip does not hold it, at the change's start.
    Empty where that round read the tip, or already holds the patch id of the finished commit."""
    assert review.task is not None and review.branch is not None
    primary = layout.path(ws, review.task.repo)
    line = held_line(review)
    if line.rank == fields.DONE:
        if not has_commit(primary, line.status):
            raise Failure(
                f"{primary} lacks {line.status}, the commit of {review.task}: run "
                f"`git -C {shlex.quote(str(primary))} fetch origin`, then `{again}` again"
            )
        start, tip = rev(primary, f"{line.status}^"), rev(primary, line.status)
    elif has_ref(primary, f"refs/heads/{task_branch(review.branch, review.task)}"):
        start, tip = branch_span(primary, review.branch, review.task)
    else:
        return None
    made = change_id(primary, start, tip)
    read = reached(primary, last_heads(rounds).get(review.holder.repo.lower()), tip)
    if read == tip or read is None and made == rounds[-1].get("change"):
        return made, ""
    return made, f"{short(read or start)}..{short(tip)}"


def check_finish(
    ws: layout.Workspace, task: layout.Task, feature: str, rerun: str
) -> tuple[Review, str] | None:
    """Refuses the finish of a task with a review record that task_gap holds against its branch.
    Returns (the review, the patch id its last round holds) of one that passes;
    None for a task without a record.
    A record left unread lets the finish go on, as None: epc pr ready asks again."""
    try:
        review = task_review(ws, task, ranged=False)
        rounds = held_record(review).rounds
    except tracking.Unread:
        return None  # tasks.finish has said so.
    except provider.HostError as error:
        print(f"epc: the review of {task} went unread: {error}; its finish goes on", flush=True)
        return None
    if not rounds:
        return None
    primary = layout.path(ws, task.repo)
    made = change_id(primary, *branch_span(primary, feature, task))
    gap = task_gap(task, rounds, made, f"epc review record {task} {flags('task')}")
    if gap:
        raise Failure(f"{task}, {gap.reason}: {gap.fix}; then run `{rerun}` again")
    return review, made


def keep_change(
    passed: tuple[Review, str], primary: Path, start: str, tip: str, built: str
) -> None:
    """Stores the patch id of built, the commit a finish made of the task's change start..tip,
    on the review that check_finish passed: the feature may have changed the lines around it.
    Leaves the record where start..tip is not the change that passed,
    or where another command stored one since.
    A failure prints one line: the commit stands, and epc pr ready asks for a ruling or a round."""
    review, stored = passed
    try:
        made = commit_change(primary, built)
        if made == stored or change_id(primary, start, tip) != stored:
            return
        with lock.alone("item", review.holder.reference):
            record = held_record(review)
            if not record.rounds or record.rounds[-1].get("change") != stored:
                return
            write(review, record.comment, with_change(record.text, made))
    except (provider.HostError, WorkspaceRefusal, lock.Refusal, OSError) as error:
        print(
            f"epc: the {review.label} holds the change on its former base: "
            f"{worktree.one_line(error)}; epc pr ready names the ruling or the round it asks for",
            flush=True,
        )


def with_change(text: str, change: str) -> str:
    """The comment text of a record, change stored on its last round, all else as it stands."""
    match = RECORD.match(text)
    assert match
    data = json.loads(match[1])
    data["rounds"][-1]["change"] = change
    return marker(data) + text[match.end() :]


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
) -> Gap | None:
    """Why the finished task, committed as commit in primary,
    whose feature review is gated, fails the gate of epc pr ready:
    the task's line names another commit, its task review is unrecorded,
    or task_gap holds against commit.
    None where it passes."""
    if task.number == gated.holder.number:
        review = task_gate(ws, gated, task)
    else:
        try:
            other = task_review(ws, task, ranged=False)
        except WorkspaceRefusal as error:
            # The text of Unread names a rerun of epc review record.
            reason = error.reason if isinstance(error, tracking.Unread) else error
            return Gap(f"{task}, its task review unread: {reason}")
        return Gap(f"{task}, a task of {other.branch}")
    try:
        if held_line(review).status != short(commit):
            return Gap(f"{task}, not the finish its line on the issue names")
        rounds = held_record(review).rounds
    except Failure as error:
        return Gap(f"{task}, unread: {error}")
    if not rounds:
        return Gap(f"{task}, its task review unrecorded")
    gap = task_gap(task, rounds, commit_change(primary, commit))
    return gap and gap._replace(reason=f"{task}, {gap.reason}")


def unreviewed(
    ws: layout.Workspace, gated: Review, pull: provider.Details, primary: Path, start: str
) -> list[Gap]:
    """The Gap of each first-parent commit of start..the head of pull,
    except the commit of a finished task of its feature that finished_task passes
    and a merge of its base that clean_merge passes.
    git reads the commits of a merged PR as start's where start holds its graft."""
    repo = repo_of(ws, pull.repo)
    try:
        base = [worktree.base_of(primary, pull.repo, pull.base)[1]]
    except WorkspaceRefusal:
        base = []
    known = worktree.grafts(ws, repo, pull.sha, start, *base)
    with worktree.replacing(primary, known) as env:
        outside = git("rev-list", pull.sha, "--not", *base, cwd=primary, env=env).split()
        past = ("--reverse", "--first-parent", f"{start}..{pull.sha}")
        log = tracking.task_log(primary, repo, *past, env=env)
    out = []
    for commit, parents, named, _ in log:
        if len(parents) == 2:
            if parents[1] in outside:
                out.append(Gap(f"{short(commit)} (a merge of a branch other than {pull.base})"))
            elif not replayed(ws, pull, primary, commit, parents):
                out.append(Gap(f"{short(commit)} (a merge of {pull.base} unlike git merge-tree's)"))
        elif len(named) == 1:
            gap = finished_task(ws, gated, named[0], primary, commit)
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
) -> bool:
    """Whether the merge commit holds what epc feature merge makes of its parents, cleanly."""
    known = worktree.grafts(ws, repo_of(ws, pull.repo), *parents)
    with worktree.replacing(primary, known) as env:
        return clean_merge(primary, commit, parents, env)


def task_gate(ws: layout.Workspace, gated: Review, task: layout.Task) -> Review:
    """The Review of task, on the issue and the comments that gated, its feature's, holds."""
    fix = tracking.fix_item(ws, gated.holder)
    return replace(gated, key=task.name, task=task, fix=fix)


def feature_due(
    ws: layout.Workspace, gated: Review, pull: provider.Details, primary: Path
) -> str | None:
    """Why pull's feature, whose review gated holds no round, needs one;
    None for a feature of one task, whose review counts for it.
    Only a draft needs a second reviewer for its title, which the user may edit once it is ready."""
    issue = gated.holder
    lines = tracking.task_lines(body.lines_of(issue.body)[0], repo_of(ws, pull.repo))
    left = [task for task, (_, line) in lines.items() if line.rank != fields.CANCELLED]
    if len(left) != 1:
        return "no feature review round"
    rounds = held_record(task_gate(ws, gated, left[0])).rounds
    if not rounds:
        return None  # finished_task names the review the task lacks.
    found = breaking_commits(issue, ws, pull, primary)
    titled = commit_message.LOOSE_HEADER.fullmatch(pull.title.removeprefix(provider.DRAFT_PREFIX))
    if pull.state == "draft" and titled and titled["breaking"]:
        found.append(f"title `{pull.title}`")
    if found and rounds[0].get("reviewers", 1) < 2:
        return f"no feature review round, and one reviewer read the breaking {', '.join(found)}"
    return None


def head_uses_kit(primary: Path, pull: provider.Details) -> bool:
    """Whether pull's head commit holds epicycle.json.
    False for a head primary lacks, which ready_gates names."""
    held = f"{pull.sha}:{layout.CONFIG}"
    return bool(pull.sha) and read_git("cat-file", "-e", held, cwd=primary) is not None


def block_gate(primary: Path, pull: provider.Details) -> list[str]:
    """Each marked block of pull's head commit, read in primary, that differs from the kit,
    with its fix.
    The kit is the running one; in the kit's own repo, the head's blocks/.
    check.verification compares them.
    A head that needs a newer epc is one line, its blocks uncompared;
    a head without epicycle.json has none."""
    if not head_uses_kit(primary, pull):
        return []
    try:
        refused, own = check.commit_kit(primary, pull.sha)
        if refused:
            return [f"{layout.CONFIG} of the head {short(pull.sha)}: {refused}"]
        kit = (lambda: check.commit_blocks(primary, pull.sha)) if own else check.KIT
        fix = partial(check.block_fix, primary, of=pull.head, own=own)
        problems = check.verification(primary, kit, pull.sha, fix)
    except config.ConfigError as error:
        return [f"the marked blocks of the head {short(pull.sha)} went unread: {error}"]
    return [f"the head {short(pull.sha)} holds {problem}" for problem in problems]


def breaking_commits(
    issue: provider.Details, ws: layout.Workspace, pull: provider.Details, primary: Path
) -> list[str]:
    """Each breaking commit of pull's head whose Task: trailer names a task of its feature issue,
    as its short hash and header.
    The head's commits past its base are those tracking.task_commits reads."""
    if not pull.sha or not has_commit(primary, pull.sha):
        return []
    repo = repo_of(ws, pull.repo)
    base = worktree.base_of(primary, pull.repo, pull.base)[1]
    named = []
    for task, commit, _ in tracking.task_commits(ws, repo, base, pull.head, pull.sha):
        if task.number == issue.number:
            named.append(commit)
    found = []
    for commit in dict.fromkeys(named):
        message = git("log", "-1", "--no-show-signature", "--format=%B", commit, cwd=primary)
        lines = commit_message.message_lines(message)
        header = lines[0] if lines else ""
        if commit_message.breaking(lines)[0]:
            found.append(f"{short(commit)} `{header}`")
    return found


def marked(title: str) -> str:
    """The words of `epc pr edit --title` that put `!` ahead of title's colon;
    <old> <new> for a title outside the commit header's form."""
    title = title.removeprefix(provider.DRAFT_PREFIX)
    found = commit_message.LOOSE_HEADER.fullmatch(title)
    if not found:
        return "<old> <new>"
    at = found.start("summary") - len(": ")
    return shlex.join([title, f"{title[:at]}!{title[at:]}"])


def closing_words(text: str) -> list[str]:
    """Each closing word with the issue after it in text,
    code included: GitHub's docs do not say that it is left out."""
    return [" ".join(found[0].split()) for found in CLOSING.finditer(text)]


def message_gates(
    ws: layout.Workspace,
    pull: provider.Details,
    issue: provider.Details | None,
    primary: Path,
    item: str,
) -> list[str]:
    """Why pull's title, with ` (#<n>)`, is no commit header,
    its title or description closes an issue by words outside a Closes line,
    or a breaking pull lacks its `!` or its `BREAKING CHANGE:` text; each names the edit.
    A commit, the title or the description makes pull breaking.
    None for a head without epicycle.json, whose repo's titles are its own."""
    if not head_uses_kit(primary, pull):
        return []
    header = pull.message[0]
    breaking, texts = commit_message.breaking(pull.message)
    errors = [e for e in commit_message.check(header) if e != commit_message.NEEDS_FOOTER]
    edit = f"run `epc pr edit {item} --title"
    title = f"{edit} <old> <new>`"
    description = f"run `epc pr edit {item} --old <file> --new <file>`"
    out = []
    if errors:
        out.append(f"the squash commit's title `{header}`: {', '.join(errors)}: {title}")
    held_lines = body.lines_of(pull.body)[0]
    closes = {index for index in body.unfenced(held_lines) if fields.closes_in(held_lines[index])}
    rest = "\n".join("" if index in closes else line for index, line in enumerate(held_lines))
    for place, text, fix in (
        ("title", pull.title.removeprefix(provider.DRAFT_PREFIX), title),
        ("description", rest, description),
    ):
        if words := closing_words(text):
            named = ", ".join(f'"{word}"' for word in words)
            out.append(
                f"the {place} holds {named}, which closes an issue at the merge; reword it: {fix}"
            )
    # A header that fails the strict form holds its `!` all the same.
    held = commit_message.LOOSE_HEADER.fullmatch(header)
    titled = bool(held and held["breaking"])
    found = breaking_commits(issue, ws, pull, primary) if issue else []
    if (breaking or titled or found) and not texts:
        out.append(f"the description: {commit_message.NEEDS_FOOTER}: {description}")
    if breaking:
        found.append("the description's `BREAKING CHANGE:` line")
    if found and not titled:
        out.append(
            f"the title lacks `!`, {', '.join(found)} being breaking: {edit} {marked(pull.title)}`"
        )
    return out


def ready_gates(
    session: provider.Session,
    pull: provider.Details,
    issue: provider.Details | None,
    cwd: str | Path,
) -> list[str]:
    """The unmet gates on pull, as items.gates takes it, each naming its fix.
    issue: its feature issue; without one no review is read.
    The gates read epc's records and pull's head commit:
    marked blocks as the kit holds them (block_gate);
    a draft's title and description (message_gates),
    which the user may edit once it is ready;
    check.pr passed on the head's files;
    the feature review's last round holds no defect ruled outside PASSING;
    each first-parent commit past that round passes unreviewed,
    or past the base where feature_due asks for no feature review."""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        raise Failure(
            f"epc pr ready reads the records of the workspace holding {pull.repo}; run `epc pr ready` there"
        )
    ws = config.load_workspace(root)
    repo = repo_of(ws, pull.repo)
    primary = layout.path(ws, repo)
    item = items.fix_item(pull, cwd)
    held = block_gate(primary, pull)
    if pull.kind == "pr" and pull.state == "draft":
        held += message_gates(ws, pull, issue, primary, item)
    checked = branch_config(primary, pull.head, CHECKED_KEY)
    local = has_ref(primary, f"refs/heads/{pull.head}") and rev(primary, f"refs/heads/{pull.head}")
    fetched = pull.sha and local and has_commit(primary, pull.sha)
    pushable = (
        checked
        and checked == local
        and checked != pull.sha
        and fetched
        and is_ancestor(primary, pull.sha, local)
    )
    behind = (
        checked != pull.sha
        and fetched
        and local != pull.sha
        and is_ancestor(primary, local, pull.sha)
    )
    feature = layout.path(ws, repo, pull.head)
    at = feature if (feature / ".git").exists() else None
    named = shlex.quote(pull.head)
    if pushable:
        held.append(
            f"check.pr passed on {short(checked)}, the head of {pull.head} here, not origin's "
            f"{short(pull.sha or '')}: run `git -C {shlex.quote(str(at or primary))} push origin {named}`"
        )
    elif behind:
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
    elif not same_files(primary, checked, pull.sha):
        passed = (
            f"on {short(checked)}, not the head {short(pull.sha or '')}"
            if checked
            else f"on no head of {pull.head}"
        )
        held.append(f"check.pr passed {passed}: run `epc feature check {shlex.quote(pull.head)}`")
    if lacked := worktree.lacked_grafts(ws, repo, pull):
        held.append(
            f"the head {short(pull.sha)} lacks {', '.join(map(short, lacked))}, which merged "
            f"a PR whose commits it holds: run {items.merge_command(pull, cwd)}"
        )
    if issue is None:
        return held
    # The one read of the comments: a gate writes nothing.
    comments = comments_of(session, issue)
    gated = Review(session, issue, "feature", issue.reference, comments=comments)
    try:
        rounds = held_record(gated).rounds
        due = None if rounds else feature_due(ws, gated, pull, primary)
    except Failure as error:
        return [*held, str(error)]
    item = items.fix_item(issue, cwd)
    record = f"epc review record {item} {flags('feature', rounds)}"
    if due:
        return [*held, f"{due}: run `{record}`"]
    last = f"round {len(rounds)} of the feature review" if rounds else f"{pull.base}"
    left = defects_left(rounds) if rounds else []
    if left:
        unruled = any(ruling is None for _, ruling in left)
        held.append(
            f"{last} holds unpassed defects ({left_words(left)}): "
            + (
                "rule on each, fixed ahead of a fix review, confirmed by a test or command, "
                "refuted by evidence, documented in the docs or answered by the user: "
                f"run `{ruling_command(item, len(rounds))}`"
                if unruled
                else f"review the fixes in a round: run `{record}`, or "
                + ruling_fix(item, len(rounds))
                + confirming(left)
            )
        )
    # The PR merges into origin's branch: a local base can hold commits no review read.
    start = worktree.host_base(primary, pull.base)
    reviewed = last_heads(rounds).get(pull.repo.lower()) if rounds else start
    if not pull.sha or not has_commit(primary, pull.sha):
        held.append(
            f"{primary} holds no head of {pull.head}, {short(pull.sha or '')}: run "
            f"`git -C {shlex.quote(str(primary))} fetch origin`"
        )
    elif not rounds and not has_ref(primary, start):
        held.append(
            f"{primary} holds no {start.removeprefix('refs/remotes/')}: run "
            f"`git -C {shlex.quote(str(primary))} fetch origin`"
        )
    elif reviewed is None or rounds and not is_ancestor(primary, reviewed, pull.sha):
        held.append(f"the head {short(pull.sha)} holds none of {last}'s range: run `{record}`")
    else:
        found = unreviewed(ws, gated, pull, primary, reviewed)
        held += [f"commits past {last}: {gap.reason}: {gap.fix}" for gap in found if gap.fix]
        rest = [gap.reason for gap in found if not gap.fix]
        if rest:
            held.append(f"commits past {last}: {', '.join(rest)}: run `{record}`")
    return held
