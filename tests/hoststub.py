"""A stub of GitHub's REST API on 127.0.0.1 for the tests of the provider seam."""

from __future__ import annotations

import atexit
import base64
import datetime
import email.utils
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Sequence
from functools import partial
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from typing import Any
from typing import Literal

PAGE = 30
GIT = "/git/"
# The tests' global git config, which git http-backend reads.
GITCONFIG = Path(__file__).resolve().parent / "fixtures" / "gitconfig"
# git's options that skip the kit's hooks for one command.
HOOKLESS = ("-c", "hook.epc-pre-commit.enabled=false", "-c", "hook.epc-pre-push.enabled=false")
# A JSON object, of a request or of an answer.
Json = dict[str, Any]
# A write's (status, answer).
Reply = tuple[int, object]


def user(login: str) -> dict[str, str]:
    return {"login": login}


ADMIN_ROLE = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}
APPROVAL = {
    "required_approving_review_count": 1,
    "dismiss_stale_reviews_on_push": True,
    "require_code_owner_review": False,
    "require_last_push_approval": True,
    "required_review_thread_resolution": False,
    "require_extra_approval_for_unattributed_changes": False,
}

# The permissions `epc agent setup` asks for.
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
REPOSITORY_TYPE = "application/vnd.github.v3.repository+json"

# A throwaway RSA key the app_env of every stub shares, made at its first use.
KEY = []
# The workspace ID that orchestrator writes, and the name it gives the agents' bot of app.
ID = "7f3a9c21"
NAME = f"agents[bot]/{ID}"


def app_key() -> str:
    if not KEY:
        folder = Path(tempfile.mkdtemp(prefix="epicycle-key."))
        atexit.register(shutil.rmtree, folder, True)
        subprocess.run(
            ["openssl", "genrsa", "-out", str(folder / "app.pem"), "2048"],
            check=True,
            capture_output=True,
        )
        KEY.append((folder / "app.pem").read_text())
    return KEY[0]


def orchestrator(ws: Path, held: str = ID) -> None:
    """Puts the workspace past its first claim, with the ID held."""
    (ws / ".epicycle").mkdir(exist_ok=True)
    (ws / ".epicycle" / "orchestrator").write_text(f"{held}\n")


METHODS = ("squash", "rebase", "merge")


def land(git: Callable[..., str], clone: Path, head: str, method: str, title: str) -> str:
    """Merges the PR at head into the branch clone has checked out, as the host does by method:
    squash, rebase or merge; push is the user's own push of head.
    Returns the commit the host names as the merge's."""
    if method == "squash":
        git("merge", "-q", "--squash", head, cwd=clone)
        git("commit", "-qm", title, cwd=clone)
    elif method == "merge":
        git("merge", "-q", "--no-ff", "-m", title, head, cwd=clone)
    else:
        branch = git("branch", "--show-current", cwd=clone)
        if method == "rebase":
            # Another committer makes new commits; the variable wins over the environment's.
            alias = "alias.host-rebase=!GIT_COMMITTER_NAME=Host git rebase -q --no-ff"
            git("-c", alias, "host-rebase", branch, head, cwd=clone)
            head = git("rev-parse", "HEAD", cwd=clone)
            git("checkout", "-q", branch, cwd=clone)
        git("merge", "-q", "--ff-only", head, cwd=clone)
    return git("rev-parse", "HEAD", cwd=clone)


def pushed(data: Json) -> str:
    """The role of a write's permission, which names Write push."""
    return "write" if data["permission"] == "push" else data["permission"]


class Handler(BaseHTTPRequestHandler):
    """Serves the stub's tables; a list answer pages by per_page with a Link header.
    server.after[path] runs once, after the next GET of path took its answer.
    server.between[path] runs once before the next PATCH of path.
    server.denied[path] answers each GET past its first ones.
    server.unserved[path] answers its first GETs 404.
    server.refused[path] answers each write its status and headers.
    server.status_refused answers each PATCH of a status 422."""

    server: Server  # ty: ignore[incompatible-mutable-override]

    def date_time_string(self, timestamp: float | None = None) -> str:
        now = self.server.stub.now
        if now is None:
            return super().date_time_string(timestamp)
        return email.utils.format_datetime(
            datetime.datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc
            ),
            usegmt=True,
        )

    def send_header(self, keyword: str, value: str) -> None:
        if keyword != "Date" or not self.server.stub.dateless:
            super().send_header(keyword, value)

    def unavailable(self) -> bool:
        if self.server.down:
            self.send_response(503)
            self.end_headers()
        return self.server.down

    def do_GET(self) -> None:
        if self.path.startswith(GIT):
            self.server.stub.serve_git(self)
            return
        self.server.stub.authorizations.append(
            ("GET", self.path.partition("?")[0], self.headers.get("Authorization"))
        )
        self.path = self.server.stub.by_name(self.path)
        self.server.requests.append(self.path)
        if self.unavailable() or self.unauthorized():
            return
        path, _, query = self.path.partition("?")
        params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}
        if self.server.unserved.get(path):
            self.server.unserved[path] -= 1
            self.answer(404, {"message": "Not Found"})
            return
        denied = self.server.denied.get(self.path) or self.server.denied.get(path)
        if denied and denied[2]:
            denied[2] -= 1
        elif denied:
            self.answer(*denied[:2], headers=denied[3])
            return
        if self.server.media.get(path, "") not in (self.headers.get("Accept") or ""):
            self.send_response(204)
            self.end_headers()
            return
        if path not in self.server.answers:
            self.send_response(404)
            self.end_headers()
            return
        data, link = self.server.answers[path], None
        if callable(data):
            data = data(params)
        if isinstance(data, list):
            size, page = int(params.get("per_page", PAGE)), int(params.get("page", 1))
            if page * size < len(data):
                following = urllib.parse.urlencode(dict(params, page=page + 1))
                link = f'<http://127.0.0.1:{self.server.server_port}{self.server.stub.by_id(path)}?{following}>; rel="next"'
            data = data[(page - 1) * size : page * size]
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if link:
            self.send_header("Link", link)
        # Ahead of the send, so that the answer's reader finds them done.
        for action in () if self.server.cut else self.server.after.pop(path, ()):
            action()
        self.end_headers()
        self.send_body(body)

    def unauthorized(self) -> bool:
        """Returns whether it answered 401 for a revoked token."""
        revoked = (self.headers.get("Authorization") or "").removeprefix(
            "Bearer "
        ) in self.server.stub.revoked
        if revoked:
            self.answer(401, {"message": "Bad credentials"})
        return revoked

    def do_CONNECT(self) -> None:
        self.server.stub.connects.append(self.path)
        self.answer(403, {"message": "no tunnels"})

    def do_PATCH(self) -> None:
        patches = self.handled(self.server.patches)
        self.write(
            lambda path, data: (
                patches(path, data) if path in self.server.patches else self.patched(path, data)
            )
        )

    def do_POST(self) -> None:
        if self.path.startswith(GIT):
            self.server.stub.serve_git(self)
            return
        self.write(self.handled(self.server.posts))

    def do_DELETE(self) -> None:
        self.write(self.handled(self.server.deletes))

    def do_PUT(self) -> None:
        self.write(self.handled(self.server.puts))

    def patched(self, path: str, data: Json) -> Reply | None:
        if path not in self.server.answers:
            return None
        if "status" in data and path in self.server.status_refused:
            return 422, {"message": "Validation Failed"}
        self.server.patch(path, data)
        return 200, self.server.answers[path]

    @staticmethod
    def handled(
        handlers: dict[str, Callable[[Json], Reply]],
    ) -> Callable[[str, Json], Reply | None]:
        return lambda path, data: handlers[path](data) if path in handlers else None

    def write(self, handler: Callable[[str, Json], Reply | None]) -> None:
        """Answers a refused path its server.refused[path] status, else handler(path, data),
        a (status, answer); 404 where handler gives None."""
        path = self.path.partition("?")[0]
        self.server.stub.authorizations.append(
            (self.command, path, self.headers.get("Authorization"))
        )
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.unavailable() or self.unauthorized():
            return
        if not (
            path == "/graphql" and not str(data.get("query", "")).lstrip().startswith("mutation")
        ):
            self.server.writes.append((path, data))
        stub = self.server.stub
        token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        stub.acting = stub.bot if token in stub.minted and stub.bot else None
        try:
            if self.command == "PATCH":
                for action in self.server.between.pop(path, ()):
                    action()
            repo = re.match(r"/repos/([^/]+/[^/]+)", path)
            if len(self.server.writes) == self.server.failing:
                self.server.failing = None
                answered = 500, {"message": "failed"}
            elif repo and not stub.opens(token, repo[1]):
                answered = 403, {"message": "Resource not accessible by integration"}
            elif path in self.server.refused:
                status, stub.reply_headers = self.server.refused[path]
                answered = status, {"message": "refused"}
            else:
                answered = handler(path, data)
        finally:
            stub.acting = None
        if answered is None:
            self.send_response(404)
            self.end_headers()
        else:
            self.answer(*answered, headers=stub.reply_headers)
            stub.reply_headers = {}

    def answer(self, status: int, data: object, headers: dict[str, str] | None = None) -> None:
        """Answers status and data as JSON, with headers.
        204 has an empty body, as on GitHub."""
        body = b"" if status == 204 else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for keyword, value in (headers or {}).items():
            self.send_header(keyword, value)
        self.end_headers()
        self.send_body(body)

    def send_body(self, body: bytes) -> None:
        """Closes the connection halfway where server.cut says so."""
        cut = self.server.cut and self.command == "GET"
        self.wfile.write(body[: len(body) // 2] if cut else body)
        if cut:
            self.close_connection = True

    def log_message(self, format: str, *args: object) -> None:
        pass


class Server(HTTPServer):
    # A backlog for every concurrent request of epc's lookup threads; the default 5 resets the rest.
    request_queue_size = 64
    stub: HostStub
    answers: dict[str, Any]
    requests: list[str]
    writes: list[tuple[str, Json]]
    after: dict[str, list[Callable[[], object]]]
    between: dict[str, list[Callable[[], object]]]
    down: bool
    cut: bool
    posts: dict[str, Callable[[Json], Reply]]
    patches: dict[str, Callable[[Json], Reply]]
    puts: dict[str, Callable[[Json], Reply]]
    deletes: dict[str, Callable[[Json], Reply]]
    patch: Callable[[str, Json], None]
    refused: dict[str, tuple[int, dict[str, str]]]
    status_refused: set[str]
    failing: int | None
    # path -> [status, answer, GETs still served, headers]
    denied: dict[str, list[Any]]
    unserved: dict[str, int]
    # path -> the media type a GET needs for an answer with a body.
    media: dict[str, str]


class HostStub:
    def __init__(self) -> None:
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.answers, self.server.requests, self.server.writes, self.server.after = (
            {},
            [],
            [],
            {},
        )
        self.server.down, self.server.posts, self.server.refused, self.server.deletes = (
            False,
            {},
            {},
            {},
        )
        self.server.cut = False
        self.server.denied, self.server.puts, self.server.patches = {}, {}, {}
        self.server.status_refused, self.server.between = set(), {}
        self.server.failing = None
        self.server.unserved, self.server.media = {}, {}
        self.server.patch, self.server.stub = self.patch, self
        # writes: each PATCH's, POST's, PUT's and DELETE's (path, data); GraphQL queries stay out.
        self.answers, self.requests, self.writes = (
            self.server.answers,
            self.server.requests,
            self.server.writes,
        )
        self.milestones, self.issues, self.pulls = {}, {}, {}
        # (repo, number) -> its id on the host; (repo, number) -> its sub-issues,
        # each (repo, number).
        self.ids, self.subs = {}, {}
        # repo -> the enabled issue types it offers; a repo absent offers none.
        self.types = {}
        # (repo, number) -> the body edits, newest first, as GitHub's GraphQL userContentEdits,
        # edits_page to a page; rate_limited answers the next GraphQL queries RATE_LIMITED.
        self.edits, self.edits_page, self.rate_limited, self.graphql_queries = {}, 100, 0, 0
        # The id of the last comment made;
        # (repo, login) -> the author_association of login's text in repo.
        self.comment_ids, self.associations = 0, {}
        self.reply_headers: dict[str, str] = {}
        self.server.posts["/graphql"] = self.graphql
        self.server.posts["/stub/gh"] = lambda data: (200, self.gh(data))
        # Repos refusing a draft PR, as GitHub does a private repo on a free plan.
        self.no_drafts = set()
        # Logins no issue can be assigned to.
        self.no_access = set()
        # The login of the token, author of each PR the API makes;
        # a login ending in [bot] belongs to a bot.
        self.login = "alice"
        # The agents' bot, author of each write a minted token makes; the login a write acts as.
        self.bot, self.acting = None, None
        # The app's installations by account; whether the app is installed on each repo added.
        self.installations, self.everywhere = {}, False
        # The token of gh's stored login, None for none, and its host; tokens answered 401.
        self.stored, self.stored_host, self.revoked = None, "github.com", set()
        # A PR's node id -> (repo, number); owner/repo -> its id, which its next pages name.
        self.nodes, self.repo_ids = {}, {}
        # now: an ISO 8601 UTC time, None the real clock; dateless drops each Date header.
        self.now, self.dateless = None, False
        self.answers["/user"] = lambda params: {
            "login": self.login,
            "type": "Bot" if self.login.endswith("[bot]") else "User",
        }
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        # authorizations: each request's (method, path as sent, Authorization header);
        # minted_for: minted token -> the owner of its installation.
        # minted_repos: minted token -> the lowercased repos it opens; the stub refuses its writes
        # and pushes to any other.
        self.authorizations, self.minted, self.minted_for = [], [], {}
        self.minted_repos: dict[str, set[str]] = {}
        # The folders of XDG_CONFIG_HOME and XDG_CACHE_HOME env() names, empty at first.
        self.xdg = Path(tempfile.mkdtemp(prefix="epicycle-xdg."))
        # owner/repo -> the bare repo git_remote serves;
        # each git request's (method, path with query,
        # Authorization); the target of each CONNECT, which the proxy answers 403.
        self.remotes, self.git_requests, self.connects = {}, [], []
        # owner/repo of a fork -> (its bare repo, its upstream's),
        # which merge-upstream fast-forwards.
        self.forks = {}
        self.git_url = self.url + GIT.rstrip("/")
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)

    def __enter__(self) -> HostStub:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        shutil.rmtree(self.xdg, ignore_errors=True)

    def down(self, down: bool = True) -> None:
        self.server.down = down

    def cut(self, cut: bool = True) -> None:
        self.server.cut = cut

    def refuse(
        self, path: str, status: int | None = 500, headers: dict[str, str] | None = None
    ) -> None:
        """Answers each PATCH, POST, PUT and DELETE of path with status and headers.
        None restores normal answers."""
        if status is None:
            self.server.refused.pop(path, None)
        else:
            self.server.refused[path] = status, headers or {}

    def fail_write(self, number: int) -> None:
        """Answers the number-th write from now 500; each other write passes."""
        self.server.failing = len(self.server.writes) + number

    def deny(
        self,
        path: str,
        status: int | None = 403,
        message: str = "denied",
        after: int = 0,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Answers each GET of path past the first after with status, message and headers;
        None restores normal answers. A path with a query denies that query alone."""
        if status is None:
            self.server.denied.pop(path, None)
        else:
            self.server.denied[path] = [status, {"message": message}, after, headers or {}]

    def patch(self, path: str, data: Json) -> None:
        """Updates the entry at path with data and stamps it at now; a new title adds its event.
        A milestone number takes that milestone; a PR's base branch its base.
        An issues entry of a PR updates its pulls entry too.
        A pulls entry updates the state of its issues entry."""
        if "/pulls/" in path and "base" in data:
            head = self.base_head(path.removeprefix("/repos/").split("/pulls/")[0], data["base"])
            data = dict(data, base=dict(self.answers[path]["base"], ref=data["base"], sha=head))
        repo, _, rest = path.removeprefix("/repos/").rpartition("/issues/")
        if "milestone" in data and rest.isdigit():
            found = next(
                (m for m in self.milestones.get(repo, ()) if m["number"] == data["milestone"]), None
            )
            data = dict(
                data,
                milestone={"title": found["title"], "number": found["number"]} if found else None,
            )
        if "status" in data and rest.isdigit():
            ended = {"Done": "completed", "Not planned": "not_planned"}
            data = dict(
                data,
                status={"name": data["status"]},
                state="closed" if data["status"] in ended else "open",
                state_reason=ended.get(data["status"]),
            )
        elif data.get("state") == "closed" and "status" in self.answers[path] and rest.isdigit():
            data = dict(
                data,
                status={
                    "name": "Not planned" if data.get("state_reason") == "not_planned" else "Done"
                },
            )
        if self.now is not None and rest.isdigit():
            data = dict(data, updated_at=self.now)
        if "title" in data and rest.isdigit() and data["title"] != self.answers[path]["title"]:
            rename = {"from": self.answers[path]["title"], "to": data["title"]}
            time = self.now or "2026-01-01T00:00:00Z"
            self.event(repo, int(rest), "renamed", time, self.actor(), rename=rename)
        if "body" in data and rest.isdigit():
            self.record(
                repo, int(rest), data["body"], self.now or "2026-01-01T00:00:00Z", self.actor()
            )
        self.answers[path].update(data)
        pull = self.pulls.get(repo, {}).get(int(rest)) if rest.isdigit() else None
        if pull is not None:
            pull.update({name: value for name, value in data.items() if name in pull})
        repo, _, rest = path.removeprefix("/repos/").rpartition("/pulls/")
        if "state" in data and rest.isdigit() and int(rest) in self.issues.get(repo, {}):
            self.issues[repo][int(rest)]["state"] = data["state"]

    def create_pull(self, repo: str, data: Json) -> Reply:
        """POST /repos/<repo>/pulls: a new PR of the token's login, numbered after the repo's items.
        422 for a draft where the repo refuses one, and for a head and base an open PR holds."""
        if data.get("draft") and repo in self.no_drafts:
            return 422, {
                "message": "Validation Failed",
                "errors": [
                    {"message": "Draft pull requests are not supported in this repository."}
                ],
            }
        if any(
            entry["state"] == "open"
            and entry["head"] == {"ref": data["head"], "repo": {"full_name": repo}}
            and entry["base"]["ref"] == data["base"]
            for entry in self.pulls.get(repo, {}).values()
        ):
            return 422, {
                "message": "Validation Failed",
                "errors": [{"message": "A pull request already exists"}],
            }
        number = max(self.issues.get(repo) or {0: None}) + 1
        self.pull(
            repo,
            number,
            self.actor(),
            base=data["base"],
            head=data["head"],
            draft=bool(data.get("draft")),
            title=data.get("title", ""),
            body=data.get("body", ""),
        )
        return 201, self.pulls[repo][number]

    def create_issue(self, repo: str, data: Json) -> Reply:
        """POST /repos/<repo>/issues: a new issue of the token's login,
        numbered after the repo's items, of the type data names.
        422 for a type the repo's enabled issue types lack."""
        kind = data.get("type")
        if kind is not None and kind not in self.types.get(repo, ()):
            return 422, {
                "message": "Validation Failed",
                "errors": [{"message": f"type {kind} is not offered"}],
            }
        number = max(self.issues.get(repo) or {0: None}) + 1
        milestone = next(
            (
                m["title"]
                for m in self.milestones.get(repo, ())
                if m["number"] == data.get("milestone")
            ),
            None,
        )
        self.issue(
            repo,
            number,
            self.actor(),
            title=data.get("title", ""),
            body=data.get("body", ""),
            milestone=milestone,
        )
        self.issues[repo][number]["type"] = {"name": kind} if kind else None
        return 201, self.issues[repo][number]

    def issue_types(self, repo: str, *names: str, enabled: bool = True) -> None:
        self.types[repo] = names if enabled else ()
        self.answers[f"/repos/{repo}/issue-types"] = [
            {"id": index, "name": name, "is_enabled": enabled}
            for index, name in enumerate(names, 1)
        ]

    def by_id(self, path: str) -> str:
        match = re.match(r"/repos/([^/]+/[^/]+)(.*)", path)
        if match is None:
            return path
        number = self.repo_ids.setdefault(match.group(1), 500 + len(self.repo_ids))
        return f"/repositories/{number}{match.group(2)}"

    def by_name(self, path: str) -> str:
        match = re.match(r"/repositories/([0-9]+)(.*)", path)
        names = {number: repo for repo, number in self.repo_ids.items()}
        return (
            f"/repos/{names[int(match.group(1))]}{match.group(2)}"
            if match and int(match.group(1)) in names
            else path
        )

    def actor(self) -> str:
        return self.acting or self.login

    def cli(self, folder: Path) -> str:
        """Returns the PATH holding folder/gh."""
        gh = folder / "gh"
        gh.write_text(f"""#!{sys.executable}
import json, os, sys, urllib.request
held = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
request = urllib.request.Request(os.environ["EPICYCLE_GITHUB_API"] + "/stub/gh", method="POST",
                                 data=json.dumps({{"args": sys.argv[1:], "token": held}}).encode())
with urllib.request.urlopen(request) as response:
    answer = json.load(response)
sys.stdout.write(answer["stdout"])
sys.stderr.write(answer["stderr"])
sys.exit(answer["status"])
""")
        gh.chmod(0o755)
        return f"{folder}:{os.environ.get('PATH', '')}"

    def gh(self, data: Json) -> Json:
        args = data["args"]
        if args[:3] == ["auth", "token", "--hostname"]:
            token = data["token"] or (self.stored if args[3] == self.stored_host else None)
            if token:
                return {"status": 0, "stdout": f"{token}\n", "stderr": ""}
            return {"status": 1, "stdout": "", "stderr": "no oauth token found for github.com\n"}
        return {
            "status": 1,
            "stdout": "",
            "stderr": f"stub gh: unknown command: {' '.join(args)}\n",
        }

    def assignees(self, repo: str, number: int, data: Json, add: bool) -> Reply:
        """Leaves out a login of no_access, with no error, as GitHub does."""
        entry = self.issues[repo][number]
        held = [held["login"] for held in entry["assignees"]]
        logins = (
            held + [login for login in data["assignees"] if login not in {*held, *self.no_access}]
            if add
            else [login for login in held if login not in data["assignees"]]
        )
        entry["assignees"] = [user(login) for login in logins]
        if number in self.pulls.get(repo, {}):
            self.pulls[repo][number]["assignees"] = entry["assignees"]
        return (201 if add else 200), entry

    def env(self, token: str = "token") -> dict[str, str]:
        config, cache, gh = self.xdg / "config", self.xdg / "cache", self.xdg / "gh"
        for folder in (config, cache, gh):
            folder.mkdir(exist_ok=True)
        return {
            "EPICYCLE_GITHUB_API": self.url,
            "GH_TOKEN": token,
            "XDG_CONFIG_HOME": str(config),
            "XDG_CACHE_HOME": str(cache),
            "GH_CONFIG_DIR": str(gh),
        }

    def app_env(self, number: int = 1) -> dict[str, str]:
        """XDG_CONFIG_HOME of a folder whose agent.json names the app; it goes after env()'s."""
        base = self.xdg / f"app{number}"
        folder = base / "epicycle"
        if not folder.exists():
            folder.mkdir(parents=True, mode=0o700)
            key = folder / "app.pem"
            key.touch(mode=0o600)
            key.write_text(app_key())
            (folder / "agent.json").write_text(json.dumps({"app": number, "key": str(key)}))
        return {"XDG_CONFIG_HOME": str(base)}

    def app(
        self,
        number: int = 1,
        slug: str = "agents",
        owner: str = "alice",
        installed: Literal[True] | Sequence[str] = (),
        expires: int = 3600,
        bot: int = 4100,
    ) -> None:
        """The agents' app numbered number.
        GET /app answers its slug and owner; GET /users/<slug>[bot] its bot, numbered bot.
        Each repo of installed answers its installation, one per owner.
        Its POST of access_tokens mints a token of the repos it names,
        expiring expires seconds after now, and answers 422 where the app is left out of one.
        installed=True installs the app on each repo the stub serves and each added later."""
        self.answers["/app"] = {
            "id": number,
            "slug": slug,
            "owner": {**user(owner), "type": "User"},
            "permissions": dict(PERMISSIONS),
        }
        self.bot_app(slug, owner, number)
        self.answers[f"/users/{slug}%5Bbot%5D"] = {
            "login": f"{slug}[bot]",
            "id": bot,
            "type": "Bot",
        }
        self.bot = f"{slug}[bot]"
        for path in [
            path for path in self.answers if re.fullmatch(r"/repos/[^/]+/[^/]+/installation", path)
        ]:
            del self.answers[path]
        self.everywhere = installed is True
        if installed is True:
            installed = [
                path[len("/repos/") :]
                for path in self.answers
                if re.fullmatch(r"/repos/[^/]+/[^/]+", path)
            ]
        self.installations, self.expires = {}, expires
        for account in sorted({repo.split("/")[0] for repo in installed}):
            self.installation(account)
        for repo in installed:
            self.install(repo)

    def installation(self, account: str) -> None:
        number = 100 + len(self.installations)
        self.installations[account] = {
            "id": number,
            "account": {**user(account), "type": "User"},
            "app_slug": self.answers["/app"]["slug"],
            "permissions": dict(PERMISSIONS),
            "html_url": f"https://github.com/settings/installations/{number}",
        }
        self.server.posts[f"/app/installations/{number}/access_tokens"] = lambda data: self.mint(
            self.expires, account, data["repositories"]
        )

    def install(self, repo: str) -> None:
        account = repo.split("/")[0]
        if account not in self.installations:
            self.installation(account)
        self.answers[f"/repos/{repo}/installation"] = self.installations[account]

    def conversion(
        self, code: str, number: int, slug: str, pem: str, owner: str | None = None
    ) -> None:
        self.server.posts[f"/app-manifests/{code}/conversions"] = lambda data: (
            201,
            {
                "id": number,
                "slug": slug,
                "name": slug,
                "pem": pem,
                "owner": user(owner or self.login),
                "html_url": f"https://github.com/apps/{slug}",
            },
        )

    def bot_app(self, slug: str, owner: str, number: int = 2) -> None:
        self.answers[f"/apps/{slug}"] = {"id": number, "slug": slug, "owner": user(owner)}

    def git_remote(self, repo: str, path: str | Path) -> None:
        self.remotes[repo] = Path(path)

    def serve_git(self, handler: Handler) -> None:
        """Answers a git smart HTTP request through git http-backend.
        A push's requests take a Basic password among self.minted that opens the repo, else 401."""
        path, _, query = handler.path.partition("?")
        auth = handler.headers.get("Authorization")
        self.git_requests.append((handler.command, handler.path, auth))
        match = re.fullmatch(r"([^/]+/[^/]+)\.git(/.*)", path[len(GIT) :])
        remote = self.remotes.get(match.group(1)) if match else None
        body = handler.rfile.read(int(handler.headers.get("Content-Length", 0)))
        if match is None or remote is None:
            handler.answer(404, {"message": "Not Found"})
            return
        password = ""
        if auth and auth.startswith("Basic "):
            password = base64.b64decode(auth[len("Basic ") :]).decode().partition(":")[2]
        if "git-receive-pack" in handler.path and (
            password not in self.minted or not self.opens(password, match[1])
        ):
            handler.send_response(401)
            handler.send_header("WWW-Authenticate", 'Basic realm="stub"')
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(
            GIT_PROJECT_ROOT=str(remote.parent),
            GIT_HTTP_EXPORT_ALL="1",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=str(GITCONFIG),
            PATH_INFO="/" + remote.name + match.group(2),
            QUERY_STRING=query,
            REQUEST_METHOD=handler.command,
            REMOTE_USER="stub",
            REMOTE_ADDR="127.0.0.1",
            CONTENT_TYPE=handler.headers.get("Content-Type", ""),
            CONTENT_LENGTH=str(len(body)),
            HTTP_CONTENT_ENCODING=handler.headers.get("Content-Encoding", ""),
        )
        run = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True)
        head, _, answer = run.stdout.partition(b"\r\n\r\n")
        headers = [line.partition(":") for line in head.decode().split("\r\n") if line]
        status = next(
            (int(value.split()[0]) for key, _, value in headers if key.lower() == "status"), 200
        )
        handler.send_response(status)
        for key, _, value in headers:
            if key.lower() != "status":
                handler.send_header(key, value.strip())
        handler.send_header("Content-Length", str(len(answer)))
        handler.end_headers()
        handler.wfile.write(answer)

    def opens(self, token: str, repo: str) -> bool:
        """Whether a write to repo may carry token; any but a minted one may."""
        opened = self.minted_repos.get(token)
        return opened is None or repo.lower() in opened

    def mint(self, expires: int, account: str, names: Sequence[str]) -> Reply:
        repos = {f"{account}/{name}".lower() for name in names}
        paths = {path.lower() for path in self.answers}
        if not repos or any(f"/repos/{repo}/installation" not in paths for repo in repos):
            return 422, {"message": "a repository is not accessible to the installation"}
        now = (
            datetime.datetime.strptime(self.now, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc
            )
            if self.now
            else datetime.datetime.now(datetime.timezone.utc)
        )
        self.minted.append(f"ghs_minted{len(self.minted) + 1}")
        self.minted_for[self.minted[-1]] = account
        self.minted_repos[self.minted[-1]] = repos
        stamp = (now + datetime.timedelta(seconds=expires)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return 201, {"token": self.minted[-1], "expires_at": stamp}

    def issue(
        self,
        repo: str,
        number: int,
        author: str,
        title: str = "",
        body: str = "",
        assignees: Iterable[str] = (),
        milestone: str | None = None,
        state: str = "open",
        created: str | None = None,
    ) -> None:
        """An issue stamped at created (default: now, else 2026-01-01), its body unedited.
        milestone names the title of one of repo's milestones, or any title."""
        self.edits.pop((repo, number), None)
        number_of = next(
            (m["number"] for m in self.milestones.get(repo, ()) if m["title"] == milestone), 0
        )
        created = created or self.now or "2026-01-01T00:00:00Z"
        entry = self.answers[f"/repos/{repo}/issues/{number}"] = {
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "user": user(author),
            "assignees": [user(login) for login in assignees],
            "labels": [],
            "comments": 0,
            "milestone": {"title": milestone, "number": number_of} if milestone else None,
            "created_at": created,
            "updated_at": created,
            "repository_url": f"{self.url}/repos/{repo}",
            "id": self.ids.setdefault((repo, number), 1000 + len(self.ids)),
            "author_association": self.associated(repo, author),
        }
        self.issues.setdefault(repo, {})[number] = entry
        self.link_parent((repo, number))
        comments = f"/repos/{repo}/issues/{number}/comments"
        self.answers.setdefault(comments, [])
        self.server.posts[comments] = lambda data: self.post_comment(repo, number, data)
        self.server.posts[f"/repos/{repo}/issues/{number}/sub_issues"] = lambda data: self.add_sub(
            repo, number, data
        )
        self.server.patches[f"/repos/{repo}/issues/{number}/sub_issues/priority"] = lambda data: (
            self.move_sub(repo, number, data)
        )
        self.server.deletes[f"/repos/{repo}/issues/{number}/sub_issue"] = lambda data: (
            self.remove_sub(repo, number, data)
        )
        self.answers.setdefault(f"/repos/{repo}/issues/{number}/events", [])
        assignees = f"/repos/{repo}/issues/{number}/assignees"
        self.server.posts[assignees] = lambda data: self.assignees(repo, number, data, True)
        self.server.deletes[assignees] = lambda data: self.assignees(repo, number, data, False)

    def set_status(
        self, repo: str, number: int, name: str = "Backlog", refused: bool = False
    ) -> None:
        """refused=True answers each write of the issue's status 422."""
        self.edit(repo, number, status={"name": name})
        path = f"/repos/{repo}/issues/{number}"
        (self.server.status_refused.add if refused else self.server.status_refused.discard)(path)

    def status_name(self, repo: str, number: int) -> str:
        return self.answers[f"/repos/{repo}/issues/{number}"]["status"]["name"]

    def listed_issues(self, repo: str, params: dict[str, str]) -> list[Json]:
        state = params.get("state", "open")
        found = [
            entry
            for _, entry in sorted(self.issues.get(repo, {}).items(), reverse=True)
            if state in ("all", entry["state"])
            and entry["updated_at"] >= params.get("since", "")
            and (
                "milestone" not in params
                or str((entry["milestone"] or {}).get("number")) == params["milestone"]
            )
        ]
        if params.get("sort") == "updated":
            found.sort(
                key=lambda entry: entry["updated_at"], reverse=params.get("direction") != "asc"
            )
        return found

    def edit(
        self,
        repo: str,
        number: int,
        time: str | None = None,
        editor: str | None = None,
        **fields: Any,
    ) -> None:
        """Sets fields of the PR or issue, and of its pulls entry.
        Stamps it at time (default: now, else 2026-01-01); merged=True merges a PR.
        editor (default: the token's login) makes a body edit."""
        time = time or self.now or "2026-01-01T00:00:00Z"
        entry = self.issues[repo][number]
        pull = self.pulls.get(repo, {}).get(number)
        if fields.pop("merged", False):
            fields["state"] = "closed"
            entry["pull_request"]["merged_at"] = pull["merged_at"] = time
        if "assignees" in fields:
            fields["assignees"] = [user(login) for login in fields["assignees"]]
        if "body" in fields:
            self.record(repo, number, fields["body"], time, editor or self.login)
        entry.update(fields, updated_at=time)
        if pull is not None:
            pull.update(
                {name: value for name, value in fields.items() if name in pull}, updated_at=time
            )

    def judge(self, repo: str, number: int, mergeable: bool | None) -> None:
        """Sets the PR's mergeable, which only its own read shows, as on the host:
        no list entry holds it and updated_at stays."""
        self.pulls[repo][number]["mergeable"] = mergeable

    def record(self, repo: str, number: int, body: str, time: str, editor: str) -> None:
        """Records editor's body edit at time.
        The first also records the original body, by its author, as GitHub does.
        GraphQL names a bot editor without [bot]."""
        entry = self.issues[repo][number]
        edits = self.edits.setdefault((repo, number), [])

        def actor(login: str) -> dict[str, str]:
            bot = login.endswith("[bot]")
            return {"login": login.removesuffix("[bot]"), "__typename": "Bot" if bot else "User"}

        if not edits:
            edits.append(
                {
                    "editedAt": entry["created_at"],
                    "diff": entry["body"],
                    "editor": actor(entry["user"]["login"]),
                }
            )
        edits.insert(0, {"editedAt": time, "diff": body, "editor": actor(editor)})

    def graphql(self, data: Json) -> Reply:
        """POST /graphql: a mutation marking a PR ready or returning it to draft, by its node id,
        refused where the repo refuses drafts.
        Else the body and a page of body edits of the item the variables name,
        after the cursor after."""
        if self.rate_limited:
            self.rate_limited -= 1
            assert self.now is not None
            now = datetime.datetime.strptime(self.now, "%Y-%m-%dT%H:%M:%SZ")
            reset = int(now.replace(tzinfo=datetime.timezone.utc).timestamp()) + 600
            self.reply_headers = {
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset),
            }
            return 200, {
                "data": None,
                "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}],
            }
        if data["query"].lstrip().startswith("mutation"):
            return self.mutation(data)
        self.graphql_queries += 1
        variables = data["variables"]
        repo = f"{variables['owner']}/{variables['name']}"
        entry = self.issues.get(repo, {}).get(variables["number"])
        if entry is None:
            return 200, {"data": {"repository": None}, "errors": [{"message": "Could not resolve"}]}
        edits = self.edits.get((repo, variables["number"]), [])
        start = int(variables.get("after") or 0)
        end = start + self.edits_page
        return 200, {
            "data": {
                "repository": {
                    "issueOrPullRequest": {
                        "body": entry["body"],
                        "userContentEdits": {
                            "nodes": edits[start:end],
                            "pageInfo": {"hasNextPage": end < len(edits), "endCursor": str(end)},
                        },
                    }
                }
            }
        }

    def mutation(self, data: Json) -> Reply:
        draft = "convertPullRequestToDraft" in data["query"]
        found = self.nodes.get(data["variables"].get("id"))
        if found is None:
            return 200, {
                "data": None,
                "errors": [{"type": "NOT_FOUND", "message": "Could not resolve to a node"}],
            }
        repo, number = found
        if draft and repo in self.no_drafts:
            return 200, {
                "data": None,
                "errors": [
                    {"message": "Draft pull requests are not supported in this repository."}
                ],
            }
        self.pulls[repo][number]["draft"] = self.issues[repo][number]["draft"] = draft
        name = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
        return 200, {"data": {name: {"pullRequest": {"isDraft": draft}}}}

    def stamp(self, repo: str, number: int, time: str | None) -> None:
        for entry in (self.issues[repo][number], self.pulls.get(repo, {}).get(number)):
            if entry is not None and entry.get("updated_at", "") < time:
                entry["updated_at"] = time

    def event(
        self,
        repo: str,
        number: int,
        kind: str,
        time: str | None = None,
        actor: str | None = None,
        assigner: str | None = None,
        assignee: str | None = None,
        **fields: object,
    ) -> None:
        """An event of the item by actor (default: the login the current write acts as), stamped:
        closed, reopened, merged, assigned, renamed, ….
        An assignment by assigner (default: actor) of the login assignee (default: the assigner)
        answers as GitHub does, with the assignee as actor."""
        time = time or self.now
        doer = user(assigner or actor or self.actor())
        if kind in ("assigned", "unassigned"):
            held = user(assignee) if assignee else doer
            fields.update(assigner=doer, assignee=held)
            doer = held
        self.answers[f"/repos/{repo}/issues/{number}/events"].append(
            {"event": kind, "created_at": time, "actor": doer, **fields}
        )
        self.stamp(repo, number, time)

    def pull(
        self,
        repo: str,
        number: int,
        author: str,
        base: str = "main",
        head: str = "feature",
        head_repo: str | None = None,
        draft: bool = False,
        merged: bool = False,
        sha: str | None = None,
        merge_commit: str | None = None,
        mergeable: bool | None = True,
        **fields: Any,
    ) -> None:
        """A PR; its author as a reviewer is refused.
        head_repo names the repo of a fork's head (default: repo).
        A merged PR is closed; merge_commit is its merge_commit_sha.
        mergeable is the host's answer on the PR's own read: False conflicts,
        None is not yet judged.
        Its head commit sha (default: one of the PR's own) is committed at creation,
        with no checks and no workflow file."""
        if merged:
            fields["state"] = "closed"
        self.issue(repo, number, author, **fields)
        entry = self.answers[f"/repos/{repo}/issues/{number}"]
        merged_at = "2026-01-02T00:00:00Z" if merged else None
        entry.update(pull_request={"merged_at": merged_at}, draft=draft)
        sha = sha or f"{number:040x}"
        node = f"PR_{len(self.nodes) + 1}"
        self.nodes[node] = (repo, number)
        self.answers[f"/repos/{repo}/pulls/{number}"] = self.pulls.setdefault(repo, {})[number] = {
            "number": number,
            "node_id": node,
            "draft": draft,
            "base": {"ref": base, "sha": self.base_head(repo, base), "repo": {"full_name": repo}},
            "head": {"ref": head, "sha": sha, "repo": {"full_name": head_repo or repo}},
            "merged_at": merged_at,
            "merge_commit_sha": merge_commit,
            "mergeable": mergeable,
            **{
                name: entry[name]
                for name in (
                    "state",
                    "title",
                    "body",
                    "user",
                    "assignees",
                    "milestone",
                    "created_at",
                    "updated_at",
                    "author_association",
                )
            },
        }
        self.answers.setdefault(f"/repos/{repo}/pulls/{number}/reviews", [])
        self.answers.setdefault(f"/repos/{repo}/pulls/{number}/comments", [])
        requested = f"/repos/{repo}/pulls/{number}/requested_reviewers"
        self.answers[requested] = {"users": [], "teams": []}
        self.server.posts[requested] = lambda data: self.request_review(repo, number, data)
        self.server.deletes[requested] = lambda data: self.unrequest_review(repo, number, data)
        self.commit(repo, sha, entry["created_at"])

    def base_head(self, repo: str, branch: str) -> str:
        """branch's head in the bare repo git_remote names for repo,
        else a commit no checkout holds."""
        if repo not in self.remotes:
            return "b" * 40
        run = subprocess.run(
            ["git", "--git-dir", str(self.remotes[repo]), "rev-parse", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
        )
        return run.stdout.strip() if run.returncode == 0 else "b" * 40

    def request_review(self, repo: str, number: int, data: Json) -> Reply:
        """POST /repos/<repo>/pulls/<n>/requested_reviewers: adds data's logins;
        422 for the PR's author, as GitHub does."""
        pull = self.pulls[repo][number]
        if pull["user"]["login"] in data.get("reviewers", ()):
            return 422, {"message": "Review cannot be requested from pull request author."}
        held = self.answers[f"/repos/{repo}/pulls/{number}/requested_reviewers"]["users"]
        held += [user(login) for login in data.get("reviewers", ()) if user(login) not in held]
        pull["requested_reviewers"] = held
        return 201, pull

    def unrequest_review(self, repo: str, number: int, data: Json) -> Reply:
        """DELETE /repos/<repo>/pulls/<n>/requested_reviewers: drops data's logins."""
        pull = self.pulls[repo][number]
        key = f"/repos/{repo}/pulls/{number}/requested_reviewers"
        self.answers[key]["users"] = pull["requested_reviewers"] = [
            held
            for held in self.answers[key]["users"]
            if held["login"] not in data.get("reviewers", ())
        ]
        return 200, pull

    def reviewers(self, repo: str, number: int) -> list[str]:
        return [
            held["login"]
            for held in self.answers[f"/repos/{repo}/pulls/{number}/requested_reviewers"]["users"]
        ]

    def commit(
        self,
        repo: str,
        sha: str,
        time: str | None,
        workflows: Sequence[str] | dict[str, str] | None = None,
    ) -> None:
        """A commit at time with no checks.
        workflows, where given, are the files of .github/workflows at every head of repo:
        names, or a dict of name -> text for each file's contents."""
        self.answers[f"/repos/{repo}/commits/{sha}"] = {
            "sha": sha,
            "commit": {"committer": {"date": time}},
        }
        self.answers.setdefault(
            f"/repos/{repo}/commits/{sha}/check-runs", {"total_count": 0, "check_runs": []}
        )
        self.answers.setdefault(
            f"/repos/{repo}/commits/{sha}/status",
            {"sha": sha, "state": "pending", "statuses": []},
        )
        if workflows is not None:
            self.answers[f"/repos/{repo}/contents/.github/workflows"] = [
                {"name": name, "path": f".github/workflows/{name}", "type": "file"}
                for name in workflows
            ]
            for name, text in workflows.items() if isinstance(workflows, dict) else ():
                self.answers[f"/repos/{repo}/contents/.github/workflows/{name}"] = {
                    "name": name,
                    "path": f".github/workflows/{name}",
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(text.encode()).decode(),
                }

    def commit_pulls(self, repo: str, sha: str) -> None:
        """Answers with each PR, of any repo, whose head or merge commit is sha."""
        self.answers[f"/repos/{repo}/commits/{sha}/pulls"] = lambda params: [
            entry
            for pulls in self.pulls.values()
            for entry in pulls.values()
            if sha in (entry["head"]["sha"], entry["merge_commit_sha"])
        ]

    def push(self, repo: str, number: int, sha: str, pusher: str, time: str | None = None) -> None:
        time = time or self.now
        self.commit(repo, sha, time)
        self.answers[f"/repos/{repo}/commits/{sha}"].update(
            author=user(pusher), committer=user(pusher)
        )
        self.pulls[repo][number]["head"]["sha"] = sha
        self.stamp(repo, number, time)

    def check_run(
        self,
        repo: str,
        sha: str,
        name: str,
        status: str = "completed",
        conclusion: str = "success",
        time: str | None = None,
    ) -> None:
        runs = self.answers[f"/repos/{repo}/commits/{sha}/check-runs"]["check_runs"]
        run: Json | None = next((run for run in runs if run["name"] == name), None)
        if run is None:
            run = {"name": name}
            runs.append(run)
            self.answers[f"/repos/{repo}/commits/{sha}/check-runs"]["total_count"] = len(runs)
        run.update(
            status=status,
            conclusion=conclusion if status == "completed" else None,
            completed_at=(time or self.now) if status == "completed" else None,
        )

    def status(
        self, repo: str, sha: str, context: str, state: str, time: str | None = None
    ) -> None:
        statuses = self.answers[f"/repos/{repo}/commits/{sha}/status"]["statuses"]
        statuses[:] = [status for status in statuses if status["context"] != context]
        statuses.append({"context": context, "state": state, "updated_at": time or self.now})

    def required(
        self,
        repo: str,
        branch: str,
        ruleset: Sequence[str] = (),
        protection: Sequence[str] = (),
        protection_checks: Sequence[str] = (),
    ) -> None:
        """The status checks branch requires.
        ruleset's contexts come from a ruleset rule,
        protection's from the branch protection's contexts, protection_checks' from its checks.
        Each answer's path holds branch percent-encoded, a / included."""
        quoted = urllib.parse.quote(branch, safe="")
        self.answers[f"/repos/{repo}/rules/branches/{quoted}"] = [
            {"type": "pull_request", "parameters": {}},
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": name} for name in ruleset]},
            },
        ]
        self.answers[f"/repos/{repo}/branches/{quoted}"] = {
            "name": branch,
            "protected": bool(protection or protection_checks),
            "protection": {
                "required_status_checks": {
                    "contexts": list(protection),
                    "checks": [{"context": name, "app_id": None} for name in protection_checks],
                }
            },
        }

    def settings(
        self,
        repo: str,
        branch: str = "main",
        sha: str = "f" * 40,
        merged: int | None = True,
        reported: Sequence[str] = (),
        rules: Sequence[str] = (),
        bypass: Sequence[str] | None = (),
        protection: Json | Literal[False] | None = None,
        limits: Sequence[Json] | None = (ADMIN_ROLE,),
        approval: Json | None = APPROVAL,
        limit_rules: Sequence[str] = (),
        limit_enforcement: str = "active",
        actions_approve: bool = False,
        workflow_permissions: str = "read",
        **fields: object,
    ) -> None:
        """repo's settings, the kit's where unnamed.
        fields override the repo answer's; None leaves one out.
        branch: the default branch.
        merged: the number of the PR last merged into it (True: after the repo's items; None: none).
        reported: check runs reported on the head sha of that PR, each required by ruleset 1.
        rules: further rule types of ruleset 1.
        bypass: its bypass list (None: left out of its answer).
        limits: the bypass list of ruleset 0, the agent limits (None: no such ruleset);
        a POST's numbering leaves ruleset 0 out.
        approval: parameters of its pull_request rule (None: no such rule).
        limit_rules: its further rule types, given on the branch while limit_enforcement is active.
        protection: overriding fields of the branch's protection answer;
        False for an unprotected branch.
        actions_approve: whether its Actions approve pull requests.
        workflow_permissions: its workflows' default token permission, read or write.
        A POST of a ruleset creates it, its rules given on the default branch.
        A PUT of the Actions workflow permissions sets the fields it holds."""
        answer = self.answers[f"/repos/{repo}"]
        answer.update(
            default_branch=branch,
            delete_branch_on_merge=True,
            has_issues=True,
        )
        self.server.posts[f"/repos/{repo}/rulesets"] = lambda data: self.create_ruleset(repo, data)
        self.answers[f"/repos/{repo}/rulesets"] = lambda params: [
            {
                field: entry[field]
                for field in ("id", "name", "source_type", "enforcement", "target")
                if field in entry
            }
            for entry in self.rulesets(repo)
            if params.get("includes_parents") != "false" or entry["source_type"] == "Repository"
        ]
        answer.update(fields)
        for name in [name for name, value in answer.items() if value is None]:
            del answer[name]
        workflow = f"/repos/{repo}/actions/permissions/workflow"
        self.answers[workflow] = {
            "default_workflow_permissions": workflow_permissions,
            "can_approve_pull_request_reviews": actions_approve,
        }
        self.server.puts[workflow] = lambda data: self.update_workflow(workflow, data)
        quoted = urllib.parse.quote(branch, safe="")
        limit = [] if approval is None else [{"type": "pull_request", "parameters": dict(approval)}]
        limit += [{"type": kind} for kind in limit_rules]
        self.answers[f"/repos/{repo}/rules/branches/{quoted}"] = (
            [{"type": kind, "parameters": {}, "ruleset_id": 1} for kind in rules]
            + [
                {"type": rule["type"], "parameters": rule.get("parameters", {}), "ruleset_id": 0}
                for rule in limit
                if limits is not None and limit_enforcement == "active"
            ]
            + [
                {
                    "type": "required_status_checks",
                    "ruleset_id": 1,
                    "parameters": {
                        "required_status_checks": [{"context": name} for name in reported]
                    },
                }
            ]
        )
        self.answers[f"/repos/{repo}/rulesets/1"] = {
            "id": 1,
            "source_type": "Repository",
            **(
                {}
                if bypass is None
                else {
                    "bypass_actors": [
                        {"actor_type": actor, "bypass_mode": "always"} for actor in bypass
                    ]
                }
            ),
        }
        self.answers.pop(f"/repos/{repo}/rulesets/0", None)
        if limits is not None:
            self.answers[f"/repos/{repo}/rulesets/0"] = {
                "id": 0,
                "name": "agent limits",
                "source_type": "Repository",
                "enforcement": limit_enforcement,
                "target": "branch",
                "bypass_actors": list(limits),
                "rules": limit,
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            }
            self.server.puts[f"/repos/{repo}/rulesets/0"] = lambda data: self.update_ruleset(
                repo, 0, data
            )
        self.answers[f"/repos/{repo}/branches/{quoted}"] = {
            "name": branch,
            "protected": True,
            "protection": {"required_status_checks": {"contexts": []}},
        }
        if merged is True:
            merged = max(self.issues.get(repo, {0: None})) + 1
        if merged is not None:
            self.pull(repo, merged, "alice", base=branch, head="feat/done", merged=True, sha=sha)
        for name in reported:
            self.check_run(repo, sha, name, time="2026-01-01T00:00:00Z")
        path = f"/repos/{repo}/branches/{quoted}/protection"
        self.deny(path, None)
        if protection is False:
            self.deny(path, 404, "Branch not protected")
            return
        self.answers[path] = {
            "required_pull_request_reviews": {"required_approving_review_count": 0},
            "allow_force_pushes": {"enabled": False},
            "allow_deletions": {"enabled": False},
            "enforce_admins": {"enabled": True},
            **(protection or {}),
        }
        for name in [name for name, value in self.answers[path].items() if value is None]:
            del self.answers[path][name]

    def update_workflow(self, path: str, data: Json) -> Reply:
        self.answers[path].update(data)
        return 204, None

    def rulesets(self, repo: str) -> list[Json]:
        prefix = f"/repos/{repo}/rulesets/"
        return sorted(
            (entry for path, entry in self.answers.items() if path.startswith(prefix)),
            key=lambda entry: entry["id"],
        )

    def org_ruleset(self, repo: str, name: str) -> None:
        """A ruleset of repo's organization named name, with no rule.
        Its repo path refuses a PUT."""
        number = 1 + max((entry["id"] for entry in self.rulesets(repo)), default=0)
        self.answers[f"/repos/{repo}/rulesets/{number}"] = {
            "id": number,
            "name": name,
            "source_type": "Organization",
            "enforcement": "active",
            "target": "branch",
            "bypass_actors": [],
            "conditions": {},
            "rules": [],
        }

    def create_ruleset(self, repo: str, data: Json) -> Reply:
        """POST /repos/<repo>/rulesets: a ruleset numbered after repo's.
        Its rules apply on the default branch while it is active and includes it.
        422 for a name another of the repo's own rulesets holds, as GitHub answers."""
        if any(
            entry.get("name") == data.get("name")
            for entry in self.rulesets(repo)
            if entry["source_type"] == "Repository"
        ):
            return 422, {"message": "Validation Failed", "errors": ["Name must be unique"]}
        number = 1 + max((entry["id"] for entry in self.rulesets(repo)), default=0)
        self.server.puts[f"/repos/{repo}/rulesets/{number}"] = lambda data: self.update_ruleset(
            repo, number, data
        )
        return self.update_ruleset(repo, number, data, 201)

    def update_ruleset(self, repo: str, number: int, data: Json, status: int = 200) -> Reply:
        """PUT /repos/<repo>/rulesets/<id>: replaces the ruleset.
        Its rules apply on the default branch while it is an active branch ruleset including it."""
        self.answers[f"/repos/{repo}/rulesets/{number}"] = dict(
            data, id=number, source_type="Repository"
        )
        branch = urllib.parse.quote(self.answers[f"/repos/{repo}"]["default_branch"], safe="")
        path = f"/repos/{repo}/rules/branches/{branch}"
        include = ((data.get("conditions") or {}).get("ref_name") or {}).get("include") or ()
        given = (
            data.get("enforcement") == "active"
            and data.get("target") == "branch"
            and ("~DEFAULT_BRANCH" in include or "~ALL" in include)
        )
        self.answers[path] = [
            rule for rule in self.answers[path] if rule.get("ruleset_id") != number
        ] + [
            {"type": rule["type"], "parameters": rule.get("parameters", {}), "ruleset_id": number}
            for rule in data["rules"]
            if given
        ]
        return status, dict(data, id=number, source_type="Repository")

    def listed_pulls(self, repo: str, params: dict[str, str]) -> list[Json]:
        state = params.get("state", "open")
        held = sorted(self.pulls.get(repo, {}).items(), reverse=True)
        if params.get("sort") == "updated":
            held.sort(key=lambda found: found[1].get("updated_at", ""), reverse=True)
        return [
            entry
            for _, entry in held
            if state in ("all", entry["state"])
            and params.get("base", entry["base"]["ref"]) == entry["base"]["ref"]
            and (
                "head" not in params
                or params["head"]
                == f"{entry['head']['repo']['full_name'].split('/')[0]}:{entry['head']['ref']}"
            )
        ]

    def milestone(
        self, repo: str, number: int, title: str, description: str = "", state: str = "open"
    ) -> None:
        self.milestones.setdefault(repo, []).append(
            {"number": number, "title": title, "description": description, "state": state}
        )

    def feature(
        self,
        repo: str,
        number: int,
        branch: str,
        pull: int | None = None,
        draft: bool = True,
        sha: str | None = None,
        owner: str | None = None,
        author: str = "alice",
    ) -> None:
        """An open feature issue titled for branch with task lines,
        and its PR numbered pull when given: ready unless draft,
        its Closes line naming the issue."""
        owned = f"- Owner: `{owner}`\n\n" if owner else ""
        self.issue(
            repo,
            number,
            author,
            title=f"`{branch}`: a feature",
            body=f"{owned}## Tasks\n\n- [ ] `#{number}.1` First: Planned\n- [ ] `#{number}.2` Second: Planned",
        )
        if pull is not None:
            self.pull(
                repo,
                pull,
                author,
                head=branch,
                draft=draft,
                sha=sha,
                body=f"- Closes #{number}",
            )

    def epic(self, repo: str, number: int, *subs: tuple[str, int]) -> None:
        """An open epic named by an open milestone, its sub-issues subs, each (repo, number)."""
        self.milestone(repo, 1, "01 Kit", f"Epic: {repo}#{number}")
        self.issue(repo, number, "alice", title="An epic", body="## Aim\n\nAn aim.")
        self.sub_issues(repo, number, *subs)

    def end_tasks(self, repo: str, number: int) -> None:
        """Finishes each task line of the issue that is Planned or In progress."""
        text = self.issues[repo][number]["body"]
        ended = re.sub(
            r"- \[ \] (`#[\d.]+` [^:\n]+): (?:Planned|In progress)", rf"- [x] \1: {'0' * 12}", text
        )
        if ended != text:
            self.edit(repo, number, body=ended)

    def review_record(
        self, repo: str, number: int, sha: str, review: str = "feature", change: str | None = None
    ) -> None:
        """The record of review, the feature's or a task's, on issue number that lets
        the review gates of epc pr ready pass on sha, in place of an earlier record.
        The feature's comes once each task ended (end_tasks).
        change: the patch id of a task's change."""
        if review == "feature":
            self.end_tasks(repo, number)
        held = {"ranges": [{"repo": repo, "from": sha, "to": sha}], "findings": []}
        data = {"review": review, "rounds": [held if change is None else held | {"change": change}]}
        listed = self.answers[f"/repos/{repo}/issues/{number}/comments"]
        listed[:] = [held for held in listed if not held["body"].startswith("<!-- epc-review ")]
        self.comment(
            repo,
            number,
            "alice",
            f"<!-- epc-review {json.dumps(data)} -->\n### Feature review\n",
            "2026-01-01T00:00:00Z",
        )

    def sub_issues(self, repo: str, number: int, *refs: tuple[str, int]) -> None:
        held = self.subs.get((repo, number), [])
        self.subs[(repo, number)] = list(refs)
        for ref in {*held, *refs}:
            self.link_parent(ref)
        self.answers[f"/repos/{repo}/issues/{number}/sub_issues"] = lambda params: [
            self.answers[f"/repos/{other}/issues/{n}"] for other, n in self.subs[(repo, number)]
        ]

    def link_parent(self, ref: tuple[str, int]) -> None:
        """Keeps the issue's parent_issue_url, absent without a parent, as the sub-issues are."""
        entry = self.issues.get(ref[0], {}).get(ref[1])
        if entry is None:
            return
        entry.pop("parent_issue_url", None)
        for (repo, number), subs in self.subs.items():
            if ref in subs:
                entry["parent_issue_url"] = f"{self.url}/repos/{repo}/issues/{number}"

    def sub_ref(self, data: Json) -> tuple[str, int] | None:
        return next(
            (ref for ref, held in self.ids.items() if held == data.get("sub_issue_id")), None
        )

    def add_sub(self, repo: str, number: int, data: Json) -> Reply:
        """POST /repos/<repo>/issues/<n>/sub_issues: adds the issue sub_issue_id names last;
        422 for an unknown id, or one that has a parent without replace_parent."""
        ref = self.sub_ref(data)
        held = [subs for subs in self.subs.values() if ref in subs]
        if ref is None or (held and not data.get("replace_parent")):
            return 422, {"message": "Validation Failed"}
        for subs in held:
            subs.remove(ref)
        if (repo, number) not in self.subs:
            self.sub_issues(repo, number)
        self.subs[(repo, number)].append(ref)
        self.link_parent(ref)
        return 201, self.issues[repo][number]

    def move_sub(self, repo: str, number: int, data: Json) -> Reply:
        """PATCH /repos/<repo>/issues/<n>/sub_issues/priority:
        moves the sub-issue sub_issue_id names ahead of before_id's or after after_id's;
        422 for an id the list lacks."""
        subs = self.subs.get((repo, number), [])
        ref = self.sub_ref(data)
        anchor = self.sub_ref({"sub_issue_id": data.get("before_id", data.get("after_id"))})
        if ref not in subs or anchor not in subs:
            return 422, {"message": "Validation Failed"}
        subs.remove(ref)
        subs.insert(subs.index(anchor) + ("after_id" in data), ref)
        return 200, self.issues[repo][number]

    def remove_sub(self, repo: str, number: int, data: Json) -> Reply:
        """DELETE /repos/<repo>/issues/<n>/sub_issue: removes the sub-issue sub_issue_id names;
        404 for one the list lacks."""
        ref = self.sub_ref(data)
        if ref not in self.subs.get((repo, number), ()):
            return 404, {"message": "Not Found"}
        assert ref is not None
        self.subs[(repo, number)].remove(ref)
        self.link_parent(ref)
        return 200, self.issues[repo][number]

    def post_comment(self, repo: str, number: int, data: Json) -> Reply:
        self.comment(repo, number, self.actor(), data["body"], self.now or "2026-01-01T00:00:00Z")
        return 201, self.answers[f"/repos/{repo}/issues/{number}/comments"][-1]

    def repo(
        self,
        repo: str,
        default: str = "main",
        fork: bool = False,
        push: bool = True,
        parent: str | None = None,
    ) -> None:
        """A repo with default branch default, a fork where fork,
        a fork of the repo parent where given.
        The token's user writes to it where push.
        Its lists of PRs, issues and milestones answer, empty at first.
        Its Actions approve no pull request.
        A fork answers a POST of merge-upstream (merge_upstream)."""
        self.answers[f"/repos/{repo}"] = {
            "full_name": repo,
            "owner": {**user(repo.split("/")[0]), "type": "User"},
            "default_branch": default,
            "fork": fork or parent is not None,
            "permissions": {"admin": False, "maintain": False, "push": push, "pull": True},
            **({"parent": {"full_name": parent}} if parent else {}),
        }
        if fork or parent is not None:
            self.server.posts[f"/repos/{repo}/merge-upstream"] = lambda data: self.merge_upstream(
                repo, data
            )
        self.answers[f"/repos/{repo}/issues"] = lambda params: self.listed_issues(repo, params)
        self.answers[f"/repos/{repo}/pulls"] = lambda params: self.listed_pulls(repo, params)
        self.server.posts[f"/repos/{repo}/pulls"] = lambda data: self.create_pull(repo, data)
        self.server.posts[f"/repos/{repo}/issues"] = lambda data: self.create_issue(repo, data)
        self.answers[f"/repos/{repo}/milestones"] = lambda params: [
            entry
            for entry in self.milestones.get(repo, ())
            if params.get("state", "open") in ("all", entry["state"])
        ]
        self.answers[f"/repos/{repo}/actions/secrets"] = {"total_count": 0, "secrets": []}
        self.answers[f"/repos/{repo}/environments"] = {"total_count": 0, "environments": []}
        self.answers[f"/repos/{repo}/actions/permissions/workflow"] = {
            "default_workflow_permissions": "read",
            "can_approve_pull_request_reviews": False,
        }
        if self.everywhere:
            self.install(repo)

    def organization(self, org: str, **fields: object) -> None:
        """The organization org, its settings right where unnamed; a None leaves one out.
        It owns each of its repos served so far, and holds no team or member."""
        for path, answer in list(self.answers.items()):
            if re.fullmatch(rf"/repos/{org}/[^/]+", path):
                answer["owner"] = {**user(org), "type": "Organization"}
        answer = {
            "login": org,
            "default_repository_permission": "write",
            "members_can_create_public_repositories": False,
            "members_can_create_private_repositories": False,
            "members_can_create_internal_repositories": False,
        }
        answer.update(fields)
        self.answers[f"/orgs/{org}"] = {k: v for k, v in answer.items() if v is not None}
        self.answers[f"/orgs/{org}/teams"] = []
        self.server.posts[f"/orgs/{org}/teams"] = lambda data: self.create_team(org, data)

    def member(self, org: str, login: str, role: str = "member") -> None:
        """role: member or admin, an owner. A PUT of the membership sets its role."""
        path = f"/orgs/{org}/memberships/{login}"
        self.answers[path] = {"role": role, "state": "active"}
        self.server.puts[path] = lambda data: self.update(path, data)

    def team(
        self,
        repo: str,
        number: int,
        slug: str,
        members: Sequence[str] = ("carol",),
        role: str | None = "write",
    ) -> None:
        """The team numbered number of repo's organization, with role on repo (None: none)."""
        org = repo.split("/")[0]
        self.add_team(org, number, slug, slug, members)
        self.team_repo(repo, slug, role)

    def add_team(self, org: str, number: int, slug: str, name: str, members: Sequence[str]) -> Json:
        """A DELETE of a member's membership removes them; a PUT of one adds the login."""
        team = {"id": number, "slug": slug, "name": name}
        self.answers[f"/orgs/{org}/teams"].append(team)
        held = f"/orgs/{org}/teams/{slug}/members"
        self.answers[held] = []
        for login in members:
            self.join_team(org, slug, login)
        return team

    def join_team(self, org: str, slug: str, login: str) -> Reply:
        held = f"/orgs/{org}/teams/{slug}/members"
        membership = f"/orgs/{org}/teams/{slug}/memberships/{login}"
        self.answers[held].append({**user(login), "inherited": False})
        self.answers[membership] = {"role": "member", "state": "active"}
        self.server.deletes[membership] = partial(self.leave_team, held, login, membership)
        return 200, self.answers[membership]

    def child_member(self, org: str, slug: str, login: str) -> None:
        """A member of a child team, whom GitHub lists for the parent too."""
        held = self.answers[f"/orgs/{org}/teams/{slug}/members"]
        held.append({**user(login), "inherited": True})

    def team_repo(self, repo: str, slug: str, role: str | None) -> None:
        """The role of the team on repo, which a PUT sets."""
        path = f"/orgs/{repo.split('/')[0]}/teams/{slug}/repos/{repo}"
        self.server.media[path] = REPOSITORY_TYPE
        self.server.puts[path] = lambda data: self.team_role(repo, path, pushed(data))
        self.answers.pop(path, None)
        if role is not None:
            self.team_role(repo, path, role)

    def create_team(self, org: str, data: Json) -> Reply:
        """POST /orgs/<org>/teams: the team holds the login, has no role on any repo,
        and takes each member of org. Its slug holds ASCII alone."""
        teams = self.answers[f"/orgs/{org}/teams"]
        number = 1 + max((team["id"] for team in teams), default=0)
        slug = re.sub(r"[^a-z0-9_]+", "-", data["name"].lower()).strip("-") or f"team-{number}"
        if any(team["slug"] == slug for team in teams):
            return 422, {"message": "Validation Failed"}
        team = self.add_team(org, number, slug, data["name"], [self.login])
        for path in list(self.answers):
            found = re.fullmatch(rf"/repos/({org}/[^/]+)", path)
            if found:
                self.team_repo(found[1], slug, None)
            member = re.fullmatch(rf"/orgs/{org}/memberships/(.+)", path)
            if member:
                membership = f"/orgs/{org}/teams/{slug}/memberships/{member[1]}"
                self.server.puts[membership] = lambda data, login=member[1]: self.join_team(
                    org, slug, login
                )
        return 201, team

    def team_role(self, repo: str, path: str, role: str) -> Reply:
        """Sets the role the team repository path answers."""
        self.answers[path] = {
            "full_name": repo,
            "role_name": role,
            "permissions": {
                "admin": role == "admin",
                "maintain": role == "maintain",
                "push": role in ("admin", "maintain", "write"),
                "pull": True,
            },
        }
        return 204, None

    def leave_team(self, members: str, login: str, membership: str, data: Json) -> Reply:
        del self.answers[membership]
        self.answers[members] = [m for m in self.answers[members] if m["login"] != login]
        return 204, None

    def update(self, path: str, data: Json) -> Reply:
        self.answers[path].update(data)
        return 200, self.answers[path]

    def team_approval(
        self,
        repo: str,
        team: int,
        patterns: Sequence[str] = ("*",),
        approvals: int = 1,
        bypass: Sequence[Json] | None = (ADMIN_ROLE,),
        ruleset: int = 7,
        branch: str = "main",
    ) -> None:
        """The ruleset numbered ruleset asks team's approval on branch,
        beside the rules already there; bypass None leaves the list out of its answer."""
        entry = {
            "file_patterns": list(patterns),
            "minimum_approvals": approvals,
            "reviewer": {"id": team, "type": "Team"},
        }
        rule = {
            "type": "pull_request",
            "parameters": {"required_reviewers": [entry]},
            "ruleset_id": ruleset,
        }
        self.answers.setdefault(f"/repos/{repo}/rules/branches/{branch}", []).append(rule)
        self.answers[f"/repos/{repo}/rulesets/{ruleset}"] = {
            "id": ruleset,
            "source_type": "Repository",
            "enforcement": "active",
            "target": "branch",
            **({} if bypass is None else {"bypass_actors": list(bypass)}),
        }

    def forkable(
        self,
        upstream: str,
        fork: str,
        unserved: int = 0,
        held: bool = False,
        parentless: bool = False,
    ) -> None:
        """A POST of /repos/<upstream>/forks makes fork, a fork of upstream with its issues off,
        created now, and answers 202 with its repo answer.
        Its default branch answers the first unserved GETs 404.
        held: the POST answers fork as the stub serves it.
        parentless: the POST's answer leaves out the parent."""

        def make(data: Json) -> Reply:
            if not held:
                self.repo(
                    fork,
                    default=self.answers[f"/repos/{upstream}"]["default_branch"],
                    parent=upstream,
                )
                self.answers[f"/repos/{fork}"].update(
                    has_issues=False,
                    created_at=self.now
                    or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                )
                self.served(fork, unserved)
            answer = self.answers[f"/repos/{fork}"]
            return 202, {k: v for k, v in answer.items() if k != "parent"} if parentless else answer

        self.server.posts[f"/repos/{upstream}/forks"] = make

    def served(self, repo: str, unserved: int = 0) -> None:
        default = self.answers[f"/repos/{repo}"]["default_branch"]
        branch = f"/repos/{repo}/branches/{default}"
        self.answers[branch] = {"name": default, "commit": {"sha": "f" * 40}}
        self.server.unserved[branch] = unserved

    def fork_remotes(self, repo: str, fork: str | Path, upstream: str | Path) -> None:
        self.forks[repo] = Path(fork), Path(upstream)

    def merge_upstream(self, repo: str, data: Json) -> Reply:
        """POST /repos/<repo>/merge-upstream:
        fast-forwards data's branch of the fork's bare repo to upstream's,
        as fork_remotes names them; 409 where that fails."""
        branch = data.get("branch")
        if repo not in self.forks:
            return 200, {"message": "This branch is not behind the upstream", "merge_type": "none"}
        fork, upstream = self.forks[repo]
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(GITCONFIG))
        run = subprocess.run(
            ["git", "push", "-q", str(fork), f"refs/heads/{branch}:refs/heads/{branch}"],
            cwd=upstream,
            env=env,
            capture_output=True,
            text=True,
        )
        if run.returncode != 0:
            return 409, {"message": "There are merge conflicts"}
        return 200, {
            "message": f"Successfully fetched and fast-forwarded from upstream {branch}",
            "merge_type": "fast-forward",
        }

    def secret(self, repo: str, name: str, environment: str | None = None) -> None:
        place = (
            f"/environments/{urllib.parse.quote(environment, safe='')}"
            if environment
            else "/actions"
        )
        secrets = self.answers[f"/repos/{repo}{place}/secrets"]
        secrets["secrets"].append({"name": name, "created_at": "2026-01-01T00:00:00Z"})
        secrets["total_count"] = len(secrets["secrets"])

    def environment(
        self,
        repo: str,
        name: str,
        policies: Sequence[tuple[str, str]] | None = None,
        protected: bool = False,
    ) -> None:
        """An environment of repo deploying from any branch,
        from protected branches where protected,
        or from the policies given, each (name, type): branch or tag.
        Its secrets list is empty."""
        policy = (
            None
            if policies is None and not protected
            else {"protected_branches": protected, "custom_branch_policies": not protected}
        )
        listed = self.answers[f"/repos/{repo}/environments"]
        listed["environments"].append(
            {
                "id": len(listed["environments"]) + 1,
                "name": name,
                "deployment_branch_policy": policy,
            }
        )
        listed["total_count"] = len(listed["environments"])
        quoted = urllib.parse.quote(name, safe="")
        entries = [
            {"id": number, "name": rule, "type": kind}
            for number, (rule, kind) in enumerate(policies or (), 1)
        ]
        self.answers[f"/repos/{repo}/environments/{quoted}/deployment-branch-policies"] = {
            "total_count": len(entries),
            "branch_policies": entries,
        }
        self.answers[f"/repos/{repo}/environments/{quoted}/secrets"] = {
            "total_count": 0,
            "secrets": [],
        }

    def file(self, repo: str, path: str, text: str = "") -> None:
        self.answers[f"/repos/{repo}/contents/{path}"] = {
            "name": path.rpartition("/")[2],
            "path": path,
            "type": "file",
            "encoding": "base64",
            "content": base64.b64encode(text.encode()).decode(),
        }

    def between(self, path: str, action: Callable[[], object]) -> None:
        # action runs before the next PATCH of path applies.
        self.server.between.setdefault(path, []).append(action)

    def after_read(self, path: str, action: Callable[[], object]) -> None:
        self.server.after.setdefault(path, []).append(action)

    def comment(self, repo: str, number: int, author: str, body: str, time: str | None) -> None:
        """A comment, stamping the item;
        a PATCH of /repos/<repo>/issues/comments/<id> rewrites it."""
        self.comment_ids += 1
        entry = {
            "id": self.comment_ids,
            "user": user(author),
            "body": body,
            "created_at": time,
            "author_association": self.associated(repo, author),
        }
        self.answers[f"/repos/{repo}/issues/{number}/comments"].append(entry)
        self.answers[f"/repos/{repo}/issues/comments/{self.comment_ids}"] = entry
        self.stamp(repo, number, time)

    def review(
        self,
        repo: str,
        number: int,
        author: str,
        body: str,
        time: str | None,
        state: str = "COMMENTED",
    ) -> None:
        self.answers[f"/repos/{repo}/pulls/{number}/reviews"].append(
            {
                "user": user(author),
                "body": body,
                "submitted_at": time,
                "state": state,
                "author_association": self.associated(repo, author),
            }
        )
        self.stamp(repo, number, time)

    def review_comment(
        self,
        repo: str,
        number: int,
        author: str,
        body: str,
        time: str | None,
        path: str = "file.py",
        line: int = 1,
        reply_to: int | None = None,
    ) -> int:
        """A review comment, returning its id; reply_to: the id of its thread's first comment.
        POST /repos/<repo>/pulls/<n>/comments/<id>/replies adds a reply in its thread."""
        self.comment_ids += 1
        entry: Json = {
            "id": self.comment_ids,
            "user": user(author),
            "body": body,
            "created_at": time,
            "path": path,
            "line": line,
            "author_association": self.associated(repo, author),
            "html_url": f"https://github.test/{repo}/pull/{number}#discussion_r{self.comment_ids}",
        }
        if reply_to:
            entry["in_reply_to_id"] = reply_to
        self.answers[f"/repos/{repo}/pulls/{number}/comments"].append(entry)
        if not reply_to:
            self.server.posts[f"/repos/{repo}/pulls/{number}/comments/{entry['id']}/replies"] = (
                lambda data: self.reply_review(repo, number, entry["id"], data)
            )
        self.stamp(repo, number, time)
        return entry["id"]

    def reply_review(self, repo: str, number: int, thread: int, data: Json) -> Reply:
        found = self.review_comment(
            repo,
            number,
            self.actor(),
            data["body"],
            self.now or "2026-01-01T00:00:00Z",
            reply_to=thread,
        )
        return 201, self.answers[f"/repos/{repo}/pulls/{number}/comments"][-1] | {"id": found}

    def association(self, repo: str, login: str, value: str) -> None:
        """The author_association of the items, comments and reviews login adds to repo
        afterwards (default NONE)."""
        self.associations[(repo, login)] = value

    def associated(self, repo: str, login: str) -> str:
        return self.associations.get((repo, login), "NONE")

    def permission(self, repo: str, login: str, role: str) -> None:
        """role: admin, maintain, write, triage, read or none.
        A PUT of the collaborator sets it."""
        self.server.puts[f"/repos/{repo}/collaborators/{login}"] = lambda data: self.set_role(
            repo, login, pushed(data)
        )
        legacy = {"maintain": "write", "triage": "read"}.get(role, role)
        self.answers[f"/repos/{repo}/collaborators/{login}/permission"] = {
            "permission": legacy,
            "role_name": role,
        }

    def set_role(self, repo: str, login: str, role: str) -> Reply:
        """422 for a role below the base permission of an organization login is a member of."""
        org = repo.split("/")[0]
        base = self.answers.get(f"/orgs/{org}", {}).get("default_repository_permission", "none")
        roles = ("none", "read", "triage", "write", "maintain", "admin")
        member = f"/orgs/{org}/memberships/{login}" in self.answers
        if member and roles.index(role) < roles.index(base):
            return 422, {"message": f"Cannot assign {login} permission of {role}"}
        self.permission(repo, login, role)
        return 204, None

    def permission_requests(self, repo: str, login: str) -> int:
        return sum(
            path == f"/repos/{repo}/collaborators/{login}/permission" for path in self.requests
        )
