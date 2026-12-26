"""epc doctor: the workspace's problems and notices, and --fix for what it can change."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from dataclasses import dataclass
from dataclasses import field
from functools import partial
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
from . import lock
from . import style
from . import sync
from .check import AGENTS_IMPORT
from .check import AGENTS_MD
from .check import AGENTS_MD_BLOCKS
from .check import CLAUDE_MD
from .check import CORE
from .check import block_fix
from .check import block_problems
from .check import find_blocks
from .check import first_difference
from .check import is_kit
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
from .install import marked_files
from .install import project_blocks
from .install import release_pin
from .install import runs_installer
from .launcher import short
from .workspace import gh_default_problem
from .workspace import pin_note

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Sequence

    from . import agent
    from . import provider

CONFIG = kit_config.CONFIG
Failure = kit_config.ConfigError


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
    except UnicodeDecodeError as error:
        return [f"{VERIFY_SKILL}: {error}"]
    except Failure as error:
        return [str(error)]
    if not found:
        return [f"{VERIFY_SKILL} holds no verify block; open the skill with the kit's verify block"]
    if path.resolve() in compared or "verify" not in texts:
        return []
    kit = words(texts["verify"])
    return [
        f"{VERIFY_SKILL}:{b.start + 1}: block verify differs from {at} {first_difference(kit, here)}; "
        f"{kit_check.COPY_BLOCK}"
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
        problems += block_problems(rel, lines, found, texts, at, partial(block_fix, root))
    return problems


def check_core(root: Path, texts: dict[str, str]) -> list[str]:
    if CORE not in texts:
        return []
    # epc install refuses in the kit's own checkout.
    if is_kit(root):
        fix = f"add blocks/{CORE}.md to it between two lines <!-- epicycle:{CORE} -->"
    else:
        fix = block_fix(root, AGENTS_MD, False)
    if not (root / AGENTS_MD).is_file():
        return [f"{AGENTS_MD} is missing; {fix}"]
    try:
        found = find_blocks(AGENTS_MD, read_lines(root, AGENTS_MD))
    except Failure as error:
        return [str(error)]
    if any(b.name == CORE for b in found):
        return []
    return [f"{AGENTS_MD} holds no core block; {fix}"]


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


def check_claude_file(root: Path) -> list[str]:
    claude = root / CLAUDE_MD
    # epc install refuses in the kit's own checkout.
    if is_kit(root):
        where, add = "", f"add {CLAUDE_MD} with the line @{AGENTS_MD}"
        again = add
    else:
        where, again = f"in a task worktree of {root.name}, ", "run `epc install`"
        add = f"{again} in a task worktree of {root.name}"
    if claude.is_symlink() and not claude.exists():
        return [
            f"link {CLAUDE_MD} is broken, pointing at {os.readlink(claude)}; "
            f"{where}delete the link, then {again}"
        ]
    if not claude.exists():
        return [f"{CLAUDE_MD} is missing; {add}"]
    if not claude.is_file():
        return [f"{CLAUDE_MD} is no file; {where}delete {CLAUDE_MD}, then {again}"]
    return []


def pin_problems(releases: Releases, config: dict[str, Any], where: str) -> list[str]:
    """where says where `epc update` runs; config_problems reports a version that is not a non-empty
    string."""
    version = config.get("version")
    if not isinstance(version, str) or not version:
        return []
    if not RELEASE.fullmatch(version):
        return [
            f"{CONFIG}: {version} is not a release version (vMAJOR.MINOR.PATCH); "
            f"run `epc update <version>` {where}"
        ]
    commit = config["commit"]
    try:
        resolved = releases.resolve(version)
    except launcher.Failure as error:
        return [f"{CONFIG}: {error}"]
    return (
        []
        if resolved == commit
        else [
            f"{CONFIG}: {version} points at {short(resolved)}, but {CONFIG} pins {short(commit)}; "
            f"run `epc update {version}` {where}"
        ]
    )


def placed_folder(workspace: layout.Workspace, version: str) -> tuple[Path | None, list[str]]:
    """Returns (folder or None, problems)."""
    folder = launcher.version_tree(workspace.root, version)
    if folder is not None:
        return folder, []
    return None, [
        f"the version folder {Path(workspace.root) / layout.VERSIONS / version} is missing; "
        "run `epc sync`"
    ]


def pinned_blocks(
    workspace: layout.Workspace, root: Path, config: dict[str, Any]
) -> tuple[dict[str, str] | None, list[str]]:
    """(the blocks of the version folder the checkout pins, the problems reading them)."""
    problems = pin_problems(Releases(), config, f"in a task worktree of {root.name}")
    if problems:
        return None, problems
    folder, problems = placed_folder(workspace, config["version"])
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
    pinned, unreleased = not kit and primary is None, False
    try:
        _, config = kit_config.read(root)
        version = config.get("version") if isinstance(config, dict) else None
        # Only epc update replaces such a version, with or without a commit.
        unreleased = (
            pinned and isinstance(version, str) and bool(version) and not RELEASE.fullmatch(version)
        )
        # The kit sets no pin, so its pin fields take the line below alone.
        found = (
            kit_config.problems(config)
            if kit and isinstance(config, dict)
            else config_problems(config, pinned and not unreleased, root.name)
        )
        problems += [f"{CONFIG}: {p}" for p in found]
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
    elif config is not None and unreleased:
        problems += pin_problems(Releases(), config, f"in a task worktree of {root.name}")
    elif config is not None and pins_commit(config) and release_pin(config.get("version"), None)[0]:
        texts, found = pinned_blocks(workspace, root, config)
        problems += found
        at = f"kit commit {short(config['commit'])}"
    if texts is not None:
        assert at
        problems += check_verify_skill(root, texts, at)
        try:
            problems += check_blocks(root, texts, at)
        except Failure as error:
            problems.append(str(error))
        problems += check_core(root, texts)
    problems += check_claude_file(root)
    problems += check_claude_import(root)
    return list(dict.fromkeys(problems))


# A repo's line: (the repo's folder, what holds).
OF_REPO = re.compile(rf"({layout.PRIMARY}/[^ :]+): (.*)", re.DOTALL)
# The command a line says to run.
RUN = re.compile(r"run `([^`]+)`")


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
    word = f"{style.FAILED}: "
    found = [
        line[len(prefix) :].removeprefix(word)
        for line in run.stderr.splitlines()
        if line.startswith(prefix)
    ]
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
        problems = pin_problems(Releases(), config, f"in a task worktree of {root.name}")
        if problems:
            return problems
        folder, problems = placed_folder(workspace, config["version"])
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
        found = pin_problems(
            Releases(), {"version": version, "commit": commit}, "at the workspace root"
        )
        if found:
            return problems + [f"{label}: {p.split(': ', 1)[1]}" for p in found], None
    folder, found = placed_folder(workspace, version)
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


def unused_commands(workspace: layout.Workspace, repo: str) -> list[str]:
    """The command fields of the repo's entry that only branches without epicycle.json use:
    all it holds once the repo's origin/HEAD holds the file, else none."""
    entry = workspace.repos[repo]
    if kit_config.repo_problems(repo, entry):
        return []
    held = [group for group in kit_config.GROUPS if group in entry]
    primary = layout.path(workspace, repo)
    if not held or not (primary / ".git").is_dir():
        return []
    return held if kit_config.origin_holds_config(primary) else []


def unused_line(repo: str, held: list[str]) -> str:
    removed = "them" if len(held) > 1 else "it"
    return (
        f"the workspace's entry for {repo} holds {' and '.join(held)}, which only branches without "
        f"{CONFIG} still use; run `epc doctor --fix` to remove {removed}"
    )


def unused_entries(workspace: layout.Workspace) -> dict[str, list[str]]:
    """The unused_commands of each repo that has some."""
    return {repo: held for repo in workspace.repos if (held := unused_commands(workspace, repo))}


def remove_unused_commands(workspace: layout.Workspace) -> list[str]:
    """Deletes each entry's unused_commands from the workspace's epicycle.json;
    returns the failures."""
    if not unused_entries(workspace):
        return []
    path = Path(workspace.root) / CONFIG
    try:
        with harness.alone(workspace.root):
            found = unused_entries(kit_config.load_workspace(workspace.root))
            data = kit_config.read_object(workspace.root)
            for repo, held in found.items():
                for group in held:
                    data["repos"][repo].pop(group, None)
            layout.write_whole(path, json.dumps(data, indent=2) + "\n")
    except (Failure, layout.LayoutError, lock.Refusal, OSError) as error:
        return [str(error)]
    for repo, held in found.items():
        print(f"epc: removed {' and '.join(held)} from the workspace's entry for {repo}")
    return []


def no_note(workspace: layout.Workspace, repo: str) -> str:
    note = Path(
        os.path.relpath(harness.conventions_note(workspace, repo), workspace.root)
    ).as_posix()
    return (
        f"{repo} holds no {CONFIG} and lacks its conventions note {note}; the deliver skill writes it "
        "before the repo's first feature"
    )


@dataclass(frozen=True)
class Checked:
    session: provider.Session
    name: str  # the repo's name on the host
    judge: Callable[[provider.Session], provider.Settings]  # reads found again
    found: provider.Settings


@dataclass(frozen=True)
class Organization:
    session: provider.Session
    login: str
    agents: tuple[str, ...]  # the account the workspace names, if any
    # The teams that approve whose members are at fault, by number.
    teams: dict[int, provider.Team] = field(default_factory=dict)
    unruled: list[str] = field(default_factory=list)  # the repos that need a team and ask none

    def judge(self, session: provider.Session) -> provider.Settings:
        return session.organization_access(self.login, self.agents, tuple(self.teams.values()))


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
) -> Checked | None:
    """None for an origin no host serves.
    A repo whose primary checkout lacks epicycle.json takes only a fork's settings.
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
        kit = (primary / CONFIG).is_file()
        judge = partial(provider.Session.settings, repo=name, kit=kit)
        found = judge(session)
        return Checked(session, host.full_name(session.repo(name), name), judge, found)
    except provider.HostError as error:
        raise provider.HostError(f"{name}'s settings are unread: {error}") from None


def unread_lines(name: str, found: provider.Settings) -> list[str]:
    reasons = {}
    for setting, reason in found.unread:
        reasons.setdefault(reason, []).append(setting)
    unread = "; ".join(f"{', '.join(settings)}: {reason}" for reason, settings in reasons.items())
    return [f"{name}'s settings unread: {unread}"] if unread else []


def apply_line(label: str) -> tuple[str, str]:
    """The notice that epc doctor --fix changes some settings of label."""
    apply = (
        f"{label}: to apply these settings, run `epc doctor --fix` in a terminal outside an agent "
        "session"
    )
    return style.NEEDS, apply


def judged_lines(name: str, found: provider.Settings, label: str = "") -> list[tuple[str, str]]:
    """The notices of found, the settings of the repo or organization name, under label."""
    from epicycle import provider

    lines = [(style.NEEDS, f"{label}{line}") for line in found.differs]
    # An unread setting is the user's to fix only where their token's access would read it.
    admin = any(why.startswith(provider.GitHub.ADMIN_READ) for _, why in found.unread)
    kind = style.NEEDS if admin else style.NOTE
    return lines + [(kind, f"{label}{line}") for line in unread_lines(name, found)]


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


def access_checks(
    workspace: layout.Workspace,
    app: agent.Installed | None,
    sessions: dict[str, provider.Session | str],
    teams: dict[str, provider.Team],
) -> tuple[dict[str, Checked], dict[str, Organization]]:
    """The agent accounts' settings of each repo holding epicycle.json that is no fork,
    and by its login lowercased each organization owning one, where there is an agent account.
    teams: the team the user chose to approve, by its organization's login lowercased.
    Leaves out a repo that fails to read, which its settings' notice names,
    and every repo where the workspace's agent field does, which its config's problem names."""
    from epicycle import provider

    data, checks, organizations = None, {}, {}
    with contextlib.suppress(Failure):
        data = kit_config.read_object(workspace.root)
    if data is None or "agent" in data and kit_config.agent_field_problems(data["agent"]):
        return checks, organizations
    account = kit_config.agent_account(data)
    agents = (account,) if account else ()
    for repo in workspace.repos:
        place = access_repo(workspace, repo)
        if place is None:
            continue
        host, origin = place
        try:
            session = user_session(host, sessions)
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
        checks[repo] = Checked(session, name, judge, found)
        if organization and (agents or bot):
            org = organizations.setdefault(owner.lower(), Organization(session, owner, agents))
            org.teams.update((team.number, team) for team in found.teams)
            org.unruled.extend([name] if found.unruled else [])
    return checks, organizations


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
        raise Failure(launcher.OUTSIDE)
    try:
        workspace = kit_config.load_workspace(place.workspace.root)
    except Failure:
        # The report names the problem.
        return report(*doctor(directory))
    failed = sync.local_fixes(workspace)
    failed += remove_unused_commands(workspace)
    sys.stdout.flush()
    changing = not harness.in_agent_session() and (
        yes or sys.stdin.isatty() and sys.stdout.isatty()
    )
    if changing:
        failed += fix_settings(workspace, yes)
        sys.stdout.flush()
    problems, notices, ok = doctor(directory, offer=not changing)
    return report(failed + problems, notices, ok)


def fix_settings(workspace: layout.Workspace, yes: bool) -> list[str]:
    """Unless yes, asks each organization change at the terminal first.
    Then applies the repos' changes once the user answers yes, or unasked where yes.
    Returns a line per failed read and per repo setting not changed, for the report,
    whose own lines are the user's steps for the rest."""
    from epicycle import provider

    app = app_lines(workspace)[2]
    teams = {} if yes else fix_organizations(workspace, app)
    # New sessions read the repos again, after the organizations' changes.
    sessions, planned, failed = {}, [], []
    access = access_checks(workspace, app, sessions, teams)[0]
    for repo in workspace.repos:
        rel = Path(os.path.relpath(layout.path(workspace, repo), workspace.root)).as_posix()
        try:
            settings = repo_settings(workspace, repo, sessions)
        except provider.HostError as error:
            failed.append(f"{rel}: {error}")
            continue
        planned.append((rel, settings, access.get(repo)))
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
    if not yes and not agreed("Apply these changes? [y/N] "):
        style.say("none applied")
        return failed
    for rel, settings, held in planned:
        if settings is not None and settings.found.changes:
            unmade = settle(settings.session, settings.judge, settings.found.changes)
            failed += [f"{rel}: {line}" for line in unmade]
        for change in held.found.changes if held is not None else ():
            tell(settle(held.session, held.judge, [change]))
    return failed


def fix_organizations(
    workspace: layout.Workspace, app: agent.Installed | None
) -> dict[str, provider.Team]:
    """Asks the user at the terminal which team approves where a repo asks none,
    then each change of the organizations and the teams that approve, and makes each agreed one.
    Returns each organization's chosen team, by its login lowercased."""
    teams = {}
    for key, org in access_checks(workspace, app, {}, {})[1].items():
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
    teams = session.org_teams(org.login)
    if isinstance(teams, provider.Unread):
        style.doctor(style.NOTE, f"{org.login}'s teams are unread: {teams.reason}")
        return None
    names = ", ".join(team.name for team in teams)
    style.say(f"{org.login}: no team's approval is asked on {', '.join(org.unruled)}", style.NEEDS)
    style.say(f"  teams of {org.login}: {names or 'none yet'}")
    style.say(
        "  Name the team of persons that approves their PRs: one of these, or a new name "
        "to make that team. An empty answer skips this."
    )
    name = typed(f"Team of {org.login} (empty: skip): ")
    if not name:
        style.say("skipped")
        return None
    team = host.find_team(teams, name)
    if team is None:
        return new_team(org, name)
    if team.name != name:
        style.say(f"{name} is the team {team.name} of {org.login}.")
    found = session.team_members(org.login, team, org.agents)
    if not found.changes and (found.differs or found.unread):
        tell([*found.differs, *unread_lines(org.login, found)])
        return None
    members, own = session.listed(host.team_members_url(org.login, team.slug)), session.own()
    logins = [] if isinstance(members, provider.Unread) else map(provider.login, members)
    if own and own not in map(str.lower, logins):
        style.say(f"You, {own}, are not in the team {team.name}: your approval does not count.")
    return team


def new_team(org: Organization, name: str) -> provider.Team | None:
    """Asks the members of a new team and whether to make it."""
    from epicycle import provider

    own = org.session.own()
    you = f"You, {own}," if own else "You"
    style.say(f"{org.login} has no team {name}. {you} would be one of its members.")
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
        style.doctor(style.OK, f"applied: {line}")
    tell(unread)
    return unmade


def tell(lines: list[str]) -> None:
    for line in lines:
        style.doctor(style.NEEDS, line)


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


def workspace_doctor(
    workspace: layout.Workspace, offer: bool = True
) -> tuple[list[str], list[tuple[str, str]]]:
    """Returns (problems, notices), with offer those naming epc doctor --fix for its changes."""
    from epicycle import provider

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
    sessions = {}
    app_problems, app_notices, app = app_lines(workspace)
    access, organizations = access_checks(workspace, app, sessions, {})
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
        stale = unused_commands(workspace, repo)
        if stale:
            notices.append((style.NOTE, f"{rel}: {unused_line(repo, stale)}"))
        if (primary / CONFIG).is_file():
            try:
                problems += [f"{rel}: {p}" for p in repo_checkout_problems(workspace, primary)]
            except launcher.Failure as error:
                problems.append(f"{rel}: {error}")
            note = pin_note(workspace, repo)
            if note:
                notices.append((style.NOTE, f"{rel}: {note[1]}"))
        elif not harness.conventions_note(workspace, repo).is_file():
            notices.append((style.NOTE, f"{rel}: {no_note(workspace, repo)}"))
        if layout.uses_kit(primary):
            problems += [f"{rel}: {p}" for p in kit_hooks.shim_problems(primary)]
        problems += moved_worktrees(workspace, repo, rel)
        problems += [
            f"{rel}: {layout.gone_line(primary, record)}"
            for record in layout.missed_worktrees(workspace, repo)
        ]
        gh_default = gh_default_problem(primary)
        if gh_default:
            problems.append(f"{rel}: {gh_default}")
        try:
            settings = repo_settings(workspace, repo, sessions)
        except provider.HostError as error:
            notices.append((style.NOTE, f"{rel}: {error}"))
            settings = None
        checked = [held for held in (settings, access.get(repo)) if held is not None]
        for held in checked:
            notices += judged_lines(held.name, held.found, f"{rel}: ")
        if offer and any(held.found.changes or held.found.unruled for held in checked):
            notices.append(apply_line(rel))
        forked = fork_lines(workspace, repo, rel, sessions)
        problems += forked[0]
        notices += forked[1]
    strangers = dict.fromkeys(login for held in access.values() for login in held.found.strangers)
    notices += [
        (
            style.NEEDS,
            f"the workspace's {CONFIG} names {login} as agent.account, which is no GitHub user; correct it",
        )
        for login in strangers
    ]
    for org in organizations.values():
        found = org.judge(org.session)
        notices += judged_lines(org.login, found)
        if offer and found.changes:
            notices.append(apply_line(org.login))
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
    directory: Path, checkout_alone: bool = False, offer: bool = True
) -> tuple[list[str], list[tuple[str, str]], str]:
    """Returns (problems, notices, what passed), report's arguments.
    checkout_alone examines directory's checkout and leaves the workspace unexamined.
    offer names epc doctor --fix for the settings it can change."""
    place = layout.locate(directory)
    if place is None:
        raise Failure(launcher.OUTSIDE)
    workspace = place.workspace
    if checkout_alone:
        if place.root is None:
            raise Failure("examines a checkout; run it inside one")
        return (
            checkout_problems(workspace, place.root),
            [],
            pin_label(*launcher.read_pin(place.root)),
        )
    problems, notices = workspace_doctor(workspace, offer)
    problems += lock_problems(directory)
    pinned = pin_label(workspace.version, workspace.commit)
    return (
        problems,
        notices,
        "the kit's working tree" if workspace.version == layout.MAIN else pinned,
    )
