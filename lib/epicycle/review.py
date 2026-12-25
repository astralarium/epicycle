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
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import TextIO

from . import body
from . import check
from . import commit_message
from . import config
from . import epic
from . import fields
from . import harness
from . import items
from . import layout
from . import lock
from . import membership
from . import provider
from . import tasks
from . import tracking
from . import worktree
from .git import Failure as WorkspaceRefusal
from .git import branch_config
from .git import default_base
from .git import git
from .git import has_commit
from .git import has_ref
from .git import is_ancestor
from .git import merge_tree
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
    sources: list[provider.Details] = field(
        default_factory=list
    )  # items whose Decisions the review reads

    @property
    def title(self) -> str:
        return f"Task review of {self.key}" if self.task else TITLES[self.key]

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
    documented or confirmed without a reason, and a finding ruled twice."""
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
            if ruling == "confirmed" and not (match.group(3) or "").strip():
                raise Failure(
                    f"{where} confirms finding {number} without the test or command that "
                    f"confirms the fix; write `{number}. confirmed: <test or command>`"
                )
            if ruling == "documented" and not (match.group(3) or "").strip():
                raise Failure(
                    f"{where} documents finding {number} without naming where the docs "
                    f"state the ruling; write `{number}. documented: <reason>`"
                )
            if number in out:
                raise Failure(f"{where} rules finding {number} a second time; give it one line")
            out[number] = ruling, (match.group(3) or "").strip()
    return out


def check_run(path: str | Path) -> tuple[str, str]:
    """(command, output) of the check file at path: the command on the first line,
    its output below."""
    command, _, output = file_text(
        path, "the command on its first line and its output below"
    ).partition("\n")
    if not command.strip():
        raise Failure(
            f"--check {path} holds no command on its first line; write the command, then its output"
        )
    return command.strip(), output.strip("\n")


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


def held_records(review: Review) -> list[Record]:
    """The records of review by core authors, oldest first: more than one
    where two machines each posted the first round."""
    session, holder = review.session, review.holder
    found = []
    for comment in session.pages(session.host.comments_url(holder.repo, holder.number)):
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


def record_lines(label: str, records: list[Record]) -> list[list[str]]:
    """The lines of each of records: its count of rounds, then the rounds.
    Two or more also name their comments."""
    return [
        [
            f"{label}: {items.plural(len(record.rounds), 'round')} recorded"
            + (f" in comment {record.comment}" if len(records) > 1 else ""),
            *round_lines(record.rounds, record.text),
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


def check_output(text: str, rounds: list[dict[str, Any]]) -> str:
    """The output of the last round, a check, read from the comment's fence."""
    lines = body.lines_of(text)[0]
    heading = f"Round {len(rounds)}, "
    at = next(
        (index for index in reversed(body.unfenced(lines)) if lines[index].startswith(heading)),
        len(lines),
    )
    index = at + 1
    fence = None
    while index < len(lines) and not (fence := body.FENCE.fullmatch(lines[index].rstrip())):
        index += 1
    if fence is None:
        return ""
    held = []
    for line in lines[index + 1 :]:
        if line.strip() == fence.group(1):
            break
        held.append(line)
    return "\n".join(held)


def rendered(
    review: Review,
    rounds: list[dict[str, Any]],
    texts: list[str],
    paths: Sequence[str | Path],
    rerun: str,
) -> str:
    """The comment of review's record holding rounds. texts: the last round's finding texts.
    Refuses one past the host's LIMIT; names the files at paths and the command to run again."""
    # Each check's output and each finding's opening line sit in the comment's text alone.
    bare = [
        {
            **{name: value for name, value in held.items() if name != "output"},
            "findings": [
                {name: value for name, value in finding.items() if name != "at"}
                for finding in held["findings"]
            ],
        }
        for held in rounds
    ]
    encoded = json.dumps({"review": review.key, "rounds": bare}, separators=(",", ":"))
    encoded = encoded.replace("<", "\\u003c").replace(">", "\\u003e")
    head = [f"<!-- epc-review {encoded} -->", f"### {review.title}"]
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
        if held.get("check"):
            lines.append(f"Check `{held['check']}`:")
            lines += (
                ["", *items.fence(held.get("output", ""))] if last and held.get("output") else []
            )
        elif not held["findings"]:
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


def patch_refusal(task: str, branch: str | None) -> str:
    finish = tracking.finish_command(task, branch, tracking.MESSAGE)
    return (
        f"{task} is a patch's task, whose review needs no record; once `{finish}` opens its PR, run "
        "`epc review record <pr>` for that PR"
    )


def finished_refusal(ws: layout.Workspace, review: Review) -> str:
    """The refusal of a round on the finished task of review: rulings on the last recorded round,
    else the feature review on the feature's PR, else the merged PR's refusal."""
    read = held_record(review).rounds
    if read:
        return (
            f"{review.task} is finished; its task review takes only rulings: run `epc review record {review.task} "
            f"--round {len(read)} --file <rulings>`"
        )
    pulls = epic.feature_pulls(review.session, review.holder)
    held = [pull for pull in pulls if pull.state in ("open", "draft")]
    merged = [pull for pull in pulls if pull.state == "merged"]
    if not held and merged:
        return merged_refusal(ws, review.session, merged[-1], review.holder, ws.root)
    named = tracking.fix_item(ws, held[0]) if held else "<pr>"
    rounds = feature_rounds(review.session, held[0]) if held else []
    return (
        f"{review.task} is finished without a task review round; its feature review covers the task: "
        f"run `epc review record {named} {flags('feature', rounds)}`"
    )


def finished(review: Review) -> bool:
    """review: a task review."""
    assert review.task is not None and review.fix is not None
    try:
        return (
            tasks.entry(
                review.holder.body,
                review.holder.reference,
                review.task,
                review.fix,
            )[1].rank
            == fields.DONE
        )
    except ValueError as error:
        raise Failure(str(error)) from None


def task_review(
    ws: layout.Workspace,
    task: layout.Task,
    branch: str | None,
    ranged: bool,
    again: str | None = None,
) -> Review:
    """The Review of task, read from its feature issue.
    ranged adds its open line and task branch.
    again: the command a failed read tells the user to run again."""
    if task.patch:
        raise Failure(patch_refusal(task, branch))
    session, issue, titled = tracking.feature_issue(
        ws, task.repo, task.number, command=None, rerun=again or f"epc review record {task}"
    )
    tasks.titled_refusal(issue, task, titled, branch)
    fix = tracking.fix_item(ws, issue)
    review = Review(
        session,
        issue,
        task.name,
        task,
        task=task,
        branch=titled,
        fix=fix,
        sources=[issue],
    )
    if not ranged:
        return review
    if finished(review):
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
    pull: provider.Details,
    issue: provider.Details | None,
    item: str,
    command: str,
    ranged: bool,
) -> Review:
    """The Review of the feature of pull. issue: its feature issue, None for a patch."""
    if pull.fork:
        raise Failure(
            f"{pull.reference} is a fork's PR; a feature review sits on a PR of a branch of {pull.repo}: "
            f"run `epc review {command} <issue>`, naming its feature issue"
        )
    review = Review(session, pull, "feature", item, sources=[issue or pull])
    if not ranged:
        return review
    primary = layout.path(ws, repo_of(ws, pull.repo))
    head = next(
        (
            ref
            for ref in (f"refs/heads/{pull.head}", f"refs/remotes/origin/{pull.head}", pull.sha)
            if ref and has_ref(primary, ref)
        ),
        None,
    )
    if head is None:
        raise Failure(
            f"{primary} holds no branch {pull.head}; run `git -C {shlex.quote(str(primary))} fetch origin`"
        )
    start = git("merge-base", head, worktree.base_of(primary, pull.repo, pull.base)[1], cwd=primary)
    review.spans = [Span(pull.repo, primary, start, rev(primary, head))]
    return review


def epic_merges(session: provider.Session, held: provider.Details) -> list[provider.Details]:
    pulls = [
        pull
        for sub in session.sub_issues(held.repo, held.number)
        for pull in epic.feature_pulls(session, sub)
        if pull.state == "merged"
    ]
    for _, head, nested in epic.entries(body.marked(held.body, epic.MARKER) or ""):
        for line in [head, *(line.strip().lstrip("-").strip() for line in nested)]:
            match = epic.HEAD_ITEM.match(line)
            ref = match and membership.reference(match.group(1), held.repo)
            if not ref:
                continue
            try:
                pull = session.details(*ref)
            except provider.HostError as error:
                if error.status not in epic.GONE:
                    raise
                continue
            if (
                pull.kind == "pr"
                and pull.state == "merged"
                and epic.names_epic(session, pull, held)
            ):
                pulls.append(pull)
    return pulls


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


def landings(
    ws: layout.Workspace, session: provider.Session, pull: provider.Details, name: str, ref: str
) -> list[str]:
    """The commits on the first-parent line of ref, the default branch name, that brought pull:
    its merge, else those of the PRs whose head holds it, any number of merges away."""
    primary = layout.path(ws, repo_of(ws, pull.repo))
    out, chain = [], [pull]
    for one in chain:
        commits = {commit for commit in (one.merge_commit_sha, one.sha) if commit}
        landed = [commit for commit in commits if is_ancestor(primary, commit, ref)]
        for commit in landed:
            line, later = (
                git("rev-list", option, f"{commit}..{ref}", cwd=primary).split()
                for option in ("--first-parent", "--ancestry-path")
            )
            found = [entry for entry in line if entry in later]
            on_line = not found or rev(primary, f"{found[-1]}^1") == commit
            out.append(commit if on_line else found[-1])
        if landed or one.base == name:
            continue
        fetch_head(primary, one)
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
    holder: provider.Details,
    cwd: str | Path,
) -> str:
    closed = f"{pull.reference} is merged, its feature review closed"
    found = tracking.epic_of(session, holder)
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
        f"{closed}; further work on it is a patch: run `epc worktree add <type>/<slug>`, then "
        f"`epc task start {tracking.patch_task(repo)} <type>/<slug>`"
    )


def item_review(
    ws: layout.Workspace, text: str, cwd: str | Path, command: str, ranged: bool = True
) -> Review:
    """The Review of the item text names: a feature's issue or PR, a patch's PR or an epic.
    A round (ranged, from epc review record) takes an open PR;
    a ruling or a view takes a PR in any state, else a feature issue's merged PR."""
    host, own, number = items.resolve(text, None, cwd)
    session = provider.session_of(host)
    held = session.details(own, number)
    item = items.fix_item(held, cwd)
    if not session.trusted(own, held.author):
        shown = "pr (fork)" if held.fork else held.kind
        raise Failure(
            f"{held.reference} {shown} {held.state} {held.author}: opened by an author outside the "
            f"core trust level; epc reads no review there: run `epc review {command} (<pr> | <epic>)`, "
            f"naming a feature issue, PR or epic you or a writer opened"
        )
    rounds = command == "record" and ranged
    if held.kind == "pr":
        if rounds and held.state not in ("open", "draft", "merged"):
            raise Failure(
                f"{held.reference} is {held.state}; a round records on an open PR: run "
                f"`gh pr reopen {number} -R {own}`"
            )
        holder = items.decision_holder(session, held)
        if rounds and held.state == "merged":
            raise Failure(merged_refusal(ws, session, held, holder, cwd))
        return feature_review(
            ws, session, held, holder if holder is not held else None, item, command, ranged
        )
    if tracking.title_branch(held.title) is not None:
        pulls = epic.feature_pulls(session, held)
        merged = [pull for pull in pulls if pull.state == "merged"]
        pulls = [pull for pull in pulls if pull.state in ("open", "draft")] or (
            [] if rounds else merged[-1:]
        )
        if not pulls and merged:
            raise Failure(merged_refusal(ws, session, merged[-1], held, cwd))
        if not pulls:
            raise Failure(
                f"{held.reference} has no open PR, which holds its feature review; its draft PR opens at "
                f"its first finish: run `{tracking.finish_command('<task>', message=tracking.MESSAGE)}`"
            )
        return feature_review(
            ws, session, pulls[0], held, items.fix_item(pulls[0], cwd), command, ranged
        )
    if is_epic(session, ws, held, host):
        spans = epic_spans(ws, session, held) if ranged else []
        return Review(session, held, "epic", item, spans, sources=[held])
    raise Failure(
        f'{held.reference} is neither a feature issue, titled "`<branch>`: <summary>", nor an epic '
        f"an open milestone's Epic line names; run `epc review {command} (<pr> | <epic>)`, naming a feature issue, "
        "its PR or an epic"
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
    branch: str | None,
    cwd: str | Path,
    ranged: bool,
    again: str | None = None,
) -> Review:
    if isinstance(item, layout.Task):
        return task_review(ws, item, branch, ranged, again)
    if branch is not None:
        raise Failure(
            f"<branch> names only a patch's task; run "
            f"`epc review record {item} {item_flags(ws, item, cwd)}`"
        )
    return item_review(ws, item, cwd, "record", ranged)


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
    branch: str | None = None,
    round_number: int | None = None,
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
    check_file: str | Path | None = None,
    commits: Sequence[str] = (),
) -> int:
    """Records a review round of item from the reviewer outputs, each (size, path),
    on commits, the commit its reviewers read in each repo;
    with round_number, the rulings of files on that round;
    with check_file, a tool's check round, holding no finding."""
    cwd = Path(cwd or Path.cwd())
    ws = worktree.load(cwd)
    if layout.TYPED_TASK.fullmatch(item):
        item = worktree.task_named(ws, item, cwd)
    if check_file is not None:
        if outputs or files or round_number is not None:
            raise Failure(
                "--check takes no reviewer output, --file or --round: "
                "run `epc review record <task> --commit <sha> --check <file>`"
            )
        if not isinstance(item, layout.Task):
            raise Failure(
                "--check records on a task: run "
                f"`epc review record <task> --commit <sha> --check <file>`; {item} is no task"
            )
    if round_number is not None and (outputs or commits or not files):
        raise Failure(
            f"--round takes only the rulings: run `epc review record {item} --round {round_number} "
            "--file <rulings>`"
        )
    if round_number is None and (not commits or (check_file is None and (files or not outputs))):
        raise Failure(
            "a round takes the commit reviewed and its result: "
            f"run `epc review record {item} "
            + ("--commit <sha> --check <file>" if check_file else item_flags(ws, item, cwd))
            + "`"
            + ("; --file takes rulings with --round <n>" if files else "")
        )
    again = shlex.join(
        [
            "epc",
            "review",
            "record",
            item,
            *([branch] if branch else []),
            *(["--round", str(round_number)] if round_number is not None else []),
            *[arg for commit in commits for arg in ("--commit", commit)],
            *[arg for size, path in outputs for arg in (f"--{size}", str(path))],
            *(["--check", str(check_file)] if check_file is not None else []),
            *[arg for path in files for arg in ("--file", str(path))],
        ]
    )
    ran = check_run(check_file) if check_file is not None else None
    ruled = rulings(files) if round_number is not None else None
    found = (
        None
        if ruled is not None
        else [finding for size, path in outputs for finding in findings(size, path)]
    )
    try:
        review = located(ws, item, branch, cwd, ranged=ruled is None, again=again)
        if ruled is None:
            review.spans = ending(review, commits)
        with lock.alone("item", review.holder.reference):
            holder = review.holder
            if review.task:  # another command may have changed the issue during the wait
                holder = review.session.details(holder.repo, holder.number)
            refusal = tracking.owned_body(review.session, holder)
            if refusal:
                raise Failure(refusal)
            return recorded(
                ws, review, outputs, files, found, ruled, round_number, out, again, ran, check_file
            )
    except provider.HostError as error:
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
    ran: tuple[str, str] | None = None,
    check_file: str | Path | None = None,
) -> int:
    """Records in review's record the round of found, the findings of outputs;
    or the rulings ruled of files on round round_number;
    or the check round ran, (command, output).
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
    if ran and any(not held.get("check") for held in rounds):
        raise Failure(
            f"the {review.label} holds a reviewer's round, which a round of the check would hide; "
            f"run `epc review record {review.item} {flags('task', rounds)}`"
        )
    if rounds and rounds[-1].get("check"):
        rounds = [*rounds[:-1], {**rounds[-1], "output": check_output(text, rounds)}]
    where = review.holder.reference

    if ruled is not None:
        assert round_number is not None
        rule(ws, review, rounds, round_number, ruled)
        write(review, comment, rendered(review, rounds, texts, files, again))
        listed = ", ".join(
            f"finding {number} {ruling}" for number, (ruling, _) in sorted(ruled.items())
        )
        print(f"{where} {review.label}, round {round_number}: {listed}", file=out)
        return 0
    assert found is not None
    heads = last_heads(rounds)
    spans = [
        {"repo": span.repo, "from": since(span, heads), "to": span.head} for span in review.spans
    ]
    moved = [span for span in spans if span["from"] != span["to"]]
    if rounds and unchanged(review, rounds, texts, found, out, ran, bool(moved)):
        return 0
    held = {
        "ranges": moved or spans,
        **(
            {}
            if rounds or ran
            else {"size": next(size for size in SIZES if size in {size for size, _ in outputs})}
        ),
        **({"check": ran[0], "output": ran[1]} if ran else {}),
        "findings": [
            {name: finding[name] for name in ("kind", "size", "own", "at")} for finding in found
        ],
    }
    rounds = [
        {
            **{name: value for name, value in past.items() if name != "output"},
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
        [*(path for _, path in outputs), *([check_file] if check_file is not None else [])],
        again,
    )
    if review.task:
        status = fields.review_status(len(rounds))
        edit = items.Edit(None, tasks.with_status, where, review.task, review.fix, status, "review")
        tasks.write(review.session, review.holder, edit, again)
        print(f"{where} task {review.task}: {status}", file=out)
    write(review, comment, written)
    print(
        f"{where} {review.label}, round {len(rounds)} ({ranges(held).replace('`', '')}): {counts(found)}",
        file=out,
    )
    return 0


def unchanged(
    review: Review,
    rounds: list[dict[str, Any]],
    texts: list[str],
    found: list[dict[str, Any]],
    out: TextIO,
    ran: tuple[str, str] | None,
    moved: bool,
) -> bool:
    """Prints a rerun of the last round as recorded and returns True;
    returns False where a new round records.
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
    last = rounds[-1]["findings"]
    if (ran and ran[0]) == rounds[-1].get("check") and [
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
        if not rounds and review.task and finished(review):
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


def round_lines(rounds: list[dict[str, Any]], text: str | None = None) -> list[str]:
    """A line per round of a review, each finding and its ruling indented under it.
    text, the record's comment, adds the last round's finding text."""
    texts = last_texts(text, rounds)[0] if rounds and text is not None else []
    out = []
    for number, held in enumerate(rounds, 1):
        spans = ranges(held).replace("`", "")
        out.append(
            f"round {number} ({spans}):"
            + (
                f" check `{held['check']}`"
                if held.get("check")
                else ""
                if held["findings"]
                else " no findings"
            )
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


def view(item: str, cwd: str | Path | None = None, out: TextIO = sys.stdout) -> int:
    """Prints the context of the feature or epic review of item:
    the range since its last round in each repo, the rounds' findings and rulings,
    and the feature's and the epic's Decisions."""
    cwd = Path(cwd or Path.cwd())
    ws = worktree.load(cwd)
    if layout.TYPED_TASK.fullmatch(item):
        item = worktree.task_named(ws, item, cwd)
        named = f"{item} <branch>" if item.patch else item
        raise Failure(
            f"{item} is a task; its review prints in its view: run `epc task view {named}`"
        )
    try:
        review = item_review(ws, item, cwd, "view")
        records = held_records(review)
        heads = last_heads([held for record in records for held in record.rounds])
        lines = []
        for span in review.spans:
            named = "" if len(review.spans) == 1 else f" of {span.repo}"
            lines.append(f"range{named}: {short(since(span, heads))}..{short(span.head)}")
        (count, *rounds), *others = record_lines(review.label, records)
        lines = [f"{review.holder.reference} {count}", *lines, *rounds, *itertools.chain(*others)]
        for source in review.sources:
            lines += decisions(review.session, source)
        if review.key == "feature":
            lines += epic_decisions(review.session, review.sources[0])
    except provider.HostError as error:
        raise Failure(
            f"{error}; run `epc review view {item}` again once the host answers"
        ) from None
    print("\n".join(lines), file=out)
    return 0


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


def ruling_fix(item: str, number: int) -> str:
    return (
        "record its ruling, refuted by evidence, documented in the docs or answered by the user: "
        f"run `epc review record {item} --round {number} --file <rulings>`"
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
    pull: provider.Details,
    task: layout.Task,
    primary: Path,
    commit: str,
    parent: str,
) -> str | None:
    """Why the finished task of pull's feature, committed as commit on parent in primary,
    fails the gate of epc pr ready:
    its task review is unrecorded, its last round holds a defect ruled outside PASSING,
    or that round holds no finding and commit makes another change than it read;
    the reason names the fix.
    None where it passes."""
    if task.patch:
        return f"{task}, a patch's task commit past the feature review"
    try:
        review = task_review(ws, task, None, ranged=False)
    except WorkspaceRefusal:
        return f"{task}, its task review unread"
    if review.branch != pull.head:
        return f"{task}, a task of {review.branch}"
    try:
        rounds = held_record(review).rounds
    except Failure as error:
        return f"{task}, unread: {error}"
    if not rounds:
        return f"{task}, its task review unrecorded"
    left = defects_left(rounds)
    if not left:
        read = last_heads(rounds).get(pull.repo.lower())
        # Findings take fixes past the commit read; git prunes it once the task branch goes.
        if (
            rounds[-1]["findings"]
            or not read
            or not has_commit(primary, read)
            or clean_merge(primary, commit, [parent, read])
        ):
            return None
        return f"{task}, changed past {short(read)}, which its task review read without findings"
    fix = ruling_fix(task, len(rounds))
    return (
        f"{task}, its task review's round {len(rounds)} holding unpassed defects: {left_words(left)}, or {fix}"
        + confirming(left)
    )


def unreviewed(
    ws: layout.Workspace, pull: provider.Details, primary: Path, start: str
) -> list[str]:
    """A description of each first-parent commit of start..the head of pull,
    except a finished task of its feature that finished_task passes
    and a merge of its base that clean_merge passes."""
    try:
        base = [worktree.base_of(primary, pull.repo, pull.base)[1]]
    except WorkspaceRefusal:
        base = []
    squashes = worktree.counted_squashes(ws, repo_of(ws, pull.repo), pull.sha, *base)
    with worktree.replacing(primary, squashes) as env:
        outside = git("rev-list", pull.sha, "--not", *base, cwd=primary, env=env).split()
    log = tracking.task_log(
        primary,
        repo_of(ws, pull.repo),
        "--reverse",
        "--first-parent",
        f"{start}..{pull.sha}",
    )
    out = []
    for commit, parents, named, _ in log:
        if len(parents) == 2:
            if parents[1] in outside:
                out.append(f"{short(commit)} (a merge of a branch other than {pull.base})")
            elif not replayed(ws, pull, primary, commit, parents):
                out.append(f"{short(commit)} (a merge of {pull.base} unlike git merge-tree's)")
        elif len(named) == 1:
            why = finished_task(ws, pull, named[0], primary, commit, parents[0])
            if why:
                out.append(f"{short(commit)} ({why})")
        else:
            out.append(f"{short(commit)} (neither a task commit nor a merge of {pull.base})")
    return out


def replayed(
    ws: layout.Workspace,
    pull: provider.Details,
    primary: Path,
    commit: str,
    parents: Sequence[str],
) -> bool:
    """Whether the merge commit holds what epc worktree merge makes of its parents, cleanly."""
    squashes = worktree.counted_squashes(ws, repo_of(ws, pull.repo), *parents)
    with worktree.replacing(primary, squashes) as env:
        return clean_merge(primary, commit, parents, env)


def feature_rounds(session: provider.Session, pull: provider.Details) -> list[dict[str, Any]]:
    return held_record(Review(session, pull, "feature", pull.reference)).rounds


def block_gate(ws: layout.Workspace, primary: Path, pull: provider.Details) -> list[str]:
    """Each marked block of pull's head commit, read in primary, that differs from the kit,
    with its fix.
    The kit is the one the head's epicycle.json pins, else the workspace's;
    in the kit's own repo, the head's blocks/. check.verification compares them.
    A head primary lacks passes here; ready_gates names that head."""
    if not pull.sha or not has_commit(primary, pull.sha):
        return []
    try:
        version, own = check.commit_pin(primary, pull.sha)
        kit = (
            (lambda: check.commit_blocks(primary, pull.sha))
            if own
            else (lambda: check.pinned_blocks(ws, version))
        )
        problems = check.verification(primary, kit, pull.sha)
    except config.ConfigError as error:
        return [f"the marked blocks of the head {short(pull.sha)} went unread: {error}"]
    fix = (
        "copy the block's text from blocks/ between its markers"
        if own
        else f"run `epc install` in a task worktree of {pull.head}"
    )
    return [f"the head {short(pull.sha)} holds {problem}: {fix}" for problem in problems]


def breaking_commits(
    session: provider.Session, ws: layout.Workspace, pull: provider.Details, primary: Path
) -> list[str]:
    """Each breaking commit of pull's head whose Task: trailer names a task of pull's feature issue,
    or a patch's task where pull has none, as its short hash and header.
    The head's commits past its base are those tracking.task_commits reads."""
    if not pull.sha or not has_commit(primary, pull.sha):
        return []
    repo = repo_of(ws, pull.repo)
    base = worktree.base_of(primary, pull.repo, pull.base)[1]
    named: dict[str, list[layout.Task]] = {}
    for task, commit, _ in tracking.task_commits(ws, repo, base, pull.head, pull.sha):
        named.setdefault(commit, []).append(task)
    found = []
    for commit, tasks_named in named.items():
        message = git("log", "-1", "--no-show-signature", "--format=%B", commit, cwd=primary)
        lines = commit_message.message_lines(message, committed=True)
        header = lines[0] if lines else ""
        if commit_message.breaking_change(lines)[0] or commit_message.marks_breaking(header):
            found.append((tasks_named, f"{short(commit)} `{header}`"))
    if not found:
        return []
    feature = items.feature_of(session, pull)
    own = feature.number if feature else 0
    lines = body.lines_of(feature.body)[0] if feature else []
    # A patch's commit that a feature issue gained is named by its task line.
    done = {held.status for _, held in tracking.named_lines(lines).values()}
    return [
        line
        for tasks_named, line in found
        if line[:12] in done or any(task.number == own for task in tasks_named)
    ]


def marked(title: str) -> str:
    """title with `!` ahead of its colon, quoted for a shell, a Draft: prefix kept;
    <title> for a title outside the commit header's form."""
    rest = title.removeprefix(provider.DRAFT_PREFIX)
    found = commit_message.LOOSE_HEADER.fullmatch(rest)
    if not found:
        return "<title>"
    at = found.start("summary") - len(": ")
    return shlex.quote(f"{title[: len(title) - len(rest)]}{rest[:at]}!{rest[at:]}")


def closing_words(text: str) -> list[str]:
    """Each closing word with the issue after it in text, code spans and fenced blocks included:
    a squash commit's message is plain text."""
    return [" ".join(found[0].split()) for found in CLOSING.finditer(text)]


def message_gates(
    session: provider.Session,
    ws: layout.Workspace,
    pull: provider.Details,
    primary: Path,
    item: str,
) -> list[str]:
    """Why the squash commit of pull, its title with ` (#<n>)` and its description
    without Needs attention, fails the commit-message check,
    closes an issue by words outside a Closes line,
    or its title lacks the `!` of a breaking commit; each names the edit.
    None for an unmanaged repo, whose titles are its own."""
    if harness.unmanaged(primary):
        return []
    header = f"{pull.title.removeprefix(provider.DRAFT_PREFIX)} (#{pull.number})"
    description = body.with_section(pull.body, body.NEEDS_ATTENTION, [])
    message = f"{header}\n\n{description}"
    errors = commit_message.check(message)
    lines = commit_message.message_lines(message)
    described = commit_message.breaking_change(lines)[1]
    edit = f"run `gh pr edit {pull.number} -R {pull.repo} --title"
    title = f"{edit} <title>`"
    out = []
    if titled := [error for error in errors if error not in described]:
        out.append(f"the squash commit's title `{header}`: {', '.join(titled)}: {title}")
    if described := [error for error in errors if error in described]:
        out.append(
            f"the squash commit's message: {', '.join(described)}: "
            f"run `epc pr body {item} --file <sections>`"
        )
    held_lines = body.lines_of(description)[0]
    closes = {index for index in body.preamble(held_lines) if fields.closes_in(held_lines[index])}
    rest = "\n".join("" if index in closes else line for index, line in enumerate(held_lines))
    # `epc pr body` writes its sections alone; the rest of the description takes gh.
    reworded = (
        f"run `epc pr body {item} --file <sections>`, or for text outside its sections "
        f"`gh pr edit {pull.number} -R {pull.repo} --body-file <file>`"
    )
    for place, text, fix in (
        ("title", pull.title.removeprefix(provider.DRAFT_PREFIX), title),
        ("description", rest, reworded),
    ):
        if words := closing_words(text):
            named = ", ".join(f'"{word}"' for word in words)
            out.append(
                f"the {place} holds {named}, which closes an issue at the merge; reword it: {fix}"
            )
    # A header that fails the strict form holds its `!` all the same.
    held = commit_message.LOOSE_HEADER.fullmatch(header)
    if not (held and held["breaking"]) and (found := breaking_commits(session, ws, pull, primary)):
        out.append(
            f"the title lacks `!`, {', '.join(found)} being breaking: {edit} {marked(pull.title)}`"
        )
    return out


def ready_gates(session: provider.Session, pull: provider.Details, cwd: str | Path) -> list[str]:
    """The unmet gates of epc pr ready on pull, each naming its fix.
    The gates read epc's records and pull's head commit:
    marked blocks as the kit holds them (block_gate);
    the PR's title and description as a commit message (message_gates);
    check.pr passed on the head's files;
    the feature review's last round holds no defect ruled outside PASSING;
    each first-parent commit past that round passes unreviewed."""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        raise Failure(
            f"epc pr ready reads the records of the workspace holding {pull.repo}; run `epc pr ready` there"
        )
    ws = config.load_workspace(root)
    repo = repo_of(ws, pull.repo)
    primary = layout.path(ws, repo)
    item = items.fix_item(pull, cwd)
    held = block_gate(ws, primary, pull) + message_gates(session, ws, pull, primary, item)
    checked = branch_config(primary, pull.head, worktree.CHECKED_KEY)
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
            f"check.pr passed on {short(checked)}, the head of {pull.head} here, not the PR's "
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
                f"epc worktree add {named} --repo {repo}",
            ]
        )
        held.append(
            f"the PR's head {short(pull.sha)} is ahead of {short(local)}, the head of {pull.head} here: "
            "run "
            + ", then ".join(
                f"`{command}`" for command in [*forward, f"epc worktree check {named}"]
            )
        )
    elif not same_files(primary, checked, pull.sha):
        passed = (
            f"on {short(checked)}, not the head {short(pull.sha or '')}"
            if checked
            else f"on no head of {pull.head}"
        )
        held.append(f"check.pr passed {passed}: run `epc worktree check {shlex.quote(pull.head)}`")
    if lacked := worktree.lacked_squashes(ws, repo, pull):
        held.append(
            f"the head {short(pull.sha)} lacks {', '.join(map(short, lacked))}, the squash commit "
            f"of a PR whose commits it holds: run {items.merge_command(pull, cwd)}"
        )
    try:
        rounds = feature_rounds(session, pull)
    except Failure as error:
        return [*held, str(error)]
    if not rounds:
        return held + [
            f"no feature review round: run `epc review record {item} {flags('feature')}`"
        ]
    record = f"epc review record {item} {flags('feature', rounds)}"
    last = f"round {len(rounds)} of the feature review"
    left = defects_left(rounds)
    if left:
        held.append(
            f"{last} holds unpassed defects ({left_words(left)}): review the fixes in a round: run `{record}`, or "
            + ruling_fix(item, len(rounds))
            + confirming(left)
        )
    reviewed = last_heads(rounds).get(pull.repo.lower())
    if not pull.sha or not has_commit(primary, pull.sha):
        held.append(
            f"{primary} holds no head of {pull.head}, {short(pull.sha or '')}: run "
            f"`git -C {shlex.quote(str(primary))} fetch origin`"
        )
    elif reviewed is None or not is_ancestor(primary, reviewed, pull.sha):
        held.append(f"the head {short(pull.sha)} holds none of {last}'s range: run `{record}`")
    else:
        found = unreviewed(ws, pull, primary, reviewed)
        if found:
            held.append(f"commits past {last}: {', '.join(found)}: run `{record}`")
    return held
