"""The agents' identity on GitHub, an app or a machine account, and its tokens."""

from __future__ import annotations

import base64
import contextlib
import datetime
import functools
import hashlib
import html
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

from epicycle import config
from epicycle import environment
from epicycle import harness
from epicycle import layout
from epicycle import provider
from epicycle import style

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Generator
    from collections.abc import Iterable
    from typing import Any
    from typing import TypeGuard

# Seconds the JWT's issue time sits back, for the host's clock running behind.
ISSUED_BACK = 60
# Seconds the JWT lives from its issue time; the host takes at most ten minutes ahead of its clock.
JWT_LIFE = 600
RENEW = 300
# The host's status for a token of a repo that the installation leaves out.
LEFT_OUT = 422
# The key of the app's JWT in Tokens.refusals.
JWT = "jwt"
USER_CONFIG = "agent.json"
SETUP = "ask the user to run `epc agent setup`"
# The refused writes: `epc` reports the first at its end.
# A command that prints one and keeps its exit status removes it.
REFUSED: list[provider.HostError] = []
# What reading a token and its expiry out of malformed data raises.
MALFORMED = (ValueError, KeyError, TypeError, AttributeError)
KIT_URL = "https://github.com/astralarium/epicycle"
PERMISSIONS = {
    "contents": "write",
    "issues": "write",
    "pull_requests": "write",
    "workflows": "write",
    "actions": "read",
    "checks": "read",
    "statuses": "read",
    "metadata": "read",
}
NEW_APP = "https://github.com/settings/apps/new"
CALLBACK = "/callback"
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
AGAIN = "run `epc agent setup` again"
APPS = "https://github.com/settings/apps"
OPENSSL = "signing the app's token needs openssl; install openssl on PATH"


class Failure(config.ConfigError):
    """error: the failed request behind it; None where epc refuses without one."""

    def __init__(self, message: str, error: provider.HostError | None = None) -> None:
        super().__init__(style.escaped(message))
        self.error = error


class NoApp(Failure):
    """No source names the agents' identity, or, for find_app, their app."""


class NotInstalled(Failure):
    """The agents' login writes nothing to the repo: the app's installation leaves it out."""


class Unlisted(NotInstalled):
    """The workspace lists no such repo, so the agents' login writes nothing to it."""


class Upstream(Unlisted):
    """The repo is the upstream of a listed one; step: what to do with a text to write there.
    read: why a read of it takes no token of the agents' login."""

    def __init__(self, repo: str, step: str) -> None:
        super().__init__(f"agents do not write to the upstream {repo}; {step}")
        self.read = style.escaped(f"the agents' login does not read the upstream {repo}")


class NoLogin(NotInstalled):
    """No token of the agents' account is here."""


class Missing(Failure):
    """The host lacks the configured agents' app: deleted, or an ID it has no app for."""


class HarnessProblem(config.ConfigError):
    """The workspace's harness field breaks its schema."""


@dataclass(frozen=True)
class App:
    id: int
    key_path: Path
    # where the app is configured, and the fix there if the host lacks the app
    place: tuple[str | Path | None, str | None] = field(default=(None, None), compare=False)


@dataclass(frozen=True)
class Account:
    """The machine account that agents write as."""

    login: str
    # the config file naming it
    place: Path | None = field(default=None, compare=False)


@dataclass(frozen=True)
class AccountUser:
    token: environment.Secret
    number: int  # the account's user ID


# (the API's URL, the lowercased login) -> what account_user gives for it,
# kept until the host refuses its token.
ACCOUNT_USERS: dict[tuple[str, str], AccountUser] = {}
ACCOUNT_TURN = threading.Lock()
# (the API's URL, GH_TOKEN's token) -> its user, which no run sees change.
ENV_USERS: dict[tuple[str, environment.Secret], dict[str, Any]] = {}


@dataclass(frozen=True)
class Grant:
    """A token of the agents' login."""

    token: environment.Secret
    expires_at: str | None  # None for an account's token
    repos: frozenset[str]  # the lowercased owner/repo of each repo the token serves

    def lasts(self) -> bool:
        return self.expires_at is None or expiry(self.expires_at) - time.time() > RENEW


def user_config() -> Path:
    base = environment.XDG_CONFIG_HOME.read() or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "epicycle" / USER_CONFIG


def cache_folder() -> Path:
    return layout.cache_folder() / "agent"


def key_path(text: str | Path, folder: str | Path) -> Path:
    path = Path(text).expanduser()
    return path if path.is_absolute() else Path(folder) / path


def workspace_config(cwd: str | Path) -> tuple[Path | None, dict[str, Any]]:
    """(root, parsed epicycle.json) checked against its schema; (None, {}) outside a workspace."""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        return None, {}
    data = config.read_object(root)
    problems = config.workspace_problems(data)
    if problems:
        raise Failure(f"{Path(root) / config.CONFIG}: " + "; ".join(problems))
    return root, data


def workspace_agent(cwd: str | Path) -> tuple[Path | None, dict[str, Any]]:
    """(root, parsed epicycle.json) with its agent field checked.
    (None, {}) outside a workspace;
    {} for a config that fails to parse, which the command's own read refuses."""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        return None, {}
    try:
        data = config.read_object(root)
    except config.ConfigError:
        return root, {}
    problems = config.agent_problems(data["agent"]) if "agent" in data else []
    if problems:
        raise Failure(f"{Path(root) / config.CONFIG}: " + "; ".join(problems))
    return root, data


def no_app(to_user: bool = False) -> str:
    setup = style.ask("run `epc agent setup`", to_user)
    return provider.login_fix(f"no agents' app; {setup}", to_user=to_user)


def or_setup(fix: str, way: str = "run `epc agent setup` for a new app") -> str:
    """fix, or the user's way through `epc agent setup`, which no cloud session can run."""
    return fix if environment.REMOTE_SESSION.read() else f"{fix}, or {style.ask(way)}"


def find_identity(root: Path | None, data: dict[str, Any]) -> App | Account:
    """Whom agents write as: the workspace's agent field names it, else the user's agent.json.
    Raises NoApp where neither does,
    and Failure where agent.json's account is the workspace's user."""
    entry = data.get("agent")
    if entry is not None:
        assert root is not None
        if config.ACCOUNT.name in entry:
            return Account(entry[config.ACCOUNT.name], Path(root) / config.CONFIG)
        return App(
            entry["app"],
            key_path(entry["key"], root),
            place=(
                f"the agent field of {Path(root) / config.CONFIG}",
                or_setup(
                    "correct that field",
                    "run `epc agent setup` and set the field to the new app",
                ),
            ),
        )
    path = user_config()
    if not path.is_file():
        raise NoApp(no_app())
    anew = "delete the file and run `epc agent setup`"
    fix = or_setup("fix the file", anew)
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise Failure(f"{path} is not valid JSON: {error}; {or_setup('fix its JSON', anew)}")
    except OSError as error:
        raise Failure(f"cannot read {path}: {error.strerror}; {fix}")
    problems = config.agent_problems(entry, "")
    if problems:
        raise Failure(f"{path}: {'; '.join(problems)}; {fix}")
    if config.ACCOUNT.name in entry:
        login = entry[config.ACCOUNT.name]
        clash = config.same_login(data.get(config.USER.name), login, f"account in {path}")
        if clash:
            assert root is not None
            raise Failure(f"{Path(root) / config.CONFIG}: {clash[0]}")
        return Account(login, path)
    return App(
        entry["app"],
        key_path(entry["key"], path.parent),
        place=(path, or_setup("correct its app and key", anew)),
    )


def find_app(root: Path | None, data: dict[str, Any]) -> App:
    """The App of find_identity; raises NoApp for an account."""
    found = find_identity(root, data)
    if isinstance(found, Account):
        raise NoApp(no_app())
    return found


def account_user(login: str) -> AccountUser:
    """The token that gh holds for login, else GH_TOKEN, each only where the host answers login
    for it, with login's user ID.
    Raises NoLogin without one, and Failure where a token is malformed, or gh or the host fails."""
    host = provider.PROVIDERS[0]
    key = host.base(), login.lower()
    with ACCOUNT_TURN:
        if key not in ACCOUNT_USERS:
            ACCOUNT_USERS[key] = read_account_user(host, login)
        return ACCOUNT_USERS[key]


def renew_account_user(host: provider.GitHub, login: str, refused: environment.Secret) -> bool:
    """Reads login's token anew where the one kept is refused. True where refused stays."""
    key = host.base(), login.lower()
    with ACCOUNT_TURN:
        found = ACCOUNT_USERS.get(key)
        if found is None or found.token != refused:
            return False
        try:
            found = ACCOUNT_USERS[key] = read_account_user(host, login)
        except NoLogin:
            return True
        return found.token == refused


def read_account_user(host: provider.GitHub, login: str) -> AccountUser:
    unread = None  # gh's failure, raised where GH_TOKEN is not login's either
    for stored, read in (
        (True, lambda: host.gh_token(login)),
        (False, environment.GH_TOKEN.token),
    ):
        try:
            token = read()
        except ValueError as error:
            raise Failure(str(error)) from None
        except provider.HostError as error:
            unread = error
            continue
        if token is None:
            continue
        data = None if stored else ENV_USERS.get((host.base(), token))
        if data is None:
            try:
                data = provider.Session(host, token).token_user
            except provider.HostError as error:
                if error.status != 401:
                    raise failed(error, f"the user of the token of {login}") from None
                continue
            if not stored:
                ENV_USERS[host.base(), token] = data
        if stored and not data:
            raise Failure(f"cannot read the user of the token of {login}: {host.name} refused")
        number = data.get("id")
        if (data.get("login") or "").lower() != login.lower():
            continue
        if not isinstance(number, int):
            raise Failure(f"cannot read the ID of the user {login}: malformed answer")
        return AccountUser(token, number)
    if unread:
        raise Failure(str(unread), unread)
    raise NoLogin(no_login(login))


def no_login(login: str, to_user: bool = False) -> str:
    step = style.ask("run `gh auth login` as that account", to_user)
    fix = (
        f"gh has no login for the agents' account {login}; {step}, "
        "and spell `agent.account` as GitHub spells the login"
    )
    return provider.login_fix(fix, login, to_user)


def read_token(host: provider.GitHub, cwd: str | Path) -> environment.Secret | None:
    """The token for reads that act as the user: the user's,
    else, where gh holds no login, that of the agents' account. Raises provider.HostError."""
    token = host.token()
    account = find_account(cwd) if token is None else None
    if account is None:
        return token
    try:
        return account_user(account.login).token
    except NoLogin:
        return None
    except Failure as error:
        raise host_error(error) from None


def holds_login(host: provider.GitHub, user: str | None) -> bool:
    """Whether gh holds a login of user, active or not."""
    try:
        return user is not None and host.gh_token(user) is not None
    except (ValueError, provider.HostError):
        return True


def switch_command(host: provider.GitHub, user: str | None) -> str:
    """The command that makes user's login gh's active one."""
    if user is None or holds_login(host, user):
        return f"gh auth switch --user {user or '<login>'}"
    return "gh auth login"


def switch_fix(host: provider.GitHub, user: str | None, to_user: bool = False) -> str:
    """The fix where host.token() gives the token of the agents' account, not the user's.
    to_user: as in style.ask."""
    variable = host.token_variable()
    if variable:
        return f"unset {variable}"
    command = switch_command(host, user)
    named = f" as {user}" if command == "gh auth login" else ""
    run = f"run `{command}`{named}"
    return style.ask(run, to_user)


def default_repo(cwd: str | Path, data: dict[str, Any]) -> str:
    """The owner/repo of the checkout's origin, else of its repo in the workspace config,
    else of the workspace's first repo; the first whose host epc has a provider for."""
    root = layout.checkout_root(Path(cwd))
    repos = data.get("repos") or {}
    try:
        place = layout.locate(Path(cwd))
    except (layout.LayoutError, config.ConfigError):
        place = None
    named = place.repo if place is not None else None
    urls = [
        provider.origin_url(root) if root is not None else "",
        config.origin(repos[named]) if named in repos else "",
        *(config.origin(entry) for entry in list(repos.values())[:1]),
    ]
    urls = [url for url in urls if url]
    found = next((repo for host, repo in map(provider.provider, urls) if host is not None), None)
    if found is not None:
        return found
    listed = filter(None, map(config.entry_origin, repos.values()))
    if all(provider.provider(url)[0] is None for url in listed):
        step = style.ask("run `epc repo add <url>`")
        raise Failure(f"the workspace lists no repo on GitHub; {step}")
    raise Failure(f"the origin {urls[0]} is not on GitHub; pass -R <owner>/<repo>")


def key_problem(who: App | Account) -> str | None:
    """None for a sound key, and for an account, which has none."""
    if isinstance(who, Account):
        return None
    path = who.key_path
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o177:
            return f"the app's key {path} has mode {mode:o}, wider than 600; run `chmod 600 {shlex.quote(str(path))}`"
        with open(path, "rb"):
            pass
    except FileNotFoundError:
        return f"the app's key {path} is missing; {or_setup('restore the key')}"
    except OSError as error:
        return f"cannot read the app's key {path}: {error.strerror or error}; make the key readable at mode 600"
    return None


def check_key(who: App | Account) -> None:
    problem = key_problem(who)
    if problem:
        raise Failure(problem)


def encoded(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(app: App) -> environment.Secret:
    check_key(app)
    openssl = shutil.which("openssl")
    if openssl is None:
        raise Failure(OPENSSL)
    issued = int(time.time()) - ISSUED_BACK
    header = encoded(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = encoded(
        json.dumps({"iat": issued, "exp": issued + JWT_LIFE, "iss": str(app.id)}).encode()
    )
    signed = f"{header}.{claims}"
    run = sign(openssl, app.key_path, signed)
    if run.returncode != 0:
        last = (
            run.stderr.decode(errors="replace").strip().splitlines() or [f"exited {run.returncode}"]
        )[0]
        fix = or_setup("replace it with the app's private key")
        raise Failure(f"openssl cannot sign with the app's key {app.key_path}: {last}; {fix}")
    return environment.Secret(f"{signed}.{encoded(run.stdout)}", "the agents' app's key")


def sign(openssl: str, key: str | Path, text: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [openssl, "dgst", "-sha256", "-sign", str(key)], input=text.encode(), capture_output=True
    )


def failed(error: provider.HostError, what: str) -> Failure:
    return Failure(f"cannot read {what}: {error}", error)


def missing(app: App) -> Missing:
    where, fix = app.place
    return Missing(f"GitHub has no app {app.id}, the agents' app in {where}; {fix}")


def app_session(app: App) -> provider.Session:
    return provider.Session(provider.PROVIDERS[0], jwt(app), of_app=True, follow=False)


def app_entry(app: App, session: provider.Session | None = None) -> dict[str, Any]:
    """Raises Missing for an app the host lacks."""
    session = session or app_session(app)
    host = session.host
    try:
        data = session.get(f"{host.base()}/app")[0]
    except provider.HostError as error:
        if error.status == 404:
            raise missing(app) from None
        raise failed(error, "the agents' app") from None
    if (
        not isinstance(data, dict)
        or not data.get("slug")
        or not isinstance(data.get("owner"), dict)
    ):
        raise Failure(f"{host.base()}/app: malformed answer")
    return data


def identity(app: App) -> tuple[str, str | None]:
    """(bot login, owner login)."""
    data = app_entry(app)
    return f"{data['slug']}[bot]", data["owner"].get("login")


def owner_of(repo: str) -> str:
    return repo.lower().split("/")[0]


def owned(repo: str, cwd: str | Path) -> dict[str, str]:
    """The lowercased owner/repo -> owner/repo of each repo under repo's owner
    that the workspace holding cwd lists; raises Unlisted where repo is none of them."""
    found = {held.lower(): held for held in listed_repos(cwd) if owner_of(held) == owner_of(repo)}
    if repo.lower() not in found:
        raise unlisted(cwd, repo)
    return found


def cache_file(app: App, asked: Iterable[str]) -> Path:
    """Named by all repos asked for, the keys of owned, also where the token opens fewer."""
    names = sorted(asked)
    digest = hashlib.sha256("\n".join(names).encode()).hexdigest()[:12]
    return cache_folder() / f"{app.id}.{owner_of(names[0])}.{digest}.json"


def grant(data: dict[str, Any]) -> Grant:
    """The Grant of a cache, or of a mint's answer with its repos.
    Raises MALFORMED for any other data."""
    expiry(data["expires_at"])
    token = environment.Secret(data["token"], "the agents' app")
    return Grant(token, data["expires_at"], frozenset(data["repos"]))


def cached(
    app: App, repo: str, asked: Iterable[str], refused: environment.Secret | None
) -> Grant | None:
    """The cached token for repo. None if there is none, if it expires soon,
    if it does not open repo, or if it is `refused`, the token that the host just answered 401."""
    try:
        held = grant(json.loads(cache_file(app, asked).read_text(encoding="utf-8")))
    except (OSError, *MALFORMED):
        return None
    usable = repo.lower() in held.repos and held.lasts() and held.token != refused
    return held if usable else None


def expiry(text: str) -> float:
    stamp = datetime.datetime.strptime(text, provider.STAMP).replace(tzinfo=datetime.timezone.utc)
    return stamp.timestamp()


def store(app: App, asked: Iterable[str], held: Grant) -> None:
    data: dict[str, object] = {
        "token": held.token.reveal(),
        "expires_at": held.expires_at,
        "repos": sorted(held.repos),
    }
    write_cache(cache_file(app, asked), data)


def write_cache(path: Path, data: dict[str, object]) -> None:
    """Skips a cache that cannot be written."""
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        handle, scratch = tempfile.mkstemp(dir=path.parent, prefix=".token.")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                json.dump(data, out)
            os.chmod(scratch, 0o600)
            os.replace(scratch, path)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(scratch)


def covering(
    session: provider.Session, repo: str, cwd: str | Path
) -> tuple[dict[str, Any] | None, str | None]:
    """(the installation holding repo under its listed name and owner, else None;
    the refusal of a repo that moved, else None), for a session of app_session.
    Raises provider.HostError where the host leaves the installation unread."""
    url = f"{session.host.base()}/repos/{repo}/installation"
    try:
        found = session.get(url)[0]
    except provider.HostError as error:
        if error.status in provider.MOVED:
            inside = layout.find_workspace(Path(cwd)) is not None
            return None, provider.moved(
                repo, provider.LISTED_REMOTES if inside else "the clone's origin"
            )
        if error.status == 404:
            return None, None
        raise
    try:
        own = found["account"]["login"].lower() == owner_of(repo)
    except MALFORMED:
        raise provider.Refused(f"{url}: malformed answer") from None
    return found if own else None, None


def mint(app: App, repo: str, asked: dict[str, str], cwd: str | Path) -> Grant:
    """A new token of the repos of asked, owned's of repo, that the app is installed on,
    with no permission outside PERMISSIONS where the host lists what the installation grants."""
    session = app_session(app)
    try:
        found, moved = covering(session, repo, cwd)
    except provider.HostError as error:
        raise failed(error, f"the installation for {repo}") from None
    if found is None:
        raise NotInstalled(moved or not_installed(app_entry(app, session)["slug"], repo))

    def ask(opened: dict[str, str]) -> Grant:
        url = f"{session.host.base()}/app/installations/{found['id']}/access_tokens"
        names = [held.split("/")[1] for held in opened.values()]
        body: dict[str, object] = {"repositories": names}
        granted = found.get("permissions")
        if granted is not None:
            # The host answers 422 to a request for more than the installation grants.
            body["permissions"] = {
                key: min(value, granted[key], key=level)
                for key, value in PERMISSIONS.items()
                if level(granted.get(key))
            }
        data = session.get(url, method="POST", data=body)[0]
        return grant({**data, "repos": opened})

    try:
        try:
            return ask(asked)
        except provider.HostError as error:
            if error.status != LEFT_OUT:
                raise
        covered = {repo.lower(): asked[repo.lower()]}
        for key, held in asked.items():
            try:
                if key in covered or covering(session, held, cwd)[0] is not None:
                    covered[key] = held
            except provider.HostError as error:
                if error.limited:
                    raise
        return ask(covered)
    except provider.HostError as error:
        raise Failure(f"cannot get a token for {repo}: {error}", error) from None
    except MALFORMED:
        raise Failure(f"cannot get a token for {repo}: malformed answer") from None


@contextlib.contextmanager
def as_host_error() -> Generator[None]:
    """Raises a Failure inside as a provider.HostError."""
    try:
        yield
    except Failure as error:
        raise host_error(error) from None


@dataclass(frozen=True)
class Presence:
    """The agents' login in one repo that the workspace holding cwd lists.
    Each method raises provider.HostError where the login or the host fails."""

    who: App | Account
    repo: str
    cwd: Path

    @property
    def app(self) -> App | None:
        return self.who if isinstance(self.who, App) else None

    def installation(self, name: str) -> dict[str, Any] | None:
        """The app's installation in the repo, by the name the host gives it; None without one."""
        assert self.app is not None
        with as_host_error():
            found, moved = covering(app_session(self.app), name, self.cwd)
        if moved:
            raise provider.Refused(moved)
        return found

    def permissions_page(self) -> str:
        assert self.app is not None
        with as_host_error():
            return provider.PROVIDERS[0].app_page(app_entry(self.app))

    def token(self) -> environment.Secret | None:
        """The login's own token; None where epc has none for the repo."""
        with as_host_error():
            try:
                return listed_token(self.who, self.repo, self.cwd).token
            except NotInstalled:
                return None


def install_page(slug: str) -> str:
    return f"https://github.com/apps/{slug}/installations/new"


def again(slug: str | None = None, created: bool = False, possibly: bool = False) -> str:
    """The rerun command, preceded by deleting the app where the conversion created one."""
    if slug:
        return f"delete the app at {APPS}/{slug}, then {AGAIN}"
    if created or possibly:
        return f"delete the app GitHub created{', if any' if possibly else ''}, at {APPS}, then {AGAIN}"
    return AGAIN


def author_file(app: App) -> Path:
    return cache_folder() / f"{app.id}.json"


def author(cwd: str | Path, token: environment.Secret | None = None) -> list[str]:
    """[name, email] of the agents' login as a commit's author; the app's bot is read with token.
    Raises NoApp where no source names the agents' identity."""
    app = find_identity(*workspace_config(cwd))
    if isinstance(app, Account):
        return [app.login, no_reply(account_user(app.login).number, app.login)]
    try:
        held = json.loads(author_file(app).read_text(encoding="utf-8")).get("author")
    except (OSError, ValueError, AttributeError):
        held = None
    if is_author(held):
        return held
    named = bot_author(app, token)
    write_cache(author_file(app), {"author": named})
    return named


def bot_author(app: App, token: environment.Secret | None = None) -> list[str]:
    """[name, email] of the agents' bot as a commit's author, with token where given."""
    login = f"{app_entry(app)['slug']}[bot]"
    session = provider.Session(provider.PROVIDERS[0], token, of_app=True)
    try:
        number = session.get(f"{session.host.base()}/users/{urllib.parse.quote(login)}")[0].get(
            "id"
        )
    except provider.HostError as error:
        raise Failure(f"cannot read the user {login}: {error}", error) from None
    except AttributeError:
        number = None
    if not isinstance(number, int):
        raise Failure(f"cannot read the user {login}: malformed answer")
    return [login, no_reply(number, login)]


def no_reply(number: int, login: str) -> str:
    return f"{number}+{login}@users.noreply.github.com"


def is_author(entry: object) -> TypeGuard[list[str]]:
    return (
        isinstance(entry, list) and len(entry) == 2 and all(isinstance(part, str) for part in entry)
    )


def checkout_repo(cwd: str | Path) -> str | None:
    """The owner/repo of the origin of the checkout at cwd."""
    root = layout.checkout_root(Path(cwd))
    return provider.provider(provider.origin_url(root))[1] if root is not None else None


def listed_repos(cwd: str | Path) -> list[str]:
    """The owner/repo of each repo the workspace holding cwd lists, by its entry's origin;
    outside a workspace, of the checkout at cwd alone."""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        found = [checkout_repo(cwd)]
    else:
        urls = map(config.entry_origin, (layout.workspace_repos(root) or {}).values())
        found = [provider.provider(url)[1] for url in urls if url]
    return [repo for repo in found if repo]


def lists(cwd: str | Path, repo: str) -> bool:
    return repo.lower() in (held.lower() for held in listed_repos(cwd))


def unlisted(cwd: str | Path, repo: str) -> Unlisted:
    root = layout.find_workspace(Path(cwd))
    if root is None:
        return Unlisted(
            f"{repo} is not the repo of this folder; run the command in {repo}'s workspace or checkout"
        )
    listing = (layout.workspace_repos(root) or {}).values()
    upstreams = (config.entry_url(entry, config.UPSTREAM) for entry in listing)
    if repo.lower() in ((provider.provider(url)[1] or "").lower() for url in upstreams if url):
        step = (
            "give the user the text to post there"
            if environment.agent_session()
            else "post the text there yourself"
        )
        return Upstream(repo, step)
    owner, name = repo.split("/", 1)
    held = {listed.lower() for listed in layout.workspace_repos(root) or {}}
    names = (name, *(f"{owner}-{name}{end}" for end in ("", *(f"-{n}" for n in range(2, 99)))))
    usable = (
        name
        for name in names
        if config.names_repo_folder(name)
        and name.lower() not in held
        and not (root / layout.PRIMARY / name).exists()
    )
    free = next(usable, None)
    if free is None:
        return Unlisted(f"the workspace does not list {repo}")
    url = provider.PROVIDERS[0].git_url(repo)
    added = shlex.quote(url if free == name else f"{free}={url}")
    step = style.ask(f"run `epc repo add {added}`")
    return Unlisted(f"the workspace does not list {repo}; {step}")


def listed_token(
    who: App | Account,
    repo: str,
    cwd: str | Path,
    refused: environment.Secret | None = None,
    read: Callable[[str], AccountUser] = account_user,
) -> Grant:
    """The Grant of a repo the workspace holding cwd lists: the account's token,
    or the app's from the cache or new, never the token refused, which the host refused.
    Raises Unlisted for another repo, as an account's token opens each repo the account reaches."""
    asked = owned(repo, cwd)
    if isinstance(who, Account):
        return Grant(read(who.login).token, None, frozenset(asked))
    held = cached(who, repo, asked, refused)
    if held is None:
        held = mint(who, repo, asked, cwd)
        store(who, asked, held)
    return held


def app_token(
    who: App,
    named: Callable[[], str],
    cwd: str | Path,
    root: str | Path,
    write: bool = False,
    refused: environment.Secret | None = None,
) -> environment.Secret:
    """The app's token for a command run in cwd, of the repo that named gives.
    A read for which named fails,
    or of a repo that the workspace root does not list or the installation leaves out,
    takes the first token that the checkout's origin, then each listed repo, gives.
    refused: as for listed_token."""
    repo = ""
    try:
        repo = named()
        return listed_token(who, repo, root, refused).token
    except Failure as error:
        if write or (repo and not isinstance(error, NotInstalled)):
            raise
        refusals: dict[str, Failure] = {repo.lower(): error} if repo else {}
        for other in filter(None, (checkout_repo(cwd), *listed_repos(root))):
            if other.lower() in refusals:
                continue
            try:
                return listed_token(who, other, root, refused).token
            except Failure as refusal:
                refusals[other.lower()] = refusal
        # Listing the repo is no fix for a read, so the reason of a listed one comes first.
        listed = (held for held in refusals.values() if not isinstance(held, Unlisted))
        raise next(listed, next(iter(refusals.values()), error)) from None


def host_error(error: Failure) -> provider.HostError:
    text, cause = str(error), error.error
    if cause is None or isinstance(cause, provider.Refused):
        return provider.Refused(text)
    return provider.HostError(text, cause.sent, text, cause.headers)


class Tokens:
    """The token of each host request of epc, for all its threads.
    A listed repo takes the token of the agents' login:
    the app's installation token, one for the listed repos of an owner, or the account's.
    For any other repo, and one the login has no token for,
    a read takes the user's token and a write is refused.
    A request that names no repo takes the user's token.
    Where gh holds no login of the user, the account's token serves that request
    and a read of a listed repo's upstream.
    Without an identity each request takes the user's token,
    and in an agent session each write is refused.
    root: the workspace of cwd; None outside one.
    refusals: a token, or JWT for the app's -> its 401, rate limit or failed renewal,
    which fails each further request of the token; None, as at first, records none."""

    def __init__(self, host: provider.GitHub, cwd: str | Path | None = None) -> None:
        self.host = host
        self.cwd = Path(cwd or os.getcwd()).resolve()
        # lowercased repo -> its Grant, or the NotInstalled that refuses it.
        self.held: dict[str, Grant | NotInstalled] = {}
        # Held while a thread mints, so that the others take what it got.
        self.turn = threading.Lock()
        # owner -> the last failure of a mint for it; provider.GH_SOURCE -> that of asking gh.
        self.failures: dict[str, provider.HostError] = {}
        # The user's token; (the bot's login, the owner's login) of GET /app.
        self.user, self.names = None, None
        # Whether the account has no token here.
        self.no_login = False
        # Whom agents write as; None where no source names an identity.
        self.who: App | Account | None = None
        self.refusals: dict[environment.Secret | str | None, provider.HostError] | None = None
        try:
            self.root, self.data = workspace_agent(self.cwd)
            self.who = find_identity(self.root, self.data)
            check_key(self.who)
            if self.account:
                self.user_login()  # refuses a user who is the account
        except NoApp:
            self.user_token()
        except Failure as error:
            raise host_error(error) from None

    def user_token(self, held: NotInstalled | None = None) -> environment.Secret:
        """The user's token, kept until refused; refuses without one or for a malformed one.
        In an agent session the refusal names the app's setup, or held,
        why a repo takes no token of the agents' login, ahead of gh's login."""
        self.user = self.user or self.host.token()
        if self.user is None:
            cause = str(held or (no_app() if self.who is None else ""))
            joint = ", or "
            if isinstance(held, Upstream):
                cause, joint = held.read, "; "
            if not cause or not environment.agent_session():
                cause = self.host.no_token()
            elif not environment.REMOTE_SESSION.read():
                cause += f"{joint}{style.ask('run `gh auth login`')} to read {self.host.name}"
            raise provider.Refused(cause)
        return self.user

    @property
    def account(self) -> str | None:
        """The login of the machine account agents write as."""
        return self.who.login if isinstance(self.who, Account) else None

    def reader(self, held: NotInstalled) -> environment.Secret:
        """The user's token for a read of a repo that held keeps from the agents' login;
        the account's for an upstream where lacks_user.
        Where the user's token is the account's, another repo stays unread."""
        if not self.account or not isinstance(held, Unlisted):
            return self.user_token(held)
        try:
            own = self.account_token()
        except NoLogin as error:
            return self.user_token(error if isinstance(held, Upstream) else held)
        if isinstance(held, Upstream) and self.lacks_user:
            return own
        user = self.user_token(held)
        if user == own:
            fix = switch_fix(self.host, self.user_login())
            cause, joint = (
                (held.read, "; ") if isinstance(held, Upstream) else (str(held), ", or, ")
            )
            raise provider.Refused(f"{cause}{joint}to read {self.host.name}, {fix}")
        return user

    @functools.cached_property
    def lacks_user(self) -> bool:
        """Whether gh holds no login of the user: none, or the account's as its active one
        and none that the workspace's user names."""
        active = self.user or self.host.token()
        return active is None or (
            active == self.account_token() and not holds_login(self.host, self.user_login())
        )

    def account_token(self) -> environment.Secret:
        """The account's token; raises NoLogin without one."""
        assert self.account is not None
        try:
            return self.read_account(self.account).token
        except NoLogin:
            raise
        except Failure as error:
            raise host_error(error) from None

    def read_account(self, login: str) -> AccountUser:
        """account_user, which asks gh for a missing login once for these Tokens."""
        if self.no_login:
            raise NoLogin(no_login(login))
        try:
            return account_user(login)
        except NoLogin:
            self.no_login = True
            raise

    @staticmethod
    def refused(message: str) -> provider.Refused:
        """The error of a refused write; its status is that of a host's refusal."""
        error = provider.Refused(message, 403)
        REFUSED.append(error)
        return error

    def refused_fix(self) -> str:
        """What the message of a refused token of the agents' login says."""
        if self.account:
            step = style.ask("run `gh auth login` as that account")
            fix = provider.login_fix(step, self.account)
            return (
                f"{self.host.name} refused the token of the agents' account {self.account}; {fix}"
            )
        return f"{self.host.name} refused the app's token; check the app's ID and key"

    def refuse(self, token: environment.Secret | str | None, error: provider.HostError) -> None:
        if self.refusals is not None and (error.status == 401 or error.limited):
            self.refusals[token] = error

    def check(self, token: environment.Secret | str) -> None:
        if self.refusals and token in self.refusals:
            raise self.refusals[token]

    def token(self, repo: str | None, write: bool) -> environment.Secret:
        token = self.resolve(repo, write)
        self.check(token)
        return token

    def resolve(self, repo: str | None, write: bool) -> environment.Secret:
        if self.who is None:
            if write and environment.agent_session():
                raise self.refused(f"agents cannot write to {repo or self.host.name}: {no_app()}")
            return self.user_token()
        if repo is None:
            self.user = self.user or self.host.token()
            if self.user is None and self.account:
                with contextlib.suppress(NoLogin):
                    return self.account_token()
            return self.user_token()
        held = self.mint(repo)
        if isinstance(held, NotInstalled):
            if write:
                raise self.refused(str(held))
            return self.reader(held)
        return held.token

    def mint(self, repo: str, refused: environment.Secret | None = None) -> Grant | NotInstalled:
        """The token for repo, from this run's record or new.
        A new one is recorded for every repo that it opens.
        `refused`: a token that the host answered 401, which is not returned again."""
        assert self.who is not None
        owner = owner_of(repo)
        before = self.failures.get(owner)
        with self.turn:
            held = self.held.get(repo.lower())
            # An unlisted repo is asked anew: a command can add it to the workspace meanwhile.
            usable = (
                held.lasts() and held.token != refused
                if isinstance(held, Grant)
                else type(held) is NotInstalled
            )
            if held is not None and usable:
                return held
            failure = self.failures.get(owner)
            if failure is not None and failure is not before:
                raise failure
            try:
                if isinstance(self.who, App) and not cached(
                    self.who, repo, owned(repo, self.cwd), refused
                ):
                    self.check(JWT)
                held = listed_token(self.who, repo, self.cwd, refused, self.read_account)
            except NotInstalled as error:
                held = self.held[repo.lower()] = error
            except Failure as error:
                self.failures[owner] = self.app_refusal(error)
                raise self.failures[owner] from None
            else:
                self.held.update(dict.fromkeys(held.repos, held))
            return held

    def lists(self, repo: str) -> bool:
        return lists(self.cwd, repo)

    def known(self, repo: str) -> bool:
        """Whether the workspace lists repo, from what is read; False also where that is unread."""
        return self.root is not None and isinstance(self.held.get(repo.lower()), Grant)

    def renew(self, repo: str | None, refused: environment.Secret | None) -> bool:
        """Gets repo another token than refused, which the host refused: gh's login anew,
        else the app's new token, or the one that another thread or process made meanwhile.
        True where the request can run again."""
        if refused is not None and refused.source == provider.GH_SOURCE:
            return self.renew_login(refused)
        if (
            not isinstance(self.who, App)
            or repo is None
            or isinstance(self.held.get(repo.lower()), NotInstalled)
        ):
            return False
        self.mint(repo, refused)
        return True

    def renew_login(self, refused: environment.Secret) -> bool:
        """Asks gh again for each login whose token is refused.
        False where one of them stays.
        A thread whose wait saw this fail raises that failure."""
        before = self.failures.get(provider.GH_SOURCE)
        with self.turn:
            self.check(refused)
            failure = self.failures.get(provider.GH_SOURCE)
            if failure is not None and failure is not before:
                raise failure
            try:
                with as_host_error():
                    if self.user == refused:
                        self.user = self.host.token() or refused
                    kept = self.user == refused
                    if self.account and renew_account_user(self.host, self.account, refused):
                        kept = True
            except provider.HostError as error:
                # The host did answer. No status: a later run of gh can succeed.
                error.sent = 401
                self.failures[provider.GH_SOURCE] = error
                if self.refusals is not None:
                    self.refusals[refused] = error
                raise
            self.held = {
                repo: held
                for repo, held in self.held.items()
                if not (isinstance(held, Grant) and held.token == refused)
            }
            return not kept

    def identity(self) -> tuple[str, str | None] | None:
        """(the bot's login, its owner's) of the agents' app; None without one."""
        if isinstance(self.who, App) and self.names is None:
            self.check(JWT)
            try:
                self.names = identity(self.who)
            except Failure as error:
                raise self.app_refusal(error) from None
        return self.names

    def app_refusal(self, error: Failure) -> provider.HostError:
        """The HostError of a failed call with the app's JWT."""
        refusal = host_error(error)
        self.refuse(JWT, refusal)
        return refusal

    def login(self) -> str:
        """The agents' login: the account's, or the app's bot's; only for one that who holds."""
        if self.account:
            return self.account
        names = self.identity()
        assert names is not None
        return names[0]

    def user_login(self) -> str | None:
        """The login the workspace's user field gives; refuses a broken one."""
        problems = config.user_problems(self.data)
        if problems:
            assert self.root is not None
            raise provider.HostError(f"{self.root / config.CONFIG}: {'; '.join(problems)}")
        return self.data.get(config.USER.name)

    def owner(self) -> str | None:
        names = self.identity()
        return names[1] if names is not None else None


class ReadingTokens(Tokens):
    """The Tokens of `epc api`: each request takes the token of the agents' login,
    of the repo that its path names, else of default_repo, also where the workspace lists neither.
    Without a login of the agents, as Tokens.
    Refuses a workspace config that breaks its schema: it may name that login."""

    def __init__(self, host: provider.GitHub, cwd: str | Path, repo: str | None) -> None:
        workspace_config(cwd)
        self.repo = repo
        self.dropped: environment.Secret | None = None  # the app's token that the host refused
        super().__init__(host, cwd)

    def resolve(self, repo: str | None, write: bool) -> environment.Secret:
        if self.who is None:
            return super().resolve(repo, write)
        try:
            if isinstance(self.who, Account):
                return self.account_token()
            return app_token(
                self.who,
                lambda: self.repo or default_repo(self.cwd, self.data),
                self.cwd,
                self.root or self.cwd,
                refused=self.dropped,
            )
        except Failure as error:
            raise host_error(error) from None

    def renew(self, repo: str | None, refused: environment.Secret | None) -> bool:
        if isinstance(self.who, App) and refused is not None:
            self.dropped = refused
            return True
        return super().renew(repo, refused)


def token(repo: str, cwd: str | Path) -> environment.Secret:
    """The token of the agents' login for repo.
    Raises NoApp where no source names their identity."""
    who = find_identity(*workspace_config(cwd))
    check_key(who)
    return listed_token(who, repo, cwd).token


def has_identity(cwd: str | Path) -> bool:
    """Whether agents write as an app or an account of their own; one whose config fails counts."""
    try:
        find_identity(*workspace_agent(cwd))
    except NoApp:
        return False
    except Failure:
        pass
    return True


def find_account(cwd: str | Path) -> Account | None:
    """The account that agents write as; None for an app, for none and for a config that fails."""
    try:
        found = find_identity(*workspace_agent(cwd))
    except (Failure, layout.LayoutError):
        return None
    return found if isinstance(found, Account) else None


def person_login(session: provider.Session, cwd: str | Path) -> str | None:
    """The login of session's token where it is a person's and not the agents' account of cwd."""
    login = session.host.person(session.token_user)
    account = find_account(cwd)
    if login is None or account is not None and account.login.lower() == login.lower():
        return None
    return login


def gh_login(cwd: str | Path) -> str | None:
    """person_login of the user's own token, for the workspace that cwd is to be.
    None also without gh or a token, and where GitHub does not answer with the token's user."""
    host = provider.PROVIDERS[0]
    if not shutil.which("gh", path=provider.cli_env()["PATH"]):
        return None
    try:
        token = host.token()
        return None if token is None else person_login(provider.Session(host, token), cwd)
    except provider.HostError:
        return None


def app_problem(cwd: str | Path, to_user: bool = False) -> str | None:
    """The failure of the config of the agents' identity with its fix; None for a sound one."""
    try:
        check_key(find_identity(*workspace_agent(cwd)))
    except NoApp:
        return no_app(to_user)
    except Failure as error:
        return str(error)
    return None


def level(permission: object) -> int:
    return (
        ("read", "write", "admin").index(permission) + 1
        if permission in ("read", "write", "admin")
        else 0
    )


def permission_lines(slug: str, data: dict[str, Any], page: str) -> list[style.Finding]:
    """The findings on the app answer data where its permissions differ from PERMISSIONS."""
    asked = data.get("permissions")
    if not isinstance(asked, dict):
        unread = f"cannot read the permissions of the agents' app {slug}: the answer has none"
        return [style.Finding(style.NOTE, style.escaped(unread))]
    if asked == PERMISSIONS:
        return []
    extra = [f"{key}: {value}" for key, value in asked.items() if PERMISSIONS.get(key) != value]
    lacked = [f"{key}: {value}" for key, value in PERMISSIONS.items() if asked.get(key) != value]
    differs = "; ".join(
        f"{words} {', '.join(found)}"
        for words, found in (("asks for", extra), ("does not ask for", lacked))
        if found
    )
    line = f"the agents' app {slug} {differs}; give it the permissions epc asks for at {page}"
    return [style.Finding(style.NEEDS, style.escaped(line))]


def installation_lines(
    slug: str, asked: object, data: dict[str, Any], page: str
) -> list[style.Finding]:
    """The findings on the installation answer data lacking a permission of PERMISSIONS
    that the app asks for, asked."""
    account = provider.login(data.get("account"))
    where = f"the agents' app {slug}'s installation on {account}"
    held = data.get("permissions")
    if not isinstance(held, dict):
        unread = f"cannot read the permissions of {where}: the answer has none"
        return [style.Finding(style.NOTE, style.escaped(unread))]
    lacked = [
        f"{key}: {value}"
        for key, value in PERMISSIONS.items()
        if isinstance(asked, dict) and level(asked.get(key)) >= level(value) > level(held.get(key))
    ]
    if not lacked:
        return []
    line = f"{where} lacks {', '.join(lacked)}, which the app asks for; accept it at {page}"
    return [style.Finding(style.NEEDS, style.escaped(line))]


def doctor(cwd: str | Path, repos: Iterable[tuple[str, str]]) -> list[style.Finding]:
    """The findings on the agents' identity of the workspace holding cwd.
    repos: (the name in the workspace, the name on the host) of each repo.
    Failed: a failing config, key, mode, openssl or signing; an app the host lacks.
    The rest: no app; an account without a login here, or whose login is gh's active one;
    a repo that moved, the installation leaves out or the host leaves unread;
    the permissions of the app or of an installation that differ."""

    def failure(error: object) -> style.Finding:
        return style.Finding(style.FAILED, str(error))

    # The text of a cloud session names a page in place of the command.
    cloud = environment.REMOTE_SESSION.read()
    try:
        root, data = workspace_agent(cwd)
        app = find_identity(root, data)
    except NoApp:
        command = None if cloud else "epc agent setup"
        text = f"{no_app(to_user=True)}; until then, only the guard keeps agents from merging"
        return [style.Finding(style.NEEDS, text, command=command)]
    except Failure as error:
        return [failure(error)]
    if isinstance(app, Account):
        host = provider.PROVIDERS[0]
        try:
            own = account_user(app.login).token
        except NoLogin:
            command = None if cloud else "gh auth login"
            text = no_login(app.login, to_user=True)
            return [style.Finding(style.NEEDS, text, command=command, stops=True)]
        except Failure as error:
            unread = f"cannot read the login of the agents' account {app.login}: {error}"
            return [style.Finding(style.NOTE, unread)]
        try:
            if own != host.token() or host.token_variable():
                return []
        except provider.HostError as error:
            return [style.Finding(style.NOTE, f"cannot read gh's active login: {error}")]
        user = None if config.user_problems(data) else data.get(config.USER.name)
        active = f"gh's active login is the agents' account {app.login}; {switch_fix(host, user, to_user=True)}"
        command = switch_command(host, user)
        return [style.Finding(style.NEEDS, active, command=command, stops=True)]
    problems = list(filter(None, [key_problem(app)]))
    folder = user_config().parent
    with contextlib.suppress(OSError):
        mode = stat.S_IMODE(folder.stat().st_mode)
        if mode & 0o077:
            problems.append(
                f"the agents' config folder {folder} has mode {mode:o}, wider than 700; run "
                f"`chmod 700 {shlex.quote(str(folder))}`"
            )
    if shutil.which("openssl") is None:
        problems.append(OPENSSL)
    if problems:
        return [failure(problem) for problem in problems]
    try:
        session = app_session(app)
    except Failure as error:
        return [failure(error)]
    try:
        entry = app_entry(app, session)
    except Missing as error:
        return [failure(error)]
    except Failure as error:
        unread = f"cannot read the installations of the agents' app: {error}"
        return [style.Finding(style.NOTE, unread)]
    slug, host = entry["slug"], session.host
    findings = permission_lines(slug, entry, host.app_page(entry))
    installations = {}
    for name, repo in repos:
        try:
            found, moved = covering(session, repo, cwd)
        except provider.HostError as error:
            unread = f"cannot read the agents' app's installation on {repo}: {error}"
            findings.append(style.Finding(style.NOTE, style.escaped(unread), name))
            continue
        if found is None:
            left = style.escaped(moved or not_installed(slug, repo))
            findings.append(style.Finding(style.NEEDS, left, name))
            continue
        installations[found.get("id")] = found
    for found in installations.values():
        page = host.installation_page(found)
        findings += installation_lines(slug, entry.get("permissions"), found, page)
    return findings


def not_installed(slug: str, repos: str) -> str:
    return f"the agents' app {slug} is not installed on {repos}; install the app at {install_page(slug)}"


def uninstalled(cwd: str | Path, repos: Iterable[str]) -> tuple[str, list[str]]:
    """(the agents' app's slug, the repos its installation leaves out).
    Raises Failure where the app fails,
    provider.HostError where the host leaves an installation unread or a repo moved."""
    app = find_app(*workspace_agent(cwd))
    session = app_session(app)
    slug = app_entry(app, session)["slug"]
    left = []
    for repo in repos:
        found, moved = covering(session, repo, cwd)
        if moved:
            raise provider.Refused(moved)
        if found is None:
            left.append(repo)
    return slug, left


def shim_root(directory: Path) -> Path | None:
    """The nearest folder from directory up that holds the workspace's gh shim.
    A checkout can hold a file of that name by a commit, so a folder in one counts for none."""
    for folder in (directory, *directory.parents):
        if (folder / harness.GH_SHIM).is_file() and layout.checkout_root(folder) is None:
            return folder
    return None


def env(cwd: str | Path) -> int:
    """A workspace config that cannot be read, or that breaks its schema,
    keeps the shim on PATH and gives the built-in table and a stderr warning."""
    print("export EPICYCLE_AGENT=1")
    directory = Path(cwd).resolve()
    try:
        root = layout.find_workspace(directory)
    except layout.LayoutError:
        root = shim_root(directory)
        if root is None:
            raise
    if root is not None:
        print(f'export PATH={shlex.quote(str(Path(root) / layout.SHIMS))}:"$PATH"')
    found = environment.session_harness()
    data = {}
    if root is not None and found:
        try:
            data = config.read_object(root)
            problems = config.harness_problems(data.get("harness", {}), agents=False)
            if problems:
                raise HarnessProblem("; ".join(problems))
        except config.ConfigError as error:
            fix = "fix the harness field" if isinstance(error, HarnessProblem) else "fix the file"
            print(
                f"epc agent env: warning: {Path(root) / config.CONFIG}: {error}; {fix}; until then, the "
                "built-in model table applies",
                file=sys.stderr,
            )
            data = {}
    table = config.resolved_models(found, data)
    if table:
        print(
            "export EPICYCLE_MODELS="
            + shlex.quote(" ".join(f"{size}={model}" for size, model in table.items()))
        )
    return 0


def manifest(login: str, name: str | None, redirect: str) -> dict[str, Any]:
    return {
        "name": f"{login}-epicycle" + (f"-{name}" if name else ""),
        "description": f"Agent workflow on behalf of https://github.com/{login} via {KIT_URL}",
        "url": KIT_URL,
        "redirect_url": redirect,
        "public": True,
        "default_events": [],
        "default_permissions": dict(PERMISSIONS),
    }


def manifest_page(state: str, data: dict[str, Any]) -> str:
    action = html.escape(f"{NEW_APP}?{urllib.parse.urlencode({'state': state})}")
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>epc agent setup</title></head>
<body onload="document.forms[0].submit()">
<form method="post" action="{action}">
<input type="hidden" name="manifest" value="{html.escape(json.dumps(data))}">
<button type="submit">Create {html.escape(data["name"])} on GitHub</button>
</form>
</body></html>
"""


def redirect_query(login: str, name: str | None) -> dict[str, list[str]]:
    """Serves the manifest page on 127.0.0.1 and opens it;
    returns the query of GitHub's redirect, each key's values.
    Refuses a redirect whose state differs from the page's."""
    import http.server
    import secrets
    import webbrowser

    state, found = secrets.token_urlsafe(16), []

    class Page(http.server.BaseHTTPRequestHandler):
        # Seconds an idle connection holds the one-at-a-time server.
        timeout = 10

        def do_GET(self) -> None:
            path, _, query = self.path.partition("?")
            if path == "/":
                self.reply(200, page, "text/html")
            elif path == CALLBACK:
                found.append(urllib.parse.parse_qs(query))
                matched = found[0].get("state") == [state]
                self.reply(
                    200 if matched else 400,
                    "Return to the terminal."
                    if matched
                    else f"The redirect does not match the page that epc opened; {again()}.",
                )
            else:
                self.reply(404, "")

        def reply(self, status: int, text: str, kind: str = "text/plain") -> None:
            body = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Page) as server:
        local = f"http://127.0.0.1:{server.server_port}"
        page = manifest_page(state, manifest(login, name, local + CALLBACK))
        style.say(
            f"Create the app on GitHub through {local}/; waiting for GitHub's redirect.",
            style.NEEDS,
        )
        webbrowser.open(f"{local}/")
        try:
            while not found:
                server.handle_request()
        except KeyboardInterrupt:
            raise Failure(f"stopped before GitHub's redirect; {AGAIN}") from None
    if found[0].get("state") != [state]:
        raise Failure(f"GitHub's redirect does not match the page that epc opened; {again()}")
    return found[0]


def write_private(path: Path, text: str) -> None:
    handle, scratch = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
        os.replace(scratch, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(scratch)


def names_key(path: Path, key: Path) -> bool:
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        return key_path(entry["key"], path.parent).resolve() == key.resolve()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def setup(name: str | None) -> int:
    """Creates the agents' app through GitHub's manifest flow, stores its key and,
    if none exists, agent.json, then opens the install page."""
    harness.user_only("epc agent setup" + (f" {name}" if name else ""))
    host = provider.PROVIDERS[0]
    try:
        user = host.token()
    except provider.HostError as error:
        raise Failure(str(error)) from None
    if user is None:
        raise Failure(host.no_token())
    session = provider.Session(host, user)
    try:
        login = provider.login(session.get(host.user_url())[0])
    except provider.HostError as error:
        raise Failure(f"cannot read the user of the token: {error}") from None
    query = redirect_query(login, name)
    code = (query.get("code") or [""])[0]
    if not code:
        raise Failure(f"GitHub's redirect has no code; {again()}")
    try:
        app = session.get(
            f"{host.base()}/app-manifests/{urllib.parse.quote(code, safe='')}/conversions",
            method="POST",
            secret=code,
        )[0]
    except provider.HostError as error:
        if error.status:
            # The URL holds the code that gives the app's key.
            raise Failure(
                f"GitHub did not hand over the app: {error.without_url()}; {again()}"
            ) from None
        raise Failure(f"cannot read GitHub's answer with the app; {again(possibly=True)}") from None
    number, slug, pem = (
        (app.get(key) for key in ("id", "slug", "pem")) if isinstance(app, dict) else (None,) * 3
    )
    if (
        not isinstance(number, int)
        or not isinstance(slug, str)
        or not SLUG.fullmatch(slug)
        or not isinstance(pem, str)
        or not pem
    ):
        named = slug if isinstance(slug, str) and SLUG.fullmatch(slug) else None
        raise Failure(f"GitHub's answer with the app is malformed; {again(named, created=True)}")
    owner = provider.login(app.get("owner"))
    if owner != login:
        raise Failure(f"the new app {slug} belongs to {owner}, not to {login}; {again(slug)}")
    path = user_config()
    key = path.parent / f"{slug}.pem"
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        write_private(key, pem)
        kept = path.exists() and not names_key(path, key)
        if not kept:
            write_private(path, json.dumps({"app": number, "key": str(key)}, indent=2) + "\n")
    except OSError as error:
        raise Failure(
            f"cannot store the app {slug}'s key in {path.parent}: {error.strerror or error}; "
            f"{again(slug)}"
        ) from None
    style.say(f"Created the app {slug}, ID {number}; its key: {key}.", style.OK)
    if kept:
        entry = json.dumps({"app": number, "key": str(key)})
        style.say(f"Your default is still the agents' login in {path}.")
        style.say(
            f'To use this app in a workspace, add "agent": {entry} to its epicycle.json.',
            style.NEEDS,
        )
    else:
        style.say(f"Set as your default app in {path}.")
    import webbrowser

    style.say(f"Install the app on the workspace's repos: {install_page(slug)}", style.NEEDS)
    webbrowser.open(install_page(slug))
    return 0
