"""`epc setup`: prints what holds in the current folder and the next steps, and changes nothing."""

from __future__ import annotations

import shlex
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
from .clone import unlisted_lines
from .git import Failure as GitFailure
from .git import default_branch
from .git import has_ref
from .workspace import blocked_primary
from .workspace import restore_command
from .workspace import work_branch_line

# The branch of the patch that adopts the workflow in a repo.
FEATURE = "chore/epicycle"
GH_INSTALL = "https://cli.github.com"
AGAIN = ", then run `epc setup` again"
NOT_FOUND = "not found on GitHub"
OFF_HOST = "its origin is not on GitHub"
# What opens unfit's reason for a repo that GitHub refuses to show.
UNREAD = "cannot read it on GitHub: "
USER, AGENT = "user", "agent"
# What opens the step that follows questions.
ASK_FIRST = "ask in one message what the user has not said, then act: "
# What the user sends the session that goes on with the setup.
PROMPT = "Use `epc setup` to finish setting up this folder"


def step(who: str, text: str, again: bool = True) -> None:
    """Prints a step: who takes it, the step, and where again, that `epc setup` follows it."""
    style.say(f"{who}: {text}{AGAIN if again else ''}", style.NEEDS if who == USER else None)


def question(text: str) -> None:
    style.say(f"ask the user: {text}", style.NEEDS)


def login_question() -> None:
    question("what is your GitHub login?")


def main() -> int:
    cwd = Path.cwd().resolve()
    root = layout.find_workspace(cwd)
    # Ahead of the login: no step is worth taking for a folder that is refused.
    if root is None:
        layout.check_home(cwd)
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
        step(USER, host.token_fix(to_user=True))
        return None
    if problem:
        step(USER, problem)
        return None
    return session


def folder(cwd: Path) -> None:
    """The questions and the step that make cwd, outside a workspace, a workspace."""
    nameless = agent.gh_login(cwd) is None
    top = layout.checkout_root(cwd)
    if top and top != cwd and layout.is_home(top):
        below_home(cwd, top, nameless)
        return
    if not (
        top
        or convert.held_checkouts(cwd)
        or convert.folder_refusals(cwd)
        or convert.bare_in_folder(cwd)
    ):
        repo_questions()
        if nameless:
            login_question()
        step(AGENT, f"{ASK_FIRST}run `epc init`, then `epc repo add <url>...`")
        return
    try:
        plan = convert.planned()
    except GitFailure as error:
        style.say(f"epc: {error}")
        step(AGENT, "make the fixes that the line above leaves to you")
        return
    for line in plan.lines():
        style.say(f"epc: {line}")
    # name -> (the clone, its move; None where a refusal leaves it none)
    clones: dict[str, tuple[Path, convert.Move | None]]
    clones = {move.name: (move.source, move) for move in plan.moves}
    if not clones and top and layout.has_checkout(top):
        clones = {top.name: (top, None)}
    clone_questions(plan.root, clones)
    if nameless:
        login_question()
    # The command that moves some of several clones, each to the place the lines above name.
    some = None
    if len(plan.moves) > 1:
        named = [f"{move.name}={move.source}" for move in plan.moves]
        some = shlex.join(["epc", "convert", *named, "--dir", str(plan.root)])
    if plan.refusals:
        text = "make the fixes that the refusals above leave to you"
        if some:
            text += f"; a clone that stays out needs no fix: run `{some}` without it"
    else:
        text = "run `epc convert`"
        if some:
            text += f", or, where a clone stays out, `{some}` without it"
    step(AGENT, (ASK_FIRST if clones or nameless else "") + text)


def below_home(cwd: Path, home: Path, nameless: bool) -> None:
    """The questions and the step for cwd inside the checkout at the home folder,
    which is never converted."""
    style.say(f"epc: {layout.inside_home(cwd, home)}")
    held = {found.name: found for found in convert.held_checkouts(cwd)}
    if held:
        moves = ", ".join(f"{name} to {layout.PRIMARY}/{name}" for name in held)
        question(f"may {cwd} become a workspace, which moves {moves}?")
        adopt_question(held)
    else:
        repo_questions()
    if nameless:
        login_question()
    if held:
        step(AGENT, f"{ASK_FIRST}run `{convert.convert_below_checkout(cwd)}`")
        return
    command = layout.clone_below(home, "<url>...", layout.new_folder(cwd))
    # A rerun here would ask the same again.
    step(AGENT, f"{ASK_FIRST}run `{command}`, then `epc setup` in that folder", again=False)


def repo_questions() -> None:
    """The questions of a workspace without repos, outside one or in it."""
    question(
        "which repos should the workspace have, by URL? Add only repos you trust: "
        "their setup, hooks and agent instructions run on this machine"
    )
    question("which of them adopt epicycle? Agents work in the others without it")


def clone_questions(root: Path | None, clones: dict[str, tuple[Path, convert.Move | None]]) -> None:
    """The questions on the clones that a convert moves: whether they may, and which adopt."""
    if len(clones) == 1:
        ((name, (_, move)),) = clones.items()
        how = "as the lines above say (show them)" if move else "into a workspace"
        question(f"may {name} move {how}?")
    elif clones:
        moves = [
            f"{name} to {move.target.relative_to(root)}"
            if root and move and move.moves
            else f"{name}, which stays where it is"
            for name, (_, move) in clones.items()
        ]
        question(
            f"may these move as the lines above say (show them): {'; '.join(moves)}? "
            "A clone can stay out"
        )
    adopt_question({name: held for name, (held, _) in clones.items()})


def adopt_question(clones: dict[str, Path]) -> None:
    """The question on which of clones, name -> checkout, that have no epicycle.json adopt."""
    kitless = [name for name, held in clones.items() if not (held / layout.CONFIG).is_file()]
    if len(kitless) == 1:
        question(f"does {kitless[0]} adopt epicycle? Agents work in a repo without it too")
    elif kitless:
        names = ", ".join(kitless)
        question(f"which of {names} adopt epicycle? Agents work in the others without it")


def workspace(root: Path, session: provider.Session) -> None:
    """The steps that give the workspace its user and its repos,
    then one for each checkout that it does not list, ahead of the step that adds repos,
    then one for the missing checkouts;
    then, in a session whose start hook did not run, the new session as the last step;
    else the step of each adoption under way, then a line on the repos without the kit,
    then, where no adoption is under way, the steps of each primary checkout
    on a work branch, what doctor finds and the last step.
    A finding that stops is the one step after the checkouts'."""
    held = config.load_workspace(root)
    nameless = config.read_object(root).get(config.USER.name) is None
    login = agent.person_login(session, root) if nameless else None
    unknown = nameless and login is None
    if not held.repos:
        repo_questions()
    if unknown:
        login_question()
    rule = ASK_FIRST if unknown or not held.repos else ""
    if nameless:
        value = login or "<the user's GitHub login>"
        text = f'add "{config.USER.name}": "{value}" to {root / config.CONFIG}'
        step(AGENT, rule + text, again=bool(held.repos))
        rule = ""
    for command, line in unlisted_lines(held):
        if command:
            step(AGENT, rule + line)
            rule = ""
        else:
            step(USER, line)
    if not held.repos:
        step(AGENT, f"{rule}run `epc repo add <url>...`")
    if nameless or not held.repos:
        return
    missing = [name for name in held.repos if not layout.has_checkout(layout.path(held, name))]
    absent = []
    for name in missing:
        if blocked := blocked_primary(layout.path(held, name), name):
            step(USER, blocked)
        else:
            absent.append(name)
    if absent:
        what = f"{', '.join(absent)}: the checkout is missing"
        if environment.agent_session():
            step(AGENT, f"{what}; run `{restore_command(held, absent)}`")
        else:
            step(USER, f"{what}; run `{in_root(root, 'epc sync')}`")
    if harness.unhooked():
        new_session(root, held)
        return
    pending, offered, kitless = bool(missing), [], []
    for name in held.repos:
        if name in missing:
            continue
        adopted = (layout.path(held, name) / layout.CONFIG).is_file()
        if not adopted:
            kitless.append(name)
        # Read for an adopted repo too: one that GitHub leaves unread is never set up.
        try:
            reason = unfit(session, config.origin(held.repos[name]))
        except provider.HostError as error:
            # A note is the fix, such as a cloud session opened with the repo too.
            if error.status != 403 or not error.note:
                raise
            pending = True
            step(AGENT, f"{name}: {UNREAD}{error}")
            continue
        if reason and (reason == NOT_FOUND or reason.startswith(UNREAD)):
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
            f"without the kit: {', '.join(offered)}; tell the user that an agent adopts epicycle "
            "in a repo if they ask, as `adopt.md` of the deliver skill says"
        )
    if pending:
        return
    for name in held.repos:
        primary = layout.path(held, name)
        several = name if len(held.repos) > 1 else None
        default = default_branch("origin", cwd=primary)
        if move := work_branch_line(primary, primary, several, default, to_user=True):
            step(USER, f"{name}: {move}", again=False)
    findings = doctor.doctor(root)[0]
    if stop := next((finding for finding in findings if finding.stops), None):
        step(USER, stop.text)
        return
    failed = limit_lines([finding for finding in findings if finding.limit])
    advice = [finding for finding in findings if finding.kind == style.ADVICE and finding.admin]
    others = [finding for finding in findings if not finding.limit]
    for finding in others:
        if finding.kind == style.NEEDS and finding.repo not in kitless:
            text = f"{finding.repo}: {finding.text}" if finding.repo else finding.text
            step(USER, text, again=False)
    for finding in advice:
        edit = "" if finding.command else "; an agent makes the edit if the user asks"
        style.say(f"recommended: {finding.repo}: {finding.text}{edit}")
    # The doctor command waits for the adoptions, so that one run serves them all.
    after = "after each adoption you asked for, if any, has merged, " if offered else ""
    limit_steps(root, failed, after)
    if any(finding.kind == style.FAILED for finding in others):
        step(AGENT, "run `epc doctor`, and fix what each line names")
    elif not failed:
        done = "the folder is set up: give an agent work"
        if command := next((finding.command for finding in advice if finding.command), None):
            done += (
                f"; {after}`{in_root(root, command)}` applies the recommendations, and asks first"
            )
        step(USER, done, again=False)


def new_session(root: Path, held: layout.Workspace) -> None:
    """The step of a session that began before the workspace: a new session takes over."""
    repos = []
    for name in held.repos:
        host, repo = provider.provider(config.origin(held.repos[name]))
        if (
            host is provider.PROVIDERS[0]
            and not (layout.path(held, name) / layout.CONFIG).is_file()
        ):
            assert repo is not None
            repos.append(repo)
    app_step(root, repos)
    # The new session would run no hook either.
    off, unread = harness.settings_faults(root)
    if problem := off or unread.get(root / harness.CLAUDE_SETTINGS):
        step(USER, problem, again=False)
    if environment.REMOTE_SESSION.read():
        step(AGENT, harness.NO_HOOKS, again=False)
        return
    step(
        AGENT,
        "add to the prompt below what the user asked for, such as the repos to adopt, "
        "and leave the rest of the work to the new session; "
        f"run `epc doctor` instead only if {root} was already a workspace when this session started",
        again=False,
    )
    step(
        USER,
        f"open a new session in {root}, in a terminal with `cd {shlex.quote(str(root))} && claude`, "
        f"and paste this prompt:\n  {PROMPT}",
        again=False,
    )


def app_step(root: Path, repos: list[str]) -> None:
    """The user's step where the agents' app leaves out one of repos, which an adoption needs."""
    if not repos:
        return
    try:
        slug, left = agent.uninstalled(root, repos)
    except agent.NoApp:
        return
    except (agent.Failure, provider.HostError) as error:
        style.say(f"cannot read the agents' app's installation: {error}", style.NOTE)
        return
    if left:
        line = agent.not_installed(slug, ", ".join(left))
        step(USER, f"{line}; an adoption needs it there", again=False)


def limit_lines(findings: list[style.Finding]) -> list[style.Finding]:
    """Prints the notes on the limits on the agents' login, then the line on those that
    a command sets. Returns the failures that the user can mend;
    one that only an admin of the repo can mend is a note."""
    failed = [finding for finding in findings if finding.kind == style.FAILED and finding.admin]
    for finding in findings:
        if finding not in failed:
            style.say(f"{finding.repo}: {finding.text}", style.NOTE)
    if repos := dict.fromkeys(str(finding.repo) for finding in failed if finding.command):
        style.say(
            f"required: limits on the agents in {', '.join(repos)}, "
            "so that agents cannot merge their own PRs"
        )
    return failed


def in_root(root: Path, command: str) -> str:
    """command as the user types it in a terminal that may be outside the workspace at root."""
    return f"cd {shlex.quote(str(root))} && {command}"


def limit_steps(root: Path, failed: list[style.Finding], after: str) -> None:
    """Prints the user's steps for the limits that are not in place.
    after: what the user waits for before the command, ahead of it in its step."""
    if any(finding.command for finding in failed):
        step(
            USER,
            f"{after}run `{in_root(root, doctor.APPLY_RECOMMENDED)}` in a terminal, "
            "which lists these changes and asks before it makes them",
        )
    for finding in failed:
        if not finding.command:
            step(USER, f"{finding.repo}: {finding.text}")


def unfit(session: provider.Session, url: str) -> str | None:
    """Why the repo at url takes no adoption, else None."""
    host, repo = provider.provider(url)
    if host is None or repo is None:
        return OFF_HOST
    try:
        data = session.repo(repo)
    except provider.HostError as error:
        if error.status not in (403, 404) or error.note:
            raise
        return NOT_FOUND if error.status == 404 else f"{UNREAD}{error}"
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
    branch = host.default_branch(session.repo(repo))
    if branch and session.holds(repo, layout.CONFIG, branch):
        several = name if len(held.repos) > 1 else None
        # `epc sync` leaves a primary on a work branch where it is.
        move = work_branch_line(primary, primary, several, branch, to_user=True)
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
    local = has_ref(primary, f"refs/heads/{FEATURE}")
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
