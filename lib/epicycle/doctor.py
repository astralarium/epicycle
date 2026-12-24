"""epc doctor: the workspace's problems and notices, and --fix for what it can change."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from . import check as kit_check
from . import config as kit_config
from . import environment
from . import harness
from . import hooks as kit_hooks
from . import launcher
from . import layout
from . import style
from . import sync
from .check import AGENTS_IMPORT
from .check import AGENTS_MD
from .check import AGENTS_MD_BLOCKS
from .check import CLAUDE_MD
from .check import CORE
from .check import block_problems
from .check import find_blocks
from .check import first_difference
from .check import outside_code
from .check import read_lines
from .check import words
from .install import COMMIT
from .install import HANDED_OFF
from .install import INSTALLER
from .install import PIN_COMMIT
from .install import RELEASE
from .install import Releases
from .install import config_problems
from .install import git
from .install import is_kit
from .install import marked_files
from .install import project_blocks
from .install import release_pin
from .install import runs_installer
from .launcher import short
from .workspace import gh_default_problem

if TYPE_CHECKING:
    from . import agent
    from . import provider

CONFIG = kit_config.CONFIG
Failure = kit_config.ConfigError
CONVERT = launcher.CONVERT


def pins_commit(config: dict[str, Any]) -> bool:
    return isinstance(config.get(PIN_COMMIT), str) and bool(COMMIT.fullmatch(config[PIN_COMMIT]))


VERIFY_SKILL = kit_check.VERIFY_SKILL


def check_verify_skill(root: Path, texts: dict[str, str], at: str) -> list[str]:
    """A file check_blocks reads already has its words compared; a git-ignored one does not."""
    path = root / VERIFY_SKILL
    parts = Path(VERIFY_SKILL).parts
    for i in range(1, len(parts) + 1):
        link = root.joinpath(*parts[:i])
        if link.is_symlink() and not link.exists():
            return [
                f"link {Path(*parts[:i]).as_posix()} is broken; it points at {os.readlink(link)}"
            ]
    if not path.is_file():
        return []
    try:
        with open(path, encoding="utf-8", newline="") as f:
            lines = f.readlines()
        found = [b for b in find_blocks(VERIFY_SKILL, lines) if b.name == "verify"]
        compared = {(root / rel).resolve() for rel in marked_files(root)}
    except (UnicodeDecodeError, Failure) as error:
        return [f"{VERIFY_SKILL}: {error}"]
    if not found:
        return [f"{VERIFY_SKILL} holds no verify block; open the skill with the kit's verify block"]
    if path.resolve() in compared or "verify" not in texts:
        return []
    kit = words(texts["verify"])
    return [
        f"{VERIFY_SKILL}:{b.start + 1}: block verify differs from {at} {first_difference(kit, here)}"
        for b in found
        for here in [words("".join(lines[b.start + 1 : b.end]))]
        if here != kit
    ]


def check_blocks(root: Path, texts: dict[str, str], at: str) -> list[str]:
    """at names the kit's source."""
    problems = []
    for rel, lines, found in project_blocks(root):
        for block in found:
            if (
                block.name in AGENTS_MD_BLOCKS
                and (root / rel).resolve() != (root / AGENTS_MD).resolve()
            ):
                problems.append(
                    f"{rel}:{block.start + 1}: block {block.name} belongs only in {AGENTS_MD}, "
                    "which every agent loads"
                )
        problems += block_problems(rel, lines, found, texts, at)
    return problems


def check_core(root: Path, texts: dict[str, str]) -> list[str]:
    if CORE not in texts:
        return []
    if not (root / AGENTS_MD).is_file():
        return [f"{AGENTS_MD} is missing; run `epc install`"]
    try:
        found = find_blocks(AGENTS_MD, read_lines(root, AGENTS_MD))
    except Failure as error:
        return [str(error)]
    if any(b.name == CORE for b in found):
        return []
    return [f"{AGENTS_MD} holds no core block; run `epc install`"]


def check_claude_import(root: Path) -> list[str]:
    """Claude Code loads the core block through CLAUDE.md's import of AGENTS.md."""
    path = root / CLAUDE_MD
    if not path.is_file() or path.resolve() == (root / AGENTS_MD).resolve():
        return []
    try:
        lines = read_lines(root, CLAUDE_MD)
    except Failure as error:
        return [str(error)]
    if any(AGENTS_IMPORT.search(line) for _, line in outside_code(lines)):
        return []
    return [f"{CLAUDE_MD} imports no {AGENTS_MD}; add the line @{AGENTS_MD}"]


def pin_problems(releases: Releases, config: dict[str, Any]) -> list[str]:
    """config_problems reports a version that is not a non-empty string."""
    version, commit = config.get("version"), config["commit"]
    if not isinstance(version, str) or not version:
        return []
    if not RELEASE.fullmatch(version):
        return [
            f"{CONFIG}: {version} is not a release version (vMAJOR.MINOR.PATCH); run `epc update <version>`"
        ]
    try:
        resolved = releases.resolve(version)
    except launcher.Failure as error:
        return [f"{CONFIG}: {error}"]
    return (
        []
        if resolved == commit
        else [f"{CONFIG}: {version} points at {short(resolved)}, but {CONFIG} pins {short(commit)}"]
    )


def placed_folder(
    workspace: layout.Workspace, version: str, where: str
) -> tuple[Path | None, list[str]]:
    """Returns (folder or None, problems); the problem of a missing folder names `epc install`."""
    folder = launcher.version_tree(workspace.root, version)
    if folder is not None:
        return folder, []
    return None, [
        f"the version folder {Path(workspace.root) / layout.VERSIONS / version} is missing; "
        f"run `epc install` {where}"
    ]


def pinned_blocks(
    workspace: layout.Workspace, config: dict[str, Any]
) -> tuple[dict[str, str] | None, list[str]]:
    """(the blocks of the version folder the checkout pins, the problems reading them)."""
    problems = pin_problems(Releases(), config)
    if problems:
        return None, problems
    folder, problems = placed_folder(workspace, config["version"], "in the checkout")
    if folder is None:
        return None, problems
    try:
        return kit_check.kit_blocks(folder), []
    except (Failure, OSError) as error:
        return None, [str(error)]


def checkout_problems(workspace: layout.Workspace, root: Path) -> list[str]:
    kit = is_kit(root)
    # A workspace pinned to main runs the kit primary's working tree for every checkout.
    primary = launcher.kit_primary(workspace) if workspace.version == layout.MAIN else None
    problems = []
    config = None
    try:
        _, config = kit_config.read(root)
        problems += [
            f"{CONFIG}: {p}" for p in config_problems(config, pinned=not kit and primary is None)
        ]
        config = config if isinstance(config, dict) else None
    except Failure as error:
        problems.append(str(error))
    texts, at = None, None
    if config is not None and kit:
        problems += [
            f"{CONFIG}: {key} stays unset in the kit, which runs its working tree"
            for key in kit_config.PIN
            if key in config
        ]
        texts, at = kit_check.kit_blocks(root), "the kit's working tree"
    elif config is not None and primary is not None:
        texts, at = kit_check.kit_blocks(primary), f"the kit's working tree at {primary}"
    elif config is not None and pins_commit(config) and release_pin(config.get("version"), None)[0]:
        texts, found = pinned_blocks(workspace, config)
        problems += found
        at = f"kit commit {short(config['commit'])}"
    elif config is not None:
        problems.append(f"blocks unchecked until {CONFIG} pins a release and its commit")
    if texts is not None:
        assert at
        problems += check_verify_skill(root, texts, at)
        try:
            problems += check_blocks(root, texts, at)
        except Failure as error:
            problems.append(str(error))
        problems += check_core(root, texts)
    claude = root / CLAUDE_MD
    if claude.is_symlink() and not claude.exists():
        problems.append(
            f"link {CLAUDE_MD} is broken, pointing at {os.readlink(claude)}; delete the link, then run "
            "`epc install`"
        )
    elif not claude.exists():
        problems.append(f"{CLAUDE_MD} is missing; run `epc install`")
    elif not claude.is_file():
        problems.append(f"{CLAUDE_MD} is no file; delete {CLAUDE_MD}, then run `epc install`")
    problems += check_claude_import(root)
    return problems


# A repo's line: (the repo's folder, what holds).
OF_REPO = re.compile(rf"({layout.PRIMARY}/[^ :]+): (.*)", re.DOTALL)
# The command a line says to run.
RUN = re.compile(r"run `([^`]+)`")
# A summary line of a handed-off doctor.
FAILED = re.compile(r"[0-9]+ failed")


def handed_off(folder: Path, root: Path) -> list[str]:
    command = folder / INSTALLER
    env = {**environment.copy(), HANDED_OFF: "1"}
    try:
        run = subprocess.run(
            [str(command), "doctor"], cwd=root, env=env, capture_output=True, text=True
        )
    except OSError as error:
        return [f"cannot run {command}: {error.strerror}"]
    prefix = "epc doctor: "
    word = f"{style.FAILED}: "  # a release before the words prints none
    found = [
        line[len(prefix) :].removeprefix(word)
        for line in run.stderr.splitlines()
        if line.startswith(prefix)
    ]
    found = [problem for problem in found if not FAILED.fullmatch(problem)]
    if run.returncode != 0 and not found:
        found = [f"{command} doctor exited {run.returncode}: {run.stderr.strip()}"]
    return found if run.returncode != 0 else []


def repo_checkout_problems(workspace: layout.Workspace, root: Path) -> list[str]:
    """A version other than this kit hands the checkout to that version's doctor."""
    try:
        config = kit_config.read_object(root)
    except Failure:
        config = None
    if (
        config is not None
        and workspace.version != layout.MAIN
        and not is_kit(root)
        and pins_commit(config)
        and isinstance(config.get("version"), str)
        and RELEASE.fullmatch(config["version"])
    ):
        problems = pin_problems(Releases(), config)
        if problems:
            return problems
        folder, problems = placed_folder(workspace, config["version"], "in the checkout")
        if folder is None:
            return problems
        if not runs_installer(folder):
            return handed_off(folder, root)
    return checkout_problems(workspace, root)


def workspace_pin_problems(workspace: layout.Workspace) -> tuple[list[str], Path | None]:
    """Returns (problems, the kit tree the workspace pins or None)."""
    label = f"the workspace's {CONFIG}"
    try:
        problems = [
            f"{label}: {p}"
            for p in kit_config.workspace_problems(kit_config.read_object(workspace.root))
        ]
    except Failure as error:
        return [f"{label}: {error}"], None
    version, commit = workspace.version, workspace.commit
    if version == layout.MAIN:
        try:
            return problems, launcher.kit_primary(workspace)
        except launcher.Failure as error:
            return problems + [str(error)], None
    if not isinstance(version, str) or not version:
        return problems + [
            f"{label} pins no version; run `epc install` at the workspace root"
        ], None
    if not RELEASE.fullmatch(version):
        return problems + [
            f"{label}: {version} is not a release version (vMAJOR.MINOR.PATCH)"
        ], None
    if isinstance(commit, str) and commit:
        found = pin_problems(Releases(), {"version": version, "commit": commit})
        if found:
            return problems + [f"{label}: {p.split(': ', 1)[1]}" for p in found], None
    folder, found = placed_folder(workspace, version, "at the workspace root")
    return problems + found, folder


def unused_versions(workspace: layout.Workspace) -> list[tuple[str, str]]:
    """No problem while a checkout's config fails to read."""
    unused, unread = sync.unused_versions(workspace)
    return (
        []
        if unread
        else [
            (
                style.NOTE,
                f"{layout.VERSIONS}/{folder.name} is a version folder no checkout and not the "
                "workspace pins; run `epc sync`",
            )
            for folder in unused
        ]
    )


def moved_worktrees(workspace: layout.Workspace, repo: str, rel: str) -> list[str]:
    return [
        f"{rel}: git records the linked worktree {place} at {recorded}, outside the workspace, as after a "
        "move of the workspace; run `epc sync`"
        for place, recorded in layout.moved_worktrees(workspace, repo)
    ]


def entry_doubles(workspace: layout.Workspace, repo: str, primary: Path) -> list[str]:
    """A notice for each group of the repo's entry in the workspace
    that the repo's own epicycle.json sets too.
    Reads that file at the primary checkout's HEAD, so an unmerged change does not count."""
    run = git("show", f"HEAD:{CONFIG}", cwd=primary, check=False)
    if run.returncode != 0:
        return []
    try:
        own = kit_config.as_object(kit_config.parse(run.stdout.decode(errors="replace")))
    except Failure:
        return []
    return [
        f"the workspace's entry for {repo} holds {group}, which its {CONFIG} holds too; delete it from "
        "the entry"
        for group in kit_config.GROUPS
        if group in workspace.repos[repo] and group in own
    ]


def no_note(workspace: layout.Workspace, repo: str) -> str:
    note = Path(
        os.path.relpath(harness.conventions_note(workspace, repo), workspace.root)
    ).as_posix()
    return (
        f"the unmanaged repo {repo} lacks its conventions note {note}; the deliver skill writes it before the "
        "repo's first feature"
    )


def user_session(
    host: provider.GitHub, sessions: dict[str, provider.Session | str]
) -> provider.Session:
    """Opens one Session per host.
    sessions holds a Session, or the error opening it, per host.
    Raises provider.HostError where it fails to open."""
    from epicycle import provider

    if host.name not in sessions:
        try:
            sessions[host.name] = provider.user_session(host)
        except provider.HostError as error:
            sessions[host.name] = str(error)
    session = sessions[host.name]
    if isinstance(session, str):
        raise provider.HostError(session)
    return session


def repo_settings(
    workspace: layout.Workspace, repo: str, sessions: dict[str, provider.Session | str]
) -> tuple[provider.Session, str, provider.Settings] | None:
    """Returns (Session, the repo's name there, its Settings), or None for an origin no host serves.
    An unmanaged repo, and one whose primary checkout is missing, takes only a fork's settings.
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
        session = user_session(host, sessions)
        primary = layout.path(workspace, repo)
        unmanaged = harness.unmanaged(primary) or not (primary / ".git").exists()
        return session, name, session.settings(name, unmanaged)
    except provider.HostError as error:
        raise provider.HostError(f"{name}'s settings are unread: {error}") from None


def unread_lines(name: str, found: provider.Settings) -> list[str]:
    reasons = {}
    for setting, reason in found.unread:
        reasons.setdefault(reason, []).append(setting)
    unread = "; ".join(f"{', '.join(settings)}: {reason}" for reason, settings in reasons.items())
    return [f"{name}'s settings unread: {unread}"] if unread else []


def settings_lines(
    workspace: layout.Workspace, repo: str, rel: str, sessions: dict[str, provider.Session | str]
) -> list[tuple[str, str]]:
    """The notices of repo's settings on the host."""
    from epicycle import provider

    try:
        read = repo_settings(workspace, repo, sessions)
    except provider.HostError as error:
        return [(style.NOTE, f"{rel}: {error}")]
    if read is None:
        return []
    session, name, found = read
    lines = [(style.NEEDS, f"{rel}: {line}") for line in found.differs]
    # An unread setting is the user's to fix only where their token's access would read it.
    admin = any(reason == session.host.ADMIN_READ for _, reason in found.unread)
    kind = style.NEEDS if admin else style.NOTE
    lines += [(kind, f"{rel}: {line}") for line in unread_lines(name, found)]
    if found.changes:
        lines.append(apply_line(rel))
    return lines


def apply_line(label: str) -> tuple[str, str]:
    """The notice that epc doctor --fix changes some settings of label."""
    apply = (
        f"{label}: to apply these settings, run `epc doctor --fix` in a terminal outside an agent "
        "session"
    )
    return style.NEEDS, apply


def judged_lines(
    session: provider.Session, label: str, name: str, found: provider.Settings
) -> list[tuple[str, str]]:
    """The notices of found, the settings of the repo or organization name, under label."""
    lines = [(style.NEEDS, f"{label}{line}") for line in found.differs]
    reads = (session.host.ADMIN_READ, session.host.OWNER_READ)
    needs = any(reason in reads for _, reason in found.unread)
    kind = style.NEEDS if needs else style.NOTE
    return lines + [(kind, f"{label}{line}") for line in unread_lines(name, found)]


def access_repo(workspace: layout.Workspace, repo: str) -> tuple[Path, provider.GitHub, str] | None:
    """(primary checkout, host, name there) of a repo holding epicycle.json that has an origin
    on a host, whose agent accounts doctor checks unless it is a fork; else None."""
    from epicycle import provider

    entry = workspace.repos[repo]
    primary = layout.path(workspace, repo)
    if (
        not (primary / CONFIG).is_file()
        or kit_config.repo_problems(repo, entry)
        or harness.unmanaged(primary)
    ):
        return None
    host, name = provider.provider(kit_config.origin(entry))
    if host is None:
        return None
    assert name is not None
    return primary, host, name


def organization_accounts(workspace: layout.Workspace) -> dict[str, list[str]]:
    """Each owner's login lowercased -> the accounts its repos in the workspace list."""
    found = {}
    for repo in workspace.repos:
        checked = access_repo(workspace, repo)
        if checked is None:
            continue
        primary, _, name = checked
        with contextlib.suppress(Failure):
            listed = kit_config.accounts(kit_config.read_object(primary)) or []
            held = found.setdefault(name.split("/")[0].lower(), {})
            held.update((login.lower(), login) for login in listed)
    return {owner: list(held.values()) for owner, held in found.items()}


def repo_access(
    workspace: layout.Workspace,
    repo: str,
    sessions: dict[str, provider.Session | str],
    app: agent.Installed | None,
    known: dict[str, list[str]],
    organizations: dict[str, tuple[provider.Session, str, dict[str, str]]],
) -> tuple[provider.Session, str, provider.Settings] | None:
    """Returns (Session, the repo's name there, its agent accounts' Settings)
    for a repo holding epicycle.json that is no fork, else None.
    known: organization_accounts' answer.
    Adds the organization of a repo with agent accounts, and the accounts it lists,
    to organizations, keyed by its login lowercased.
    None too for a repo whose settings fail to read, which settings_lines names."""
    from epicycle import provider

    checked = access_repo(workspace, repo)
    if checked is None:
        return None
    primary, host, name = checked
    try:
        accounts = kit_config.accounts(kit_config.read_object(primary)) or []
        session = user_session(host, sessions)
        data = session.repo(name)
        if not isinstance(data, dict) or data.get("fork") is True:
            return None
    except (Failure, provider.HostError):
        return None
    bot = app.bot if app is not None and name in app.repos else None
    owner = host.owner_of(data)
    if (accounts or bot) and owner is not None and owner[1]:
        held = organizations.setdefault(owner[0].lower(), (session, owner[0], {}))[2]
        held.update((login.lower(), login) for login in accounts)
    others = known.get(name.split("/")[0].lower(), [])
    return session, name, session.access(name, data, accounts, bot, others)


def fork_lines(
    workspace: layout.Workspace, repo: str, rel: str, sessions: dict[str, provider.Session | str]
) -> tuple[list[str], list[tuple[str, str]]]:
    """Returns (problems, notices); a notice where the host's parent fails to read."""
    from epicycle import provider

    entry = workspace.repos[repo]
    if kit_config.repo_problems(repo, entry):
        return [], []
    source = kit_config.upstream(entry)
    if source is None:
        return [], []
    host, name = provider.provider(kit_config.origin(entry))
    if host is None:
        return [], []
    assert name is not None
    upstream = host.repo(source)
    if upstream is None:
        return [], []
    try:
        parent = user_session(host, sessions).parent(name)
    except provider.HostError as error:
        return [], [(style.NOTE, f"{rel}: the parent of {name} is unread: {error}")]
    if parent is not None and parent.lower() == upstream.lower():
        return [], []
    held = f"it forks {parent}" if parent else "it forks none"
    return [
        f"{rel}: origin {name} is no fork of upstream {upstream}, {held}; list the repo origin forks as "
        f"remotes.upstream in the workspace's {CONFIG}, or rename that remote"
    ], []


def fix(directory: Path, yes: bool) -> int:
    """The local fixes, the repositories' settings, then doctor's report.
    A config failing to load runs no fix.
    Returns 1 where a fix failed or a problem remains."""
    place = layout.locate(directory)
    if place is None:
        raise Failure(CONVERT)
    try:
        workspace = kit_config.load_workspace(place.workspace.root)
    except Failure:
        # The report names the problem.
        return report(*doctor(directory))
    failed = sync.local_fixes(workspace)
    sys.stdout.flush()
    failed += fix_settings(workspace, yes)
    sys.stdout.flush()
    problems, notices, ok = doctor(directory)
    return report(failed + problems, notices, ok)


def fix_settings(workspace: layout.Workspace, yes: bool) -> list[str]:
    """Unless yes, asks each organization change at the terminal first.
    Then applies the repos' changes once the user answers yes, or unasked where yes.
    Prints a step for each unread setting of a role, team or organization.
    Changes nothing without a terminal or yes.
    Does nothing in an agent session, which holds no token of the user.
    Returns a line per failed read or change, for the report."""
    from epicycle import provider

    if environment.agent_session():
        return []
    changing = yes or sys.stdin.isatty() and sys.stdout.isatty()
    app = app_lines(workspace)[2]
    known = organization_accounts(workspace)
    teams = fix_organizations(workspace, app, known, ask=changing and not yes)
    # New sessions read the repos again, after the organizations' changes.
    sessions, planned, failed, steps = {}, [], [], {}
    for repo in workspace.repos:
        rel = Path(os.path.relpath(layout.path(workspace, repo), workspace.root)).as_posix()
        read = None
        if changing:
            try:
                read = repo_settings(workspace, repo, sessions)
            except provider.HostError as error:
                failed.append(f"{rel}: {error}")
                continue
        access = repo_access(workspace, repo, sessions, app, known, {})
        setup = []
        if access:
            steps.update(dict.fromkeys(access[2].steps))
            name, branch = access[1], access[2].unruled
            if branch:
                org = name.split("/")[0]
                team = teams.get(org.lower())
                if team and read:
                    agents = known.get(org.lower(), [])
                    set_up = access[0].team_setup(name, branch, org, team, agents)
                    setup = set_up.changes
                    steps.update(dict.fromkeys(set_up.steps))
                else:
                    steps[access[0].host.team_step(name, branch, org)] = None
        if read is None:
            continue
        session, name, found = read
        changes = []
        for change in [*found.changes, *(access[2].changes if access else ()), *setup]:
            left = session.left(change)
            if left is None:
                changes.append(change)
            else:
                steps[left] = None
        if changes:
            planned.append((rel, session, name, changes))
    for step in steps:
        style.doctor(style.NEEDS, step)
    for *_, changes in planned:
        for change in changes:
            show_change(change)
    if not planned:
        return failed
    if not yes and not agreed("Apply these changes? [y/N] "):
        style.say("none applied")
        return failed
    for rel, session, name, changes in planned:
        done, refused = session.apply(name, [change for change in changes if not change.step])
        for line in done:
            style.doctor(style.OK, f"applied: {line}")
        failed += [f"{rel}: {line}" for line in refused]
        unmade = []
        for change in changes:
            if change.step and change.needs not in unmade and not settle(session, change):
                unmade.append(change)
    return failed


def fix_organizations(
    workspace: layout.Workspace,
    app: agent.Installed | None,
    known: dict[str, list[str]],
    ask: bool,
) -> dict[str, provider.Team]:
    """Prints a step for each unread setting of the organizations.
    Where ask, for a user at a terminal, asks which team approves where a repo asks none,
    then each change of the organizations and their required teams, and makes each agreed one.
    Returns each organization's chosen team, by its login lowercased."""

    sessions, organizations, faults, unruled, teams = {}, {}, [], {}, {}
    for repo in workspace.repos:
        access = repo_access(workspace, repo, sessions, app, known, organizations)
        if access:
            faults += access[2].faults
            if access[2].unruled:
                unruled.setdefault(access[1].split("/")[0].lower(), []).append(access[1])
    for key, (session, org, logins) in organizations.items():
        found = session.organization_access(org, list(logins.values()))
        if ask and key in unruled:
            team = ask_team(session, org, unruled[key], known.get(key, []), faults)
            if team:
                teams[key] = team
        for step in found.steps:
            style.doctor(style.NEEDS, step)
        if not ask:
            continue
        held = [fault for fault in faults if fault.org.lower() == key]
        for change in [*session.host.team_changes(held), *found.changes]:
            left = session.left(change)
            if left is not None:
                style.doctor(style.NEEDS, left)
                continue
            show_change(change)
            if agreed("Apply this change? [y/N] "):
                settle(session, change)
            else:
                style.say("not applied")
    return teams


def ask_team(
    session: provider.Session,
    org: str,
    repos: list[str],
    agents: list[str],
    faults: list[provider.TeamFault],
) -> provider.Team | None:
    """The team the user names to approve on repos, made where the organization has none
    of that name; None where the user skips or no team serves.
    agents: the accounts the organization's repos list.
    Adds to faults the agent accounts a chosen team holds."""
    from epicycle import provider

    held = session.org_teams(org)
    if isinstance(held, provider.Unread):
        style.doctor(style.NOTE, f"{org}'s teams are unread: {held.reason}")
        return None
    names = ", ".join(team.name for team in held)
    style.say(f"{org}: no team's approval is asked on {', '.join(repos)}", style.NEEDS)
    style.say(f"  teams of {org}: {names or 'none yet'}")
    style.say(
        "  Name the team of persons that approves their PRs: one of these, or a new name "
        "to make that team. An empty answer skips this."
    )
    name = typed(f"Team of {org} (empty: skip): ")
    if not name:
        style.say("skipped")
        return None
    slug = session.host.team_slug(name)
    team = next((team for team in held if team.name.lower() == name.lower()), None)
    team = team or next(
        (team for team in held if slug in (team.slug, session.host.team_slug(team.name))), None
    )
    if team and team.name != name:
        style.say(f"{name} is the team {team.name} of {org}.")
    try:
        own = session.token_user.get("login")
    except provider.HostError:
        own = None
    lowered = {account.lower() for account in agents}
    if team is None:
        return new_team(session, org, name, own, lowered)
    members = session.team_logins(org, team.slug)
    page = session.host.team_page(org, team.slug)
    if isinstance(members, provider.Unread):
        style.doctor(style.NOTE, f"{org}'s team {team.name} is unread: {members.reason}")
        return None
    if all(member.lower() in lowered for member in members):
        style.doctor(
            style.NEEDS,
            f"{org}'s team {team.name} holds no person, so it is not used; add one at {page}",
        )
        return None
    if own and own.lower() not in (member.lower() for member in members):
        style.say(f"You, {own}, are not in the team {team.name}: your approval does not count.")
    held_agents = tuple(member for member in members if member.lower() in lowered)
    if held_agents:
        faults.append(provider.TeamFault(org, team.slug, team.name, "", held_agents))
    return team


def new_team(
    session: provider.Session, org: str, name: str, own: str | None, agents: set[str]
) -> provider.Team | None:
    """Asks the members of a new team and whether to make it.
    own: the token's login, which the team holds; agents: in lower case."""
    from epicycle import provider

    if not own:
        style.doctor(
            style.NEEDS,
            f"no team is made, as your own login is unread; make {name} at "
            f"https://github.com/orgs/{org}/new-team",
        )
        return None
    if own.lower() in agents:
        style.doctor(
            style.NEEDS,
            f"no team is made: it would hold you, {own}, which a repo lists in accounts",
        )
        return None
    style.say(f"{org} has no team {name}. You, {own}, would be one of its members.")
    answer = typed("Other members, logins separated by spaces (empty: only you): ")
    members = {}
    for member in answer.replace(",", " ").split():
        member = member.removeprefix("@")
        if member.lower() != own.lower():
            members.setdefault(member.lower(), member)
    for lowered, member in members.items():
        refused = ""
        if lowered in agents:
            refused = f"{member} is an agent account that a repo lists in accounts"
        else:
            try:
                if not session.active_member(org, member):
                    refused = f"{member} is no member of {org}"
            except provider.HostError as error:
                refused = f"{member}'s membership is unread: {error}"
        if refused:
            style.doctor(style.NEEDS, f"{refused}; no team is made")
            return None
    holds = ", ".join([own, *members.values()])
    style.say(f"new team {name}: {holds}; every member of {org} can see it", style.NEEDS)
    if not agreed("Make this team? [y/N] "):
        style.say("not made")
        return None
    team, steps = session.make_team(org, name, list(members.values()))
    if team:
        style.doctor(style.OK, f"applied: {org}: make the team {team.name}")
    for step in steps:
        style.doctor(style.NEEDS, step)
    return team


def settle(session: provider.Session, change: provider.Change) -> bool:
    """Makes a change that holds a step, and prints it as applied or the step.
    Returns whether it is made."""
    step = session.settle(change)
    if step is None:
        style.doctor(style.OK, f"applied: {change.line}")
    else:
        style.doctor(style.NEEDS, step)
    return step is None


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
        style.doctor(style.OK, f"to apply: {change.line}")
        return
    arrow = style.symbol("→", "->", sys.stdout)
    style.say(f"{change.setting}: {change.now} {arrow} {change.new}", style.NEEDS)
    print(style.color(style.render(f"  reaches {change.reach}", sys.stdout), style.DIM))


def workspace_doctor(workspace: layout.Workspace) -> tuple[list[str], list[tuple[str, str]]]:
    """Returns (problems, notices)."""
    workspace = layout.Workspace(
        Path(workspace.root).resolve(), workspace.repos, workspace.version, workspace.commit
    )
    shared = sync.shared_line(workspace)
    if shared is not None:
        return [shared], []
    problems, tree = workspace_pin_problems(workspace)
    problems += filter(None, [kit_config.git_problem()])
    notices = []
    if tree is not None:
        try:
            dry = harness.Harness(workspace, tree, dry=True).write()
            problems += [
                f"the harness's {stale}; run `epc install` at the workspace root"
                for stale in dry.stale
            ]
            notices += [
                (getattr(note, "kind", style.NOTE), f"the harness: {note}") for note in dry.notes
            ]
        except (harness.Failure, Failure) as error:
            problems.append(f"the harness: {error}")
    released = isinstance(workspace.version, str) and RELEASE.fullmatch(workspace.version)
    sessions, organizations, faults = {}, {}, []
    app_problems, app_notices, app = app_lines(workspace)
    known = organization_accounts(workspace)
    for repo in workspace.repos:
        primary = layout.path(workspace, repo)
        rel = Path(os.path.relpath(primary, workspace.root)).as_posix()
        if not (primary / ".git").is_dir():
            missing = f"{rel}: the primary checkout of the repo {repo} is missing"
            entry = workspace.repos[repo]
            if not kit_config.repo_problems(repo, entry):
                missing += f"; run `epc repo add {repo}={shlex.quote(kit_config.origin(entry))}`"
            problems.append(missing)
            continue
        with contextlib.suppress(Failure):
            if not kit_config.checkout_commands(workspace, repo, primary).holds_check:
                notices.append((style.NEEDS, f"{rel}: {kit_config.no_check(repo, primary)}"))
        if not kit_config.repo_problems(repo, workspace.repos[repo]):
            notices += [
                (style.NOTE, f"{rel}: {notice}")
                for notice in entry_doubles(workspace, repo, primary)
            ]
        if harness.unmanaged(primary) and not harness.conventions_note(workspace, repo).is_file():
            notices.append((style.NOTE, f"{rel}: {no_note(workspace, repo)}"))
        if (primary / CONFIG).is_file():
            try:
                problems += [f"{rel}: {p}" for p in repo_checkout_problems(workspace, primary)]
            except launcher.Failure as error:
                problems.append(f"{rel}: {error}")
            problems += [f"{rel}: {p}" for p in kit_hooks.shim_problems(primary)]
            pinned = launcher.read_pin(primary)[0]
            if released and pinned and pinned != workspace.version:
                pins = f"{rel}: pins {pinned}, and the workspace {workspace.version}"
                notices.append((style.NOTE, pins))
        problems += moved_worktrees(workspace, repo, rel)
        problems += [
            f"{rel}: {layout.gone_line(primary, record)}"
            for record in layout.missed_worktrees(workspace, repo)
        ]
        gh_default = gh_default_problem(primary)
        if gh_default:
            problems.append(f"{rel}: {gh_default}")
        notices += settings_lines(workspace, repo, rel, sessions)
        access = repo_access(workspace, repo, sessions, app, known, organizations)
        if access:
            session, name, found = access
            faults += found.faults
            notices += judged_lines(session, f"{rel}: ", name, found)
            if (found.changes or found.unruled) and apply_line(rel) not in notices:
                notices.append(apply_line(rel))
        forked = fork_lines(workspace, repo, rel, sessions)
        problems += forked[0]
        notices += forked[1]
    if faults:
        from epicycle import provider

        notices += [(style.NEEDS, line) for line in provider.GitHub().team_lines(faults)]
    for key, (session, org, logins) in organizations.items():
        found = session.organization_access(org, list(logins.values()))
        notices += judged_lines(session, "", org, found)
        held = [fault for fault in faults if fault.org.lower() == key]
        if found.changes or session.host.team_changes(held):
            notices.append(apply_line(org))
    problems += app_problems
    notices += app_notices + unused_versions(workspace)
    return problems, notices


def app_lines(
    workspace: layout.Workspace,
) -> tuple[list[str], list[tuple[str, str]], agent.Installed | None]:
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
            repos.append(
                (
                    Path(os.path.relpath(layout.path(workspace, repo), workspace.root)).as_posix(),
                    name,
                )
            )
    return agent.doctor(workspace.root, repos) if repos else ([], [], None)


def report(problems: list[str], notices: list[tuple[str, str]], ok: str) -> int:
    """Prints doctor's findings, grouped by repo at a terminal, else a line each.
    A notice is (its kind, its text)."""
    if style.styled(sys.stdout) and style.styled(sys.stderr):
        show_report(problems, notices, ok)
    else:
        for kind, notice in notices:
            style.doctor(kind, notice)
        for problem in problems:
            style.doctor(style.FAILED, problem)
        if not problems:
            style.doctor(style.OK, ok)
    return 1 if problems else 0


def show_report(problems: list[str], notices: list[tuple[str, str]], ok: str) -> None:
    """The failures and notes under the workspace and each repo,
    then the summary, and last what needs the user, with its count and commands."""
    needs = [text for kind, text in notices if kind == style.NEEDS]
    findings = [(style.FAILED, problem) for problem in problems]
    findings += [(kind, text) for kind, text in notices if kind != style.NEEDS]
    groups = {}
    for kind, finding in findings:
        found = OF_REPO.fullmatch(finding)
        rel, text = found.groups() if found else ("workspace", finding)
        groups.setdefault(rel, []).append((kind, text))
    for rel, lines in groups.items():
        style.say(rel)
        for kind, text in lines:
            style.say(f"  {text}", kind)
    if groups:
        print()
    if problems:
        style.say(f"{len(problems)} failed", style.FAILED)
    else:
        style.say(f"{ok} ok", style.OK)
    if not needs:
        return
    print()
    for text in needs:
        style.say(text, style.NEEDS)
    if len(needs) > 1:
        commands = dict.fromkeys(command for text in needs for command in RUN.findall(text))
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
        f"the check lock refuses: {lines[-1] if lines else f'epc lock -- true exited {request.returncode}'}"
    ]


def pin_label(version: str | None, commit: str | None) -> str:
    return f"{version} ({short(commit)})" if isinstance(commit, str) and commit else str(version)


def doctor(
    directory: Path, checkout_alone: bool = False
) -> tuple[list[str], list[tuple[str, str]], str]:
    """Returns (problems, notices, what passed), report's arguments.
    checkout_alone examines directory's checkout and leaves the workspace unexamined."""
    place = layout.locate(directory)
    if place is None:
        raise Failure(CONVERT)
    workspace = place.workspace
    if checkout_alone:
        if place.root is None:
            raise Failure("examines a checkout; run it inside one")
        return (
            checkout_problems(workspace, place.root),
            [],
            pin_label(*launcher.read_pin(place.root)),
        )
    problems, notices = workspace_doctor(workspace)
    problems += lock_problems(directory)
    pinned = pin_label(workspace.version, workspace.commit)
    return (
        problems,
        notices,
        "the kit's working tree" if workspace.version == layout.MAIN else pinned,
    )
