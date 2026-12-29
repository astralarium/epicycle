"""`epc setup`: prints what holds in the current folder and the next step, and changes nothing."""

from __future__ import annotations

import shutil
from pathlib import Path

from . import agent
from . import config
from . import convert
from . import doctor
from . import environment
from . import layout
from . import provider
from . import style
from .git import Failure as GitFailure
from .git import has_ref
from .sync import origin_default
from .workspace import work_branch_line

# The branch of the patch that adopts the workflow in a repo.
FEATURE = "chore/epicycle"
GH_INSTALL = "https://cli.github.com"
AGAIN = ", then run `epc setup` again"
NOT_FOUND = "not found on GitHub"
OFF_HOST = "its origin is not on GitHub"
USER, AGENT = "user", "agent"
NEW_SESSION = (
    "if this session started before the workspace, it lacks the workspace's skills and guard: "
    "ask the user to open a new session in {root}"
)


def step(who: str, text: str, again: bool = True) -> None:
    """Prints a step: who takes it, the step, and where again, that `epc setup` follows it."""
    style.say(f"{who}: {text}{AGAIN if again else ''}", style.NEEDS if who == USER else None)


def main() -> int:
    cwd = Path.cwd().resolve()
    root = layout.find_workspace(cwd)
    # A harness without EPICYCLE_AGENT: its session ran no start hook of the workspace.
    if root is not None and environment.session_harness() and not environment.AGENT.read().strip():
        style.say(NEW_SESSION.format(root=root))
    try:
        session = login(cwd)
        if session is not None:
            if root is None:
                folder(cwd)
            else:
                workspace(root, session)
    except provider.HostError as error:
        style.error("epc setup", f"cannot read GitHub: {error}; run `epc setup` again")
        return 1
    return 0


def login(cwd: Path) -> provider.Session | None:
    """The Session on GitHub that agent.read_token gives, once gh, the login
    and the agents' identity hold;
    else None, the step that is missing printed."""
    if not shutil.which("gh", path=provider.cli_env()["PATH"]):
        step(USER, f"install gh from {GH_INSTALL}")
        return None
    problem = agent.app_problem(cwd, to_user=True)
    # A missing identity waits for the login, which its setup needs; a broken one does not.
    if problem and agent.has_identity(cwd):
        step(USER, problem)
        return None
    host = provider.PROVIDERS[0]
    token = agent.read_token(host, cwd)
    session = provider.Session(host, token) if token else None
    if session is not None:
        try:
            session.token_user
        except provider.HostError as error:
            if error.status != 401:
                raise
            session = None
    if session is None:
        step(USER, provider.login_fix(host.token_fix(), to_user=True))
        return None
    if problem:
        step(USER, problem)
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
        convert.convert(dry_run=True)
    except GitFailure as error:
        style.say(f"epc: {error}")
        step(AGENT, "once the user agrees, make the fixes the refusals leave to you")
        return
    step(AGENT, "once the user agrees, run `epc convert`")


def workspace(root: Path, session: provider.Session) -> None:
    """The user's step where the workspace names no user;
    else the step of each adoption under way, then a line on the repos without the kit,
    then, where no adoption is under way, the steps of each primary checkout on a work branch,
    the limits on the agents' login that are not in place, what else needs the user
    and the last step. A finding that stops is the one step after the checkouts'."""
    held = config.load_workspace(root)
    if config.read_object(root).get(config.USER.name) is None:
        step(USER, user_step(root, session))
        return
    if not held.repos:
        step(AGENT, "run `epc repo add <url>...` with the URLs the user gives")
        return
    pending, offered, kitless = False, [], []
    for name in held.repos:
        adopted = (layout.path(held, name) / layout.CONFIG).is_file()
        if not adopted:
            kitless.append(name)
        # Read for an adopted repo too: a host that leaves it unread ends the run.
        reason = unfit(session, config.origin(held.repos[name]))
        if reason == NOT_FOUND:
            pending = True
            step(
                USER,
                f"{name}: {reason}; give your login access, or correct or drop its entry "
                f"in {root / layout.CONFIG}",
            )
        elif adopted:
            continue
        elif reason != OFF_HOST and adoption(session, held, name, begun=reason is None):
            pending = True
        elif reason:
            style.say(f"{name}: without the kit: {reason}")
        else:
            offered.append(name)
    if offered:
        style.say(
            f"without the kit: {', '.join(offered)}; if the user asks for the kit in a repo, "
            "an agent adopts it there, as `adopt.md` of the deliver skill says"
        )
    if pending:
        return
    for name in held.repos:
        primary = layout.path(held, name)
        if not (primary / ".git").exists():
            continue
        several = name if len(held.repos) > 1 else None
        default = origin_default(primary)
        if move := work_branch_line(primary, primary, several, default, to_user=True):
            step(USER, f"{name}: {move}", again=False)
    findings = doctor.doctor(root)[0]
    if stop := next((finding for finding in findings if finding.stops), None):
        step(USER, stop.text)
        return
    waits = limit_steps([finding for finding in findings if finding.limit])
    others = [finding for finding in findings if not finding.limit]
    for finding in others:
        if finding.kind == style.NEEDS and finding.repo not in kitless:
            text = f"{finding.repo}: {finding.text}" if finding.repo else finding.text
            step(USER, text, again=False)
    if any(finding.kind == style.FAILED for finding in others):
        step(AGENT, "run `epc doctor`, and fix what each line names")
    elif not waits:
        done = "the folder is set up: give an agent work"
        if any(finding.command == doctor.SEE_RECOMMENDED for finding in findings):
            done += f"; `{doctor.SEE_RECOMMENDED}` shows recommendations"
        step(USER, done, again=False)


def limit_steps(findings: list[style.Finding]) -> bool:
    """Prints the findings about the limits on the agents' login: notes, then the user's steps.
    A failure that only an admin of the repo can mend is a note.
    Returns whether the user has a step."""
    failed = [finding for finding in findings if finding.kind == style.FAILED and finding.admin]
    for finding in findings:
        if finding not in failed:
            style.say(f"{finding.repo}: {finding.text}", style.NOTE)
    if repos := dict.fromkeys(str(finding.repo) for finding in failed if finding.command):
        step(USER, f"agents could merge in {', '.join(repos)}; run `{provider.Limits.COMMAND}`")
    for finding in failed:
        if not finding.command:
            step(USER, f"{finding.repo}: {finding.text}")
    return bool(failed)


def user_step(root: Path, session: provider.Session) -> str:
    """The step that names the user: with the token's login where it is a person's
    and not the agents' account."""
    login = session.host.person(session.token_user)
    account = agent.find_account(root)
    if login is None or account is not None and account.login.lower() == login.lower():
        login = "<your GitHub login>"
    return f'add "{config.USER.name}": "{login}" to {root / config.CONFIG}'


def unfit(session: provider.Session, url: str) -> str | None:
    """Why the repo at url takes no adoption, else None."""
    host, repo = provider.provider(url)
    if host is None or repo is None:
        return OFF_HOST
    try:
        data = session.repo(repo)
    except provider.HostError as error:
        if error.status != 404:
            raise
        return NOT_FOUND
    if host.fork(data):
        return "a fork"
    return None if host.pushes(data) else "no write access"


def adoption(
    session: provider.Session, held: layout.Workspace, name: str, begun: bool = True
) -> bool:
    """Prints the step of the adoption under way in the repo name, which GitHub serves;
    returns whether one is.
    begun: whether one that is not merged counts.
    A closed PR counts while the primary checkout holds its branch:
    ending the adoption drops the branch."""
    host, repo = provider.provider(config.origin(held.repos[name]))
    assert host is not None and repo is not None
    primary = layout.path(held, name)
    cloned = (primary / ".git").exists()
    branch = host.default_branch(session.repo(repo))
    if branch and session.holds(repo, layout.CONFIG, branch):
        several = name if len(held.repos) > 1 else None
        # `epc sync` leaves a primary on a work branch where it is.
        move = cloned and work_branch_line(primary, primary, several, branch, to_user=True)
        if move:
            step(USER, f"{name}: {move}")
        else:
            step(AGENT, f"{name}: the adoption is merged on GitHub; run `epc sync`")
        return True
    if not begun:
        return False
    pulls = session.head_pulls(repo, FEATURE)
    pull = pulls[-1] if pulls else None
    link = host.pull_page(pull.repo, pull.number) if pull else ""
    local = cloned and has_ref(primary, f"refs/heads/{FEATURE}")
    if pull and pull.state == "open":
        step(USER, f"{name}: read and merge {link}")
    elif local and pull and pull.state == "closed":
        step(
            USER,
            f"{name}: {link} closed unmerged; reopen it, or tell the agent to end the adoption",
        )
    elif local or pull and pull.state == "draft":
        step(
            AGENT,
            f"{name}: go on with its adoption, as `adopt.md` of the deliver skill says",
            again=False,
        )
    else:
        return False
    return True
