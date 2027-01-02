"""`epc doctor`: finds the workspace's problems, fixes some and gives recommendations."""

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
from typing import Any

from . import config as kit_config
from . import environment
from . import harness
from . import hooks as kit_hooks
from . import launcher
from . import layout
from . import privacy
from . import style
from . import sync
from . import work
from .launcher import KIT
from .workspace import REMOVED
from .workspace import blocked_primary
from .workspace import gh_default_problem
from .workspace import restore_command

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Sequence

    from . import agent
    from . import provider

CONFIG = kit_config.CONFIG
Failure = kit_config.ConfigError

# What unread_line names.
LAST_MERGED, REQUIRED = "the last merged PR", "the required checks"
# The command that prints the recommendations.
SEE_RECOMMENDED = "epc doctor --recommended"
# The command that sets the recommended settings, with the limits.
APPLY_RECOMMENDED = "epc doctor --fix --recommended"
# What follows where no check is required.
UNHELD = "so GitHub lets a PR merge while its checks run or after they fail"

# Each recommendation on a repo's settings: what it gives, then for each field of GitHub's answer
# the value it recommends and the flag of `gh repo edit` that sets it.
RECOMMENDED = (
    (
        "GitHub deletes a merged branch, so merged branches do not pile up",
        {"delete_branch_on_merge": (True, "--delete-branch-on-merge")},
    ),
    (
        "you can set a PR to merge itself once it is approved and its checks pass",
        {"allow_auto_merge": (True, "--enable-auto-merge")},
    ),
    (
        "a PR merges by squash only, so its many commits become one on the default branch",
        {
            "allow_squash_merge": (True, "--enable-squash-merge"),
            "allow_merge_commit": (False, "--enable-merge-commit=false"),
            "allow_rebase_merge": (False, "--enable-rebase-merge=false"),
        },
    ),
)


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
        f"git has the worktree {place} at {recorded}, outside the workspace; run `epc sync`"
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


def unchecked_line(
    workspace: layout.Workspace, repo: str, last: Callable[[], tuple[int, bool] | None]
) -> str | None:
    """The warning for a repo whose full check is GitHub's, which ran none on the last merged PR.
    last gives Session.last_merged of the repo, and is called only for such a full check."""
    from epicycle.feature import takes_host_checks

    primary = layout.path(workspace, repo)
    commands = kit_config.checkout_commands(workspace, repo, primary)
    if not takes_host_checks(workspace, repo, commands, "HEAD"):
        return None
    found = last()
    if found is None or found[1]:
        return None
    return (
        f"GitHub ran no check on the last merged PR, #{found[0]}; "
        f"add a workflow that checks pull requests, or name a `check.feature` in `{CONFIG}`"
    )


def unrequired_line(
    workspace: layout.Workspace,
    repo: str,
    branch: str,
    page: str,
    requires: Callable[[], bool],
    commands: kit_config.Config | None = None,
) -> str | None:
    """The warning for a repo whose full check is GitHub's and whose default branch requires none.
    page: where to require them;
    requires gives Session.requires_check of branch, and is called only for such a full check.
    commands: the repo's config, where the primary checkout's is not the one to judge by."""
    from epicycle.feature import takes_host_checks

    primary = layout.path(workspace, repo)
    commands = commands or kit_config.checkout_commands(workspace, repo, primary)
    if not takes_host_checks(workspace, repo, commands, "HEAD") or requires():
        return None
    return f"{branch} requires no check, {UNHELD}; require them at {page}"


@dataclass(frozen=True)
class Unrequired:
    """A default branch that requires no check, where GitHub's checks are the full check."""

    line: str  # what doctor says without a change to make
    gain: str = ""  # what change gives
    change: provider.Change | None = None  # what requires the checks that pass
    planless: bool = False  # the repo's plan cannot require checks
    unread: Exception | None = None  # what failed to read while choosing the change


def unrequired_checks(
    workspace: layout.Workspace,
    repo: str,
    session: provider.Session,
    name: str,
    branch: str,
    offer: bool = True,
    commands: kit_config.Config | None = None,
) -> Unrequired | None:
    """None where branch requires a check, or GitHub's checks are not the full check.
    Where not offer, the merged PRs are not read and there is no change.
    commands is as for unrequired_line.
    Raises what provider.UNREADABLE holds where the read of what branch requires fails;
    a failed read after it is in unread."""
    from epicycle import provider

    host = session.host
    requires = partial(session.requires_check, name, branch)
    try:
        page = host.rulesets_page(name)
        line = unrequired_line(workspace, repo, branch, page, requires, commands)
    except provider.HostError as error:
        if not host.plan_lacks(error):
            raise
        return Unrequired(f"the repo's plan cannot require checks, {UNHELD}", planless=True)
    if line is None:
        return None
    if not offer:
        return Unrequired(line)
    try:
        passing = session.passing_checks(name, branch)
        if (
            not passing.checks
            or session.merge_queue(name, branch)
            or session.has_ruleset(name, host.REQUIRED_RULESET)
        ):
            return Unrequired(line)
    except provider.UNREADABLE as error:
        return Unrequired(line, unread=error)
    gain = host.checks_gain(branch, passing)
    return Unrequired(line, gain, host.checks_change(name, gain, passing))


def repeated_line(
    workspace: layout.Workspace, repo: str, last: Callable[[], tuple[int, bool] | None]
) -> str | None:
    """The recommendation for a repo that names a check.feature, where GitHub's checks would be
    the full check without it and ran on the last merged PR. last is as for unchecked_line."""
    from epicycle.feature import host_checks_usable

    primary = layout.path(workspace, repo)
    commands = kit_config.checkout_commands(workspace, repo, primary)
    if not commands.names_feature_check or not host_checks_usable(workspace, repo, "HEAD"):
        return None
    found = last()
    if found is None or not found[1]:
        return None
    return (
        f"GitHub's checks ran on the last merged PR, #{found[0]}; "
        "delete `check.feature` unless your project needs both"
    )


def unread_line(host: provider.GitHub, what: str, name: str, error: Exception) -> str:
    return style.escaped(f"cannot read {what} of {name}: {host.why(error)}")


def remarks(
    workspace: layout.Workspace, repo: str, sessions: dict[str, provider.Session | str]
) -> list[style.Finding]:
    """The findings on the Issues, the Actions secrets and the checks of a repo holding
    epicycle.json, and on the Issues of any fork.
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
    if not fork and not holds_kit(workspace, repo):
        return []
    findings = []
    if data.get("has_issues") is False:
        command = f"gh repo edit {name} --enable-issues"
        line = style.escaped(f"{name} has issues off; {style.ask(f'run `{command}`')}")
        findings.append(style.Finding(style.NEEDS, line, repo, command))
    branch = host.default_branch(data)
    if branch and not fork:
        count = 0
        with contextlib.suppress(*provider.UNREADABLE):
            count = session.open_secrets(name, branch)
        if count:
            line = style.escaped(host.secrets_note(name, branch, count))
            findings.append(style.Finding(style.NOTE, line, repo))
    if not fork:
        findings += check_findings(workspace, repo, session, name, branch, host.admin(data))
    return findings


def check_findings(
    workspace: layout.Workspace,
    repo: str,
    session: provider.Session,
    name: str,
    branch: str,
    admin: bool,
) -> list[style.Finding]:
    """The finding on the checks of the repo name, whose default branch is branch:
    that GitHub ran none, else that branch requires none."""
    from epicycle import provider

    what = LAST_MERGED
    findings = []
    # An epicycle.json that fails to load is checkout_problems' to name.
    with contextlib.suppress(Failure):
        try:
            line = unchecked_line(workspace, repo, partial(session.last_merged, name, branch))
            if line:
                return [style.Finding(style.NEEDS, style.escaped(line), repo)]
        except provider.UNREADABLE as error:
            findings.append(
                style.Finding(style.NOTE, unread_line(session.host, what, name, error), repo)
            )
        what = REQUIRED
        try:
            held = unrequired_checks(workspace, repo, session, name, branch, offer=admin)
        except provider.UNREADABLE as error:
            note = unread_line(session.host, what, name, error)
            return [*findings, style.Finding(style.NOTE, note, repo)]
        if held is None:
            return findings
        if held.unread:
            note = unread_line(session.host, what, name, held.unread)
            findings.append(style.Finding(style.NOTE, note, repo))
        if held.change:
            advice = style.Finding(style.ADVICE, held.gain, repo, APPLY_RECOMMENDED, admin=True)
            return [*findings, advice]
        kind = style.NOTE if held.planless else style.NEEDS
        findings.append(style.Finding(kind, style.escaped(held.line), repo))
    return findings


def agent_logins(
    workspace: layout.Workspace, account: str | None
) -> tuple[agent.Account | agent.App | None, tuple[str, ...]] | None:
    """(the agents' identity, the machine accounts among it and account);
    None where the config of the agents' login fails, which agent.doctor names."""
    from epicycle import agent

    try:
        who = agent.find_identity(*agent.workspace_agent(workspace.root))
        agent.check_key(who)
    except agent.NoApp:
        who = None
    except Failure:
        return None
    own = who.login if isinstance(who, agent.Account) else None
    return who, tuple({login.lower(): login for login in (own, account) if login}.values())


def read_limits(
    workspace: layout.Workspace,
    account: str | None,
    sessions: dict[str, provider.Session | str],
) -> list[tuple[str, provider.Limits | style.Finding]]:
    """What keeps the agents' login from merging its own PRs, read anew,
    in each repo that holds epicycle.json or that the login can write to,
    by its name in the workspace;
    a Finding in place of the limits where there is no session to read them.
    account: a machine account to check beside the workspace's identity.
    None where there is no login to check,
    and where the config of the agents' login fails, which agent.doctor names."""
    from epicycle import agent
    from epicycle import provider

    logins = agent_logins(workspace, account)
    if logins is None:
        return []
    who, accounts = logins
    if who is None and not accounts:
        return []
    found = []
    for repo in workspace.repos:
        place = access_repo(workspace, repo)
        if place is None:
            continue
        host, name = place
        agents = agent.Presence(who, name, Path(workspace.root)) if who else None
        try:
            session = user_session(host, sessions, workspace.root)
        except provider.HostError as error:
            unread = style.escaped(f"cannot read {name}: {error}")
            finding = style.Finding(style.FAILED, unread, repo, limit=True)
            if holds_kit(workspace, repo):
                found.append((repo, finding))
            continue
        kit = holds_kit(workspace, repo)
        if kit or can_write(session, name, accounts, agents):
            held = session.limits(name, accounts, agents)
            missing = any(finding.kind == style.FAILED for finding in held.findings)
            if missing and not held.admin and not kit:
                line = style.escaped(
                    f"agents may be able to merge in {name}, which you do not administer; "
                    "only the guard stops them"
                )
                held.findings = [style.Finding(style.NOTE, line, limit=True, admin=False)]
            found.append((repo, held))
    return found


def limits(workspace: layout.Workspace, account: str | None) -> list[style.Finding]:
    """The findings of read_limits, and a note where account can write to none of the repos."""
    findings, writes = [], []
    for repo, found in read_limits(workspace, account, {}):
        if isinstance(found, style.Finding):
            findings.append(found)
            continue
        findings += [replace(finding, repo=repo) for finding in found.findings]
        writes += [found.writes] if found.writes else []
    if account and writes and all(held[account] is False for held in writes):
        note = f"{account} cannot write to any of the repos checked"
        findings.append(style.Finding(style.NOTE, note))
    return findings


def holds_kit(workspace: layout.Workspace, repo: str) -> bool:
    return (layout.path(workspace, repo) / CONFIG).is_file()


def can_write(
    session: provider.Session, name: str, accounts: Sequence[str], agents: agent.Presence | None
) -> bool:
    """Whether a login of agents can write to the repo name on the host.
    False where the host hides that, as it does from a user who cannot write there;
    True where the read fails otherwise, for the limits to say why."""
    from epicycle import provider

    try:
        if agents and agents.app and agents.installation(name) is not None:
            return True
        found = (session.get(session.host.permission_url(name, login))[0] for login in accounts)
        return any(map(session.host.writes, found))
    except provider.UNREADABLE as error:
        return not (isinstance(error, provider.HostError) and error.status in (403, 404))


def access_repo(workspace: layout.Workspace, repo: str) -> tuple[provider.GitHub, str] | None:
    """(host, name there) of a repo that has an origin on a host."""
    from epicycle import provider

    entry = workspace.repos[repo]
    if kit_config.repo_problems(repo, entry):
        return None
    host, name = provider.provider(kit_config.origin(entry))
    if host is None:
        return None
    assert name is not None
    return host, name


Lacked = list[tuple[str, dict[str, tuple[bool, str]]]]


def lacked(data: dict[str, Any]) -> Lacked:
    """(gain, the entries of RECOMMENDED's fields) of each recommendation
    that the repo answer data does not follow, with the fields that differ alone.
    GitHub leaves the fields out for those who cannot write to the repo."""
    missing = []
    for gain, settings in RECOMMENDED:
        differ = {
            field: entry for field, entry in settings.items() if data.get(field) is (not entry[0])
        }
        if differ:
            missing.append((gain, differ))
    return missing


def offered(session: provider.Session, name: str, data: dict[str, Any]) -> Lacked:
    """lacked(data) without auto-merge in a private repo whose plan lacks rulesets:
    GitHub gives both to private repos from the same plans on."""
    missing = lacked(data)
    auto = "allow_auto_merge"
    branch = session.host.default_branch(data)
    if (
        data.get("private") is True
        and branch
        and any(auto in differ for _, differ in missing)
        and session.lacks_rulesets(name, branch)
    ):
        return [(gain, differ) for gain, differ in missing if auto not in differ]
    return missing


def flagged(missing: Lacked) -> list[tuple[str, str]]:
    """(the flags of `gh repo edit`, gain) of each recommendation in missing."""
    return [(" ".join(flag for _, flag in differ.values()), gain) for gain, differ in missing]


def missing_settings(data: dict[str, Any]) -> list[tuple[str, str]]:
    return flagged(lacked(data))


def setting_lines(name: str, missing: list[tuple[str, str]]) -> list[str]:
    """What --recommended prints on the settings missing_settings gives for the repo name."""
    if not missing:
        return []
    command = " ".join(["gh repo edit", name, *(flags for flags, _ in missing)])
    lines = [
        f"with the recommended settings for {name}:",
        *(f"  - {gain}" for _, gain in missing),
        f"  {style.ask(f'run `{command}`')}",
    ]
    return [style.escaped(line) for line in lines]


def host_config(host: provider.GitHub, data: object, branch: str) -> kit_config.Config:
    """The config in the contents answer data on branch.
    Raises provider.HostError where it is not valid."""
    from epicycle import provider

    try:
        text = host.file_bytes(data)
        return kit_config.Config(kit_config.as_object(kit_config.parse(text)))
    except kit_config.ConfigError as error:
        raise provider.HostError(f"on {branch}: {error}")


def setting_changes(
    workspace: layout.Workspace, repo: str, sessions: dict[str, provider.Session | str]
) -> tuple[bool, list[provider.Change], provider.HostError | None]:
    """(whether the user administers the repo, what sets the recommended settings that it lacks
    and requires its checks, the failed read of its checks).
    No change for a fork, and one with epicycle.json neither in the primary checkout
    nor on its default branch. Raises provider.HostError where another read fails."""
    from epicycle import provider

    found = access_repo(workspace, repo)
    if found is None:
        return False, [], None
    host, name = found
    session = user_session(host, sessions, workspace.root)
    data = session.repo(name)
    if host.fork(data):
        return False, [], None
    name = host.full_name(data, name)
    missing = offered(session, name, data)
    branch = host.default_branch(data)
    here = holds_kit(workspace, repo)
    adopted = None  # GitHub's answer on its epicycle.json, which may be newer than the one here
    if not here:
        adopted = session.contents(name, CONFIG, branch) if branch else None
        if adopted is None:
            return False, [], None
    changes = [
        host.settings_change(name, gain, {field: value for field, (value, _) in differ.items()})
        for gain, differ in missing
    ]
    failed = None
    try:
        with contextlib.suppress(Failure):
            held = None
            # Without its primary checkout, a repo has no workflows to judge by.
            if branch and layout.has_checkout(layout.path(workspace, repo)):
                if here:
                    adopted = session.contents(name, CONFIG, branch)
                commands = None if adopted is None else host_config(host, adopted, branch)
                held = unrequired_checks(workspace, repo, session, name, branch, commands=commands)
            if held and held.unread:
                raise held.unread
            if held and held.change:
                changes.append(held.change)
    except provider.UNREADABLE as error:
        known = isinstance(error, provider.HostError)
        failed = error if known else provider.HostError(host.why(error))
    return host.admin(data), changes, failed


@dataclass
class Settings:
    """The recommended settings that the adopted repos of a workspace lack, their checks too."""

    # Of the repos that the user administers.
    changes: list[provider.Change] = field(default_factory=list)
    # A repo lacks one, whoever administers it.
    lacking: bool = False
    # The failed reads, by the repo's name in the workspace.
    unread: dict[str, provider.HostError] = field(default_factory=dict)


def settings_in_reach(
    workspace: layout.Workspace, sessions: dict[str, provider.Session | str]
) -> Settings:
    from epicycle import provider

    found = Settings()
    for repo in workspace.repos:
        try:
            admin, changes, failed = setting_changes(workspace, repo, sessions)
        except provider.HostError as error:
            found.unread[repo] = error
            continue
        if failed:
            found.unread[repo] = failed
        found.lacking |= bool(changes)
        found.changes += changes if admin else []
    return found


def unread_settings(
    workspace: layout.Workspace,
    unread: dict[str, provider.HostError],
    findings: list[style.Finding],
) -> list[style.Finding]:
    """A note on each repo of unread whose error no finding of the repo has."""
    notes = []
    for repo, error in unread.items():
        # Without its note, whose time differs between two reads.
        message = error.args[0]
        if any(held.repo == repo and message in held.text for held in findings):
            continue
        place = access_repo(workspace, repo)
        assert place is not None
        line = style.escaped(f"cannot read {place[1]}: {error}")
        notes.append(style.Finding(style.NOTE, line, repo))
    return notes


def recommendations(
    workspace: layout.Workspace, repo: str, sessions: dict[str, provider.Session | str]
) -> tuple[str, list[tuple[str, str]], str | None, str | None, bool]:
    """The recommendations of a repo holding epicycle.json that is not a fork, empty for another:
    (its name on the host, flagged settings, repeated_line, the line on a failed read,
    whether the user administers the repo)."""
    from epicycle import provider

    nothing = "", [], None, None, False
    found = access_repo(workspace, repo) if holds_kit(workspace, repo) else None
    if found is None:
        return nothing
    host, name = found
    try:
        session = user_session(host, sessions, workspace.root)
        data = session.repo(name)
    except provider.HostError as error:
        return name, [], None, style.escaped(f"cannot read {name}: {error}"), False
    if host.fork(data):
        return nothing
    full = host.full_name(data, name)
    line = unread = None
    merged = partial(session.last_merged, full, host.default_branch(data))
    # An epicycle.json that fails to load is checkout_problems' to name.
    with contextlib.suppress(Failure):
        try:
            line = repeated_line(workspace, repo, merged)
        except provider.UNREADABLE as error:
            unread = unread_line(host, LAST_MERGED, full, error)
    return full, flagged(offered(session, full, data)), line, unread, host.admin(data)


def check_lines(
    workspace: layout.Workspace,
    repo: str,
    sessions: dict[str, provider.Session | str],
    name: str,
) -> list[str]:
    """What --recommended prints on the checks to require in the repo name.
    Raises what provider.UNREADABLE holds where a read fails."""
    found = access_repo(workspace, repo)
    assert found is not None
    host = found[0]
    session = user_session(host, sessions, workspace.root)
    branch = host.default_branch(session.repo(name))
    held = None
    # An epicycle.json that fails to load is checkout_problems' to name.
    with contextlib.suppress(Failure):
        held = unrequired_checks(workspace, repo, session, name, branch) if branch else None
    if held and held.unread:
        raise held.unread
    if not held or not held.change:
        return []
    lines = [
        f"with the required checks for {name}:",
        f"  - {held.gain}",
        f"  run `{APPLY_RECOMMENDED}`, or require them at {host.rulesets_page(name)}",
    ]
    return [style.escaped(line) for line in lines]


def recommended(directory: Path) -> int:
    """Prints the recommendations of each repo. Returns 1 where a read fails."""
    from epicycle import provider

    place = layout.locate(directory)
    if place is None:
        raise Failure(launcher.OUTSIDE)
    sessions, lines, status = {}, [], 0
    for repo in place.workspace.repos:
        name, missing, line, unread, admin = recommendations(place.workspace, repo, sessions)
        lines += setting_lines(name, missing)
        if line:
            lines.append(style.escaped(f"{name}: {line}"))
        if unread:
            style.error("epc doctor", unread)
            status = 1
        if admin:
            try:
                lines += check_lines(place.workspace, repo, sessions, name)
            except provider.UNREADABLE as error:
                host = provider.PROVIDERS[0]
                style.error("epc doctor", unread_line(host, REQUIRED, name, error))
                status = 1
    for line in lines:
        style.say(line)
    if not lines and not status:
        style.say("no recommendations")
    return status


def check_account(login: str) -> None:
    """Raises Failure unless GitHub answers that login is a user."""
    from epicycle import provider

    host = provider.PROVIDERS[0]
    try:
        found = user_session(host, {}, Path.cwd()).get(host.account_url(login))[0]
    except provider.HostError as error:
        if error.status != 404:
            raise Failure(f"cannot read --account {login}: {error}") from None
        found = None
    if not isinstance(found, dict) or found.get("type") != "User":
        raise Failure(f"--account {login} is not a GitHub user")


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


def fix(directory: Path, account: str | None, recommended: bool = False) -> int:
    """The local fixes, the limits on GitHub and, where recommended, the recommended settings,
    then doctor's report.
    A config failing to load runs no fix.
    Returns 1 where a fix failed or a problem remains."""
    from epicycle import provider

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
    in_session = environment.agent_session()
    changing = not in_session and sys.stdin.isatty() and sys.stdout.isatty()
    unread: dict[str, provider.HostError] = {}
    if changing:
        unread = fix_github(workspace, account, recommended)
        sys.stdout.flush()
    findings, ok = doctor(directory, account=account)
    # The report's dry run of the harness refuses what the write refused.
    failed = [finding for finding in failed if finding not in findings]
    command = provider.Limits.COMMAND
    fixable = any(held.command == command and held.admin for held in findings)
    if not changing:
        if recommended:
            sessions: dict[str, provider.Session | str] = {}
            settings = settings_in_reach(workspace, sessions)
            unread = settings.unread
            due = fixable or bool(settings.changes)
            due = due or (settings.lacking and maybe_agents(workspace, account, sessions))
        else:
            # In an agent session, the findings on the limits already ask the user.
            due = fixable and not in_session
        if due:
            given = [command, *(["--recommended"] if recommended else [])]
            given += ["--account", shlex.quote(account)] if account else []
            command = " ".join(given)
            why = (
                "an agent session changes nothing on GitHub"
                if in_session
                else "changing GitHub needs a terminal"
            )
            line = f"{why}; ask the user to run `{command}`"
            findings.append(style.Finding(style.NEEDS, line, command=command))
    findings += unread_settings(workspace, unread, findings)
    return report(failed + findings, ok)


def maybe_agents(
    workspace: layout.Workspace,
    account: str | None,
    sessions: dict[str, provider.Session | str],
) -> bool:
    """Whether the login that reads may be the agents' account, which tells nothing
    of the repos the user administers: it is one, or GitHub does not name it."""
    from epicycle import provider

    logins = agent_logins(workspace, account)
    try:
        own = user_session(provider.PROVIDERS[0], sessions, workspace.root).token_user.get("login")
    except provider.HostError:
        return True
    return own is None or own.lower() in map(str.lower, logins[1] if logins else ())


def fix_github(
    workspace: layout.Workspace, account: str | None, recommended: bool
) -> dict[str, provider.HostError]:
    """Asks the user at the terminal for the teams, then once for all changes,
    the limits' and, where recommended, the recommended settings',
    and makes those that a second reading still finds due.
    What stays missing or unread is left to doctor's report,
    but for the failed reads of the settings, which it returns by repo."""
    from epicycle import provider

    sessions: dict[str, provider.Session | str] = {}
    found = limits_in_reach(workspace, account, sessions)
    if not any(line.kind == style.FAILED for held in found.values() for line in held.findings):
        found = {}
    lacked_settings = settings_in_reach(workspace, sessions) if recommended else Settings()
    settings, unread = lacked_settings.changes, lacked_settings.unread
    if not found and not lacked_settings.lacking:
        return unread
    session = user_session(provider.PROVIDERS[0], sessions, workspace.root)
    logins = agent_logins(workspace, account)
    accounts = logins[1] if logins else ()
    try:
        own = session.token_user.get("login")
        why = "GitHub does not name it"
    except provider.HostError as error:
        own, why = None, str(error)
    if own is not None and own.lower() in map(str.lower, accounts):
        fix = switch(workspace, session.host)
        refuse(f"changed nothing on GitHub: `epc` runs as the agents' account {own}; {fix}")
        return unread
    if not found and not settings:
        return unread
    if own is None:
        refuse(f"changed nothing on GitHub: cannot read whose login this is: {why}")
        return unread
    asked: dict[str, list[provider.Limits]] = {}
    for held in found.values():
        if held.teamless and held.admin:
            asked.setdefault(held.teamless, []).append(held)
    teams = {org: ask_team(org, repos, own) for org, repos in asked.items()}
    listed: list[provider.Change] = []
    # A ruleset may ask less than the user agreed to: without its team, once that is refused.
    agreed_to: set[str] = set()

    def plan(change: provider.Change) -> bool:
        listed.append(change)
        return True

    for org, team in teams.items():
        if team and not team.number:
            plan(session.new_team(org, team.name, own))
    for held in found.values():
        set_limits(held, teams.get(held.teamless or ""), plan)
        agreed_to.update(change.line for change in held.changes(None))
    for change in settings:
        plan(change)
    if not listed:
        return unread
    style.say("Changes on GitHub:")
    for change in listed:
        mark = "recommended: " if change.recommended else "required: "
        style.say(f"  {mark if recommended else ''}{change.line}")
    if not agreed("Make these changes? [y/N] "):
        line = "changed nothing on GitHub"
        if {change.recommended for change in listed} == {True, False}:
            line += f"; `{provider.Limits.COMMAND}` asks for the required changes alone"
        style.say(line)
        return unread
    agreed_to.update(change.line for change in listed)

    def make(change: provider.Change) -> bool:
        return change.line in agreed_to and send(session, change) is not None

    # The same token, whatever login gh has by now.
    anew: dict[str, provider.Session | str] = {session.host.name: session.anew()}
    found = limits_in_reach(workspace, account, anew) if found else {}
    due = {held.teamless for held in found.values()}
    for org, team in teams.items():
        if team and not team.number and org in due:
            made = send(session, session.new_team(org, team.name, own))
            teams[org] = replace(team, number=made["id"], slug=made["slug"]) if made else None
        elif team and team.number and org in due and unfit(session, org, team, accounts):
            teams[org] = None
    for held in found.values():
        set_limits(held, teams.get(held.teamless or ""), make)
    if settings:
        again = settings_in_reach(workspace, anew)
        unread.update(again.unread)
        for change in again.changes:
            make(change)
    return unread


def limits_in_reach(
    workspace: layout.Workspace,
    account: str | None,
    sessions: dict[str, provider.Session | str],
) -> dict[str, provider.Limits]:
    found = read_limits(workspace, account, sessions)
    return {repo: held for repo, held in found if not isinstance(held, style.Finding)}


def set_limits(
    held: provider.Limits, team: provider.Team | None, make: Callable[[provider.Change], bool]
) -> None:
    """Gives make each change that sets a limit of held.
    The ruleset asks no team without the role Write, nor one that make did not give it."""
    from epicycle import provider

    if team and held.teamless and held.admin:
        try:
            role = held.team_role(team)
            if role and not make(role):
                team = None
        except provider.UNREADABLE as error:
            what = f"cannot read the role of the team {team.name} in {held.repo}"
            refuse(f"{what}: {held.host.why(error)}")
            team = None
    for change in held.changes(team):
        make(change)


def send(session: provider.Session, change: provider.Change) -> dict[str, Any] | None:
    """Makes the change and prints what came of it.
    Returns GitHub's answer, empty where it has none, and None for a change not made:
    one refused, or a recommended one that the answer does not show."""
    from epicycle import provider

    method, url, data = change.request
    try:
        answer = session.get(url, method, data)[0]
    except provider.HostError as error:
        refuse(f"not made: {change.line}: {session.host.why(error)}")
        return None
    answer = answer or {}
    if change.recommended and not shows(answer, data):
        refuse(f"not made: {change.line}: GitHub's answer does not show it")
        return None
    style.doctor(style.OK, style.escaped(f"made: {change.line}"))
    return answer


def shows(answer: object, sent: object) -> bool:
    """Whether answer has all that was sent, at every depth; it may have more,
    except where an empty list was sent, which asks for none."""
    if isinstance(sent, dict):
        return isinstance(answer, dict) and all(
            field in answer and shows(answer[field], value) for field, value in sent.items()
        )
    if isinstance(sent, list):
        if not isinstance(answer, list) or (answer and not sent):
            return False
        return all(any(shows(found, entry) for found in answer) for entry in sent)
    return type(answer) is type(sent) and answer == sent


def refuse(line: str) -> None:
    style.doctor(style.FAILED, style.escaped(line))


def switch(workspace: layout.Workspace, host: provider.GitHub) -> str:
    """The fix of a login of `gh` that is the agents' account."""
    from epicycle import agent

    data = kit_config.read_object(workspace.root)
    user = None if kit_config.user_problems(data) else data.get(kit_config.USER.name)
    return agent.switch_fix(host, user, to_user=True)


def ask_team(org: str, asked: list[provider.Limits], own: str) -> provider.Team | None:
    """The team the user names to approve, with the number 0 for a new one;
    None where the user skips or the team cannot approve.
    asked: the limits of the repos of org that need it."""
    from epicycle import provider

    session = asked[0].session
    try:
        teams = session.teams(org)
    except provider.UNREADABLE as error:
        refuse(f"cannot read the teams of {org}: {session.host.why(error)}")
        return None
    repos = ", ".join(held.repo for held in asked)
    style.say(style.escaped(f"{org}: no team has to approve the PRs of {repos}"), style.NEEDS)
    names = ", ".join(team.name for team in teams) or "none"
    style.say(style.escaped(f"  teams of {org}: {names}"))
    name = typed("Team that approves them, or the name of a new team (empty: none): ")
    if not name:
        return None
    team = session.host.find_team(teams, name)
    if team is None:
        return provider.Team(0, "", name)
    return None if unfit(session, org, team, asked[0].accounts, own) else team


def unfit(
    session: provider.Session,
    org: str,
    team: provider.Team,
    accounts: Sequence[str],
    own: str | None = None,
) -> bool:
    """Whether the team cannot approve for a person, printed with its page.
    own: the user's login, for a line where it is not in the team."""
    from epicycle import provider

    page = session.host.team_page(org, team.slug)
    try:
        members = session.team_members(org, team.slug)
    except provider.UNREADABLE as error:
        refuse(f"cannot read the members of the team {team.name}: {session.host.why(error)}")
        return True
    inside = [account for account in accounts if account.lower() in members]
    if inside:
        refuse(
            f"the team {team.name} cannot approve: the agents' account {inside[0]} is in it; "
            f"remove it at {page}"
        )
    elif not members:
        refuse(f"the team {team.name} has no members; add one at {page}")
    elif own and own.lower() not in members:
        line = f"you, {own}, are not in the team {team.name}, so your approval will not count"
        style.doctor(style.NEEDS, style.escaped(f"{line}; its page is {page}"))
    return bool(inside) or not members


def typed(question: str) -> str:
    print(style.line(question, style.NEEDS, sys.stdout), end="", flush=True)
    try:
        return input().strip()
    except EOFError:
        print()
        return ""


def agreed(question: str) -> bool:
    return typed(question).lower() in ("y", "yes")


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


def term_lines(root: Path) -> list[style.Finding]:
    """A note with the number of private terms, and one on each file of .epicycle/
    that is neither epc's nor the list: the list under another name."""
    from . import autopilot
    from . import orchestrator

    folder, listing = root / layout.LOCAL, root / privacy.LIST
    paths = (harness.KIT_COPY, harness.OWN_AGENTS, layout.SHIMS, orchestrator.FILE, REMOVED)
    # What epc writes in the folder.
    written = [Path(path).name for path in paths]
    written += [autopilot.LOCK, autopilot.SHOWN, autopilot.SINCE, sync.LOCK]

    def is_list(path: Path) -> bool:
        # Where the file system ignores case, the list may show under another spelling.
        try:
            return path.samefile(listing)
        except OSError:
            return path.name == listing.name

    try:
        count = len(privacy.listed(root))
        files = sorted(os.listdir(folder)) if folder.exists() else []
    except layout.LayoutError as error:
        return [style.Finding(style.FAILED, str(error))]
    except OSError as error:
        return [style.Finding(style.FAILED, f"cannot read {folder}: {error.strerror}")]
    lines = [f"{count} private term{'' if count == 1 else 's'} in {privacy.LIST}"]
    lines += [
        f"{layout.LOCAL}/{style.escaped(name)} is not a file of epc's; "
        f"private terms are read from {privacy.LIST} alone"
        for name in files
        if name not in written
        and not is_list(folder / name)
        and not name.startswith(".")
        and not name.endswith(".new")
    ]
    return [style.Finding(style.NOTE, line) for line in lines]


def workspace_doctor(workspace: layout.Workspace, account: str | None) -> list[style.Finding]:
    from epicycle import provider

    findings = []

    def found(kind: str, *lines: str, repo: str | None = None) -> None:
        findings.extend(style.Finding(kind, line, repo) for line in lines)

    workspace = layout.Workspace(Path(workspace.root).resolve(), workspace.repos)
    shared = work.shared_line(workspace)
    if shared is not None:
        return [style.Finding(style.FAILED, shared)]
    config = kit_config.read_object(workspace.root)
    problems = kit_config.workspace_problems(config)
    found(style.FAILED, *(f"the workspace's {CONFIG}: {problem}" for problem in problems))
    found(style.FAILED, *filter(None, [kit_config.git_problem()]))
    dry = harness.Harness(workspace, dry=True).write()
    found(style.FAILED, *(f"the harness's {stale}; run `epc sync`" for stale in dry.stale))
    found(style.FAILED, *(f"the harness: {refusal}" for refusal in dry.refused))
    off, unread = harness.settings_faults(workspace.root)
    found(style.FAILED, *(line for line in unread.values() if line not in dry.refused))
    found(style.NOTE, *(f"the harness: {note}" for note in dry.notes))
    # An unhooked session's line names the file that turns the hooks off.
    line = harness.unhooked_line(workspace.root) or off
    found(style.FAILED if off else style.NEEDS, *filter(None, [line]))
    findings += term_lines(workspace.root)
    sessions, advice = {}, []
    identity = app_lines(workspace)
    # A login that fails is named alone.
    broken = any(finding.kind == style.FAILED for finding in identity)
    limited = [] if broken else limits(workspace, account)
    for repo in workspace.repos:
        primary = layout.path(workspace, repo)
        if not layout.has_checkout(primary):
            restore = restore_command(workspace, [repo])
            missing = f"the primary checkout of the repo {repo} is missing; run `{restore}`"
            if blocked := blocked_primary(primary, repo):
                missing = f"{blocked}, then run `{restore}`"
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
            _, missing, line, _, admin = recommendations(workspace, repo, sessions)
            advised: list[tuple[str, str | None]]
            advised = [(gain, APPLY_RECOMMENDED) for _, gain in missing]
            advised += [(line, None)] if line else []
            advice += [
                style.Finding(style.ADVICE, text, repo, command, admin=admin)
                for text, command in advised
            ]
        except provider.HostError as error:
            if all(finding.repo != repo for finding in limited):
                found(style.NOTE, f"cannot read the repo's settings: {error}", repo=repo)
        findings += fork_lines(workspace, repo, sessions)
    return findings + limited + user_lines(workspace) + identity + advice


def app_lines(workspace: layout.Workspace) -> list[style.Finding]:
    """agent.doctor's findings, in a workspace with a repo whose origin is on GitHub."""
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
    return agent.doctor(workspace.root, repos) if repos else []


def report(findings: list[style.Finding], ok: str) -> int:
    """Prints doctor's findings, grouped by repo at a terminal, else a line each;
    of the recommendations, only their number."""
    if count := sum(finding.kind == style.ADVICE for finding in findings):
        noun = "recommendation" if count == 1 else "recommendations"
        line = f"{count} {noun}; run `{SEE_RECOMMENDED}`"
        findings = [finding for finding in findings if finding.kind != style.ADVICE]
        findings.append(style.Finding(style.NOTE, line, command=SEE_RECOMMENDED))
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
