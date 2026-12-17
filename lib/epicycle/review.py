"""epc review record and epc review view: a review's rounds, each its commit ranges and its
findings, in one marked comment on the item holding what it reviews: a task review on its feature
issue, a feature review on the feature's PR, an epic review on the epic issue.

A round's findings come from reviewer outputs, one file per reviewer, each of the xl, lg or md
size, unfenced: a finding opens with the line `F<n> defect` or `F<n> suggestion`, its location
after, numbered from F1, and the output ends `Defects: n, suggestions: m`; epc numbers the round's
findings F1… in argument order, each keeping its reviewer's size and own number. A range runs in one
repo. Round 1's runs from the review's start: the task's fork from its feature branch, the feature's
merge-base with its PR's base as epc worktree merge takes it (worktree.base_of); an epic's, in each
repo where a PR of its feature issues or of the patches its lists name merged, from the first parent
of the oldest merge into origin's default branch bringing one. Round n's runs from the repo's last
recorded head to its head: the task branch's, the feature branch's, origin's default branch's. A
ruling, fixed, disputed, stands, refuted, documented or answered, with its reason, goes on a finding
of a recorded round; documented takes a reason, an epic review's naming the PR that states it.
refuted, documented and answered pass a defect at epc pr ready and a landed task's gate. A record
written earlier reads as the current words: its tiers as sizes (senior lg, worker md), blocking and
advisory as defect and suggestion, declined, upheld, overruled and the user's as disputed, stands,
refuted and answered; its next write holds them.

The comment opens with the record as JSON in an HTML comment: each round's ranges and findings by
ID, kind, size, location and ruling. Then it shows the rounds, earlier rounds' findings by ID,
location and ruling and the last round's in full, each finding's text fenced, which epc reads back.
A record counts where a core author wrote it.

A feature's task reviews share one record comment on its feature issue: its JSON holds each task's
record by task, `{"tasks": {"<task>": {"rounds": […]}}}`, then `### Task reviews` and a part
`#### Task review of <task>` per task in task order, each shown as a review's comment shows it. A
task's record that would pass the host's LIMIT there moves to a record comment newer than its own
with room, else to a new one, written before the old copy goes; each write drops the task from every
other record comment. A task's record is the newest a core author's comment holds, a task's own comment
`{"review": "<task>", …}`, written before, included and left unedited. In a workspace, writes of a
feature's record comments run one at a time under a lock in the git directory of its repo. A task
review sets the task's line `Review <n> (`<task branch>`)`; a patch's task review has no record: its
feature review sits on its PR. epc pr ready reads the records and the head commit's marked blocks
(ready_gates).

Usage: epc review record (<item> | <task> [<branch>]) (--xl <file> | --lg <file> | --md <file>)...
       epc review record (<item> | <task>) --round <n> --file <rulings>
       epc review view <item>

Environment: those of epicycle.provider.
"""

import contextlib
import fcntl
import json
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import body, check, config, epic, items, layout, membership, provider, tasks, tracking, workspace, worktree
from .branches import default_base, has_ref, task_branch
from .items import Failure, file_text
from .layout import TASK
from .workspace import git

# The comment's opening line: the record's JSON.
RECORD = re.compile(r"<!-- epc-review (\{.*\}) -->")
# A reviewer output's line opening a finding: its number, its kind, its location.
OPENER = re.compile(r"F([0-9]+)\s+(defect|suggestion)(?:\s+(.*))?")
# A line opening a finding with a kind of a record written earlier.
EARLIER_OPENER = re.compile(r"F([0-9]+)\s+(blocking|advisory)(?:\s+.*)?")
# A line reading like an opener of another kind.
PROSE = re.compile(r"F[0-9]+\s+\S.*")
# A reviewer output's closing line: its counts.
COUNTS = re.compile(r"Defects:\s*([0-9]+),\s*suggestions:\s*([0-9]+)\.?")
# A closing line of a reviewer output of the earlier words.
EARLIER_COUNTS = re.compile(r"Blocking:\s*([0-9]+),\s*advisory:\s*([0-9]+)\.?")
KINDS = ("defect", "suggestion")
SIZES = ("xl", "lg", "md")
# A rulings file's line: the finding's number, its ruling, its reason.
RULING = re.compile(r"F([0-9]+)\s+([^:]*?)\s*(?::\s*(.*))?")
RULINGS = ("fixed", "disputed", "stands", "refuted", "documented", "answered")
# What a record written earlier calls each size, kind and ruling.
EARLIER = {"senior": "lg", "worker": "md", "blocking": "defect", "advisory": "suggestion", "declined": "disputed",
           "upheld": "stands", "overruled": "refuted", "the user's": "answered"}
TITLES = {"feature": "Feature review", "epic": "Epic review"}
# An object name, SHA-1 or SHA-256.
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The rulings that leave a defect passing epc pr ready.
PASSING = ("refuted", "documented", "answered")
# A PR a ruling's reason names: <owner>/<repo>#<n>, #<n> or a pull URL.
# A bare #<n> has no word right before it and no task id's `.<k>` after it.
PULL_NAME = re.compile(r"(?:([\w.-]+/[\w.-]+)#|(?<![\w.-])#)([0-9]+)(?![0-9]|\.[0-9])"
                       r"|https?://[^\s/]+/([\w.-]+/[\w.-]+)/pull/([0-9]+)")
# The longest comment the host takes, in characters.
LIMIT = 65536
# The heading of a feature's record comment of task reviews, and the opening of each task's part.
SHEET = "### Task reviews"
PART = "#### Task review of "
# The lock file, in the git directory of a feature's repo, held across writes of its record comments.
LOCK = "epc-review-lock"


@dataclass
class Span:
    """A review's commits in one repo: from start to head in the repo of primary."""

    repo: str  # owner/repo
    primary: Path
    start: str
    head: str


@dataclass
class Review:
    """A review: the item holding its record, its key there, its spans, and for a task review the
    task and its feature issue."""

    session: provider.Session
    holder: provider.Details
    key: str  # the task's id, feature or epic
    item: str  # the review's item as a fix names it
    spans: list = field(default_factory=list)  # none where only rulings change
    task: str = None
    branch: str = None  # the task's feature branch
    fix: str = None  # the feature issue as a fix names it
    sources: list = field(default_factory=list)  # the items whose Decisions the review reads
    primary: Path = None  # a task review's primary checkout

    @property
    def label(self):
        return f"task review of {self.key}" if self.task else TITLES[self.key].lower()


def flags(kind, rounds=()):
    """The reviewer-output flags of a round of a review of kind task, feature or epic: its sizes; once
    it holds rounds, round 1's strongest reviewer size alone, the fix review's."""
    sizes = {"task": ("md",), "feature": ("lg", "md"), "epic": ("xl", "lg")}[kind]
    if rounds:
        sizes = (rounds[0]["size"],) if rounds[0].get("size") in SIZES else sizes[:1]
    return " ".join(f"--{size} <file>" for size in sizes)


def short(commit):
    return commit[:12]


def rev(primary, ref):
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=primary)


def fenced(flag, lines, index):
    """The refusal of lines[index], a line inside a fenced block, naming the block's opening line: the
    last fence line before it that body.unfenced reads outside a block."""
    opening = next(at for at in range(index - 1, -1, -1)
                   if body.FENCE.match(lines[at]) and at in body.unfenced(lines[:at] + [""]))
    return Failure(f"{flag} holds `{lines[index].strip()}` inside the fence {lines[opening].strip()} on line "
                   f"{opening + 1}; pass the reviewer's output unfenced")


def findings(size, path):
    """The findings of the reviewer output at path, of size, each a dict with its text; refuses a
    finding numbered out of order, a line opening the next finding with another kind, an output
    without its counts or holding others, and one inside a fence."""
    flag = f"--{size} {path}"
    lines = body.lines_of(file_text(path, "the reviewer's output"))[0]
    outside = body.unfenced(lines)
    wrong = []
    for index in outside:
        text = lines[index].strip()
        match = EARLIER_OPENER.fullmatch(text)
        if match:
            wrong.append(f"`{text}` opens a finding of no kind; open it F{match.group(1)} defect or "
                         f"F{match.group(1)} suggestion")
        elif EARLIER_COUNTS.fullmatch(text):
            wrong.append(f"`{text}` is no closing line; end the output `Defects: n, suggestions: m`")
    if wrong:
        raise Failure(f"{flag}: {'; '.join(wrong)}")
    ends = [index for index in outside if COUNTS.fullmatch(lines[index].strip())]
    if not ends:
        inside = [index for index in range(len(lines)) if index not in set(outside)
                  and COUNTS.fullmatch(lines[index].strip())]
        if inside:
            raise fenced(flag, lines, inside[-1])
        raise Failure(f"{flag} holds no closing line `Defects: n, suggestions: m`; pass the reviewer's whole output")
    end = ends[-1]
    openers = [(index, OPENER.fullmatch(lines[index].strip())) for index in outside if index < end]
    openers = [(index, match) for index, match in openers if match]
    out = []
    for at, (start, match) in enumerate(openers):
        number = int(match.group(1))
        if number != len(out) + 1:
            held = "repeats" if number <= len(out) else f"skips F{len(out) + 1}"
            raise Failure(f"{flag}: F{number} {held}; number its findings F1, F2, … in order")
        stop = openers[at + 1][0] if at + 1 < len(openers) else end
        misspelled = next((lines[index].strip() for index in outside if start < index < stop
                           and re.fullmatch(rf"F{number + 1}\s+\S.*", lines[index].strip())), None)
        if misspelled:
            raise Failure(f"{flag}: `{misspelled}` misspells F{number + 1}'s kind; open it F{number + 1} defect "
                          f"or F{number + 1} suggestion")
        out.append({"kind": match.group(2), "size": size, "own": number, "at": (match.group(3) or "").strip(),
                    "text": "\n".join(body.trimmed(lines[start + 1:stop]))})
    counted = tuple(map(int, COUNTS.fullmatch(lines[end].strip()).groups()))
    held = tuple(sum(finding["kind"] == kind for finding in out) for kind in KINDS)
    if counted != held:
        inside = [(index, OPENER.fullmatch(lines[index].strip())) for index in range(end) if index not in set(outside)]
        inside = [(index, match) for index, match in inside if match]
        if inside and counted == tuple(count + sum(match.group(2) == kind for _, match in inside)
                                       for count, kind in zip(held, KINDS)):
            raise fenced(flag, lines, inside[0][0])
        opened = {index for index, _ in openers}
        stray = next((lines[index].strip() for index in outside
                      if index < end and index not in opened and PROSE.fullmatch(lines[index].strip())), None)
        named = f"; `{stray}` opens no finding" if stray else ""
        raise Failure(f"{flag} counts {counted[0]} defect and {counted[1]} suggestion, and holds {held[0]} and "
                      f"{held[1]}{named}; open each finding F<n> defect or F<n> suggestion")
    return out


def rulings(paths):
    """F<n> -> (ruling, reason) of the files at paths; refuses a line other than
    F<n> <ruling>[: <reason>], a ruling outside RULINGS, documented without a reason and a finding
    ruled twice."""
    out = {}
    for path in paths:
        for line in file_text(path, "lines F<n> <ruling>[: <reason>]").splitlines():
            if not line.strip():
                continue
            match = RULING.fullmatch(line.strip().replace("\u2019", "'"))
            if not match:
                raise Failure(f"--file {path}: {line.strip()!r} is no ruling; write F<n> <ruling>[: <reason>]")
            number, ruling = int(match.group(1)), match.group(2)
            if ruling not in RULINGS:
                raise Failure(f"--file {path}: F{number} reads {ruling!r}; a ruling is fixed, disputed, stands, "
                              "refuted, documented or answered")
            if ruling == "documented" and not (match.group(3) or "").strip():
                raise Failure(f"--file {path}: F{number} documented takes a reason naming where the docs "
                              "state the ruling; write F<n> documented: <reason>")
            if number in out:
                raise Failure(f"--file {path}: F{number} is ruled twice; give it one line")
            out[number] = ruling, (match.group(3) or "").strip()
    return out


def valid(data):
    """Whether data is a record's shape, written in the current words or earlier ones."""
    rounds = data.get("rounds") if isinstance(data, dict) else None
    return isinstance(rounds, list) and all(
        isinstance(held, dict) and isinstance(held.get("ranges"), list) and isinstance(held.get("findings"), list)
        and all(isinstance(span, dict) and all(isinstance(span.get(name), str) for name in ("repo", "from", "to"))
                for span in held["ranges"])
        and all(isinstance(found, dict) and isinstance(found.get("kind"), str)
        and (found["kind"] in KINDS or EARLIER.get(found["kind"]) in KINDS)
                for found in held["findings"])
        for held in rounds)


def modern(data):
    """data, a record, with its sizes, kinds and rulings in the current words; its findings' other
    fields stay."""
    def word(value):
        return EARLIER.get(value, value) if isinstance(value, str) else value

    def current(record):
        if isinstance(record, dict) and isinstance(record.get("rounds"), list) and valid(record):
            for held in record["rounds"]:
                for found in held["findings"]:
                    found["kind"] = word(found["kind"])
                    if "ruling" in found:
                        found["ruling"] = word(found["ruling"])
                    if "tier" in found:
                        found["size"] = word(found.pop("tier"))

    if isinstance(data, dict):
        current(data)
        if isinstance(data.get("tasks"), dict):
            for record in data["tasks"].values():
                current(record)
    return data


@dataclass
class Sheet:
    """A feature's record comment of task reviews."""

    id: int
    at: int  # its place among the item's comments
    records: dict  # task -> its record, {"rounds": […]}
    parts: dict  # task -> its part of the comment's text, from its heading on


def task_order(task):
    match = TASK.fullmatch(task)
    return match["repo"], tuple(map(int, match["number"].split(".")))


def sheet_of(data, text):
    """(records, parts) of a feature's record comment of task reviews holding data and text; None for
    another comment."""
    held = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(held, dict) or not all(TASK.fullmatch(task) and valid(record) for task, record in held.items()):
        return None
    lines = body.lines_of(text)[0]
    heads = [index for index in body.unfenced(lines) if lines[index].startswith(PART)]
    parts = {}
    for at, start in enumerate(heads):
        stop = heads[at + 1] if at + 1 < len(heads) else len(lines)
        parts[lines[start][len(PART):].strip()] = "\n".join(body.trimmed(lines[start:stop]))
    return held, parts


def comments(review):
    """(comment, its record's JSON) of each record comment on review's item by a core author, in
    order."""
    session, holder = review.session, review.holder
    for comment in session.pages(session.host.comments_url(holder.repo, holder.number)):
        match = RECORD.match(comment.get("body") or "")
        if not match or not session.trusted(holder.repo, provider.login(comment.get("user"))):
            continue
        try:
            data = modern(json.loads(match.group(1)))
        except ValueError:
            continue
        if isinstance(data, dict):
            yield comment, data


def task_records(review):
    """(the Sheets on the feature issue of review, a task review, in order; the task's record in the
    newest comment holding it: (its Sheet, None for a task's own comment; the comment's id; the
    record; the text holding its rounds; the comment's place), each None for none)."""
    sheets, found = [], (None, None, None, None, None)
    for at, (comment, data) in enumerate(comments(review)):
        text = comment.get("body") or ""
        held = sheet_of(data, text)
        if held:
            sheets.append(Sheet(comment.get("id"), at, *held))
            if review.key in held[0]:
                found = sheets[-1], comment.get("id"), held[0][review.key], held[1].get(review.key, ""), at
        elif valid(data) and data.get("review") == review.key:
            found = None, comment.get("id"), data, text, at
    return sheets, found


def held_record(review):
    """(the comment's id, the record, the text holding its rounds) of review by a core author, the
    last one; (None, None, None)."""
    if review.task:
        return task_records(review)[1][1:4]
    found = None, None, None
    for comment, data in comments(review):
        if valid(data) and data.get("review") == review.key:
            found = comment.get("id"), data, comment.get("body") or ""
    return found


def last_texts(text, rounds):
    """The text of each finding of the last of rounds, read from the comment's text: the fenced
    block under its line; empty where it holds none."""
    lines = body.lines_of(text)[0]
    heading = f"Round {len(rounds)}, "
    at = next((index for index in reversed(body.unfenced(lines)) if lines[index].startswith(heading)), len(lines))
    outside = body.unfenced(lines)
    out = []
    for number, finding in enumerate(rounds[-1]["findings"], 1):
        openers = tuple(f"**F{number} {word}**" for word in (finding["kind"], *(old for old, new in EARLIER.items()
                                                                             if new == finding["kind"])))
        at = next((index for index in outside if index > at and lines[index].startswith(openers)), len(lines))
        index = at + 1
        while index < len(lines) and not lines[index].strip():
            index += 1
        fence = body.FENCE.fullmatch(lines[index].rstrip()) if index < len(lines) else None
        held = []
        if fence:
            index += 1
            while index < len(lines) and lines[index].strip() != fence.group(1):
                held.append(lines[index])
                index += 1
        out.append("\n".join(held))
    return out


def ruling_text(finding):
    ruling = finding.get("ruling")
    return f": {ruling}" + (f": {finding['reason']}" if finding.get("reason") else "") if ruling else ""


def finding_line(number, finding):
    """A finding as a line: its ID, kind, location and ruling."""
    where = f" {finding['at']}" if finding.get("at") else ""
    return f"F{number} {finding['kind']}{where}{ruling_text(finding)}"


def ranges(held):
    """A round's ranges as words: a..b, each repo named where it holds several."""
    spans = held["ranges"]
    if len(spans) == 1:
        return f"`{short(spans[0]['from'])}..{short(spans[0]['to'])}`"
    return ", ".join(f"{span['repo']} `{short(span['from'])}..{short(span['to'])}`" for span in spans)


def marked(data):
    """The opening line of a record comment holding data."""
    encoded = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<!-- epc-review {encoded} -->"


def rendered(review, rounds, texts):
    """The comment of review's record, a feature's or an epic's, holding rounds, texts the last
    round's findings' texts."""
    return marked({"review": review.key, "rounds": rounds}) + "\n" + shown(f"### {TITLES[review.key]}", rounds, texts)


def shown(title, rounds, texts):
    """The text showing rounds under the line title, texts the last round's findings' texts, empty for
    none."""
    texts = texts or [""] * (len(rounds[-1]["findings"]) if rounds else 0)
    lines = [title]
    for number, held in enumerate(rounds, 1):
        lines += ["", f"Round {number}, {ranges(held)}:", ""]
        if not held["findings"]:
            lines.append("No findings.")
        last = number == len(rounds)
        for at, finding in enumerate(held["findings"], 1):
            if not last:
                lines.append(f"- {finding_line(at, finding)}")
                continue
            where = f" {finding['at']}" if finding.get("at") else ""
            source = f" ({finding['size']}'s F{finding['own']})" if finding.get("size") else ""
            lines += [f"**F{at} {finding['kind']}**{where}{source}{ruling_text(finding)}", ""]
            lines += [*items.fence(texts[at - 1]), ""] if texts[at - 1] else []
    return "\n".join(body.trimmed(lines)) + "\n"


def bounded(review, text, paths, rerun):
    """text, a comment holding review's record alone; refuses one past the host's LIMIT, naming the
    files at paths and the rerun command."""
    if len(text) > LIMIT:
        raise Failure(f"the record of the {review.label} would run to {len(text)} characters, past the host's {LIMIT}; "
                      f"shorten {', '.join(map(str, paths))}, then run `{rerun}` again")
    return text


def sheet_text(records, parts):
    """A feature's record comment of task reviews holding records, each task's part from parts."""
    order = sorted(records, key=task_order)
    lines = [marked({"tasks": {task: records[task] for task in order}}), SHEET]
    for task in order:
        lines += ["", parts.get(task) or shown(f"{PART}{task}", records[task]["rounds"], []).rstrip("\n")]
    return "\n".join(lines) + "\n"


def placed(review, sheets, home, at, rounds, texts, paths, rerun):
    """The writes, each (a comment's id, None for a new comment; its text), putting the record of
    review, a task review, holding rounds into home, the Sheet holding it, else into the newest Sheet
    of sheets past at, the place of the comment holding it, with room, else a new comment; then
    dropping it from each other Sheet. Refuses a record past the host's LIMIT alone, naming the files
    at paths."""
    key, record = review.key, {"rounds": rounds}
    part = shown(f"{PART}{key}", rounds, texts).rstrip("\n")
    alone = bounded(review, sheet_text({key: record}, {key: part}), paths, rerun)

    def joined(sheet):
        return sheet_text({**sheet.records, key: record}, {**sheet.parts, key: part})

    target = home if home and len(joined(home)) <= LIMIT else next(
        (sheet for sheet in reversed(sheets) if (at is None or sheet.at > at) and len(joined(sheet)) <= LIMIT), None)
    writes = [(target.id, joined(target)) if target else (None, alone)]
    return writes + [(sheet.id, sheet_text({task: held for task, held in sheet.records.items() if task != key},
                                           sheet.parts))
                     for sheet in sheets if sheet is not target and key in sheet.records]


def write(review, comment, text):
    session, holder = review.session, review.holder
    if comment is None:
        session.comment(holder.repo, holder.number, text)
    else:
        session.edit_comment(holder.repo, comment, text)


@contextlib.contextmanager
def locked(review):
    """Holds the lock on the record comments of the feature of review, a task review; nothing for
    another review."""
    if not review.task:
        yield
        return
    folder = review.primary / git("rev-parse", "--git-common-dir", cwd=review.primary)
    with open(folder / LOCK, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def repo_of(ws, own):
    """The workspace's repo whose origin is own, its primary checkout present."""
    held = [name for name in ws.repos if (tracking.served(ws, name)[1] or "").lower() == own.lower()]
    if not held:
        raise Failure(f"the workspace holds no repo whose origin is {own}; run `epc repo add <url>`")
    return worktree.chosen_repos(ws, held[:1], ws.root)[0]


def patch_refusal(task, branch):
    finish = tracking.finish_command(task, branch, tracking.MESSAGE)
    return (f"{task} is a patch's task, whose review needs no record; once `{finish}` opens its PR, run "
            "`epc review record <n>` for that PR")


def landed_refusal(ws, review):
    """The refusal of a round on the landed task of review: its rulings on the last recorded round,
    else its feature review on the feature's PR, else the merged PR's refusal."""
    _, data, _ = held_record(review)
    if data and data["rounds"]:
        return (f"{review.task} landed; its task review takes rulings alone: run `epc review record {review.task} "
                f"--round {len(data['rounds'])} --file <rulings>`")
    pulls = epic.feature_pulls(review.session, review.holder)
    held = [pull for pull in pulls if pull.state in ("open", "draft")]
    merged = [pull for pull in pulls if pull.state == "merged"]
    if not held and merged:
        return merged_refusal(ws, review.session, merged[-1], review.holder, ws.root)
    named = tracking.fix_item(ws, held[0]) if held else "<n>"
    rounds = feature_rounds(review.session, held[0]) if held else []
    return (f"{review.task} landed without a task review round; its feature review covers the task: "
            f"run `epc review record {named} {flags('feature', rounds)}`")


def landed(review):
    """Whether the task of review landed, its line checked."""
    try:
        return tasks.entry(review.holder.body, review.holder.reference, review.task, review.fix)[2] == tracking.DONE
    except ValueError as error:
        raise Failure(str(error)) from None


def task_review(ws, task, branch, ranged, again=None):
    """The Review of task, read from its feature issue, and where ranged its open line and task
    branch. again: the command a failed read names to run again."""
    repo = worktree.task_repo_named(ws, task)
    if layout.task_issue(task) == 0:
        raise Failure(patch_refusal(task, branch))
    session, issue, titled = tracking.feature_issue(ws, repo, layout.task_issue(task), command=None,
                                                    rerun=again or f"epc review record {task}")
    tasks.titled_refusal(issue, task, titled, branch)
    fix = tracking.fix_item(ws, issue)
    review = Review(session, issue, task, task, task=task, branch=titled, fix=fix, sources=[issue],
                    primary=layout.path(ws, repo))
    if not ranged:
        return review
    if landed(review):
        raise Failure(landed_refusal(ws, review))
    try:
        tasks.open_entry(issue.body, issue.reference, task, fix, "review")
    except ValueError as error:
        raise Failure(str(error)) from None
    primary, named = layout.path(ws, repo), task_branch(titled, task)
    if not has_ref(primary, f"refs/heads/{named}"):
        raise Failure(f"{repo} holds no task branch {named}; run `epc task start {task}`")
    review.spans = [Span(issue.repo, primary, worktree.task_start(primary, titled, named),
                         rev(primary, f"refs/heads/{named}"))]
    return review


def feature_review(ws, session, pull, issue, item, command, ranged):
    """The Review of the feature of pull, issue its feature issue or None for a patch."""
    if pull.fork:
        raise Failure(f"{pull.reference} is a fork's PR; a feature review sits on a PR of a branch of {pull.repo}: "
                      f"run `epc review {command} <n>`, naming its feature issue")
    review = Review(session, pull, "feature", item, sources=[issue or pull])
    if not ranged:
        return review
    primary = layout.path(ws, repo_of(ws, pull.repo))
    head = next((ref for ref in (f"refs/heads/{pull.head}", f"refs/remotes/origin/{pull.head}", pull.sha)
                 if ref and has_ref(primary, ref)), None)
    if head is None:
        raise Failure(f"{primary} holds no branch {pull.head}; run `git -C {shlex.quote(str(primary))} fetch origin`")
    start = git("merge-base", head, worktree.base_of(primary, pull.repo, pull.base)[1], cwd=primary)
    review.spans = [Span(pull.repo, primary, start, rev(primary, head))]
    return review


def epic_merges(session, held):
    """The merged PRs of the epic held: its feature issues', then those of the patches its lists
    name."""
    pulls = [pull for sub in session.sub_issues(held.repo, held.number)
             for pull in epic.feature_pulls(session, sub) if pull.state == "merged"]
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
            if pull.kind == "pr" and pull.state == "merged" and epic.names_epic(session, pull, held):
                pulls.append(pull)
    return pulls


def epic_spans(ws, session, held):
    """A Span per repo where a PR of the epic held merged into origin's default branch, a PR merged
    through another's merge covered by that one; refuses a merged PR whose head the repo's checkout
    lacks or holds outside origin's default branch, naming the route of its base into the default
    branch where that is another branch."""
    merged = {}
    for pull in epic_merges(session, held):
        merged.setdefault(pull.repo.lower(), (pull.repo, []))[1].append(pull)
    out = []
    for repo, pulls in merged.values():
        primary = layout.path(ws, repo_of(ws, repo))
        name, ref = default_base(primary, repo)
        merges = []
        for pull in pulls:
            present = pull.sha and has_ref(primary, f"{pull.sha}^{{commit}}")
            reached = present and worktree.is_ancestor(primary, pull.sha, ref)
            if present and not reached and pull.base != name:
                raise Failure(f"{primary} holds no merge of {pull.reference}, its head {short(pull.sha)}, into "
                              f"origin/{name}: it merged into {pull.base}; bring {pull.base} into {name} through its "
                              f"PR, reopened where closed, or a new one: run `gh pr create --draft -R {pull.repo} -B "
                              f"{shlex.quote(name)} -H {shlex.quote(pull.base)} -t <title> -b <body>`; once "
                              f"{pull.base} is in origin/{name}, run `epc sync`")
            if not reached:
                raise Failure(f"{primary} holds no merge of {pull.reference}, its head {short(pull.sha or '')}, into "
                              f"origin/{name}; run `epc sync`")
            found = git("rev-list", "--first-parent", "--ancestry-path", f"{pull.sha}..{ref}", cwd=primary).split()
            if found:
                merges.append((int(git("rev-list", "--count", "--first-parent", found[-1], cwd=primary)), found[-1]))
        if merges:
            out.append(Span(repo, primary, rev(primary, f"{min(merges)[1]}^1"), rev(primary, ref)))
    if not out:
        raise Failure(f"{held.reference} has no PR merged into a default branch the workspace holds; once its "
                      "features merge, run `epc sync`")
    return out


def is_epic(session, ws, held, host):
    """Whether an open milestone of held's repo or of a workspace repo names held."""
    return held.key in epic.milestone_epics(session, [held.repo, *epic.workspace_repos(ws.root, host)])


def merged_refusal(ws, session, pull, holder, cwd):
    """The refusal of a round on pull, merged, holder its feature issue or itself: naming the epic
    review, else a patch."""
    closed = f"{pull.reference} is merged, its feature review closed"
    found = tracking.epic_of(session, holder)
    if found:
        epic_issue = session.details(*found)
        data = held_record(Review(session, epic_issue, "epic", ""))[1]
        return (f"{closed}; review it in the epic review: run "
                f"`epc review record {items.fix_item(epic_issue, cwd)} {flags('epic', data['rounds'] if data else ())}`")
    try:
        repo = repo_of(ws, pull.repo)
    except Failure:
        repo = "<repo>"
    return (f"{closed}; further work on it is a patch: run `epc worktree add <type>/<slug>`, then "
            f"`epc task start {tracking.patch_task(repo)} <type>/<slug>`")


def item_review(ws, text, cwd, command, ranged=True):
    """The Review of the item text names: a feature's issue or PR, a patch's PR or an epic. A round
    (ranged, of epc review record) takes an open PR; a ruling or a view, a PR in any state, a feature
    issue's merged PR where none is open."""
    host, own, number = items.resolve(text, None, cwd)
    session = provider.session_of(host)
    held = session.details(own, number)
    item = items.fix_item(held, cwd)
    if not session.trusted(own, held.author):
        shown = "pr (fork)" if held.fork else held.kind
        raise Failure(f"{held.reference} {shown} {held.state} {held.author}: opened by an author outside the "
                      f"core trust level; epc reads no review there: run `epc review {command} <n>`, "
                      f"naming a feature issue, PR or epic you or a writer opened")
    rounds = command == "record" and ranged
    if held.kind == "pr":
        if rounds and held.state not in ("open", "draft", "merged"):
            raise Failure(f"{held.reference} is {held.state}; a round records on an open PR: run "
                          f"`gh pr reopen {number} -R {own}`")
        holder = items.decision_holder(session, held)
        if rounds and held.state == "merged":
            raise Failure(merged_refusal(ws, session, held, holder, cwd))
        return feature_review(ws, session, held, holder if holder is not held else None, item, command, ranged)
    if tracking.title_branch(held.title) is not None:
        pulls = epic.feature_pulls(session, held)
        merged = [pull for pull in pulls if pull.state == "merged"]
        pulls = [pull for pull in pulls if pull.state in ("open", "draft")] or ([] if rounds else merged[-1:])
        if not pulls and merged:
            raise Failure(merged_refusal(ws, session, merged[-1], held, cwd))
        if not pulls:
            raise Failure(f"{held.reference} has no open PR, which holds its feature review; its draft PR opens at "
                          f"its first landing: run `{tracking.finish_command('<task>', message=tracking.MESSAGE)}`")
        return feature_review(ws, session, pulls[0], held, items.fix_item(pulls[0], cwd), command, ranged)
    if is_epic(session, ws, held, host):
        spans = epic_spans(ws, session, held) if ranged else []
        return Review(session, held, "epic", item, spans, sources=[held])
    raise Failure(f"{held.reference} is neither a feature issue, titled \"`<branch>`: <summary>\", nor an epic "
                  f"an open milestone's Epic line names; run `epc review {command} <n>`, naming a feature issue, "
                  "its PR or an epic")


def item_flags(ws, item, cwd):
    """The flags of a round of the review item names, the feature review's where the host or the item
    leaves its kind unread."""
    if TASK.fullmatch(item):
        return flags("task")
    try:
        review = item_review(ws, item, cwd, "record", False)
        data = held_record(review)[1]
    except (Failure, provider.HostError):
        return flags("feature")
    return flags(review.key, data["rounds"] if data else ())


def located(ws, item, branch, cwd, ranged, again=None):
    if TASK.fullmatch(item):
        return task_review(ws, item, branch, ranged, again)
    if branch is not None:
        raise Failure(f"<branch> names a patch's task alone; run "
                      f"`epc review record {item} {item_flags(ws, item, cwd)}`")
    return item_review(ws, item, cwd, "record", ranged)


def counts(found):
    return ", ".join(f"{sum(finding['kind'] == kind for finding in found)} {kind}" for kind in KINDS)


def last_heads(rounds):
    """owner/repo, lowered -> the head its last recorded range reached."""
    return {span["repo"].lower(): span["to"] for held in rounds for span in held["ranges"]}


def reached(primary, reviewed, head):
    """reviewed, the head a recorded range reached, where head holds it in the repo of primary; else None, as
    for a task taken from another workspace."""
    return reviewed if reviewed and worktree.is_ancestor(primary, reviewed, head) else None


def since(span, heads):
    """Where span's range starts: the head heads, of last_heads, recorded for its repo where span's head holds it;
    else span's start."""
    return reached(span.primary, heads.get(span.repo.lower()), span.head) or span.start


def record(item, outputs=(), files=(), branch=None, round_number=None, cwd=None, out=sys.stdout):
    """Records a review round of item from the reviewer outputs, each (size, path), or with
    round_number the rulings of files on that round. The exit status."""
    cwd = Path(cwd or Path.cwd())
    ws = worktree.load(cwd)
    if round_number is not None and (outputs or not files):
        raise Failure(f"--round takes the rulings alone: run `epc review record {item} --round {round_number} "
                      "--file <rulings>`")
    if round_number is None and (files or not outputs):
        raise Failure(f"a round takes each reviewer's output: run `epc review record {item} "
                      + item_flags(ws, item, cwd) + "`" + ("; --file takes rulings with --round <n>" if files else ""))
    again = shlex.join(["epc", "review", "record", item, *([branch] if branch else []),
                        *(["--round", str(round_number)] if round_number is not None else []),
                        *[arg for size, path in outputs for arg in (f"--{size}", str(path))],
                        *[arg for path in files for arg in ("--file", str(path))]])
    ruled = rulings(files) if round_number is not None else None
    found = None if ruled is not None else [finding for size, path in outputs for finding in findings(size, path)]
    try:
        review = located(ws, item, branch, cwd, ranged=ruled is None, again=again)
        with locked(review):
            return recorded(ws, review, outputs, files, found, ruled, round_number, out, again)
    except provider.HostError as error:
        raise Failure(f"{error}; run `{again}` again once the host answers") from None


def recorded(ws, review, outputs, files, found, ruled, round_number, out, again):
    """Records the round of found, the findings of outputs, or the rulings ruled of files on round
    round_number, in the record of review. The exit status."""
    sheets, home, at, comment = [], None, None, None
    if review.task:
        sheets, (home, _, data, text, at) = task_records(review)
    else:
        comment, data, text = held_record(review)
    rounds = data["rounds"] if data else []
    texts = last_texts(text, rounds) if rounds else []
    where = review.holder.reference

    def writes(rounds, texts, paths):
        if review.task:
            return placed(review, sheets, home, at, rounds, texts, paths, again)
        return [(comment, bounded(review, rendered(review, rounds, texts), paths, again))]

    if ruled is not None:
        rule(ws, review, rounds, round_number, ruled)
        for target, written in writes(rounds, texts, files):
            write(review, target, written)
        listed = ", ".join(f"F{number} {ruling}" for number, (ruling, _) in sorted(ruled.items()))
        print(f"{where} {review.label}, round {round_number}: {listed}", file=out)
        return 0
    heads = last_heads(rounds)
    spans = [{"repo": span.repo, "from": since(span, heads), "to": span.head} for span in review.spans]
    moved = [span for span in spans if span["from"] != span["to"]]
    if rounds and not moved:
        if any(heads.get(span.repo.lower()) != span.head for span in review.spans):
            starts = ", ".join(short(span.head) for span in review.spans)
            raise Failure(f"the {review.label} holds no commit past its start, {starts}, and round {len(rounds)} "
                          "reviewed commits off its branch; commit the work first")
        return unchanged(review, rounds, texts, found, out)
    held = {"ranges": moved or spans,
            **({} if rounds else {"size": next(size for size in SIZES if size in {size for size, _ in outputs})}),
            "findings": [{name: finding[name] for name in ("kind", "size", "own", "at")} for finding in found]}
    rounds = [{**past, "findings": [{name: finding[name] for name in ("kind", "at", "ruling", "reason")
                                    if name in finding}
                                    for finding in past["findings"]]} for past in rounds] + [held]
    planned = writes(rounds, [finding["text"] for finding in found], [path for _, path in outputs])
    if review.task:
        status = f"Review {len(rounds)} (`{task_branch(review.branch, review.task)}`)"
        tasks.write(review.session, review.holder,
                    items.Edit(None, tasks.with_status, where, review.task, review.fix, status, "review"),
                    again)
        print(f"{where} task {review.task}: {status}", file=out)
    for target, written in planned:
        write(review, target, written)
    print(f"{where} {review.label}, round {len(rounds)} ({ranges(held).replace('`', '')}): {counts(found)}",
          file=out)
    return 0


def unchanged(review, rounds, texts, found, out):
    """Prints a rerun of the last round as recorded; refuses other findings on its heads."""
    last = rounds[-1]["findings"]
    if [(finding["kind"], finding["size"], finding["at"], finding["text"]) for finding in found] == \
            [(finding["kind"], finding.get("size"), finding.get("at"), text) for finding, text in zip(last, texts)]:
        print(f"{review.holder.reference} {review.label}, round {len(rounds)}: already recorded", file=out)
        return 0
    heads = ", ".join(short(span.head) for span in review.spans)
    raise Failure(f"round {len(rounds)} of the {review.label} already reviews {heads}; commit the fixes first, or "
                  f"run `epc review record {review.item} --round {len(rounds)} --file <rulings>`")


def names_pulls(reason):
    """The PRs reason names, each (owner/repo lowered, None for a bare #<n>; number)."""
    return [((own or other or "").lower() or None, int(number or other_number))
            for own, number, other, other_number in PULL_NAME.findall(reason)]


def rule(ws, review, rounds, number, ruled):
    """Puts each ruling of ruled on its finding of round number of rounds."""
    if not 1 <= number <= len(rounds):
        if not rounds and review.task and landed(review):
            raise Failure(landed_refusal(ws, review))
        if not rounds:
            raise Failure(f"--round {number} names no round of the {review.label}, which records none; run "
                          f"`epc review record {review.item} {flags('task' if review.task else review.key)}`")
        held = f"rounds 1 to {len(rounds)}" if len(rounds) > 1 else "round 1"
        raise Failure(f"--round {number} names no round of the {review.label}, which records {held}; run "
                      f"`epc review record {review.item} --round {len(rounds)} --file <rulings>`")
    held = rounds[number - 1]["findings"]
    for finding, (ruling, reason) in ruled.items():
        if not 1 <= finding <= len(held):
            if not held:
                raise Failure(f"round {number} of the {review.label} holds no findings; nothing to rule on")
            listed = ", ".join(f"F{at}" for at in range(1, len(held) + 1))
            raise Failure(f"round {number} of the {review.label} holds {listed}, no F{finding}; run "
                          f"`epc review record {review.item} --round {number} --file <rulings>`")
        if ruling == "documented" and review.key == "epic" and not names_pulls(reason):
            raise Failure(f"--file: F{finding} documented names no PR in its reason; an epic review's documented "
                          "ruling names the PR that states the ruling: write F<n> documented: <reason naming #<n>>")
        held[finding - 1].update(ruling=ruling, reason=reason)


def decisions(session, item):
    """The lines naming the Decisions of item, a core author's."""
    if not session.trusted(item.repo, item.author):
        return ["", f"Decisions of {item.reference}: left out, by an author outside the core trust level"]
    lines = body.lines_of(item.body)[0]
    span = body.section(lines, "Decisions")
    held = body.trimmed(lines[span[0] + 1:span[1]]) if span else []
    return ["", f"Decisions of {item.reference}:" + ("" if held else " none"), *held]


def epic_decisions(session, item):
    """The lines naming the Decisions of item's epic (tracking.epic_of); none without one."""
    found = tracking.epic_of(session, item)
    if not found:
        return []
    try:
        return decisions(session, epic.epic_issue(session, *found))
    except epic.Misdirected as error:
        return ["", str(error)]


def round_lines(rounds, text=None, item=""):
    """A review's rounds: a line per round, each finding with its ruling indented under it, the last
    round's with its text where text, the record's comment, is given. item opens each line: a list
    item's marker, its ranges in backticks."""
    texts = last_texts(text, rounds) if rounds and text is not None else []
    out = []
    for number, held in enumerate(rounds, 1):
        spans = ranges(held) if item else ranges(held).replace("`", "")
        out.append(f"{item}round {number} ({spans}):" + ("" if held["findings"] else " no findings"))
        for at, finding in enumerate(held["findings"], 1):
            out.append(f"  {item}{finding_line(at, finding)}")
            if texts and number == len(rounds):
                out += [f"    {line}".rstrip() for line in texts[at - 1].splitlines()]
    return out


def view(item, cwd=None, out=sys.stdout):
    """Prints the context of the feature or epic review of item: the range since its last round in
    each repo, its rounds' findings and rulings, and the feature's and the epic's Decisions. The exit
    status."""
    cwd = Path(cwd or Path.cwd())
    ws = worktree.load(cwd)
    if TASK.fullmatch(item):
        named = f"{item} <branch>" if layout.task_issue(item) == 0 else item
        raise Failure(f"{item} is a task; its review prints in its view: run `epc task view {named}`")
    try:
        review = item_review(ws, item, cwd, "view")
        _, data, text = held_record(review)
        rounds = data["rounds"] if data else []
        heads = last_heads(rounds)
        lines = [f"{review.holder.reference} {review.label}: {items.plural(len(rounds), 'round')} recorded"]
        for span in review.spans:
            named = "" if len(review.spans) == 1 else f" of {span.repo}"
            lines.append(f"range{named}: {short(since(span, heads))}..{short(span.head)}")
        lines += round_lines(rounds, text)
        for source in review.sources:
            lines += decisions(review.session, source)
        if review.key == "feature":
            lines += epic_decisions(review.session, review.sources[0])
    except provider.HostError as error:
        raise Failure(f"{error}; run `epc review view {item}` again once the host answers") from None
    print("\n".join(lines), file=out)
    return 0


def defects_left(rounds):
    """(F<n>, its ruling or None) of each defect of the last of rounds ruled outside PASSING."""
    return [(number, finding.get("ruling")) for number, finding in enumerate(rounds[-1]["findings"], 1)
            if finding["kind"] == "defect" and finding.get("ruling") not in PASSING]


def left_words(left):
    return ", ".join(f"F{number} " + (f"ruled {ruling}" if ruling else "unruled") for number, ruling in left)


def ruling_fix(item, number):
    """The fix that passes defects of round number of item's review without a new round."""
    return (f"record its ruling, a dispute's refuted, the docs' documented or an answered item's answered: "
            f"run `epc review record {item} --round {number} --file <rulings>`")


def clean_merge(primary, commit, parents):
    """Whether the tree of commit is the one git merge-tree writes for parents, merged without a
    conflict. A git error, which exits 1 as a conflict does but writes no tree, raises Failure."""
    args = ["merge-tree", "--write-tree", *parents]
    run = subprocess.run(["git", *args], cwd=primary, capture_output=True, text=True, env=config.project_env())
    written = run.stdout.split("\n", 1)[0]
    if run.returncode not in (0, 1) or not OID.fullmatch(written):
        said = run.stderr.strip().split("\n", 1)[0] or f"exit {run.returncode}"
        raise Failure(f"git {' '.join(args)}: {said}")
    return run.returncode == 0 and written == git("rev-parse", f"{commit}^{{tree}}", cwd=primary)


def landed_task(ws, pull, task):
    """Why the landed task of pull's feature fails the gate of epc pr ready: its task review
    unrecorded or its last round holding a defect ruled outside PASSING, with the ruling's
    fix; None where it passes."""
    if layout.task_issue(task) == 0:
        return f"{task}, a patch's landing past the feature review"
    try:
        review = task_review(ws, task, None, ranged=False)
    except workspace.Failure:
        return f"{task}, its task review unread"
    if review.branch != pull.head:
        return f"{task}, a task of {review.branch}"
    _, data, _ = held_record(review)
    rounds = data["rounds"] if data else []
    if not rounds:
        return f"{task}, its task review unrecorded"
    left = defects_left(rounds)
    if not left:
        return None
    fix = ruling_fix(task, len(rounds))
    return f"{task}, its task review's round {len(rounds)} holding defects {left_words(left)}, or {fix}"


def unreviewed(ws, pull, primary, start):
    """A description of each first-parent commit of start..the head of pull other than a landed task
    of its feature that landed_task passes or a merge of its base that clean_merge passes."""
    try:
        base = worktree.base_of(primary, pull.repo, pull.base)[1]
    except workspace.Failure:
        base = None
    log = git("log", "--reverse", "--first-parent", "--no-show-signature",
              "--format=%H %P%x00%(trailers:key=Task,valueonly,separator=%x2C)%x02", f"{start}..{pull.sha}",
              cwd=primary)
    out = []
    for entry in filter(None, (entry.strip("\n") for entry in log.split("\x02"))):
        commits, _, trailers = entry.partition("\x00")
        commit, *parents = commits.split()
        named = [task.strip() for task in trailers.split(",") if TASK.fullmatch(task.strip())]
        if len(parents) == 2:
            if base is None or not worktree.is_ancestor(primary, parents[1], base):
                out.append(f"{short(commit)} (a merge of a branch other than {pull.base})")
            elif not clean_merge(primary, commit, parents):
                out.append(f"{short(commit)} (a merge of {pull.base} unlike git merge-tree's)")
        elif len(named) == 1:
            why = landed_task(ws, pull, named[0])
            if why:
                out.append(f"{short(commit)} ({why})")
        else:
            out.append(f"{short(commit)} (neither a landed task nor a merge of {pull.base})")
    return out


def documented(session, pull, rounds, cwd):
    """The lines of a PR's Review naming each finding ruled documented, `<item> R<n>F<n>: <reason>`, the
    item `#<n>` or `<owner>/<repo>#<n>` in another repo: its feature review's, those of its feature's
    task reviews and the epic review's whose reason names the PR; rounds are the feature review's."""
    out = []

    def named(held):
        return f"#{held.number}" if held.repo.lower() == pull.repo.lower() else held.reference

    def listed(item, rounds, names=None):
        for number, held in enumerate(rounds, 1):
            for at, finding in enumerate(held["findings"], 1):
                reason = finding.get("reason") or ""
                if finding.get("ruling") == "documented" and (names is None or names(reason)):
                    out.append(f"- {item} R{number}F{at}: {reason}")

    listed(named(pull), rounds)
    holder = items.decision_holder(session, pull)
    if holder is not pull:
        records = {}
        for comment, data in comments(Review(session, holder, "feature", "")):
            held = sheet_of(data, comment.get("body") or "")
            if held:
                records.update(held[0])
            elif valid(data) and TASK.fullmatch(str(data.get("review"))):
                records[data["review"]] = data
        for task in sorted(records, key=task_order):
            listed(task, records[task]["rounds"])
    found = tracking.epic_of(session, holder)
    if found:
        try:
            issue = epic.epic_issue(session, *found)
        except epic.Misdirected:
            return out
        _, data, _ = held_record(Review(session, issue, "epic", ""))

        def names(reason):
            return any(number == pull.number and (own or issue.repo.lower()) == pull.repo.lower()
                       for own, number in names_pulls(reason))

        listed(named(issue), data["rounds"] if data else [], names)
    return out


def feature_rounds(session, pull):
    """The rounds of pull's feature review, as its record holds them."""
    _, data, _ = held_record(Review(session, pull, "feature", pull.reference))
    return data["rounds"] if data else []


def block_gate(ws, primary, pull):
    """Each marked block of pull's head commit, read in primary, that differs from the kit the
    head's epicycle.json pins, else the workspace's, in the kit's own repo from the head's blocks/,
    as check.verification compares them, with its fix. Fetches a head primary lacks first; a head
    still missing passes here, the head's gate of ready_gates naming it."""
    if not pull.sha:
        return []
    if not has_ref(primary, f"{pull.sha}^{{commit}}"):
        subprocess.run(["git", "fetch", "-q", "origin", pull.sha], cwd=primary, capture_output=True,
                       env=config.project_env())
        if not has_ref(primary, f"{pull.sha}^{{commit}}"):
            return []
    try:
        version, own = check.commit_pin(primary, pull.sha)
        kit = (lambda: check.commit_blocks(primary, pull.sha)) if own else (lambda: check.pinned_blocks(ws, version))
        problems = check.verification(primary, kit, pull.sha)
    except config.ConfigError as error:
        return [f"the marked blocks of the head {short(pull.sha)} went unread: {error}"]
    fix = "copy the block's text from blocks/ between its markers" if own \
        else f"run `epc install` in a task worktree of {pull.head}"
    return [f"the head {short(pull.sha)} holds {problem}: {fix}" for problem in problems]


def ready_gates(session, pull, cwd):
    """(the unmet gates of epc pr ready on pull, each naming its fix, the rounds of its feature
    review they read), read from epc's records and pull's head commit: its marked blocks as the kit
    holds them (block_gate); check.merge passed on its head; its feature review's last round holding
    no defect ruled outside PASSING; each first-parent commit past that round passing
    unreviewed."""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        raise Failure(f"epc pr ready reads the records of the workspace holding {pull.repo}; run `epc pr ready` there")
    ws = config.load_workspace(root)
    repo = repo_of(ws, pull.repo)
    primary = layout.path(ws, repo)
    item = items.fix_item(pull, cwd)
    held = block_gate(ws, primary, pull)
    checked = worktree.branch_config(primary, pull.head, worktree.CHECKED_KEY)
    local = has_ref(primary, f"refs/heads/{pull.head}") and rev(primary, f"refs/heads/{pull.head}")
    fetched = pull.sha and local and has_ref(primary, f"{pull.sha}^{{commit}}")
    pushable = checked and checked == local and checked != pull.sha and fetched \
        and worktree.is_ancestor(primary, pull.sha, local)
    behind = checked != pull.sha and fetched and local != pull.sha and worktree.is_ancestor(primary, local, pull.sha)
    feature = layout.path(ws, repo, pull.head)
    at = feature if (feature / ".git").exists() else None
    named = shlex.quote(pull.head)
    if pushable:
        held.append(f"check.merge passed on {short(checked)}, the head of {pull.head} here, not the PR's "
                    f"{short(pull.sha or '')}: run `git -C {shlex.quote(str(at or primary))} push origin {named}`")
    elif behind:
        tracked = f"origin/{pull.head}"
        source = tracked if has_ref(primary, f"refs/remotes/{tracked}") \
            and rev(primary, f"refs/remotes/{tracked}") == pull.sha else pull.sha
        forward = [f"git -C {shlex.quote(str(at))} merge --ff-only {shlex.quote(source)}"] if at \
            else [f"git -C {shlex.quote(str(primary))} fetch origin {named}:{named}", f"epc worktree add {named} --repo {repo}"]
        held.append(f"the PR's head {short(pull.sha)} is ahead of {short(local)}, the head of {pull.head} here: "
                    "run " + ", then ".join(f"`{command}`" for command in [*forward, f"epc worktree check {named}"]))
    elif checked != pull.sha:
        passed = f"on {short(checked)}, not the head {short(pull.sha or '')}" if checked \
            else f"on no head of {pull.head}"
        held.append(f"check.merge passed {passed}: run `epc worktree check {shlex.quote(pull.head)}`")
    rounds = feature_rounds(session, pull)
    if not rounds:
        return held + [f"no feature review round: run `epc review record {item} {flags('feature')}`"], rounds
    record = f"epc review record {item} {flags('feature', rounds)}"
    last = f"round {len(rounds)} of the feature review"
    left = defects_left(rounds)
    if left:
        held.append(f"{last} holds defects {left_words(left)}: review the fixes in a round: run `{record}`, or "
                    + ruling_fix(item, len(rounds)))
    reviewed = last_heads(rounds).get(pull.repo.lower())
    if not pull.sha or not has_ref(primary, f"{pull.sha}^{{commit}}"):
        held.append(f"{primary} holds no head of {pull.head}, {short(pull.sha or '')}: run "
                    f"`git -C {shlex.quote(str(primary))} fetch origin`")
    elif reviewed is None or not worktree.is_ancestor(primary, reviewed, pull.sha):
        held.append(f"the head {short(pull.sha)} holds none of {last}'s range: run `{record}`")
    else:
        found = unreviewed(ws, pull, primary, reviewed)
        if found:
            held.append(f"commits past {last}: {', '.join(found)}: run `{record}`")
    return held, rounds
