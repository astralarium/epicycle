"""The agents' app on GitHub: where it is configured, its installation tokens and their cache.

The app: EPICYCLE_APP and EPICYCLE_APP_KEY, else the workspace's epicycle.json field agent, else
the user's config, agent.json in ${XDG_CONFIG_HOME:-~/.config}/epicycle/. A token is the
installation token of the repo's owner, minted with a JWT that `openssl dgst -sha256 -sign` signs,
and cached in ${XDG_CACHE_HOME:-~/.cache}/epicycle/agent/ until five minutes before its expiry.

Usage: epc agent token [-R <owner>/<repo>]

Environment: EPICYCLE_APP (the app's ID), EPICYCLE_APP_KEY (its private key's text),
XDG_CONFIG_HOME, XDG_CACHE_HOME; those of epicycle.provider.
"""

import base64
import contextlib
import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from epicycle import config, layout, provider

# Seconds the JWT's issue time sits back, for the host's clock running behind.
ISSUED_BACK = 60
# Seconds the JWT lives from its issue time; the host takes at most ten minutes ahead of its clock.
JWT_LIFE = 600
# Seconds before its expiry a cached token is renewed.
RENEW = 300
USER_CONFIG = "agent.json"
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
NO_APP = ("no agents' app; run epc agent setup, or in a cloud environment set the secrets EPICYCLE_APP "
          "and EPICYCLE_APP_KEY")


class Failure(config.ConfigError):
    """A refusal or a host failure; the command exits 1."""


@dataclass(frozen=True)
class App:
    """The agents' app: its ID and its private key, a file or the key's text."""

    id: int
    key_path: Path = None  # the key's file; None where the text comes from the environment
    key_text: str = None  # the key's text from the environment


def user_config():
    """The user's agent config file."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "epicycle" / USER_CONFIG


def cache_folder():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "epicycle" / "agent"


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


def find_app(root, data):
    """The App the environment names, else the workspace at root, its config data, else the user's
    config; refuses where none does."""
    app, text = os.environ.get("EPICYCLE_APP", "").strip(), os.environ.get("EPICYCLE_APP_KEY", "")
    if app or text.strip():
        if not app.isdigit() or not text.strip():
            raise Failure("EPICYCLE_APP takes the app's ID and EPICYCLE_APP_KEY its private key's text; set both")
        return App(int(app), key_text=text)
    entry = data.get("agent")
    if entry is not None:
        return App(entry["app"], key_path(entry["key"], root))
    path = user_config()
    if not path.is_file():
        raise Failure(NO_APP)
    fix = "fix it, or delete it and run epc agent setup"
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise Failure(f"{path} is no valid JSON: {error}; fix its JSON, or delete it and run epc agent setup")
    except OSError as error:
        raise Failure(f"cannot read {path}: {error.strerror}; {fix}")
    problems = config.agent_problems(entry, "")
    if problems:
        raise Failure(f"{path}: {'; '.join(problems)}; {fix}")
    return App(entry["app"], key_path(entry["key"], path.parent))


def default_repo(cwd, data):
    """The owner/repo of the checkout's origin, else of the first repo of the workspace's config
    data."""
    root = layout.checkout_root(Path(cwd))
    url = provider.origin_url(root) if root is not None else ""
    repos = data.get("repos") or {}
    if not url and repos:
        url = config.origin(next(iter(repos.values())))
    if not url:
        raise Failure("names no repo outside a checkout or workspace; pass -R <owner>/<repo>")
    host, repo = provider.provider(url)
    if host is None:
        raise Failure(f"{url} is on a host epc has no provider for; pass -R <owner>/<repo>")
    return repo


def check_key(app):
    """Refuses the app's key file where it is unreadable or readable beyond its owner."""
    if app.key_text is not None:
        return
    path = app.key_path
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o177:
            raise Failure(f"the app's key {path} has mode {mode:o}, wider than 600; run chmod 600 {path}")
        with open(path, "rb"):
            pass
    except OSError as error:
        raise Failure(f"cannot read the app's key {path}: {error.strerror or error}")


def encoded(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(app):
    """The app's JWT, signed RS256 by openssl: issued ISSUED_BACK seconds back, the app's ID its
    issuer. A key file signs in place; the environment's key text, from a file of mode 600 removed
    after signing."""
    check_key(app)
    openssl = shutil.which("openssl")
    if openssl is None:
        raise Failure("signing the app's token needs openssl; install it on PATH")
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
        raise Failure(f"openssl cannot sign with the app's key {source}: {last}")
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
        return Failure(f"the host refused the app's JWT: {answer(error)}; check the app's ID and key")
    return Failure(f"the host gave no {what}: {answer(error)}")


def app_session(app):
    return provider.Session(provider.PROVIDERS[0], jwt(app))


def app_entry(session):
    """The host's answer of GET /app."""
    host = session.host
    try:
        data = session.get(f"{host.base()}/app")[0]
    except provider.HostError as error:
        raise failed(error, "app") from None
    if not isinstance(data, dict) or not data.get("slug") or not isinstance(data.get("owner"), dict):
        raise Failure(f"{host.base()}/app: malformed answer")
    return data


def identity(app):
    """(the agents' bot login, the login of the app's owner)."""
    data = app_entry(app_session(app))
    return f"{data['slug']}[bot]", data["owner"].get("login")


def cache_file(app, repo):
    owner, name = repo.lower().split("/", 1)
    return cache_folder() / f"{app.id}.{owner}.{name}.json"


def cached(app, repo, now):
    """The cached token of repo holding more than RENEW seconds; None for none."""
    try:
        data = json.loads(cache_file(app, repo).read_text(encoding="utf-8"))
        expires = expiry(data["expires_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return data.get("token") if expires - now > RENEW and isinstance(data.get("token"), str) else None


def expiry(text):
    """The epoch seconds of the host's expiry stamp."""
    stamp = datetime.datetime.strptime(text, provider.STAMP).replace(tzinfo=datetime.timezone.utc)
    return stamp.timestamp()


def store(app, repo, token, expires_at):
    """Writes the token to the cache, folder 700 and file 600; a cache it cannot write keeps none."""
    path = cache_file(app, repo)
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        handle, scratch = tempfile.mkstemp(dir=path.parent, prefix=".token.")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                json.dump({"token": token, "expires_at": expires_at}, out)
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
        slug = app_entry(session)["slug"]
        raise Failure(f"the agents' app {slug} is not installed on {repo}; install it at "
                      f"https://github.com/apps/{slug}/installations/new") from None
    try:
        data = session.get(f"{base}/app/installations/{installation['id']}/access_tokens", method="POST")[0]
        minted, expires_at = data["token"], data["expires_at"]
        expiry(expires_at)
    except provider.HostError as error:
        raise Failure(f"the host minted no token for {repo}: {answer(error)}") from None
    except (KeyError, TypeError, ValueError):
        minted = None
    if not isinstance(minted, str) or not minted:
        raise Failure(f"the host minted no token for {repo}: malformed answer")
    return minted, expires_at


def token(repo, cwd):
    """A token for repo good for more than RENEW seconds: the cache's, else a new one."""
    root, data = workspace_config(cwd)
    app = find_app(root, data)
    repo = repo or default_repo(cwd, data)
    if not REPO.fullmatch(repo):
        raise Failure(f"-R takes <owner>/<repo>: {repo!r}")
    check_key(app)
    held = cached(app, repo, time.time())
    if held:
        return held
    minted, expires_at = mint(app, repo)
    store(app, repo, minted, expires_at)
    return minted


def main(repo, cwd):
    """epc agent token: prints the token."""
    print(token(repo, cwd))
    return 0
