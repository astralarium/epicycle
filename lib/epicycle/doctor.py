"""epc doctor: the workspace's problems and notices, and --fix for what it can change."""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import sys
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from . import config as kit_config
from . import environment
from . import harness
from . import hooks as kit_hooks
from . import launcher
from . import layout
from . import style
from . import sync
from .launcher import KIT
from .workspace import gh_default_problem

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Sequence

    from . import agent
    from . import provider

CONFIG = kit_config.CONFIG
Failure = kit_config.ConfigError


def kit_name() -> str:
    """The running kit, as doctor names it."""
    release = launcher.own_release()
    return f"kit {release}" if release else f"the kit's working tree at {KIT}"


def checkout_problems(root: Path) -> list[str]:
    try:
        return [f"{CONFIG}: {p}" for p in kit_config.problems(kit_config.read_object(root))]
    except Failure as error:
        return [str(error)]


def moved_worktrees(workspace: layout.Workspace, repo: str) -> list[str]:
    return [
        f"git has the worktree {place} at {recorded}, outside the workspace, as happens when "
        "the workspace moves; run `epc sync`"
        for place, recorded in layout.moved_worktrees(workspace, repo)
    ]


def no_note(workspace: layout.Workspace, repo: str) -> str:
    note = Path(
        os.path.relpath(harness.conventions_note(workspace, repo), workspace.root)
    ).as_posix()
    return (
        f"no {CONFIG} in the default branch, and its conventions note {note} is missing; "
        "the deliver skill writes the note before the repo's first feature"
    )


@dataclass(frozen=True)
class Checked:
    session: provider.Session
    judge: Callable[[provider.Session], provider.Settings]  # reads found again
    found: provider.Settings


@dataclass(frozen=True)
class Organization:
    session: provider.Session
    login: str
    agents: tuple[str, ...]  # the machine accounts checked
    # The teams that approve whose members are at fault, by number.
    teams: dict[int, provider.Team] = field(default_factory=dict)
    unruled: list[str] = field(default_factory=list)  # the repos that need a team and ask none

    def judge(self, session: provider.Session) -> provider.Settings:
        return session.organization_access(self.login, self.agents, tuple(self.teams.values()))


def user_session(
    host: provider.GitHub, sessions: dict[str, provider.Session | str], cwd: Path
) -> provider.Session:
    """Opens one Session per host, with agent.read_token's token in the workspace holding cwd.
    sessions holds a Session, or the error opening it, per host.
    Raises provider.HostError where it fails to open."""
    from epicycle import agent
    from epicycle import provider

    if host.name not in sessions:
        try:
            token = agent.read_token(host, cwd)
            if token is None:
                raise provider.HostError(host.no_token())
            sessions[host.name] = provider.Session(host, token)
        except provider.HostError as error:
            sessions[host.name] = str(error)
    session = sessions[host.name]
    if isinstance(session, str):
        raise provider.HostError(session)
    return session


def repo_settings(
    workspace: layout.Workspace, repo: str, sessions: dict[str, provider.Session | str]
) -> Checked | None:
    """None for an origin no host serves.
    Raises provider.HostError, naming the repo, where its settings fail to read."""
    from epicycle import provider

    entry = workspace.repos[repo]
    host, name = (
        provider.provider(kit_config.origin(entry))
        if not kit_config.repo_problems(repo, entry)
        else (None, None)
    )
    if host is None or name is None:
        return None
    try:
        session = user_session(host, sessions, workspace.root)
        primary = layout.path(workspace, repo)
        kit = (primary / CONFIG).is_file()
        judge = partial(provider.Session.settings, repo=name, kit=kit)
        found = judge(session)
        return Checked(session, judge, found)
    except provider.HostError as error:
        raise provider.HostError(f"cannot read {name}'s settings: {error}") from None


def unread_lines(name: str, found: provider.Settings) -> list[str]:
    reasons = {}
    for setting, reason in found.unread:
        reasons.setdefault(reason, []).append(setting)
    unread = "; ".join(f"{', '.join(settings)}: {reason}" for reason, settings in reasons.items())
    return [f"cannot read some settings of {name}: {unread}"] if unread else []


def remarks(
    workspace: layout.Workspace, repo: str, sessions: dict[str, provider.Session | str]
) -> list[style.Finding]:
    """The findings on the Issues and the Actions secrets of a repo holding epicycle.json,
    and on the Issues of any fork.
    Raises provider.HostError where the repo fails to read."""
    from epicycle import provider

    entry = workspace.repos[repo]
    if kit_config.repo_problems(repo, entry):
        return []
    host, name = provider.provider(kit_config.origin(entry))
    if host is None or name is None:
        return []
    session = user_session(host, sessions, workspace.root)
    data = session.repo(name)
    name, fork = host.full_name(data, name), host.fork(data)
    if not fork and not (layout.path(workspace, repo) / CONFIG).is_file():
        return []
    findings = []
    if data.get("has_issues") is False:
        command = f"gh repo edit {name} --enable-issues"
        line = style.escaped(f"{name} has issues off; run `{command}`")
        findings.append(style.Finding(style.NEEDS, line, repo, command))
    branch = host.default_branch(data)
    if branch and not fork:
        count, failed = session.read(partial(session.open_secrets, name, branch), "Actions secrets")
        if count and not failed:
            line = style.escaped(host.secrets_note(name, branch, count))
            findings.append(style.Finding(style.NOTE, line, repo))
    return findings


def limits(workspace: layout.Workspace, account: str | None = None) -> list[style.Finding]:
    """The findings on what keeps the agents' login from merging its own PRs, read anew,
    in each repo that holds epicycle.json and is no fork.
    account: a machine account to check beside the workspace's identity.
    None where there is no login to check,
    and where the config of the agents' login fails, which agent.doctor names."""
    from epicycle import agent
    from epicycle import provider

    try:
        who = agent.find_identity(*agent.workspace_agent(workspace.root))
        agent.check_key(who)
    except agent.NoApp:
        who = None
    except Failure:
        return []
    own = who.login if isinstance(who, agent.Account) else None
    accounts = tuple({login.lower(): login for login in (own, account) if login}.values())
    if who is None and not accounts:
        return []
    findings, sessions, writes = [], {}, []
    for repo in workspace.repos:
        place = access_repo(workspace, repo)
        if place is None:
            continue
        host, name = place
        agents = agent.Presence(who, name, Path(workspace.root)) if who else None
        try:
            found = user_session(host, sessions, workspace.root).limits(name, accounts, agents)
        except provider.HostError as error:
            unread = style.escaped(f"cannot read {name}: {error}")
            findings.append(style.Finding(style.FAILED, unread, repo, limit=style.UNREAD))
            continue
        findings += [replace(finding, repo=repo) for finding in found.findings]
        writes += [found.writes] if found.writes else []
    if account and writes and all(held[account] is False for held in writes):
        note = f"{account} cannot write to any of the repos checked"
        findings.append(style.Finding(style.NOTE, note))
    return findings


def access_repo(workspace: layout.Workspace, repo: str) -> tuple[provider.GitHub, str] | None:
    """(host, name there) of a repo holding epicycle.json that has an origin on a host,
    whose agent accounts doctor checks unless it is a fork."""
    from epicycle import provider

    entry = workspace.repos[repo]
    primary = layout.path(workspace, repo)
    if kit_config.repo_problems(repo, entry) or not (primary / CONFIG).is_file():
        return None
    host, name = provider.provider(kit_config.origin(entry))
    if host is None:
        return None
    assert name is not None
    return host, name


def check_account(login: str) -> None:
    """Raises Failure unless GitHub answers that login is a user."""
    from epicycle import provider

    host = provider.PROVIDERS[0]
    try:
        found = user_session(host, {}, Path.cwd()).lookup(host.account_url(login))
    except provider.HostError as error:
        found = provider.Unread(str(error))
    if isinstance(found, provider.Unread) and not isinstance(found, provider.Absent):
        raise Failure(f"cannot read --account {login}: {found.reason}")
    if not isinstance(found, dict) or found.get("type") != "User":
        raise Failure(f"--account {login} is not a GitHub user")


def access_checks(
    workspace: layout.Workspace,
    app: agent.Installed | None,
    sessions: dict[str, provider.Session | str],
    teams: dict[str, provider.Team],
    given: str | None,
) -> tuple[dict[str, Checked], dict[str, Organization]]:
    """The agent accounts' settings of each repo holding epicycle.json that is no fork,
    and by its login lowercased each organization owning one, where there is an agent account.
    teams: the team the user chose to approve, by its organization's login lowercased.
    given: a machine account to check beside the workspace's identity.
    Leaves out a repo that fails to read, which its settings' notice names,
    and every repo where the workspace's agent field does, which its config's problem names."""
    from epicycle import agent
    from epicycle import provider

    data, checks, organizations = None, {}, {}
    with contextlib.suppress(Failure):
        data = kit_config.read_object(workspace.root)
    if data is None or "agent" in data and kit_config.agent_problems(data["agent"]):
        return checks, organizations
    held = agent.find_account(workspace.root)
    named = held.login if held else None
    agents = tuple({login.lower(): login for login in (named, given) if login}.values())
    for repo in workspace.repos:
        place = access_repo(workspace, repo)
        if place is None:
            continue
        host, origin = place
        try:
            session = user_session(host, sessions, workspace.root)
            data = session.repo(origin)
        except provider.HostError:
            continue
        if host.fork(data):
            continue
        name = host.full_name(data, origin)
        owner, organization = host.owner_of(data) or (origin.split("/")[0], False)
        bot = app.bot if app is not None and origin in app.repos else None
        judge = partial(
            provider.Session.access,
            repo=name,
            agents=agents,
            app=bot,
            team=teams.get(owner.lower()),
        )
        found = judge(session)
        checks[repo] = Checked(session, judge, found)
        if organization and (agents or bot):
            org = organizations.setdefault(owner.lower(), Organization(session, owner, agents))
            org.teams.update((team.number, team) for team in found.teams)
            org.unruled.extend([name] if found.unruled else [])
    return checks, organizations


def fork_lines(
    workspace: layout.Workspace, repo: str, sessions: dict[str, provider.Session | str]
) -> list[style.Finding]:
    """A note where the host's parent fails to read."""
    from epicycle import provider

    entry = workspace.repos[repo]
    if kit_config.repo_problems(repo, entry):
        return []
    source = kit_config.upstream(entry)
    if source is None:
        return []
    host, name = provider.provider(kit_config.origin(entry))
    if host is None:
        return []
    assert name is not None
    upstream = host.repo(source)
    if upstream is None:
        return []
    try:
        parent = user_session(host, sessions, workspace.root).parent(name)
    except provider.HostError as error:
        return [style.Finding(style.NOTE, f"cannot read the parent of {name}: {error}", repo)]
    if parent is not None and parent.lower() == upstream.lower():
        return []
    listed = f"remotes.upstream in the workspace's {CONFIG}"
    fix = (
        f"it is a fork of {parent}; list {parent} as {listed}, or rename that remote"
        if parent
        else f"it is not a fork; rename {listed}"
    )
    problem = f"origin {name} is not a fork of upstream {upstream}: {fix}"
    return [style.Finding(style.FAILED, style.escaped(problem), repo)]


def fix(directory: Path, account: str | None) -> int:
    """The local fixes, the repositories' settings, then doctor's report.
    A config failing to load runs no fix.
    Returns 1 where a fix failed or a problem remains."""
    place = layout.locate(directory)
    if place is None:
        raise Failure(launcher.OUTSIDE)
    try:
        workspace = kit_config.load_workspace(place.workspace.root)
    except Failure:
        # The report names the problem.
        return report(*doctor(directory, account=account))
    failed = [style.Finding(style.FAILED, line) for line in sync.local_fixes(workspace)]
    sys.stdout.flush()
    changing = not environment.agent_session() and sys.stdin.isatty() and sys.stdout.isatty()
    if changing:
        failed += fix_settings(workspace, account)
        sys.stdout.flush()
    findings, ok = doctor(directory, account=account)
    return report(failed + findings, ok)


def fix_settings(workspace: layout.Workspace, account: str | None) -> list[style.Finding]:
    """Asks each organization change at the terminal first.
    Then applies the repos' changes once the user answers yes.
    Returns a failure per failed read and per repo setting not changed, for the report,
    whose own lines are the user's steps for the rest."""
    from epicycle import provider

    app = app_lines(workspace)[1]
    teams = fix_organizations(workspace, app, account)
    # New sessions read the repos again, after the organizations' changes.
    sessions, planned, failed = {}, [], []
    access = access_checks(workspace, app, sessions, teams, account)[0]
    for repo in workspace.repos:
        try:
            settings = repo_settings(workspace, repo, sessions)
        except provider.HostError as error:
            failed.append(style.Finding(style.FAILED, str(error), repo))
            continue
        planned.append((repo, settings, access.get(repo)))
    changes = [
        change
        for _, *checked in planned
        for held in checked
        if held is not None
        for change in held.found.changes
    ]
    tell(list(dict.fromkeys(line for held in access.values() for line in held.found.barred)))
    for change in changes:
        show_change(change)
    if not changes:
        return failed
    if not agreed("Apply these changes? [y/N] "):
        style.say("none applied")
        return failed
    for repo, settings, held in planned:
        if settings is not None and settings.found.changes:
            unmade = settle(settings.session, settings.judge, settings.found.changes)
            failed += [style.Finding(style.FAILED, line, repo) for line in unmade]
        for change in held.found.changes if held is not None else ():
            tell(settle(held.session, held.judge, [change]))
    return failed


def fix_organizations(
    workspace: layout.Workspace, app: agent.Installed | None, account: str | None
) -> dict[str, provider.Team]:
    """Asks the user at the terminal which team approves where a repo asks none,
    then each change of the organizations and the teams that approve, and makes each agreed one.
    Returns each organization's chosen team, by its login lowercased."""
    teams = {}
    for key, org in access_checks(workspace, app, {}, {}, account)[1].items():
        team = ask_team(org) if org.unruled else None
        if team:
            teams[key] = org.teams[team.number] = team
        for change in org.judge(org.session).changes:
            show_change(change)
            if agreed("Apply this change? [y/N] "):
                tell(settle(org.session, org.judge, [change]))
            else:
                style.say("not applied")
    return teams


def ask_team(org: Organization) -> provider.Team | None:
    """The team the user names to approve, made where the organization has none of that name;
    None where the user skips or the team cannot serve."""
    from epicycle import provider

    session, host = org.session, org.session.host
    shown, repos = style.escaped(org.login), style.escaped(", ".join(org.unruled))
    teams = session.org_teams(org.login)
    if isinstance(teams, provider.Unread):
        style.doctor(style.NOTE, f"cannot read the teams of {shown}: {teams.reason}")
        return None
    names = ", ".join(team.name for team in teams)
    style.say(f"{shown}: no team has to approve PRs in {repos}", style.NEEDS)
    style.say(f"  teams of {shown}: {names or 'none'}")
    style.say(
        "  Name the team of persons that approves their PRs: one of these, or a new name "
        "to make that team. An empty answer skips this."
    )
    name = typed(f"Team of {shown} (empty: skip): ")
    if not name:
        style.say("skipped")
        return None
    team = host.find_team(teams, name)
    if team is None:
        return new_team(org, name)
    if team.name != name:
        style.say(f"{name} is the team {team.name} of {shown}.")
    found = session.team_members(org.login, team, org.agents)
    if not found.changes and (found.differs or found.unread):
        tell([*found.differs, *unread_lines(org.login, found)])
        return None
    members, own = session.listed(host.team_members_url(org.login, team.slug)), session.own()
    logins = [] if isinstance(members, provider.Unread) else map(provider.login, members)
    if own and own not in map(str.lower, logins):
        you = f"You, {style.escaped(own)},"
        style.say(f"{you} are not in the team {team.name}: your approval does not count.")
    return team


def new_team(org: Organization, name: str) -> provider.Team | None:
    """Asks the members of a new team and whether to make it."""
    from epicycle import provider

    own = org.session.own()
    you = f"You, {style.escaped(own)}," if own else "You"
    style.say(f"{style.escaped(org.login)} has no team {name}. {you} would be one of its members.")
    answer = typed("Other members, logins separated by spaces (empty: only you): ")
    logins = [member.removeprefix("@") for member in answer.replace(",", " ").split()]
    members = {login.lower(): login for login in logins if login.lower() != own}
    judge = partial(
        provider.Session.new_team,
        org=org.login,
        name=name,
        members=tuple(members.values()),
        agents=org.agents,
    )
    found = judge(org.session)
    if not found.changes:
        tell([*found.differs, *unread_lines(org.login, found)])
        return None
    for change in found.changes:
        show_change(change)
    if not agreed("Make this team? [y/N] "):
        style.say("not made")
        return None
    unmade = settle(org.session, judge, found.changes)
    if unmade:
        tell(unmade)
        return None
    anew = org.session.anew()
    try:
        found = judge(anew)
    except provider.HostError as error:
        found = provider.Settings((), (("members", str(error)),))
    tell([*found.differs, *unread_lines(org.login, found)])
    for change in found.changes:
        tell(settle(org.session, judge, [change]))
    teams = anew.org_teams(org.login)
    return None if isinstance(teams, provider.Unread) else anew.host.find_team(teams, name)


def settle(
    session: provider.Session,
    judge: Callable[[provider.Session], provider.Settings],
    changes: Sequence[provider.Change],
) -> list[str]:
    """Prints each of changes that the host takes; returns a line per other one."""
    done, unmade, unread = session.settle(judge, changes)
    for line in done:
        style.doctor(style.OK, style.escaped(f"applied: {line}"))
    tell(unread)
    return [style.escaped(line) for line in unmade]


def tell(lines: list[str]) -> None:
    for line in lines:
        style.doctor(style.NEEDS, style.escaped(line))


def typed(question: str) -> str:
    print(style.line(question, style.NEEDS, sys.stdout), end="", flush=True)
    try:
        return input().strip()
    except EOFError:
        print()
        return ""


def agreed(question: str) -> bool:
    return typed(question).lower() in ("y", "yes")


def show_change(change: provider.Change) -> None:
    """A change --fix applies: at a terminal its value now and after, and whom it reaches."""
    if not style.styled(sys.stdout):
        style.doctor(style.OK, style.escaped(f"to apply: {change.line}"))
        return
    arrow = style.symbol("→", "->", sys.stdout)
    value = style.escaped(f"{change.setting}: {change.now} {arrow} {change.new}")
    style.say(value, style.NEEDS)
    reach = style.escaped(f"  reaches {change.reach}")
    print(style.color(style.render(reach, sys.stdout), style.DIM))


def user_lines(workspace: layout.Workspace) -> list[style.Finding]:
    """The findings on a workspace that names no user, or one who is not core in a listed repo.
    Trust is read as the agents' commands read it: the user's own token would make its login core.
    A broken field or app is left to its own problem, an unread repo to its settings' notice."""
    from epicycle import provider

    try:
        data = kit_config.read_object(workspace.root)
    except Failure:
        return []
    if kit_config.user_problems(data):
        return []
    user, sessions, findings = data.get(kit_config.USER.name), {}, []
    if user is None:
        return [style.Finding(style.NEEDS, kit_config.no_user(workspace.root))]
    for repo, entry in workspace.repos.items():
        if kit_config.repo_problems(repo, entry):
            continue
        host, name = provider.provider(kit_config.origin(entry))
        if host is None or name is None:
            continue
        try:
            if host.name not in sessions:
                sessions[host.name] = provider.session_of(host, workspace.root)
            session = sessions[host.name]
            session.repo(name)
        except provider.HostError:
            continue
        try:
            if not session.trusted(name, user):
                line = (
                    f"{user} cannot write to {name}, so agents ignore the answers of {user} "
                    f"there; give {user} write access, or correct `user` in the workspace's {CONFIG}"
                )
                findings.append(style.Finding(style.NEEDS, line, repo))
        except provider.HostError as error:
            line = f"cannot read whether {user} can write to {name}: {error}"
            findings.append(style.Finding(style.NOTE, line, repo))
    return findings


def workspace_doctor(workspace: layout.Workspace, account: str | None) -> list[style.Finding]:
    from epicycle import provider

    findings = []

    def found(kind: str, *lines: str, repo: str | None = None) -> None:
        findings.extend(style.Finding(kind, line, repo) for line in lines)

    workspace = layout.Workspace(Path(workspace.root).resolve(), workspace.repos, workspace.version)
    shared = sync.shared_line(workspace)
    if shared is not None:
        return [style.Finding(style.FAILED, shared)]
    config = kit_config.read_object(workspace.root)
    problems = kit_config.workspace_problems(config)
    found(style.FAILED, *(f"the workspace's {CONFIG}: {problem}" for problem in problems))
    found(style.FAILED, *filter(None, [kit_config.git_problem()]))
    try:
        dry = harness.Harness(workspace, harness.kit_tree(workspace), dry=True).write()
        found(style.FAILED, *(f"the harness's {stale}; run `epc sync`" for stale in dry.stale))
        found(style.FAILED, *(f"the harness: {refusal}" for refusal in dry.refused))
        for note in dry.notes:
            found(getattr(note, "kind", style.NOTE), f"the harness: {note}")
    except Failure as error:
        found(style.FAILED, f"the harness: {error}")
    sessions = {}
    identity = app_lines(workspace)[0]
    # A login that fails is named alone.
    broken = any(finding.kind == style.FAILED for finding in identity)
    limited = [] if broken else limits(workspace, account)
    for repo in workspace.repos:
        primary = layout.path(workspace, repo)
        if not (primary / ".git").is_dir():
            missing = f"the primary checkout of the repo {repo} is missing"
            entry = workspace.repos[repo]
            if not kit_config.repo_problems(repo, entry):
                missing += f"; run `epc repo add {repo}={shlex.quote(kit_config.origin(entry))}`"
            found(style.FAILED, missing, repo=repo)
            continue
        with contextlib.suppress(Failure):
            if not kit_config.checkout_commands(workspace, repo, primary).holds_check:
                found(style.NEEDS, kit_config.no_check(repo, primary), repo=repo)
        if (primary / CONFIG).is_file():
            found(style.FAILED, *checkout_problems(primary), repo=repo)
        elif not harness.conventions_note(workspace, repo).is_file():
            found(style.NOTE, no_note(workspace, repo), repo=repo)
        found(style.FAILED, *kit_hooks.problems(primary), repo=repo)
        found(style.FAILED, *moved_worktrees(workspace, repo), repo=repo)
        gone = layout.missed_worktrees(workspace, repo)
        found(style.FAILED, *(layout.gone_line(primary, record) for record in gone), repo=repo)
        found(style.FAILED, *filter(None, [gh_default_problem(primary)]), repo=repo)
        try:
            findings += remarks(workspace, repo, sessions)
        except provider.HostError as error:
            if all(finding.repo != repo for finding in limited):
                found(style.NOTE, f"cannot read the repo's settings: {error}", repo=repo)
        findings += fork_lines(workspace, repo, sessions)
    return findings + limited + user_lines(workspace) + identity


def app_lines(
    workspace: layout.Workspace,
) -> tuple[list[style.Finding], agent.Installed | None]:
    """Returns agent.doctor's answer.
    Applies to a workspace holding a repo whose origin is on GitHub."""
    from epicycle import agent
    from epicycle import provider

    repos = []
    for repo, entry in workspace.repos.items():
        host, name = (
            provider.provider(kit_config.origin(entry))
            if not kit_config.repo_problems(repo, entry)
            else (None, None)
        )
        if host is provider.PROVIDERS[0]:
            assert name is not None
            repos.append((repo, name))
    return agent.doctor(workspace.root, repos) if repos else ([], None)


def report(findings: list[style.Finding], ok: str) -> int:
    """Prints doctor's findings, grouped by repo at a terminal, else a line each."""
    failed = [finding for finding in findings if finding.kind == style.FAILED]
    rest = [finding for finding in findings if finding.kind != style.FAILED]
    if style.styled(sys.stdout) and style.styled(sys.stderr):
        show_report(failed, rest, ok)
    else:
        for finding in rest + failed:
            style.doctor(finding.kind, named(finding))
        if not failed:
            style.doctor(style.OK, ok)
    return 1 if failed else 0


def named(finding: style.Finding) -> str:
    return f"{layout.PRIMARY}/{finding.repo}: {finding.text}" if finding.repo else finding.text


def show_report(failed: list[style.Finding], rest: list[style.Finding], ok: str) -> None:
    """The failures and notes under the workspace and each repo,
    then the summary, and last what needs the user, with its count and commands."""
    needs = [finding for finding in rest if finding.kind == style.NEEDS]
    groups = {}
    for finding in [*failed, *(finding for finding in rest if finding.kind != style.NEEDS)]:
        folder = f"{layout.PRIMARY}/{finding.repo}" if finding.repo else "workspace"
        groups.setdefault(folder, []).append(finding)
    for folder, held in groups.items():
        style.say(folder)
        for finding in held:
            style.say(f"  {finding.text}", finding.kind)
    if groups:
        print()
    if failed:
        style.say(f"{len(failed)} failed", style.FAILED)
    else:
        style.say(f"{ok} ok", style.OK)
    if not needs:
        return
    print()
    for finding in needs:
        style.say(named(finding), style.NEEDS)
    if len(needs) > 1:
        commands = dict.fromkeys(finding.command for finding in needs if finding.command)
        run = ", then ".join(f"`{command}`" for command in commands)
        count = f"{len(needs)} need you"
        style.say(f"{count}: run {run}" if run else count, style.NEEDS)


# Seconds doctor's request for the check turn runs; one still waiting then has a working lock.
LOCK_WAIT = 2


def lock_problems(directory: Path) -> list[str]:
    """No problem for a request that runs,
    or that still waits after LOCK_WAIT seconds, which doctor ends."""
    try:
        request = subprocess.Popen(
            ["epc", "lock", "--", "true"],
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as error:
        return [
            f"the check lock: cannot run epc from PATH: {error.strerror or error}; run `{kit_hooks.INSTALL}`"
        ]
    try:
        err = request.communicate(timeout=LOCK_WAIT)[1]
    except subprocess.TimeoutExpired:
        return []
    finally:
        if request.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(request.pid, signal.SIGTERM)
            request.communicate()
    if request.returncode == 0:
        return []
    lines = [line.strip() for line in err.splitlines() if line.strip()]
    return [
        f"the check lock failed: {lines[-1] if lines else f'epc lock -- true exited {request.returncode}'}"
    ]


def doctor(directory: Path, account: str | None = None) -> tuple[list[style.Finding], str]:
    """Returns (the findings, what passed), report's arguments.
    account is a machine account to check beside the workspace's identity."""
    place = layout.locate(directory)
    if place is None:
        raise Failure(launcher.OUTSIDE)
    findings = workspace_doctor(place.workspace, account)
    locked = [style.Finding(style.FAILED, problem) for problem in lock_problems(directory)]
    return findings + locked, kit_name()
