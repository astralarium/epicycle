"""`epc setup`: prints what holds in the current folder and the next step, and changes nothing."""

from __future__ import annotations

import shutil
from pathlib import Path

from . import agent
from . import config
from . import convert
from . import doctor
from . import environment
from . import harness
from . import layout
from . import provider
from . import style
from .git import Failure as GitFailure
from .workspace import work_branch_line

# The branch of the patch that adopts the workflow in a repo.
FEATURE = "chore/epicycle"
GH_INSTALL = "https://cli.github.com"
AGAIN = ", then run `epc setup` again"
NOT_FOUND = "not found on GitHub"
USER, AGENT = "user", "agent"
NEW_SESSION = (
    "if this session started before the workspace, it lacks the workspace's skills and guard: "
    "the user opens a new session in {root}"
)


def step(who: str, text: str, again: bool = True) -> None:
    """Prints a step: who takes it, the step, and where again, that `epc setup` follows it."""
    style.say(f"{who}: {text}{AGAIN if again else ''}", style.NEEDS if who == USER else None)


def main() -> int:
    cwd = Path.cwd().resolve()
    root = layout.find_workspace(cwd)
    if root is not None and harness.session_harness() and not environment.agent_session():
        style.say(NEW_SESSION.format(root=root))
    try:
        session = login(cwd)
        if session is not None:
            if root is None:
                folder(cwd)
            else:
                workspace(root, session)
    except provider.HostError as error:
        style.error("epc setup", f"GitHub went unread: {error}; run `epc setup` again")
        return 1
    return 0


def login(cwd: Path) -> provider.Session | None:
    """The user's Session on GitHub, once gh, the login and the agents' app hold;
    else None, the step that is missing printed."""
    if not shutil.which("gh", path=provider.cli_env()["PATH"]):
        step(USER, f"install gh from {GH_INSTALL}")
        return None
    host = provider.PROVIDERS[0]
    token = host.token()
    session = provider.Session(host, token) if token else None
    if session is not None:
        try:
            session.token_user
        except provider.HostError as error:
            if error.status != 401:
                raise
            session = None
    if session is None:
        step(USER, f"in a terminal, {host.token_fix()}")
        return None
    problem = agent.app_problem(cwd)
    if problem:
        step(USER, f"in a terminal: {problem}")
        return None
    return session


def folder(cwd: Path) -> None:
    """The step that makes cwd, outside a workspace, a workspace."""
    if not (
        layout.checkout_root(cwd)
        or convert.held_checkouts(cwd)
        or convert.folder_refusals(cwd)
        or convert.bare_in_folder(cwd)
    ):
        step(AGENT, "once the user agrees, run `epc init`")
        return
    try:
        convert.convert(dry_run=True, worktrees=True)
    except GitFailure as error:
        style.say(f"epc: {error}")
        step(AGENT, "once the user agrees, make the fixes the refusals name")
        return
    step(AGENT, "once the user agrees, run `epc convert --worktrees`")


def workspace(root: Path, session: provider.Session) -> None:
    """A line for each unmanaged repo, then each adoption's step, else the last step."""
    held = config.load_workspace(root)
    if not held.repos:
        step(AGENT, "run `epc repo add <url>...` with the URLs the user gives")
        return
    managed = [name for name in held.repos if layout.managed(held, name)]
    offered = []
    for name in (name for name in held.repos if name not in managed):
        if config.answered(held, name):
            print(f"{name}: unmanaged, left alone")
            continue
        reason = unfit(session, config.origin(held.repos[name]), managed=False)
        print(f"{name}: unmanaged" + (f": {reason}" if reason else ""))
        if not reason:
            offered.append(name)
    if offered:
        step(
            USER,
            f"to adopt the workflow in {', '.join(offered)}, run "
            f"`epc repo manage {' '.join(offered)}` in a terminal, in {root}",
        )
    pending = False
    for name in managed:
        url = config.origin(held.repos[name])
        adopted = (layout.path(held, name) / layout.CONFIG).is_file()
        # Read for an adopted repo too: a host that leaves it unread ends the run.
        reason = unfit(session, url, managed=True)
        if adopted and reason != NOT_FOUND:
            continue
        pending = True
        if reason:
            step(
                USER,
                f"{name}: {reason}; to leave it alone, run `epc repo unmanage {name}` in a "
                f"terminal, in {root}",
            )
        else:
            adoption(session, held, name)
    if pending:
        return
    problems, notices, _ = doctor.doctor(root)
    found = problems + [text for kind, text in notices if kind == style.NEEDS]
    alone = tuple(f"{layout.PRIMARY}/{name}: " for name in held.repos if name not in managed)
    if any(not line.startswith(alone) for line in found):
        step(AGENT, "run `epc doctor`, and fix what each line names")
    else:
        step(USER, "the folder is set up: give an agent work", again=False)


def unfit(session: provider.Session, url: str, managed: bool) -> str | None:
    """Why the repo at url takes no adoption, else None. A fork the user manages takes one."""
    host, repo = provider.provider(url)
    if host is None or repo is None:
        return "its origin is off GitHub"
    try:
        data = session.repo(repo)
    except provider.HostError as error:
        if error.status != 404:
            raise
        return NOT_FOUND
    if host.fork(data) and not managed:
        return "a fork"
    return None if host.pushes(data) else "no write access"


def adoption(session: provider.Session, held: layout.Workspace, name: str) -> None:
    """The step of the adoption of the repo name, which unfit passed."""
    host, repo = provider.provider(config.origin(held.repos[name]))
    assert host is not None and repo is not None
    branch = host.default_branch(session.repo(repo))
    if branch and session.holds(repo, layout.CONFIG, branch):
        primary = layout.path(held, name)
        several = name if len(held.repos) > 1 else None
        # `epc sync` leaves a primary on a work branch where it is.
        move = (primary / ".git").exists() and work_branch_line(primary, primary, several, branch)
        if move:
            step(USER, f"{name}: {move}, in a terminal in {held.root}")
        else:
            step(AGENT, f"{name}: the adoption is merged on GitHub; run `epc sync`")
        return
    pulls = session.head_pulls(repo, FEATURE)
    pull = pulls[-1] if pulls else None
    link = f"https://github.com/{pull.repo}/pull/{pull.number}" if pull else ""
    if pull and pull.state == "open":
        step(USER, f"{name}: read and merge {link}")
    elif pull and pull.state == "closed":
        step(
            USER,
            f"{name}: {link} closed unmerged; reopen it, or tell the agent to end the adoption",
        )
    else:
        step(AGENT, f"{name}: adopt it, as `adopt.md` of the deliver skill says", again=False)
