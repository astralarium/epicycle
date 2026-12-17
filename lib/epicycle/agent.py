"""The agents' app on GitHub: where it is configured, its installation tokens and their cache, and
the token of each host request of epc.

The app: EPICYCLE_APP and EPICYCLE_APP_KEY, else the workspace's epicycle.json field agent, else
the user's config, agent.json in ${XDG_CONFIG_HOME:-~/.config}/epicycle/. A token is the
installation token of the repo's owner, minted with a JWT that `openssl dgst -sha256 -sign` signs,
and cached in agent/ of the kit's cache folder until five minutes before its expiry, beside the
commit author of the agents' bot. EPICYCLE_AGENT marks an agent
session. The gh shim, <ws>/.claude/shims/gh, runs gh with the token of the command's repo; without
the app, a read with the session's own login; a write without the app or its token is refused. Setup
creates the app through GitHub's manifest flow, a page on 127.0.0.1 posting the manifest and taking
the redirect's code. Doctor checks its config, key, openssl and installations.

Usage: epc agent setup [<name>]
       epc agent token [-R <owner>/<repo>]
       epc agent env

Environment: EPICYCLE_APP (the app's ID), EPICYCLE_APP_KEY (its private key's text),
EPICYCLE_AGENT (set in an agent session), CLAUDECODE, CODEX_SESSION_ID and CODEX_THREAD_ID (the session's
harness, whose model table agent env prints), XDG_CONFIG_HOME, EPICYCLE_CACHE and XDG_CACHE_HOME (the
cache folder: layout.cache_folder), BROWSER (the browser command of Python's webbrowser); those of
epicycle.provider.
"""

import base64
import contextlib
import datetime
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
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from epicycle import config, guard, harness, launcher, layout, provider

# Seconds the JWT's issue time sits back, for the host's clock running behind.
ISSUED_BACK = 60
# Seconds the JWT lives from its issue time; the host takes at most ten minutes ahead of its clock.
JWT_LIFE = 600
# Seconds before its expiry a cached token is renewed.
RENEW = 300
USER_CONFIG = "agent.json"
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# The fix where the agents have no app.
SETUP = "run `epc agent setup`, or in a cloud environment set the secrets EPICYCLE_APP and EPICYCLE_APP_KEY"
NO_APP = f"no agents' app; {SETUP}"
# The fix, after the app's, of an agent session without the user's token.
READS = "or run `gh auth login` for host reads"
# The gh commands running locally alone, beside guard.GH_LOCAL's groups.
GH_LOCAL = {"version", "help", "completion"}
# The refusal of each host write a Tokens refused in this process, in order.
REFUSED = []
# The token the gh shim gives gh for a read where the token fails: one the host refuses.
NO_TOKEN = "epicycle-no-token"
# gh api's options taking a value.
API_VALUES = {"-X", "--method", "-F", "--field", "-f", "--raw-field", "-H", "--header", "--input", "-q", "--jq",
              "-t", "--template", "-p", "--preview", "--cache", "--hostname"}
API_PATH = re.compile(r"(?:https://[^/]+/)?/?repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:[/?#].*)?")
# The kit's repo: the app's homepage.
KIT_URL = launcher.REMOTE[:-len(".git")]
# The permissions the app asks for.
PERMISSIONS = {"contents": "write", "issues": "write", "pull_requests": "write", "workflows": "write",
               "actions": "read", "checks": "read", "statuses": "read", "metadata": "read"}
# GitHub's form creating an app on the user's account from a manifest.
NEW_APP = "https://github.com/settings/apps/new"
# The local page's path GitHub redirects to with the code.
CALLBACK = "/callback"
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
AGAIN = "run `epc agent setup` again"
# The user's apps on GitHub.
APPS = "https://github.com/settings/apps"
OPENSSL = "signing the app's token needs openssl; install openssl on PATH"


class Failure(config.ConfigError):
    """A refusal or a host failure; the command exits 1. status: the host's HTTP status, None for a
    request that got no answer, 200 for a refusal of epc's own; headers: the host's answer's."""

    def __init__(self, message, status=200, headers=None):
        super().__init__(message)
        self.status, self.headers = status, headers


class NoApp(Failure):
    """No source names the agents' app."""


class NotInstalled(Failure):
    """The installation of the agents' app leaves the repo out."""


class Missing(Failure):
    """The host lacks the configured agents' app: deleted, or an ID it has no app for."""


class ModelsProblem(config.ConfigError):
    """The workspace's models field breaks its schema."""


def in_session():
    """Whether epc runs in an agent session."""
    return bool(os.environ.get("EPICYCLE_AGENT", "").strip())


@dataclass(frozen=True)
class App:
    """The agents' app: its ID and its private key, a file or the key's text."""

    id: int
    key_path: Path = None  # the key's file; None where the text comes from the environment
    key_text: str = None  # the key's text from the environment
    # (where it is configured, the fix there where the host lacks the app)
    place: tuple = field(default=(None, None), compare=False)


def user_config():
    """The user's agent config file."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "epicycle" / USER_CONFIG


def cache_folder():
    """The agents' cache: agent/ of the kit's cache folder."""
    return layout.cache_folder() / "agent"


def key_path(text, folder):
    """The key's path as an entry names it: ~ expanded, a relative path from folder."""
    path = Path(text).expanduser()
    return path if path.is_absolute() else Path(folder) / path


def workspace_config(cwd):
    """(root, the parsed epicycle.json) of the workspace holding cwd, checked against its schema;
    (None, {}) outside one."""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        return None, {}
    data = config.read_object(root)
    problems = config.workspace_problems(data)
    if problems:
        raise Failure(f"{Path(root) / config.CONFIG}: " + "; ".join(problems))
    return root, data


def workspace_agent(cwd):
    """(root, the parsed epicycle.json) of the workspace holding cwd, its agent field checked; (None, {})
    outside one, and {} for a config that fails to parse, which the command's own read refuses."""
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


def find_app(root, data):
    """The App the environment names, else the workspace at root, its config data, else the user's
    config; refuses where none does."""
    app, text = os.environ.get("EPICYCLE_APP", "").strip(), os.environ.get("EPICYCLE_APP_KEY", "")
    if app or text.strip():
        if not app.isdigit() or not text.strip():
            raise Failure("EPICYCLE_APP takes the app's ID and EPICYCLE_APP_KEY its private key's text; set both")
        return App(int(app), key_text=text, place=(
            "EPICYCLE_APP", "set EPICYCLE_APP and EPICYCLE_APP_KEY to an existing app's, or run `epc agent setup` "
                            "and set both to the new app's"))
    entry = data.get("agent")
    if entry is not None:
        return App(entry["app"], key_path(entry["key"], root), place=(
            f"the agent field of {Path(root) / config.CONFIG}",
            "correct that field, or run `epc agent setup` and set the field to the new app"))
    path = user_config()
    if not path.is_file():
        raise NoApp(NO_APP)
    fix = "fix the file, or delete the file and run `epc agent setup`"
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise Failure(f"{path} is no valid JSON: {error}; fix its JSON, or delete the file and run `epc agent setup`")
    except OSError as error:
        raise Failure(f"cannot read {path}: {error.strerror}; {fix}")
    problems = config.agent_problems(entry, "")
    if problems:
        raise Failure(f"{path}: {'; '.join(problems)}; {fix}")
    return App(entry["app"], key_path(entry["key"], path.parent),
               place=(path, "correct its app and key, or delete the file and run `epc agent setup`"))


def default_repo(cwd, data):
    """The owner/repo of the checkout's origin, else of the checkout's repo in the workspace's config
    data, else of its first repo: the first of them on a host epc has a provider for."""
    root = layout.checkout_root(Path(cwd))
    repos = data.get("repos") or {}
    try:
        place = layout.locate(Path(cwd))
    except (layout.LayoutError, config.ConfigError):
        place = None
    named = place.repo if place is not None else None
    urls = [provider.origin_url(root) if root is not None else "",
            config.origin(repos[named]) if named in repos else "",
            *(config.origin(entry) for entry in list(repos.values())[:1])]
    urls = [url for url in urls if url]
    if not urls:
        raise Failure("names no repo outside a checkout or workspace; pass -R <owner>/<repo>")
    found = next((repo for host, repo in map(provider.provider, urls) if host is not None), None)
    if found is None:
        raise Failure(f"{urls[0]} is on a host epc has no provider for; pass -R <owner>/<repo>")
    return found


def key_problem(app):
    """What fails of the app's key file, with its fix: missing, wider than 600 or unreadable; None where
    it holds, and for the environment's key text."""
    if app.key_text is not None:
        return None
    path = app.key_path
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o177:
            return f"the app's key {path} has mode {mode:o}, wider than 600; run `chmod 600 {shlex.quote(str(path))}`"
        with open(path, "rb"):
            pass
    except FileNotFoundError:
        return f"the app's key {path} is missing; restore the key, or run `epc agent setup` for a new app"
    except OSError as error:
        return f"cannot read the app's key {path}: {error.strerror or error}; make the key readable at mode 600"
    return None


def check_key(app):
    """Refuses the app's key file where key_problem names one."""
    problem = key_problem(app)
    if problem:
        raise Failure(problem)


def encoded(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(app):
    """The app's JWT, signed RS256 by openssl: issued ISSUED_BACK seconds back, the app's ID its
    issuer. A key file signs in place; the environment's key text, from a file of mode 600 removed
    after signing."""
    check_key(app)
    openssl = shutil.which("openssl")
    if openssl is None:
        raise Failure(OPENSSL)
    issued = int(time.time()) - ISSUED_BACK
    header = encoded(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = encoded(json.dumps({"iat": issued, "exp": issued + JWT_LIFE, "iss": str(app.id)}).encode())
    signed = f"{header}.{claims}"
    if app.key_text is None:
        run = sign(openssl, app.key_path, signed)
        source = app.key_path
    else:
        with tempfile.TemporaryDirectory(prefix="epicycle-agent.") as folder:
            key = Path(folder) / "key.pem"
            with open(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
                out.write(app.key_text)
            run = sign(openssl, key, signed)
        source = "EPICYCLE_APP_KEY"
    if run.returncode != 0:
        last = (run.stderr.decode(errors="replace").strip().splitlines() or [f"exited {run.returncode}"])[0]
        raise Failure(f"openssl cannot sign with the app's key {source}: {last}; give the app's private key, or run "
                      "`epc agent setup` for a new app")
    return f"{signed}.{encoded(run.stdout)}"


def sign(openssl, key, text):
    return subprocess.run([openssl, "dgst", "-sha256", "-sign", str(key)], input=text.encode(), capture_output=True)


def answer(error):
    """The host's answer of a HostError: its status and message."""
    try:
        message = json.loads(error.detail).get("message")
    except (ValueError, AttributeError):
        message = None
    return f"{error.status} {message}" if error.status and message else str(error)


def failed(error, what):
    """The refusal of a HostError: a 401 refuses the app's JWT; else the host gave no what."""
    if error.status == 401:
        return Failure(f"the host refused the app's JWT: {answer(error)}; check the app's ID and key", 401,
                       error.headers)
    return Failure(f"the host gave no {what}: {answer(error)}", error.status, error.headers)


def missing(app):
    """The refusal of an app the host lacks, naming where it is configured and the fix there."""
    where, fix = app.place
    return Missing(f"the host has no agents' app {app.id}, the app in {where}; {fix}")


def app_session(app):
    return provider.Session(provider.PROVIDERS[0], jwt(app))


def app_entry(app, session=None):
    """The host's answer of GET /app, read with session, by default a new one with the app's JWT; refuses
    an app the host lacks as Missing."""
    session = session or app_session(app)
    host = session.host
    try:
        data = session.get(f"{host.base()}/app")[0]
    except provider.HostError as error:
        if error.status == 404:
            raise missing(app) from None
        raise failed(error, "app") from None
    if not isinstance(data, dict) or not data.get("slug") or not isinstance(data.get("owner"), dict):
        raise Failure(f"{host.base()}/app: malformed answer")
    return data


def identity(app):
    """(the agents' bot login, the login of the app's owner)."""
    data = app_entry(app)
    return f"{data['slug']}[bot]", data["owner"].get("login")


def cache_file(app, repo):
    owner, name = repo.lower().split("/", 1)
    return cache_folder() / f"{app.id}.{owner}.{name}.json"


def cached(app, repo, now):
    """The cache's entry of repo whose token holds more than RENEW seconds; None for none."""
    try:
        data = json.loads(cache_file(app, repo).read_text(encoding="utf-8"))
        expires = expiry(data["expires_at"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return data if expires - now > RENEW and isinstance(data.get("token"), str) else None


def expiry(text):
    """The epoch seconds of the host's expiry stamp."""
    stamp = datetime.datetime.strptime(text, provider.STAMP).replace(tzinfo=datetime.timezone.utc)
    return stamp.timestamp()


def store(app, repo, token, expires_at):
    """Writes the token to the cache."""
    write_cache(cache_file(app, repo), {"token": token, "expires_at": expires_at})


def write_cache(path, data):
    """Writes data as JSON to path in the cache, folder 700 and file 600; a cache it cannot write keeps
    none."""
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


def mint(app, repo):
    """(token, expires_at) of the installation on the repo's owner."""
    session = app_session(app)
    base = session.host.base()
    try:
        installation = session.get(f"{base}/repos/{repo}/installation")[0]
    except provider.HostError as error:
        if error.status != 404:
            raise failed(error, f"installation for {repo}") from None
        slug = app_entry(app, session)["slug"]
        raise NotInstalled(f"the agents' app {slug} is not installed on {repo}; install the app at "
                           f"{install_page(slug)}") from None
    try:
        data = session.get(f"{base}/app/installations/{installation['id']}/access_tokens", method="POST")[0]
        minted, expires_at = data["token"], data["expires_at"]
        expiry(expires_at)
    except provider.HostError as error:
        raise Failure(f"the host minted no token for {repo}: {answer(error)}", error.status, error.headers) from None
    except (KeyError, TypeError, ValueError):
        minted = None
    if not isinstance(minted, str) or not minted:
        raise Failure(f"the host minted no token for {repo}: malformed answer")
    return minted, expires_at


def install_page(slug):
    return f"https://github.com/apps/{slug}/installations/new"


def again(slug=None, created=False, possibly=False):
    """The fix of a refused setup: the rerun; where the conversion created the app, or possibly did, its
    deletion first, at {APPS}/<slug> where slug is given, else on the user's apps page."""
    if slug:
        return f"delete the app at {APPS}/{slug}, then {AGAIN}"
    if created or possibly:
        return f"delete the app GitHub created{', if any' if possibly else ''}, at {APPS}, then {AGAIN}"
    return AGAIN


def author_file(app):
    return cache_folder() / f"{app.id}.json"


def author(cwd, token=None):
    """[name, email] of the agents' bot of the workspace holding cwd as a commit's author: the cache's,
    else bot_author's with token, stored. Raises NoApp where no source names the app."""
    app = find_app(*workspace_config(cwd))
    try:
        held = json.loads(author_file(app).read_text(encoding="utf-8")).get("author")
    except (OSError, ValueError, AttributeError):
        held = None
    if is_author(held):
        return held
    named = bot_author(app, token)
    write_cache(author_file(app), {"author": named})
    return named


def bot_author(app, token=None):
    """[name, email] of the agents' bot as a commit's author: <slug>[bot] and
    <id>+<slug>[bot]@users.noreply.github.com, its slug from GET /app with the app's JWT, its id from
    the public GET /users/<slug>[bot], with token where given."""
    login = f"{app_entry(app)['slug']}[bot]"
    session = provider.Session(provider.PROVIDERS[0], token)
    try:
        number = session.get(f"{session.host.base()}/users/{urllib.parse.quote(login)}")[0].get("id")
    except provider.HostError as error:
        raise Failure(f"the host gave no user {login}: {answer(error)}", error.status, error.headers) from None
    except AttributeError:
        number = None
    if not isinstance(number, int):
        raise Failure(f"the host gave no user {login}: malformed answer")
    return [login, f"{number}+{login}@users.noreply.github.com"]


def is_author(entry):
    """Whether a cache entry's author is [name, email]."""
    return isinstance(entry, list) and len(entry) == 2 and all(isinstance(part, str) for part in entry)


def installation_token(app, repo, renew=False):
    """(token, expires_at) of repo good for more than RENEW seconds: the cache's, else a new one,
    stored; renew mints a new one whatever the cache holds."""
    held = None if renew else cached(app, repo, time.time())
    if held:
        return held["token"], held["expires_at"]
    minted, expires_at = mint(app, repo)
    store(app, repo, minted, expires_at)
    return minted, expires_at


def host_error(error):
    """The provider.HostError of a Failure, keeping its status and headers."""
    return provider.HostError(str(error), error.status, headers=error.headers)


class Tokens:
    """The token of each host request of epc. With the agents' app: the installation token of the
    request's repo, renewed RENEW seconds before its expiry; the user's token for a request naming no
    repo and for a read of a repo the installation leaves out, a write there refused naming the
    install page. Without it: the user's token, each write refused in an agent session. Each
    refusal and failure raises provider.HostError."""

    def __init__(self, host, cwd=None):
        self.host = host
        # repo, lowered -> (its token, its expiry in epoch seconds), or the NotInstalled refusing it.
        self.held = {}
        # The user's token; (the bot's login, the owner's login) of GET /app.
        self.user, self.names = None, None
        try:
            self.app = find_app(*workspace_agent(cwd or os.getcwd()))
            check_key(self.app)
        except NoApp:
            self.app = None
        except Failure as error:
            raise host_error(error) from None
        if self.app is None:
            self.user_token()

    def user_token(self, repo=None):
        """The user's token, read once; refuses without one, in an agent session naming the app's setup,
        or the install page of repo where the installation leaves it out, ahead of gh's login."""
        if self.user is None:
            self.user = self.host.token()
            if self.user is None:
                held = self.held.get(repo.lower()) if repo else None
                cause = str(held) if isinstance(held, NotInstalled) else NO_APP if self.app is None else None
                raise provider.HostError(f"{cause}, {READS}" if cause and in_session() else self.host.no_token(),
                                         200)
        return self.user

    @staticmethod
    def refused(message):
        """The HostError refusing a host write, recorded in REFUSED."""
        REFUSED.append(message)
        return provider.HostError(message, 403)

    def token(self, repo, write):
        """The token of a request to repo, None for one naming no repo; write: whether it writes."""
        if self.app is None:
            if write and in_session():
                raise self.refused(f"writes nothing to {repo or 'the host'}: {NO_APP}")
            return self.user_token()
        if repo is None:
            return self.user_token()
        held = self.held.get(repo.lower())
        if held is None or not isinstance(held, NotInstalled) and held[1] - time.time() <= RENEW:
            held = self.mint(repo)
        if isinstance(held, NotInstalled):
            if write:
                raise self.refused(str(held))
            return self.user_token(repo)
        return held[0]

    def mint(self, repo, renew=False):
        """repo's entry of held, minted where renew or the cache holds no token for it."""
        try:
            token, expires_at = installation_token(self.app, repo, renew)
            self.held[repo.lower()] = token, expiry(expires_at)
        except NotInstalled as error:
            self.held[repo.lower()] = error
        except Failure as error:
            raise host_error(error) from None
        return self.held[repo.lower()]

    def renew(self, repo):
        """Mints a new token for repo after the host refused its token; whether repo takes the app's
        token."""
        if self.app is None or repo is None or isinstance(self.held.get(repo.lower()), NotInstalled):
            return False
        self.mint(repo, renew=True)
        return True

    def identity(self):
        """(the agents' bot login, the login of the app's owner), read once; None without the app."""
        if self.app is not None and self.names is None:
            try:
                self.names = identity(self.app)
            except Failure as error:
                raise host_error(error) from None
        return self.names

    def bot(self):
        """The agents' bot login."""
        return self.identity()[0]

    def owner(self):
        """The login of the app's owner; None without the app."""
        return self.identity()[1] if self.app is not None else None


def token(repo, cwd):
    """A token for repo good for more than RENEW seconds: the cache's, else a new one. repo: by default
    as default_repo gives it. Raises NoApp where no source names the app."""
    root, data = workspace_config(cwd)
    app = find_app(root, data)
    repo = repo or default_repo(cwd, data)
    if not REPO.fullmatch(repo):
        raise Failure(f"-R takes <owner>/<repo>: {repo!r}")
    check_key(app)
    return installation_token(app, repo)[0]


def main(repo, cwd):
    """epc agent token: prints the token."""
    print(token(repo, cwd))
    return 0


def has_app(cwd):
    """Whether a source names the agents' app for the workspace holding cwd; an app whose config fails
    counts."""
    try:
        find_app(*workspace_agent(cwd))
    except NoApp:
        return False
    except Failure:
        pass
    return True


def app_problem(cwd):
    """The failure of the agents' app of the workspace holding cwd, with its fix: no source names it, its
    config fails or its key does; None where it holds."""
    try:
        check_key(find_app(*workspace_agent(cwd)))
    except Failure as error:
        return str(error)
    return None


def doctor(cwd, repos):
    """(problems, notices) of the agents' app of the workspace holding cwd. Problems: its config, its key,
    the key's mode, the config folder's mode, openssl or the signing failing, the host lacking it. Notices:
    no app; each of repos, each (label, owner/repo on GitHub), its installation leaves out or the host
    leaves unread."""
    try:
        app = find_app(*workspace_agent(cwd))
    except NoApp:
        return [], [NO_APP]
    except Failure as error:
        return [str(error)], []
    problems = list(filter(None, [key_problem(app)]))
    folder = user_config().parent
    with contextlib.suppress(OSError):
        mode = stat.S_IMODE(folder.stat().st_mode)
        if mode & 0o077:
            problems.append(f"the agents' config folder {folder} has mode {mode:o}, wider than 700; run "
                            f"`chmod 700 {shlex.quote(str(folder))}`")
    if shutil.which("openssl") is None:
        problems.append(OPENSSL)
    if problems:
        return problems, []
    try:
        session = provider.Session(provider.PROVIDERS[0], jwt(app))
    except Failure as error:
        return [str(error)], []
    try:
        slug = app_entry(app, session)["slug"]
    except Missing as error:
        return [str(error)], []
    except Failure as error:
        return [], [f"the agents' app's installations are unread: {error}"]
    notices = []
    for label, repo in repos:
        try:
            if not installed(session, repo):
                notices.append(f"{label}: {not_installed(slug, repo)}")
        except provider.HostError as error:
            notices.append(f"{label}: the agents' app's installation on {repo} is unread: {answer(error)}")
    return problems, notices


def installed(session, repo):
    """Whether the installation of the app whose JWT session holds covers repo, owner/repo on GitHub;
    raises provider.HostError where the host leaves it unread."""
    try:
        session.get(f"{session.host.base()}/repos/{repo}/installation")
    except provider.HostError as error:
        if error.status == 404:
            return False
        raise
    return True


def not_installed(slug, repos):
    """The line naming repos, the installation of the app slug leaves out, and the install page."""
    return f"the agents' app {slug} is not installed on {repos}; install the app at {install_page(slug)}"


def uninstalled(cwd, repos):
    """(the slug of the agents' app of the workspace holding cwd, the repos of repos, each owner/repo on
    GitHub, its installation leaves out); raises Failure where the app fails, provider.HostError where the
    host leaves an installation unread."""
    app = find_app(*workspace_agent(cwd))
    session = app_session(app)
    slug = app_entry(app, session)["slug"]
    return slug, [repo for repo in repos if not installed(session, repo)]


def env(cwd):
    """epc agent env: prints the exports of an agent session, PATH led by the gh shim's folder in a
    workspace, then EPICYCLE_MODELS, the session's harness's model table with the workspace's overrides;
    a workspace config breaking its schema leaves the built-in table and a warning on stderr."""
    print("export EPICYCLE_AGENT=1")
    root = layout.find_workspace(Path(cwd))
    if root is not None:
        print(f'export PATH={shlex.quote(str(Path(root) / provider.SHIMS))}:"$PATH"')
    found = harness.session_harness(os.environ)
    data = {}
    if root is not None and found:
        try:
            data = config.read_object(root)
            problems = config.models_problems(data["models"]) if "models" in data else []
            if problems:
                raise ModelsProblem("; ".join(problems))
        except config.ConfigError as error:
            fix = "fix the models field" if isinstance(error, ModelsProblem) else "fix the file"
            print(f"epc agent env: warning: {Path(root) / config.CONFIG}: {error}; {fix}, the built-in model "
                  "table applies", file=sys.stderr)
            data = {}
    table = config.resolved_models(found, data)
    if table:
        print("export EPICYCLE_MODELS=" + shlex.quote(" ".join(f"{size}={model}" for size, model in table.items())))
    return 0


def manifest(login, name, redirect):
    """The manifest of the agents' app of the user login: <login>-epicycle, -<name> appended where
    given; GitHub redirects to redirect with the code."""
    return {"name": f"{login}-epicycle" + (f"-{name}" if name else ""),
            "description": f"Agent workflow on behalf of https://github.com/{login} via {KIT_URL}",
            "url": KIT_URL, "redirect_url": redirect,
            "public": True, "default_events": [], "default_permissions": dict(PERMISSIONS)}


def manifest_page(state, data):
    """The local page posting the manifest data to GitHub's form with state."""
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


def redirect_query(login, name):
    """Serves the manifest page on 127.0.0.1 and opens it; the query of GitHub's redirect, each key's
    values. Refuses a redirect whose state differs from the page's."""
    import http.server
    import secrets
    import webbrowser
    state, found = secrets.token_urlsafe(16), []

    class Page(http.server.BaseHTTPRequestHandler):
        # Seconds an idle connection holds the one-at-a-time server.
        timeout = 10

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path == "/":
                self.reply(200, page, "text/html")
            elif path == CALLBACK:
                found.append(urllib.parse.parse_qs(query))
                matched = found[0].get("state") == [state]
                self.reply(200 if matched else 400, "Return to the terminal." if matched else
                           f"The redirect's state differs from the page's; {again()}.")
            else:
                self.reply(404, "")

        def reply(self, status, text, kind="text/plain"):
            body = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Page) as server:
        local = f"http://127.0.0.1:{server.server_port}"
        page = manifest_page(state, manifest(login, name, local + CALLBACK))
        print(f"Create the app on GitHub through {local}/; waiting for GitHub's redirect.", flush=True)
        webbrowser.open(f"{local}/")
        try:
            while not found:
                server.handle_request()
        except KeyboardInterrupt:
            raise Failure(f"stopped before GitHub's redirect; {AGAIN}") from None
    if found[0].get("state") != [state]:
        raise Failure(f"GitHub's redirect holds a state other than the page's; {again()}")
    return found[0]


def write_private(path, text):
    """Writes text to path, mode 600, replacing it whole."""
    handle, scratch = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
        os.replace(scratch, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(scratch)


def names_key(path, key):
    """Whether the agent config at path names the key file key."""
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        return key_path(entry["key"], path.parent).resolve() == key.resolve()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def setup(name):
    """epc agent setup: creates the agents' app through GitHub's manifest flow, stores its key and,
    where none exists, agent.json, then opens its install page."""
    host = provider.PROVIDERS[0]
    user = host.token()
    if user is None:
        raise Failure(host.no_token())
    session = provider.Session(host, user)
    try:
        login = provider.login(session.get(host.user_url())[0])
    except provider.HostError as error:
        raise Failure(f"the host gave no user for the token: {answer(error)}") from None
    query = redirect_query(login, name)
    code = (query.get("code") or [""])[0]
    if not code:
        raise Failure(f"GitHub's redirect holds no code; {again()}")
    try:
        app = session.get(f"{host.base()}/app-manifests/{urllib.parse.quote(code, safe='')}/conversions",
                          method="POST")[0]
    except provider.HostError as error:
        if error.status:
            raise Failure(f"the host converted no app: {answer(error)}; {again()}") from None
        raise Failure(f"the host's answer to the conversion went unread: {error}; {again(possibly=True)}") from None
    number, slug, pem = (app.get(key) for key in ("id", "slug", "pem")) if isinstance(app, dict) else (None,) * 3
    if not isinstance(number, int) or not isinstance(slug, str) or not SLUG.fullmatch(slug) \
            or not isinstance(pem, str) or not pem:
        named = slug if isinstance(slug, str) and SLUG.fullmatch(slug) else None
        raise Failure(f"the host's answer to the conversion is unreadable; {again(named, created=True)}")
    owner = provider.login(app.get("owner"))
    if owner != login:
        raise Failure(f"the converted app {slug} belongs to {owner}, not to {login}; {again(slug)}")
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
        raise Failure(f"cannot store the app {slug}'s key in {path.parent}: {error.strerror or error}; "
                      f"{again(slug)}") from None
    print(f"Created the app {slug}, ID {number}; its key: {key}.")
    if kept:
        entry = json.dumps({"app": number, "key": str(key)})
        print(f"Your default app stays the one in {path}.")
        print(f"To use this app in a workspace, add \"agent\": {entry} to its epicycle.json.")
        print(f"To use this app in a cloud environment, set the secrets EPICYCLE_APP={number} and EPICYCLE_APP_KEY "
              "to the key's text.")
    else:
        print(f"Set as your default app in {path}.")
    import webbrowser
    print(f"Install the app on the workspace's repos: {install_page(slug)}")
    webbrowser.open(install_page(slug))
    return 0


def command_repo(args):
    """The owner/repo a gh command names: -R or --repo, else the path of gh api's
    repos/<owner>/<repo>/…; None for neither."""
    words = iter(args)
    for word in words:
        if word == "--":
            break
        value = next(words, "") if word in ("-R", "--repo") else \
            word[len("--repo="):] if word.startswith("--repo=") else word[2:] if word.startswith("-R") else None
        if value is not None:
            parts = value.rstrip("/").split("/")
            return "/".join(parts[-2:]) if REPO.fullmatch("/".join(parts[-2:])) and len(parts) <= 3 else None
    if args[:1] != ["api"]:
        return None
    words = iter(args[1:])
    for word in words:
        if word in API_VALUES:
            next(words, None)
        elif not word.startswith("-"):
            found = API_PATH.fullmatch(word)
            return f"{found.group(1)}/{found.group(2)}" if found else None
    return None


def shim_token(args, cwd, root):
    """The token the gh shim gives `gh <args>` run in cwd, the shim in the workspace at root: of the
    repo the command names, else of the checkout's origin, else of the workspace's first repo; for a
    read of a named repo the installation leaves out, of the checkout's origin."""
    root, data = workspace_config(root)
    app = find_app(root, data)
    check_key(app)
    named = command_repo(args)
    repo = named or default_repo(cwd, data)
    try:
        return installation_token(app, repo)[0]
    except NotInstalled:
        fallback = default_repo(cwd, data) if named else repo
        if fallback.lower() == repo.lower() or guard.gh_write(args):
            raise
        return installation_token(app, fallback)[0]


def local(args):
    """Whether `gh <args>` runs locally alone: help, its version, a group of guard.GH_LOCAL or GH_LOCAL;
    an extension's exec runs the extension. A help option, as guard.gh_help names them, right after
    another option is its value."""
    words = guard.read_options(args, guard.GH_OPTIONS, first=True)[1]
    if words[:1] and words[0] in guard.GH_LOCAL and words[1:2] == ["exec"]:
        return False
    helps = guard.gh_help(args)
    head = args[:args.index("--")] if "--" in args else args
    helped = any(word in helps and not (i and head[i - 1].startswith("-")) for i, word in enumerate(head))
    return not words or words[0] in guard.GH_LOCAL | GH_LOCAL or helped


def gh(args, shim):
    """The gh shim at the path shim: runs the next gh on PATH past its folder with GH_TOKEN as
    shim_token gives it, a local command as it is; without the app, a read with the session's own
    login. Where the token fails, or without the app, a write prints the refusal and exits 1, running
    no gh; where the token fails, a read prints it and gives gh NO_TOKEN."""
    folder = Path(shim).resolve().parent
    env = dict(os.environ)
    try:
        if not local(args):
            env["GH_TOKEN"] = shim_token(args, os.getcwd(), folder.parent.parent)
    except (config.ConfigError, layout.LayoutError) as error:
        write = guard.gh_write(args)
        if write or not isinstance(error, NoApp):
            print(f"epc gh shim: {error}", file=sys.stderr)
        if write:
            return 1
        if not isinstance(error, NoApp):
            env["GH_TOKEN"] = NO_TOKEN
    path = [entry for entry in os.environ.get("PATH", "").split(os.pathsep)
            if entry and Path(entry).resolve() != folder]
    found = shutil.which("gh", path=os.pathsep.join(path))
    if found is None:
        print(f"epc gh shim: no gh on PATH past {folder}; install gh", file=sys.stderr)
        return 127
    os.execve(found, ["gh", *args], env)
