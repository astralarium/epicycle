"""Posts feature files as feature issues, moves them and cancels them."""

from __future__ import annotations

import dataclasses
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Optional
from typing import TextIO

from epicycle import body
from epicycle import commit_message
from epicycle import config
from epicycle import epic
from epicycle import fields
from epicycle import items
from epicycle import layout
from epicycle import lock
from epicycle import membership
from epicycle import provider
from epicycle import tasks
from epicycle import tracking
from epicycle import worktree
from epicycle.git import git
from epicycle.git import has_commit
from epicycle.git import has_ref
from epicycle.git import task_branch
from epicycle.membership import key
from epicycle.tracking import title_branch

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Collection
    from collections.abc import Mapping
    from collections.abc import Sequence


USAGE = "epc plan add (<epic> [--before <issue>] | --backlog) (<file>... | --pr <pr>)"
MOVE_USAGE = "epc plan move <issue> (--epic <epic> [--before <issue>] | --backlog)"
EMPTY_BEFORE = "--before is empty; name a feature after it, or drop --before"
ISSUE_TYPE = "Feature"
BACKLOG = "Backlog"
TODO = "Todo"
KEPT = ("In progress", "In review")
# N in a task id #N.<k> becomes the issue number.
TASK_ID = re.compile(r"(?<![\w.])N\.(?=[0-9])")
# A task section's heading in a feature file.
TASK_HEADING = re.compile(
    rf"##\s+(?P<own>{fields.OWNER_REPO})?(?P<name>#N\.[0-9]+)\s+(?P<title>\S.*?)\s*"
)
# The collapsed opening of a task section, which a feature file may not hold.
FOLDED_TASK = re.compile(rf"<details><summary><b>(?:<code>)?(?:{fields.OWNER_REPO})?#N\.")
BACKTICKS = re.compile(r"`+")
# A Markdown heading of any level.
HEADED = re.compile(r" {0,3}#{1,6}\s")
SECTION = "## #N.<k> <title>"


@dataclass
class Plan:
    path: str  # the file, or the PR reference
    title: str
    body: str
    branch: str
    # the owner/repo to post in; "" until placed_in gives a file without one its default
    repo: str = ""
    kept: Optional[str] = None  # the section the task-id fill leaves unchanged
    # (the file's line number, entry) of each Waits for entry of a task section
    waits: list[tuple[int, str]] = dataclasses.field(default_factory=list)
    # branch -> the earlier plan `<branch>` task <k> names, set by with_siblings
    earlier: dict[str, Plan] = dataclasses.field(default_factory=dict)


def check_branch(branch: str, where: str | Path, fix: str = "name it <type>/<slug>") -> None:
    kind, _, slug = branch.partition("/")
    if kind not in commit_message.TYPES or not slug or any(char.isspace() for char in branch):
        raise items.Failure(
            f"{where}: its branch {branch} is outside <type>/<slug>; {fix}, the type one of "
            f"{', '.join(commit_message.TYPES)}"
        )


def task_headings(
    path: str | Path, lines: list[str], first: int
) -> list[tuple[int, re.Match[str]]]:
    """Returns (index, TASK_HEADING match) of each task section's heading.
    Refuses another heading whose first word is a task id, and a second section of one task.
    first: the file's line number of lines[0]."""
    out, seen = [], set()
    for index in body.unfenced(lines):
        line = lines[index]
        words = line.split(None, 2)
        first_word = words[1].strip("`") if HEADED.match(line) and len(words) > 1 else ""
        if not (TASK_ID.search(first_word) or re.search(fields.NAME, first_word)):
            continue
        found = TASK_HEADING.fullmatch(line)
        if not found:
            raise items.Failure(
                f"{path}:{first + index}: the heading {line.strip()!r} names a task id in another "
                f"form; write {SECTION}"
            )
        if found["name"] in seen:
            raise items.Failure(
                f"{path}:{first + index}: a second section of {found['name']}; give each task one "
                f"{SECTION}"
            )
        if fields.holds_status(found["title"]):
            raise items.Failure(
                f"{path}:{first + index}: the title {found['title']!r} {tasks.STATUS_IN_TITLE}"
            )
        seen.add(found["name"])
        out.append((index, found))
    return out


def without_own(lines: list[str], own: str) -> list[str]:
    """lines with each id <own>#N.<k> outside code as #N.<k>."""
    prefix = re.compile(rf"(?<![\w./-]){re.escape(own)}(?=#N\.[0-9])", re.IGNORECASE)
    out = list(lines)
    for index in body.unfenced(lines):
        out[index] = outside_spans(lines[index], lambda part: prefix.sub("", part))
    return out


def with_generated(text: str, headings: list[tuple[int, re.Match[str]]]) -> str:
    """Adds Needs attention, then Tasks with a Planned line for each of headings,
    ahead of text's first section."""
    lines = text.split("\n")
    cut = next(index for index in body.unfenced(lines) if body.HEADING.match(lines[index]))
    head = body.trimmed(lines[:cut])
    added = [
        f"## {body.NEEDS_ATTENTION}",
        "",
        body.EMPTY_NEEDS,
        "",
        f"## {tracking.TASKS}",
        "",
        *(
            fields.TaskLine(found["name"], found["title"], fields.PLANNED_STATUS).text()
            for _, found in headings
        ),
        "",
    ]
    return "\n".join([*head, "", *added, *lines[cut:]])


def with_blocks(text: str) -> str:
    """text with its Decisions and each task section collapsed."""
    lines = text.split("\n")
    starts = [index for index in body.unfenced(lines) if body.HEADING.match(lines[index])]
    parts = [body.trimmed(lines[: starts[0]])]
    for start, end in zip(starts, [*starts[1:], len(lines)]):
        name, found = body.title(lines[start]), TASK_HEADING.fullmatch(lines[start])
        if found:
            name = fields.section_name(found["name"], found["title"])
        if found or name == body.DECISIONS:
            parts.append(fields.collapsed(name, body.content(lines, (start, end))))
        else:
            parts.append(body.trimmed(lines[start:end]))
    return "\n".join([*body.blocks(*parts), ""])


def check_plain(path: str | Path, lines: list[str], first: int) -> None:
    """Refuses a collapsed Decisions or task section,
    and a section that leaves a fenced or <details> block open.
    first: the file's line number of lines[0]."""
    for index in body.unfenced(lines):
        task = FOLDED_TASK.match(lines[index])
        found = fields.COLLAPSED.fullmatch(lines[index])
        if task or found:
            form = SECTION if task or (found and found[2]) else f"## {body.DECISIONS}"
            raise items.Failure(
                f"{path}:{first + index}: the collapsed section {lines[index].strip()!r}; "
                f"write its opening as {form} and drop its </details> line"
            )
    starts = body.sections(lines)
    for start, end in zip(starts, [*starts[1:], len(lines)]):
        try:
            body.check_closed(lines[start:end], f"{path}:{first + start}: the section")
        except ValueError as error:
            raise items.Failure(str(error)) from None


def read_file(path: str | Path) -> Plan:
    """A file holds a title line, a blank line, then the body; the title names the branch.
    The body holds a Base line, Decisions and task sections; the plan's body gains
    the sections epc writes."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise items.Failure(f"{path}: {error.strerror}; name a feature file") from None
    lines = text.replace("\r\n", "\n").split("\n")
    title = lines[0].strip()
    if not title or len(lines) < 3 or lines[1].strip():
        raise items.Failure(
            f"{path}: open the file with its title line, then a blank line, then its body"
        )
    branch = title_branch(title)
    if branch is None:
        raise items.Failure(
            f"{path}: its title names no branch; open it with `<type>/<slug>`: <summary>"
        )
    check_branch(branch, path)
    text = "\n".join(lines[2:]).strip("\n") + "\n"
    first = next((number for number, line in enumerate(lines[2:], 3) if line), 3)
    held = text.split("\n")
    check_plain(path, held, first)
    base = base_index(text)
    if base is None:
        raise items.Failure(
            f"{path}: its body holds no Base line; add - Base: <feature or base branch>"
        )
    named = base_branch(text)
    if not fields.BRANCH_OR_ITEM.fullmatch(named):
        raise items.Failure(
            f"{path}:{first + base}: {held[base].strip()!r} names no base; write - Base: <branch> "
            "or - Base: <item>, with nothing after it"
        )
    for name in (body.NEEDS_ATTENTION, tracking.TASKS):
        span = body.section(held, name)
        if span is not None:
            raise items.Failure(
                f"{path}:{first + span[0]}: epc writes the {name} section; drop it, and give each "
                f"task a section {SECTION}"
            )
    headings = task_headings(path, held, first)
    if not headings:
        raise items.Failure(f"{path}: its body holds no task section; add {SECTION}")
    owners = {found["own"].lower(): found["own"] for _, found in headings if found["own"]}
    if len(owners) > 1:
        raise items.Failure(
            f"{path}: its task sections name the repos {', '.join(sorted(owners.values()))}; a feature "
            "is one repo: split it into a file per repo"
        )
    repo = next(iter(owners.values()), "")
    if repo:
        held = without_own(held, repo)
        text = "\n".join(held)
        headings = task_headings(path, held, first)
    starts = [index for index in body.unfenced(held) if body.HEADING.match(held[index])]
    ends = dict(zip(starts, [*starts[1:], len(held)]))
    waits = []
    for start, _ in headings:
        for at, entries in fields.waits_lines(tasks.unfenced_within(held, start + 1, ends[start])):
            waits += [(first + start + 1 + at, entry) for entry in entries]
    return Plan(str(path), title, with_generated(text, headings), branch, repo, waits=waits)


def with_siblings(plans: list[Plan]) -> list[Plan]:
    """Gives each plan, for each branch, the earlier plan `<branch>` task <k> names:
    the one of its own repo, else the only one of another repo.
    Refuses a Waits for entry that is then no task id."""
    out: list[Plan] = []
    for plan in plans:
        earlier = {}
        for branch in {other.branch for other in out}:
            found = [other for other in out if other.branch == branch]
            own = [other for other in found if other.repo == plan.repo]
            if own or len(found) == 1:
                earlier[branch] = (own or found)[0]
        for number, entry in plan.waits:
            sibling = fields.SIBLING.fullmatch(entry)
            if sibling and sibling[1] in earlier:
                continue
            found_id = fields.WAIT.fullmatch(TASK_ID.sub("1.", entry))
            # N stands for this file's issue number, which names no task of another repo.
            if not found_id or (
                TASK_ID.search(entry)
                and found_id["own"]
                and found_id["own"].lower() != plan.repo.lower()
            ):
                raise items.Failure(
                    f"{plan.path}:{number}: the Waits for entry {entry!r} is no task id; write "
                    f"{fields.NAME_FORM}, {fields.OWNED_FORM}, #N.<k> or `<branch>` task <k> of an "
                    "earlier file, with commas between them; drop the line for a task that waits for none"
                )
        out.append(dataclasses.replace(plan, earlier=earlier))
    return out


def placed_in(plans: list[Plan], cwd: str | Path) -> list[Plan]:
    """Gives each plan without a repo the repo a bare issue number would name from cwd."""
    placed, spelled = [], {}
    for plan in plans:
        repo = plan.repo
        if not repo:
            try:
                repo = items.default_repo(cwd)[1]
            except items.Failure as error:
                raise items.Failure(
                    f"{plan.path}: its task ids name no repo: {str(error).split('; ')[0]}; open each task "
                    "with ## <owner>/<repo>#N.<k> <title>, or run `epc plan add` in a checkout of its repo"
                ) from None
        # One spelling for each repo, which later comparisons read.
        placed.append(dataclasses.replace(plan, repo=spelled.setdefault(repo.lower(), repo)))
    return placed


def base_branch(text: str) -> str:
    """text must hold a Base line; returns what it names, as written."""
    index = base_index(text)
    assert index is not None
    named = fields.base_in(body.lines_of(text)[0][index])
    assert named is not None
    return named


def base_index(text: str) -> int | None:
    """None without a Base line."""
    lines = body.lines_of(text)[0]
    return next(
        (index for index in body.preamble(lines) if fields.BASE.fullmatch(lines[index])), None
    )


def rebased(text: str, posted: dict[str, int]) -> str:
    number = posted.get(base_branch(text))
    if number is None:
        return text
    lines = text.split("\n")
    index = base_index(text)
    assert index is not None
    lines[index] = fields.base_line(number)
    return "\n".join(lines)


def issue_text(plan: Plan, epic_ref: str | None, numbers: dict[tuple[str, str], int]) -> str:
    """Returns the body to post: each earlier plan's number fills `<branch>` task <k>
    outside fenced blocks and a Base naming its branch in the same repo; the Epic line is added.
    numbers: (owner/repo, branch) -> issue number."""
    text = plan.body
    free = set(body.unfenced(text.split("\n")))

    def task_id(found: re.Match[str]) -> str:
        earlier = plan.earlier.get(found[1])
        number = numbers.get((earlier.repo, earlier.branch)) if earlier else None
        if not earlier or number is None or text.count("\n", 0, found.start()) not in free:
            return found[0]
        own = "" if earlier.repo.lower() == plan.repo.lower() else earlier.repo
        return f"{own}#{number}.{found[2]}"

    # Collapsed once filled in: a summary line holds its code spans as <code>.
    filled_in = with_blocks(fields.SIBLING.sub(task_id, text))
    return with_epic(rebased(filled_in, same_repo(numbers, plan.repo)), epic_ref)


def outside_spans(line: str, edit: Callable[[str], str]) -> str:
    runs = list(BACKTICKS.finditer(line))
    out, done, at = [], 0, 0
    while at < len(runs):
        opening = runs[at]
        closing = next(
            (run for run in runs[at + 1 :] if len(run.group()) == len(opening.group())), None
        )
        if closing is None:
            at += 1
            continue
        out += [edit(line[done : opening.start()]), line[opening.start() : closing.end()]]
        done = closing.end()
        at = runs.index(closing) + 1
    return "".join(out) + edit(line[done:])


def filled(text: str, number: int, kept: str | None = None) -> str:
    """text with the issue's number for N, outside fenced blocks, code spans and the section kept.
    The ids epc writes as code, a section's opening and a task line, are filled too."""
    lines = text.split("\n")
    span = body.section(lines, kept) if kept else None
    free = [
        index for index in body.unfenced(lines) if span is None or not span[0] <= index < span[1]
    ]

    def fill_written(pattern: re.Pattern[str], index: int) -> None:
        if found := pattern.match(lines[index]):
            lines[index] = f"{found[1]}{number}{lines[index][found.end() :]}"

    for index in free:
        fill_written(fields.UNFILLED_OPENING, index)
    # Read after the openings, which end the Tasks section once filled.
    listed = body.section(lines, tracking.TASKS)
    for index in free:
        if listed and listed[0] < index < listed[1]:
            fill_written(fields.UNFILLED_LINE, index)
        # A collapsed section's summary holds its code spans as <code>.
        parts = fields.CODE_SPAN.split(lines[index])
        parts[::2] = [
            outside_spans(part, lambda held: TASK_ID.sub(f"{number}.", held)) for part in parts[::2]
        ]
        lines[index] = "".join(parts)
    return "\n".join(lines)


def with_epic(text: str, ref: str | None) -> str:
    """Replaces or adds the Epic line ahead of the first heading; ref None drops the line."""
    lines = text.split("\n")
    index = next((i for i in body.preamble(lines) if fields.EPIC.fullmatch(lines[i])), None)
    if ref is None:
        return text if index is None else "\n".join(lines[:index] + lines[index + 1 :])
    line = fields.epic_line(ref)
    if index is None:
        return "\n".join([line, *lines])
    lines[index] = line
    return "\n".join(lines)


def item_ref(text: str, repo: str) -> tuple[str, int]:
    """A bare number belongs to repo."""
    try:
        _, named, number = provider.parse_name(text)
    except ValueError as error:
        raise items.Failure(str(error)) from None
    return named or repo, number


def milestone_of(
    session: provider.Session,
    repo: str,
    ref: tuple[str, int],
    path: str,
    other: str = ", or move the file's tasks to a repo of the epic",
) -> provider.Milestone:
    """path: the item posting there; other: the refusal's fix besides opening the milestone."""
    found = [
        milestone
        for milestone in session.milestones(repo, "open")
        if key(ref) in map(key, epic.epics_named(milestone.description))
    ]
    if not found:
        raise items.Failure(
            f"{path}: {repo} has no open milestone naming {named(ref)}; open one whose "
            f"description holds Epic: {named(ref)}{other}"
        )
    return found[0]


def named(ref: tuple[str, int]) -> str:
    return f"{ref[0]}#{ref[1]}"


def short(repo: str, number: int, where: str) -> str:
    """Returns #<n> where repo is where, else owner/repo#<n>."""
    return f"#{number}" if repo == where else f"{repo}#{number}"


def fix_ref(names: dict[str, str | None] | None, ref: tuple[str, int]) -> str:
    """Returns the bare number in a workspace of one repo whose origin matches ref,
    else <owner>/<repo>#<n>."""
    served = list((names or {}).values())
    if len(served) == 1 and served[0] and served[0].lower() == ref[0].lower():
        return str(ref[1])
    return named(ref)


@dataclass
class Checked:
    milestones: dict[
        str, provider.Milestone | None
    ]  # owner/repo -> Milestone naming the epic; None in the backlog
    ahead: provider.Details | None  # Details of the --before sub-issue; None without --before
    placed: set[tuple[str, int]]  # keys of the epic's sub-issues
    earlier: dict[
        tuple[str, str], provider.Details
    ]  # (owner/repo, branch) -> Details of the issue posted before


def checked(
    session: provider.Session,
    place: tuple[str, int] | None,
    plans: list[Plan],
    before: tuple[str, int] | None,
    made: Collection[tuple[str, int]] = (),
) -> Checked:
    """Refuses a post the host or the plans rule out; place None: the backlog.
    made: the keys of the open feature issues that this run finishes, whatever they hold."""
    milestones, subs = {}, []
    if place is not None:
        epic.epic_issue(session, *place)
        for plan in plans:
            if plan.repo not in milestones:
                milestones[plan.repo] = milestone_of(session, plan.repo, place, plan.path)
        subs = session.sub_issues(*place)
    else:
        milestones = dict.fromkeys(plan.repo for plan in plans)
    placed = {sub.key for sub in subs}
    ahead = before and next((sub for sub in subs if sub.key == key(before)), None)
    for plan in plans:
        twin = next(
            (
                other
                for other in plans
                if (other.repo, other.branch) == (plan.repo, plan.branch) and other is not plan
            ),
            None,
        )
        if twin is not None:
            raise items.Failure(
                f"{plan.path} and {twin.path} each name {plan.branch} of {plan.repo}; drop one"
            )
    for plan in plans:
        base = base_branch(plan.body)
        homes = {other.repo for other in plans if other.branch == base}
        if homes and plan.repo not in homes:
            raise items.Failure(
                f"{plan.path}: its Base {base} is a feature of {sorted(homes)[0]}; name a feature "
                f"of {plan.repo} by its issue, #<n>, or {plan.repo}'s base branch"
            )
    held = {}
    for plan_repo in milestones:
        for issue in session.open_issues(plan_repo):
            if session.trusted(issue.repo, issue.author):
                held.setdefault((plan_repo, title_branch(issue.title)), []).append(issue)
    earlier, branches = {}, {}
    for plan in plans:
        epic_ref = place and short(*place, plan.repo)
        for issue in held.get((plan.repo, plan.branch), ()):
            if issue.key in made or posted_before(
                issue, plan, milestones[plan.repo], epic_ref, branches
            ):
                earlier[(plan.repo, plan.branch)] = issue
                branches[(plan.repo, plan.branch)] = issue.number
            else:
                raise items.Failure(
                    f"{plan.path}: {plan.branch} has the open feature issue {issue.reference}; "
                    "drop the file, or name another branch in its title"
                )
    # A --before item outside the sub-issues passes where each plan's issue is among them.
    if (
        before is not None
        and ahead is None
        and not all(
            (plan.repo, plan.branch) in earlier and earlier[(plan.repo, plan.branch)].key in placed
            for plan in plans
        )
    ):
        assert place is not None  # main refuses --before with --backlog
        raise items.Failure(
            f"--before {named(before)} names no sub-issue of {named(place)}; "
            "name one of its sub-issues"
        )
    return Checked(milestones, ahead, placed, earlier)


def same_repo(branches: dict[tuple[str, str], int], repo: str) -> dict[str, int]:
    """branches: (owner/repo, branch) -> issue number."""
    return {branch: number for (held, branch), number in branches.items() if held == repo}


def posted_before(
    issue: provider.Details,
    plan: Plan,
    milestone: provider.Milestone | None,
    epic_ref: str | None,
    branches: dict[tuple[str, str], int],
) -> bool:
    if issue.title != plan.title or issue.milestone != (milestone.title if milestone else ""):
        return False
    expected = issue_text(plan, epic_ref, branches)
    return (
        filled(issue.body.replace("\r\n", "\n"), issue.number, plan.kept).rstrip()
        == filled(expected, issue.number, plan.kept).rstrip()
    )


def put_status(
    session: provider.Session, issue: provider.Details, status: str, rerun: list[str], out: TextIO
) -> None:
    """A failure prints a line naming the rerun."""
    try:
        session.set_status(issue, status)
    except provider.HostError as error:
        print(
            f"{issue.reference}: its status {status} went unwritten: {error}; run `{shlex.join(rerun)}` again",
            file=out,
        )


def refresh_epic(
    session: provider.Session, ref: tuple[str, int], repos: list[str], out: TextIO
) -> None:
    """Refreshes the epic where this orchestrator leads it.
    Else prints whose it is, and for an item that is no epic why."""
    try:
        epic.refresh(session, *ref, repos, out)
    except (tracking.Owned, epic.Misdirected) as error:
        print(error, file=out)


def post(
    session: provider.Session,
    place: tuple[str, int] | None,
    plans: list[Plan],
    before: tuple[str, int] | None,
    repos: list[str],
    rerun: list[str],
    out: TextIO = sys.stdout,
    made: Collection[tuple[str, int]] = (),
) -> list[provider.Details]:
    """Posts plans as sub-issues of place (None: the backlog),
    then refreshes the epic (refresh_epic).
    Each issue's body is issue_text's; the issue number fills its task ids.
    A rerun completes a failed post; a failure names each step left and the rerun.
    tracking.Owned stops the post with its own message.
    The caller holds the plans' repos, so a second post finds this one's issues.
    Returns the issues posted."""
    found = checked(session, place, plans, before, made)
    epic_name = place and named(place)
    where = f"its place among {epic_name}'s sub-issues"
    posted, branches = [], {}
    # reference -> steps still to do, in order.
    todo = {}
    failing = ""
    try:
        for plan in plans:
            milestone = found.milestones[plan.repo]
            issue = found.earlier.get((plan.repo, plan.branch))
            if issue is None:
                failing = f"posting {plan.path}"
                text = issue_text(plan, place and short(*place, plan.repo), branches)
                issue = session.create_issue(
                    plan.repo,
                    plan.title,
                    text,
                    ISSUE_TYPE,
                    milestone.number if milestone else None,
                )
            posted.append(issue)
            branches[(plan.repo, plan.branch)] = issue.number
            steps = todo[issue.reference] = [
                "its task ids",
                *(
                    [where]
                    if place
                    and (
                        issue.key not in found.placed
                        or found.ahead is not None
                        and found.ahead.key != issue.key
                    )
                    else []
                ),
            ]
            failing = f"{issue.reference}: {steps[0]}"
            session.edit_body(
                plan.repo, issue.number, lambda held: filled(held, issue.number, plan.kept)
            )
            steps.pop(0)
            if steps:
                failing = f"{issue.reference}: {steps[0]}"
                assert place is not None  # a step past the first is the place's
                if issue.key in found.placed:
                    assert found.ahead is not None  # else it has its place
                    session.move_sub_issue(*place, issue, before_id=found.ahead.id)
                else:
                    session.add_sub_issue(*place, issue, found.ahead)
                steps.pop(0)
            if milestone and not issue.milestone:
                failing = f"{issue.reference}: its milestone"
                session.set_milestone(plan.repo, issue.number, milestone.number)
            if place is None and not (issue.key in made and issue.status):
                put_status(session, issue, BACKLOG, rerun, out)
            print(f"{issue.reference} posted: {plan.title}", file=out)
        if place is not None:
            todo[named(place)] = [f"its lists: run `epc epic refresh {named(place)}`"]
            failing = f"{epic_name}: its lists"
            refresh_epic(session, place, repos, out)
    except tracking.Owned:
        raise
    except (provider.HostError, items.Failure) as error:
        parts = [
            f"{reference} lacks {', '.join(steps)}" for reference, steps in todo.items() if steps
        ]
        left = [plan.path for plan in plans[len(posted) :]]
        if left:
            parts.append(f"files left {', '.join(left)}")
        done = ", ".join(issue.reference for issue in posted) or "none"
        raise items.Failure(
            f"{failing} failed: {error}; posted {done}; still to do: {'; '.join(parts)}; "
            f"run `{shlex.join(rerun)}` again"
        ) from None
    return posted


def open_features(
    ws: layout.Workspace, based: tracking.Based, titled: tracking.Titled, bases: Mapping[str, str]
) -> None:
    """Posts a feature issue of one task for the branch of based in each repo that lacks one,
    and gives it to based;
    an issue the branch has gains what a stopped run left out.
    bases: repo -> the base branch, of each repo of the command."""
    branch, title = based.branch, tasks.title_of(titled.title)
    section = tasks.section_text(titled.file) if titled.file is not None else []
    issues = {repo: based.lacking.get(repo) or based.found[repo][0] for repo in bases}
    names = {repo: tracking.served(ws, repo)[1] for repo in bases}
    session = next(iter(issues.values())).session
    place = item_ref(titled.epic, next(iter(names.values()))) if titled.epic is not None else None
    plans = []
    for repo, own in names.items():
        text = [based.base_line(issues[repo], own, bases[repo]), "", f"## #N.1 {title}", *section]
        opening = with_generated("\n".join(text), task_headings(branch, text, 1))
        plans.append(Plan(branch, f"`{branch}`: {title}", opening, branch, own))
    made = [issue for _, issue, _ in based.found.values()]
    for issue in made:
        if place is None:
            break
        milestone = milestone_of(session, issue.repo, place, branch, "").title
        if issue.milestone not in ("", milestone) or key(issue.parent or place) != key(place):
            raise items.Failure(
                f"{issue.reference} has another place than {named(place)}; run "
                f"`epc plan move {issue.reference} --epic {named(place)}`, then `{based.rerun}` again"
            )
    with lock.alone("repo", *names.values()):
        for repo in based.lacking:
            if tracking.Issues(session, [names[repo]]).feature(branch, names[repo]):
                raise items.Failure(
                    f"another command opened the issue of {branch}; run `{based.rerun}` again"
                )
        posted = post(
            session,
            place,
            plans,
            None,
            epic.workspace_repos(ws.root, session.host),
            shlex.split(based.rerun),
            made=[issue.key for issue in made],
        )
    for repo, issue in zip(bases, posted):
        if repo in based.lacking:
            based.found[repo] = based.lacking[repo], issue, True


@dataclass
class Patch:
    pull: provider.Details  # Details of the PR
    name: str  # the repo's name in the workspace
    commit: str  # the patch's task commit, twelve hex digits
    made: (
        provider.Details | None
    )  # the open feature issue an earlier run made from the PR; None before
    decisions: tuple[
        dict[str, str], list[str]
    ]  # Decisions of the PR, as body.held_decisions reads them
    owner: Optional[str] = None  # name in the Owner line of the issue to open (patch_owner); None


def task_commit(ws: layout.Workspace, name: str, pull: provider.Details, rerun: list[str]) -> str:
    """Fetches origin where the checkout lacks the head; refuses a patch without a task commit.
    Returns twelve hex digits.
    rerun: the command to run again once origin holds the head."""
    primary, task = layout.path(ws, name), tracking.patch_task(name)
    if not has_commit(primary, pull.sha):
        git("fetch", "-q", "origin", cwd=primary)
    if not has_commit(primary, pull.sha):
        raise items.Failure(
            f"{pull.reference}: its head {pull.sha[:12]} is missing from origin of {name}; "
            f"run `{shlex.join(rerun)}` again once origin holds that commit"
        )
    base = tracking.base_ref(primary, name, pull.base)
    found = [
        commit
        for held, commit, _ in tracking.task_commits(ws, name, base, pull.head, pull.sha)
        if held == task
    ]
    if not found:
        raise items.Failure(
            f"{pull.reference} holds no commit of {task} past {pull.base}; run "
            f"`{tracking.finish_command(task, pull.head, tracking.MESSAGE, None)}`"
        )
    return found[-1][:12]


def made_from(issue: provider.Details, commit: str) -> bool:
    # A post that stopped short leaves N in the line.
    held = filled(issue.body.replace("\r\n", "\n"), issue.number, body.DECISIONS)
    entry = tracking.named_lines(held.split("\n")).get(f"#{issue.number}.1")
    return entry is not None and entry[1].status == commit


def patch_of(
    session: provider.Session,
    ws: layout.Workspace,
    names: dict[str, str | None],
    ref: tuple[str, int],
    rerun: list[str],
) -> Patch:
    """Refuses a PR that --pr cannot take.
    rerun: the command that runs --pr again."""
    pull = session.details(*ref)
    if pull.kind != "pr":
        raise items.Failure(f"{pull.reference} is an issue; --pr takes a patch's open PR")
    if not session.trusted(pull.repo, pull.author):
        raise items.Failure(
            f"{pull.reference} {'pr (fork)' if pull.fork else 'pr'} {pull.state} {pull.author}: "
            "opened by an author outside the core trust level; epc takes no branch from that PR"
        )
    if pull.fork:
        raise items.Failure(
            f"{pull.reference} is a fork's PR; --pr takes a PR of a branch of {pull.repo}"
        )
    if pull.state not in ("open", "draft"):
        raise items.Failure(f"{pull.reference} is {pull.state}; --pr takes a patch's open PR")
    check_branch(pull.head, pull.reference, "open the patch's PR from a <type>/<slug> branch")
    name = next(
        (held for held, own in names.items() if own and own.lower() == pull.repo.lower()), None
    )
    if name is None:
        raise items.Failure(
            f"the workspace holds no repo whose origin is {pull.repo}; run `epc repo add <url>`"
        )
    worktree.chosen_repos(ws, [name], ws.root)
    task = tracking.patch_task(name)
    if pull.head in worktree.task_features(ws, name, task):
        raise items.Failure(
            f"a task folder holds {task} of {pull.head}; run "
            f"`{tracking.finish_command(task, pull.head, tracking.MESSAGE, None)}` first"
        )
    try:
        decisions = body.held_decisions(pull.body)
    except ValueError as error:
        raise items.Failure(f"{pull.reference}: {error}") from None
    commit = task_commit(ws, name, pull, rerun)
    issue = tracking.Issues(session, [pull.repo]).feature(pull.head, pull.repo)
    held = membership.feature_named(pull)
    if held is not None and (issue is None or key(held) != issue.key):
        issue_ref = short(*held, pull.repo)
        raise items.Failure(
            f"{pull.reference} names the feature issue {issue_ref} in its Closes line; drop its Closes line, "
            f"or reopen {issue_ref}"
        )
    if issue is not None and not made_from(issue, commit):
        finish = f"`{tracking.finish_command(task, pull.head, None, None)}`"
        if not has_ref(layout.path(ws, name), f"refs/heads/{pull.head}"):
            take = tracking.add_command(ws, name, pull.head, take=True)
            fix = f"at the user's word run `{take}`, then {finish}"
        else:
            fix = f"run {finish}"
        raise items.Failure(
            f"{pull.head} has the feature issue {issue.reference}; {fix}, which writes "
            f"{pull.reference}'s Closes line"
        )
    return Patch(pull, name, commit, issue, decisions)


def patch_owner(
    session: provider.Session, ws: layout.Workspace, patch: Patch, out: TextIO
) -> str | None:
    """Returns None unless the agents' app is set and the workspace holds the PR's branch.
    An unread bot warns."""
    pull = patch.pull
    if not session.app() or not has_ref(layout.path(ws, patch.name), f"refs/heads/{pull.head}"):
        return None
    try:
        return tracking.claim_name(session)
    except provider.HostError as error:
        args = shlex.join([pull.head, *(["--repo", patch.name] if len(ws.repos) > 1 else [])])
        steps = worktree.add_steps(ws, patch.name, pull.head, args)
        word = "" if steps == [f"epc feature start {args}"] else "at the user's word "
        print(
            f"{pull.reference}: the agents' bot went unread: {error}; its feature issue opens without an Owner "
            f"line; {word}run {worktree.run_steps(steps)} to write the line",
            file=out,
            flush=True,
        )
        return None


def without_decisions(text: str) -> str:
    lines, newline = body.lines_of(text)
    span = body.section(lines, body.DECISIONS)
    if span is None:
        return text
    head, tail = body.trimmed(lines[: span[0]]), body.trimmed(lines[span[1] :])
    out = head + ([""] if head and tail else []) + tail
    return newline.join(out) + (newline if text.endswith(newline) else "")


def patch_plan(patch: Patch) -> Plan:
    """Title "`<branch>`: <summary>"; body: Base line, a `## Tasks` line for the task commit,
    the PR's Decisions."""
    pull = patch.pull
    title = (
        pull.title[len(provider.DRAFT_PREFIX) :]
        if pull.title.startswith(provider.DRAFT_PREFIX)
        else pull.title
    )
    summary = tracking.summary(title)
    if fields.holds_status(summary):
        raise items.Failure(f"{pull.reference}: the title {summary!r} {tasks.STATUS_IN_TITLE}")
    lines = body.lines_of(pull.body)[0]
    span = body.section(lines, body.DECISIONS)
    held = body.content(lines, span) if span else []
    try:
        body.check_closed(held, f"{pull.reference}: the {body.DECISIONS} section")
    except ValueError as error:
        raise items.Failure(str(error)) from None
    text = "\n".join(
        [
            fields.base_line(pull.base),
            "",
            f"## {tracking.TASKS}",
            "",
            fields.TaskLine("#N.1", summary, patch.commit).text(),
            *(["", f"## {body.DECISIONS}", "", *held] if held else []),
            "",
        ]
    )
    if patch.owner is not None:
        text = tracking.with_owner(text, patch.owner)
    return Plan(
        pull.reference,
        f"`{pull.head}`: {summary}",
        text,
        pull.head,
        pull.repo,
        body.DECISIONS,
    )


def made_place(
    session: provider.Session,
    patch: Patch,
    place: tuple[str, int] | None,
    names: dict[str, str | None] | None,
    pull_fix: str,
    rerun: list[str],
) -> None:
    """Refuses a rerun whose feature issue has another parent, or a milestone other than place's.
    An issue without a parent passes: its post may have stopped before the sub-issue write."""
    issue = patch.made
    assert issue is not None
    held = issue.parent
    milestone = (
        milestone_of(session, issue.repo, place, patch.pull.reference).title if place else ""
    )
    elsewhere = held is not None and (place is None or key(held) != key(place))
    if not elsewhere and issue.milestone == milestone:
        return
    again = f"then run `{shlex.join(rerun)}` again"
    if elsewhere and tracking.epic_of(session, issue) is None:
        assert held is not None
        holds = f"is a sub-issue of {named(held)}, which is no epic"
        fix = f"remove that link on the host, {again}"
    elif elsewhere:
        assert held is not None
        holds = f"is a sub-issue of {named(held)}"
        fix = f"run `epc plan add {fix_ref(names, held)} --pr {pull_fix}`"
    elif held is not None:
        holds = f"holds the milestone {issue.milestone or 'none'}"
        fix = f"set its milestone to {milestone}, {again}"
    elif issue.milestone:
        holds = f"holds the milestone {issue.milestone}"
        fix = (
            f"run `epc plan add <epic> --pr {pull_fix}`, <epic> one that milestone names, "
            f"or clear the milestone, {again}"
        )
    else:
        holds = "holds no milestone"
        fix = f"run `epc plan add --backlog --pr {pull_fix}`"
    raise items.Failure(
        f"{issue.reference}, the feature issue made from {patch.pull.reference}, {holds}; {fix}"
    )


def pull_lines(text: str, number: int, epic_lines: list[str]) -> str:
    """Returns the PR body opening with `- Closes #<number>`,
    with epic_lines replacing the Epic line and the Decisions dropped."""
    text = tracking.with_line(text, fields.CLOSES, fields.closes_line(number), first=True)
    lines, newline = body.lines_of(text)
    held = {index for index in body.preamble(lines) if fields.EPIC.fullmatch(lines[index])}
    kept = [line for index, line in enumerate(lines) if index not in held]
    at = next((i for i, line in enumerate(kept) if not fields.closes_in(line)), len(kept))
    return without_decisions(newline.join(kept[:at] + epic_lines + kept[at:]))


def moved(
    session: provider.Session,
    patch: Patch,
    issue: provider.Details,
    place: tuple[str, int] | None,
    rerun: list[str],
    item: str,
    out: TextIO,
) -> None:
    """Copies each PR Decision the issue lacks onto the issue;
    refuses a name both hold with different text, and an unnamed Decision the issue lacks.
    Then gives the PR the Closes line and the Epic line of place, dropping its Decisions.
    A rerun finishes the move.
    item: issue as a fix names it."""
    pull = patch.pull
    given, loose = patch.decisions

    def merged(text: str) -> str:
        try:
            held, held_loose = body.held_decisions(text)
        except ValueError as error:
            raise items.Failure(
                f"{issue.reference}: {error}, then run `{shlex.join(rerun)}` again"
            ) from None
        for line in loose:
            if line not in held_loose:
                raise items.Failure(
                    f"{pull.reference} holds the unnamed Decision {line.splitlines()[0]!r}, which "
                    f"{issue.reference} lacks; run `epc issue decide {item} "
                    f"<name> --file <file>`, drop it from the PR, then run `{shlex.join(rerun)}` again"
                )
        for name, decision in given.items():
            if name not in held:
                try:
                    text = body.put_decision(text, name, decision, collapse=True)
                except ValueError as error:
                    raise items.Failure(
                        f"{issue.reference}: {error}, then run `{shlex.join(rerun)}` again"
                    ) from None
            elif body.decision_lines(name, held[name]) != body.decision_lines(name, decision):
                raise items.Failure(
                    f"{pull.reference} and {issue.reference} each hold the Decision {name}, with other "
                    f"text; to keep the PR's, run `epc issue decide {item} {shlex.quote(name)} "
                    f"--file <file>`, then `{shlex.join(rerun)}`"
                )
        lines, newline = body.lines_of(text)
        epic_ref = place and short(*place, issue.repo)
        return with_epic("\n".join(lines), epic_ref).replace("\n", newline)

    step = f"{issue.reference}: the Decisions of {pull.reference}"
    try:
        session.edit_body(issue.repo, issue.number, merged)
        step = f"{pull.reference}: its Closes line"
        epic_lines = tracking.epic_line(pull.repo, place)
        wrote = session.edit_body(
            pull.repo, pull.number, lambda text: pull_lines(text, issue.number, epic_lines)
        )
    except provider.HostError as error:
        raise items.Failure(
            f"{step} failed: {error}; posted {issue.reference}; run `{shlex.join(rerun)}` again"
        ) from None
    print(f"{pull.reference} Closes #{issue.number}" + ("" if wrote else ", already"), file=out)


def check_patches(
    session: provider.Session,
    ws: layout.Workspace,
    names: dict[str, str | None] | None,
    plans: list[Plan],
    head: list[str],
) -> None:
    """Refuses a plan whose branch holds the repo's patch task, open or with a task commit
    and no feature issue.
    head: the post command."""
    issues = tracking.Issues(session, sorted({plan.repo for plan in plans}))
    for plan in plans:
        name = held_repo(names, plan.repo)
        if name is None:
            continue
        task = tracking.patch_task(name)
        if (layout.path(ws, name, plan.branch, task) / ".git").exists():
            raise items.Failure(
                f"{plan.path}: {plan.branch} holds the open patch task {task}; run "
                f"`{tracking.finish_command(task, plan.branch, tracking.MESSAGE)}`, then "
                f"`{shlex.join(head)} --pr <pr>`"
            )
        if issues.feature(plan.branch, plan.repo) is None and tracking.patch_squashed(
            issues, ws, name, plan.branch
        ):
            fix = tracking.patch_fix(ws, name, plan.branch, squashed=True, held=False)
            raise items.Failure(
                f"{plan.path}: {plan.branch} holds the patch task {task}; "
                + fix.replace("epc plan add <epic>", shlex.join(head))
            )


def main(
    text: str | None,
    before: str | None,
    files: list[str],
    backlog: bool = False,
    pull: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    """text: the epic, or with backlog the first file.
    pull: the patch PR of --pr; posts its feature issue in place of files."""
    if backlog and text is not None:
        if worktree.item_of(text) is not None:
            raise items.Failure(f"--backlog posts outside an epic; drop the epic {text}: {USAGE}")
        text, files = None, [text, *files]
    if not backlog and (text is None or worktree.item_of(text) is None):
        raise items.Failure(f"name the epic, or pass --backlog: {USAGE}")
    if backlog and before is not None:
        raise items.Failure(
            "--before places features among an epic's sub-issues; drop --before, or name the epic in "
            "place of --backlog"
        )
    if pull is not None and files:
        raise items.Failure(f"--pr takes no file; post the files in a run of their own: {USAGE}")
    if pull is None and not files:
        raise items.Failure(f"name the feature files, or --pr <pr>: {USAGE}")
    if before == "":
        raise items.Failure(EMPTY_BEFORE)
    place = None
    host = provider.PROVIDERS[0]
    if text is not None:
        host, repo, number = items.resolve(text, None, cwd)
        place = (repo, number)
    ahead = item_ref(before, place[0]) if before is not None and place else None
    root = layout.find_workspace(Path(cwd))
    names = epic.workspace_names(root, host)
    head = [
        "epc",
        "plan",
        "add",
        *([fix_ref(names, place)] if place else ["--backlog"]),
        *(["--before", fix_ref(names, ahead)] if ahead else []),
    ]
    try:
        if pull is None:
            read = [read_file(path) for path in files]
            plans = with_siblings(placed_in(read, cwd))
            session = provider.session_of(host, cwd)
            if root is not None:
                check_patches(session, config.load_workspace(root), names, plans, head)
            with lock.alone("repo", *(plan.repo for plan in plans)):
                post(session, place, plans, ahead, epic.served_repos(names), [*head, *files], out)
            return 0
        _, pull_repo, pull_number = items.resolve(pull, None, cwd)
        if root is None:
            raise items.Failure(
                "--pr takes a PR of a workspace's repo; run `epc plan add` inside the workspace"
            )
        session = provider.session_of(host, cwd)
        ws = config.load_workspace(root)
        pull_fix = fix_ref(names, (pull_repo, pull_number))
        rerun = [*head, "--pr", pull_fix]
        assert names is not None  # root holds a workspace
        patch = patch_of(session, ws, names, (pull_repo, pull_number), rerun)
        if patch.made is not None:
            made_place(session, patch, place, names, pull_fix, rerun)
        else:
            patch.owner = patch_owner(session, ws, patch, out)
        planned = patch_plan(patch)
        with lock.alone("repo", planned.repo):
            issue = post(
                session,
                place,
                [planned],
                ahead,
                epic.served_repos(names),
                rerun,
                out,
                (patch.made.key,) if patch.made is not None else (),
            )[0]
        moved(session, patch, issue, place, rerun, fix_ref(names, (issue.repo, issue.number)), out)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    return 0


@dataclass
class Moving:
    left: tuple[str, int] | None  # (owner/repo, number) of the epic left
    milestone: provider.Milestone | None  # the Milestone to join; None in the backlog
    subs: list[provider.Details]  # Details of the epic's sub-issues; empty in the backlog
    ahead: provider.Details | None  # Details of the --before sub-issue; None for last
    base: Optional[str]  # the branch the Base line takes; None keeps it
    status: str


def feature_of(
    session: provider.Session,
    ref: tuple[str, int],
    names: dict[str, str | None] | None,
    rerun: list[str],
) -> tuple[provider.Details, str]:
    """Returns (Details, the branch the title names); refuses a PR, and a title naming no branch.
    rerun: the command, whose fourth word names ref."""
    issue = session.details(*ref)
    if not session.trusted(issue.repo, issue.author):
        raise items.Failure(
            f"{issue.reference} {issue.kind} {issue.state} {issue.author}: opened by an author outside "
            "the core trust level; name a feature issue you or a writer opened"
        )
    if issue.kind != "issue":
        held = tracking.pull_feature(session, issue)
        if held is None:
            again = [*rerun[:3], tracking.Placeholder("<issue>"), *rerun[4:]]
            raise items.Failure(tracking.no_feature(session, issue, tracking.quoted(again)))
        raise items.Failure(
            f"{issue.reference} is a PR; name its feature issue: "
            + fix_ref(names, (held.repo, held.number))
        )
    branch = title_branch(issue.title)
    if branch is None:
        raise items.Failure(
            f'the title of {issue.reference} names no branch; title it "`<type>/<slug>`: <summary>"'
        )
    return issue, branch


def base_key(session: provider.Session, issue: provider.Details) -> tuple[str, int] | None:
    """Returns None for a base branch or no Base line."""
    if base_index(issue.body) is None:
        return None
    text = base_branch(issue.body)
    ref = membership.reference(text, issue.repo)
    if ref is not None:
        return key(ref)
    found = tracking.Issues(session, [issue.repo]).feature(text, issue.repo)
    return found.key if found else None


def check_open_pull(session: provider.Session, issue: provider.Details, branch: str) -> None:
    """A move calls it where the Base or the epic changes; a cancel always calls it."""
    pull = next(
        (
            pull
            for pull in session.head_pulls(issue.repo, branch, "open")
            if session.trusted_open(pull)
        ),
        None,
    )
    if pull is not None:
        raise items.Failure(
            f"{pull.reference}, the PR of {branch}, is open; run "
            f"`gh pr close {pull.number} -R {pull.repo}` first"
        )


def dependents_of(
    session: provider.Session, issue: provider.Details, branch: str
) -> list[provider.Details]:
    """Returns the open features whose Base line names the issue or the branch,
    in the sub-issue order of the issue's epic, the rest after."""
    found = []
    for other in tracking.Issues(session, [issue.repo]).features():
        if other.key == issue.key or base_index(other.body) is None:
            continue
        text = base_branch(other.body)
        ref = membership.reference(text, other.repo)
        if (key(ref) == issue.key) if ref else text == branch:
            found.append(other)
    if found:
        held = tracking.epic_of(session, issue)
        order = [sub.key for sub in session.sub_issues(*held)] if held else []
        found.sort(key=lambda other: order.index(other.key) if other.key in order else len(order))
    return found


def check_dependents(
    session: provider.Session,
    issue: provider.Details,
    dependents: Sequence[provider.Details],
    names: dict[str, str | None] | None,
    place: tuple[str, int] | None,
    cancelling: bool = False,
) -> None:
    if not dependents:
        return
    one = len(dependents) == 1
    where = f"--epic {fix_ref(names, place)}" if place else "--backlog"
    fixes = "run " + ", then ".join(
        f"`epc plan move {fix_ref(names, (other.repo, other.number))} {where}`"
        for other in dependents
    )
    if cancelling:
        fixes += ", or run " + ", then ".join(
            f"`epc plan cancel {fix_ref(names, (other.repo, other.number))} --reason <text>`"
            for other in dependents
        )
    default = session.default_branch(issue.repo)
    stacked = ", ".join(other.reference for other in dependents)
    raise items.Failure(
        f"the Base {'line' if one else 'lines'} of {stacked} {'names' if one else 'name'} "
        f"{issue.reference}; unstack {'the feature' if one else 'each feature'} first, "
        f"{'its Base' if one else 'their Bases'} becoming {default}: {fixes}"
    )


def moving(
    session: provider.Session,
    issue: provider.Details,
    place: tuple[str, int] | None,
    before: tuple[str, int] | None,
    dependents: Sequence[provider.Details] = (),
    names: dict[str, str | None] | None = None,
) -> Moving:
    """dependents: the open features whose Base line names the issue."""
    held = tracking.epic_of(session, issue)
    within = place is not None and held is not None and key(held) == key(place)
    left = None if within else held
    base = None if within else session.default_branch(issue.repo)
    if place is None:
        check_dependents(session, issue, dependents, names, None)
        return Moving(left, None, [], None, base, BACKLOG)
    if key(place) == issue.key:
        raise items.Failure(f"--epic {named(place)} names the feature it moves; name its epic")
    target = epic.epic_issue(session, *place)
    milestone = milestone_of(session, issue.repo, place, issue.reference, "")
    subs = session.sub_issues(*place)
    if not within:
        joined = {sub.key for sub in subs}
        check_dependents(
            session, issue, [other for other in dependents if other.key not in joined], names, place
        )
    ahead = None
    if before is not None:
        ahead = next((sub for sub in subs if sub.key == key(before) != issue.key), None)
        if ahead is None:
            raise items.Failure(
                f"--before {named(before)} names no other sub-issue of {named(place)}; name one of "
                f"its sub-issues besides {issue.reference}"
            )
    order = [sub.key for sub in subs if sub.key != issue.key]
    order.insert(order.index(ahead.key) if ahead else len(order), issue.key)
    based = base_key(session, issue) if within else None
    if based is not None and based in order and order.index(based) > order.index(issue.key):
        assert before is not None  # a move to last puts no Base behind
        raise items.Failure(
            f"--before {named(before)} places {issue.reference} ahead of its Base {named(based)} among "
            f"{named(place)}'s sub-issues; name a sub-issue after {named(based)}, or drop --before"
        )
    behind = sorted(
        (other for other in dependents if other.key in order[: order.index(issue.key)]),
        key=lambda other: order.index(other.key),
    )
    if behind:
        first = behind[0]
        placing = f"--before {named(before)}" if before else "a move to last"
        whose = "whose Base line names" if len(behind) == 1 else "whose Base lines name"
        stacked = ", ".join(other.reference for other in behind)
        said = (
            f"{placing} places {issue.reference} after {stacked}, {whose} {issue.reference}, among "
            f"{named(place)}'s sub-issues"
        )
        first_ref = fix_ref(names, (first.repo, first.number))
        if based is not None and based in order and order.index(first.key) < order.index(based):
            raise items.Failure(
                f"{said}, {first.reference} ahead of {issue.reference}'s Base {named(based)}; run "
                f"`epc plan move {first_ref} --epic {fix_ref(names, place)}`"
            )
        raise items.Failure(
            f"{said}; run `epc plan move {fix_ref(names, (issue.repo, issue.number))} "
            f"--epic {fix_ref(names, place)} --before {first_ref}`"
        )
    status = BACKLOG if target.status == BACKLOG else TODO
    if within and issue.status in KEPT:
        status = issue.status
    return Moving(left, milestone, subs, ahead, base, status)


def in_place(
    subs: list[provider.Details], issue: provider.Details, ahead: provider.Details | None
) -> bool:
    keys = [sub.key for sub in subs]
    if issue.key not in keys:
        return False
    at = keys.index(issue.key) + 1
    return keys[at : at + 1] == [ahead.key] if ahead else at == len(keys)


def moved_body(text: str, epic_ref: str | None, base: str | None) -> str:
    """epic_ref None, a move to the backlog, drops the Epic line and the Owner line."""
    if epic_ref is None:
        text = tracking.without_owner(text)
    lines, newline = body.lines_of(text)
    text = with_epic("\n".join(lines), epic_ref)
    index = base_index(text)
    if base is not None and (index is None or base_branch(text) != base):
        line = fields.base_line(base)
        if index is None:
            text = tracking.with_line(text, fields.BASE, line)
        else:
            held = text.split("\n")
            held[index] = line
            text = "\n".join(held)
    return text.replace("\n", newline)


def write_move(
    session: provider.Session,
    issue: provider.Details,
    place: tuple[str, int] | None,
    found: Moving,
    names: dict[str, str | None] | None,
    rerun: list[str],
    out: TextIO,
) -> None:
    """A rerun finishes a failed write.
    A failure names its step, the rerun and each epic left to refresh;
    tracking.Owned stops the write with its own message."""
    refreshed, step = [], "its Epic and Base lines"
    try:
        session.edit_body(
            issue.repo,
            issue.number,
            lambda text: moved_body(text, place and short(*place, issue.repo), found.base),
        )
        step = "its milestone"
        if found.milestone is None and issue.milestone:
            session.clear_milestone(issue.repo, issue.number)
        elif found.milestone is not None and issue.milestone != found.milestone.title:
            session.set_milestone(issue.repo, issue.number, found.milestone.number)
        put_status(session, issue, found.status, rerun, out)
        step = "its sub-issue"
        if issue.parent and (place is None or key(issue.parent) != key(place)):
            session.remove_sub_issue(*issue.parent, issue)
        if place is not None and not in_place(found.subs, issue, found.ahead):
            if issue.key not in {sub.key for sub in found.subs}:
                session.add_sub_issue(*place, issue, found.ahead)
            elif found.ahead is not None:
                session.move_sub_issue(*place, issue, before_id=found.ahead.id)
            else:
                session.move_sub_issue(*place, issue, after_id=found.subs[-1].id)
        for ref in filter(None, (found.left, place)):
            step = f"the lists of {named(ref)}"
            refresh_epic(session, ref, epic.served_repos(names), out)
            refreshed.append(ref)
    except tracking.Owned:
        raise
    except (provider.HostError, items.Failure) as error:
        later = (
            f", then `epc epic refresh {fix_ref(names, found.left)}`"
            if found.left and found.left not in refreshed
            else ""
        )
        raise items.Failure(
            f"{issue.reference}: {step} failed: {error}; run `{shlex.join(rerun)}` again{later}"
        ) from None


def check_local(ws: layout.Workspace, name: str, branch: str) -> None:
    primary = layout.path(ws, name)
    if not (primary / ".git").exists():
        return
    prefix = task_branch(branch, "")
    found = sorted(
        (
            entry
            for entry in worktree.worktrees(primary)
            if entry.branch == branch or (entry.branch or "").startswith(prefix)
        ),
        key=lambda entry: entry.branch == branch,
    )
    if not found:
        return
    fixes = []
    for entry in found:
        if entry.branch != branch:
            assert entry.branch is not None  # it opens with prefix
            folder = entry.branch[len(prefix) :]
            task = layout.folder_task(folder)
            if folder == worktree.MERGE_TASK:
                fixes.append(worktree.abort_fix(branch))
            elif task is not None:
                fixes.append(
                    f"epc worktree remove {task}"
                    + (f" {shlex.quote(branch)}" if task.patch else "")
                )
    fixes += [f"epc worktree remove {shlex.quote(branch)}"] * any(
        entry.branch == branch for entry in found
    )
    paths = ", ".join(entry.path for entry in found)
    raise items.Failure(
        f"{paths} {'holds' if len(found) == 1 else 'hold'} {branch} or its tasks; first run "
        + ", then ".join(f"`{fix}`" for fix in fixes)
    )


def held_repo(names: dict[str, str | None] | None, repo: str) -> str | None:
    """Returns None outside a workspace, or where no repo matches."""
    return next(
        (name for name, own in (names or {}).items() if own and own.lower() == repo.lower()), None
    )


def move(
    text: str,
    epic_text: str | None = None,
    before: str | None = None,
    backlog: bool = False,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    if backlog == (epic_text is not None):
        raise items.Failure(f"name the epic, or pass --backlog: {MOVE_USAGE}")
    if backlog and before is not None:
        raise items.Failure(
            "--before places features among an epic's sub-issues; drop --before, or name the epic in "
            "place of --backlog"
        )
    if epic_text == "":
        raise items.Failure(f"--epic is empty; name the epic after it: {MOVE_USAGE}")
    if before == "":
        raise items.Failure(EMPTY_BEFORE)
    host, repo, number = items.resolve(text, None, cwd)
    target = items.resolve(epic_text, None, cwd)[1:] if epic_text is not None else None
    ahead = item_ref(before, target[0]) if before is not None and target else None
    root = layout.find_workspace(Path(cwd))
    names = epic.workspace_names(root, host)
    rerun = [
        "epc",
        "plan",
        "move",
        fix_ref(names, (repo, number)),
        *(["--epic", fix_ref(names, target)] if target else ["--backlog"]),
        *(["--before", fix_ref(names, ahead)] if ahead else []),
    ]
    try:
        session = provider.session_of(host, cwd)
        issue, branch = feature_of(session, (repo, number), names, rerun)
        if issue.state != "open":
            raise items.Failure(
                f"{issue.reference} is closed; a move takes an open feature issue: run "
                f"`gh issue reopen {issue.number} -R {issue.repo}`"
            )
        tracking.check_owner(session, issue)
        found = moving(session, issue, target, ahead, dependents_of(session, issue, branch), names)
        if found.base is not None:
            check_open_pull(session, issue, branch)
            name = held_repo(names, issue.repo)
            if name:
                assert root is not None  # names come from the workspace at root
                check_local(config.load_workspace(root), name, branch)
        write_move(session, issue, target, found, names, rerun, out)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    print(f"{issue.reference} moved to {named(target) if target else 'the backlog'}", file=out)
    return 0


def cancel(text: str, reason: str, cwd: str | Path = ".", out: TextIO = sys.stdout) -> int:
    """Comments the reason, removes the feature's local worktrees and branch with their work,
    then closes the issue as not planned.
    Refuses a feature whose PR merged."""
    held = items.one_line(reason, "--reason", "why the feature ends")
    host, repo, number = items.resolve(text, None, cwd)
    root = layout.find_workspace(Path(cwd))
    names = epic.workspace_names(root, host)
    rerun = ["epc", "plan", "cancel", fix_ref(names, (repo, number)), "--reason", held]
    try:
        session = provider.session_of(host, cwd)
        issue, branch = feature_of(session, (repo, number), names, rerun)
        if issue.state != "open":
            print(f"{issue.reference} is closed, already", file=out)
            return 0
        tracking.check_owner(session, issue)
        check_open_pull(session, issue, branch)
        check_dependents(
            session, issue, dependents_of(session, issue, branch), names, None, cancelling=True
        )
        merged = next(
            (pull for pull in epic.feature_pulls(session, issue) if pull.state == "merged"), None
        )
        if merged is not None:
            fix = f"`gh issue close {issue.number} -R {issue.repo}`"
            if body.pending(issue.body):
                fix = (
                    f"`epc issue needs {fix_ref(names, (issue.repo, issue.number))} --done <name>`, "
                    f"then {fix}"
                )
            raise items.Failure(f"{merged.reference}, the PR of {branch}, merged: run {fix}")
        name = held_repo(names, issue.repo)
        dropping = None
        if name:
            assert root is not None  # names come from the workspace at root
            ws = config.load_workspace(root)
            if (layout.path(ws, name) / ".git").exists():
                dropping = worktree.discarding(ws, name, branch, shlex.join(rerun))
        found = moving(session, issue, None, None)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    write_move(session, issue, None, found, names, rerun, out)
    items.comment_reason(session, issue, held, shlex.join(rerun), out)
    if name and dropping is not None:
        failed = worktree.discard(ws, name, branch, dropping, shlex.join(rerun))
        if failed:
            raise items.Failure("; ".join(failed))
    try:
        session.close_issue(issue.repo, issue.number, "not_planned")
    except provider.HostError as error:
        raise items.Failure(
            f"{issue.reference}: its close failed: {error}; run `{shlex.join(rerun)}` again"
        ) from None
    print(f"{issue.reference} closed as not planned", file=out)
    return 0
