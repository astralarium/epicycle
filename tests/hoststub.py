"""A stub of GitHub's REST API on 127.0.0.1 for the tests of the provider seam.

Usage: with HostStub() as host: host.issue("owner/repo", 7, "alice", ...); then run epc with
host.env(), and with host.cli(folder) for a stub gh. host.requests holds each GET's path,
host.writes each PATCH's, POST's, PUT's and DELETE's (path, data), a GraphQL query's aside;
host.comment(repo, number, author, body, time) adds a comment, which a PATCH rewrites;
host.down() answers every request 503 until host.down(False); host.cut() closes each answered GET's body
halfway until host.cut(False); host.refuse(path, status) answers
each PATCH, POST, PUT and DELETE of path status until host.refuse(path, None); host.deny(path, status, message,
headers=headers) answers each GET of path status and message until host.deny(path, None). host.now, an ISO 8601 UTC time,
is the host's clock: each answer's Date and each write's stamp; None follows the real clock.
host.dateless leaves the Date header out of each answer. host.between(path, action) runs action
before the next PATCH of path applies, as a peer's write between epc's read and its write.
host.meet(path, count, timeout) holds each of the next count GETs of path until all have come, or for
timeout seconds, and serves each request in a thread of its own from then on.
host.pull(repo, number, author) adds a PR, whose review requests a POST adds to, refusing its author;
host.association(repo, login, value) gives the items, comments and reviews login adds to repo afterwards
that author_association (default NONE);
host.reviewers(repo, number) lists them. host.issue_types(repo, *names) offers those issue types,
which a POST of an issue may name; host.issue_types(repo, *names, enabled=False) lists them disabled.
host.sub_issues(repo, number, *refs) sets an issue's sub-issues, which a POST adds to, a PATCH of their
priority reorders and a DELETE removes from; host.subs[(repo, number)] holds them.
host.set_status(repo, number, name) gives an issue a status, as GitHub's issue statuses do: a PATCH of
its status moves it and its state, a close sets Done or Not planned; refused=True answers each write of
its status 422. host.status_name(repo, number) reads it.
host.app(id, slug, owner, installed) serves the agents' app: GET /app and /apps/<slug>, its bot's user, the
installation of each repo of installed (True: every repo) and its access_tokens, each POST minting the next of host.minted, its
owner in host.minted_for; a write with a minted token acts as the app's bot. host.bot_app(slug, owner) serves
another app. host.app_env() names the app by EPICYCLE_APP and EPICYCLE_APP_KEY, a throwaway key's text.
host.conversion(code, id, slug, pem) answers POST /app-manifests/<code>/conversions with the app it creates.
host.revoked holds tokens each request answers 401. host.secret(repo, name, environment) adds an Actions
secret; host.environment(repo, name, policies, protected) an environment and its deployment branch policies. A
next page's Link names its repo /repositories/<id>, as GitHub's does; host.requests holds each GET by name,
host.authorizations each request's (method, path as sent, Authorization header). host.env() points
XDG_CONFIG_HOME, XDG_CACHE_HOME and GH_CONFIG_DIR at empty folders of its own. The stub gh answers gh auth
token with GH_TOKEN, else GITHUB_TOKEN, else host.stored, gh's stored login; None is logged out.
host.git_remote(repo, path) serves the bare repo at path over git's smart HTTP at host.git_url/<repo>.git: a
fetch as is, a push with a Basic password among host.minted alone; host.git_requests holds each request's
(method, path with its query, Authorization header). As a proxy, host.url answers each CONNECT 403,
host.connects holding its target. host.repo(repo, parent=<owner/repo>) serves a fork of parent;
host.fork_remotes(repo, fork, upstream) has its POST of merge-upstream fast-forward the bare repo fork's branch to
upstream's. host.served(repo, unserved) serves repo's default branch, answering its first unserved GETs 404.
host.forkable(upstream, fork, unserved) has a POST of upstream's forks make the fork repo, its issues off, served
as host.served serves it; held=True answers the fork the stub serves, parentless=True leaves out its parent.

Environment: none.
"""

import atexit
import base64
import datetime
import email.utils
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# Entries per page where a request names no per_page.
PAGE = 30
# The path under which the stub serves git remotes.
GIT = "/git/"
# The tests' global git config, which git http-backend reads.
GITCONFIG = Path(__file__).resolve().parent / "fixtures" / "gitconfig"


def user(login):
    return {"login": login}


# The bypass actor of the repository admin role.
ADMIN_ROLE = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}
# The parameters of the approval rule epc doctor --fix creates.
APPROVAL = {"required_approving_review_count": 1, "dismiss_stale_reviews_on_push": True,
            "require_code_owner_review": False, "require_last_push_approval": True,
            "required_review_thread_resolution": False, "require_extra_approval_for_unattributed_changes": False}

# A throwaway RSA key the app_env of every stub shares, made at its first use.
KEY = []


def app_key():
    """The text of the throwaway key."""
    if not KEY:
        folder = Path(tempfile.mkdtemp(prefix="epicycle-key."))
        atexit.register(shutil.rmtree, folder, True)
        subprocess.run(["openssl", "genrsa", "-out", str(folder / "app.pem"), "2048"], check=True,
                       capture_output=True)
        KEY.append((folder / "app.pem").read_text())
    return KEY[0]


class Handler(BaseHTTPRequestHandler):
    """Answers a GET with server.answers[path], a callable's called with the query: a list paged
    by per_page and page with a Link header, any other value whole; 404 for a path it lacks. A
    PATCH answers server.patches[path] called with its data, else updates the answer at its path through
    server.patch; a POST answers server.posts[path]
    called with its data, (status, answer); a PUT and a DELETE answer server.puts[path] and
    server.deletes[path] alike.
    server.after[path] runs once after the next GET of path, server.between[path] once before the
    next PATCH of path; server.down answers 503; server.cut closes each answered GET's body halfway;
    server.refused[path] answers each write of path its status;
    server.status_refused, paths, a PATCH of its status 422; server.denied[path] each GET of path past
    its first answered ones; server.unserved[path] answers that many GETs of path 404 first."""

    def date_time_string(self, timestamp=None):
        now = self.server.stub.now
        if now is None:
            return super().date_time_string(timestamp)
        return email.utils.format_datetime(
            datetime.datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc), usegmt=True)

    def send_header(self, keyword, value):
        if keyword != "Date" or not self.server.stub.dateless:
            super().send_header(keyword, value)

    def unavailable(self):
        if self.server.down:
            self.send_response(503)
            self.end_headers()
        return self.server.down

    def do_GET(self):
        if self.path.startswith(GIT):
            self.server.stub.serve_git(self)
            return
        self.server.stub.authorizations.append(("GET", self.path.partition("?")[0], self.headers.get("Authorization")))
        self.path = self.server.stub.by_name(self.path)
        self.server.requests.append(self.path)
        if self.unavailable() or self.unauthorized():
            return
        path, _, query = self.path.partition("?")
        params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}
        meeting = self.server.meetings.get(path)
        if meeting:
            meeting[1] -= 1
            if not meeting[1]:
                del self.server.meetings[path]
            try:
                meeting[0].wait()
            except threading.BrokenBarrierError:
                pass
        if self.server.unserved.get(path):
            self.server.unserved[path] -= 1
            self.answer(404, {"message": "Not Found"})
            return
        denied = self.server.denied.get(path)
        if denied and denied[2]:
            denied[2] -= 1
        elif denied:
            self.answer(*denied[:2], headers=denied[3])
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
            data = data[(page - 1) * size:page * size]
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if link:
            self.send_header("Link", link)
        self.end_headers()
        if self.send_body(body):
            return
        for action in self.server.after.pop(path, ()):
            action()

    def unauthorized(self):
        """Answers 401 for a revoked token; whether it did."""
        revoked = (self.headers.get("Authorization") or "").removeprefix("Bearer ") in self.server.stub.revoked
        if revoked:
            self.answer(401, {"message": "Bad credentials"})
        return revoked

    def do_CONNECT(self):
        self.server.stub.connects.append(self.path)
        self.answer(403, {"message": "no tunnels"})

    def do_PATCH(self):
        patches = self.handled(self.server.patches)
        self.write(lambda path, data: patches(path, data) if path in self.server.patches else self.patched(path, data))

    def do_POST(self):
        if self.path.startswith(GIT):
            self.server.stub.serve_git(self)
            return
        self.write(self.handled(self.server.posts))

    def do_DELETE(self):
        self.write(self.handled(self.server.deletes))

    def do_PUT(self):
        self.write(self.handled(self.server.puts))

    def patched(self, path, data):
        if path not in self.server.answers:
            return None
        if "status" in data and path in self.server.status_refused:
            return 422, {"message": "Validation Failed"}
        self.server.patch(path, data)
        return 200, self.server.answers[path]

    @staticmethod
    def handled(handlers):
        return lambda path, data: handlers[path](data) if path in handlers else None

    def write(self, handler):
        """Answers a write of the path server.refused[path] where it is refused, else handler(path, data),
        (status, answer); 404 where handler gives None."""
        path = self.path.partition("?")[0]
        self.server.stub.authorizations.append((self.command, path, self.headers.get("Authorization")))
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.unavailable() or self.unauthorized():
            return
        if not (path == "/graphql" and not str(data.get("query", "")).lstrip().startswith("mutation")):
            self.server.writes.append((path, data))
        stub = self.server.stub
        token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        stub.acting = stub.bot if token in stub.minted and stub.bot else None
        try:
            if self.command == "PATCH":
                for action in self.server.between.pop(path, ()):
                    action()
            answered = (self.server.refused[path], {"message": "refused"}) if path in self.server.refused \
                else handler(path, data)
        finally:
            stub.acting = None
        if answered is None:
            self.send_response(404)
            self.end_headers()
        else:
            self.answer(*answered)

    def answer(self, status, data, headers=None):
        """Answers status and data as JSON, with headers; 204 with an empty body, as GitHub answers it."""
        body = b"" if status == 204 else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for keyword, value in (headers or {}).items():
            self.send_header(keyword, value)
        self.end_headers()
        self.send_body(body)

    def send_body(self, body):
        """Writes body, a GET's half of it and closes the connection while server.cut; True where cut."""
        cut = self.server.cut and self.command == "GET"
        self.wfile.write(body[:len(body) // 2] if cut else body)
        if cut:
            self.close_connection = True
        return cut

    def log_message(self, *args):
        pass


class Server(socketserver.ThreadingMixIn, HTTPServer):
    # A backlog for every concurrent request of epc's lookup threads; the default 5 resets the rest.
    request_queue_size = 64
    daemon_threads = True
    # Whether each request runs in a thread of its own; else they run one at a time.
    threaded = False

    def process_request(self, request, client_address):
        if self.threaded:
            super().process_request(request, client_address)
        else:
            HTTPServer.process_request(self, request, client_address)


class HostStub:
    """The stub server and builders of its answers, each in GitHub's shape."""

    def __init__(self):
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.answers, self.server.requests, self.server.writes, self.server.after = {}, [], [], {}
        self.server.down, self.server.posts, self.server.refused, self.server.deletes = False, {}, {}, {}
        self.server.cut = False
        self.server.denied, self.server.puts, self.server.patches = {}, {}, {}
        self.server.status_refused, self.server.between = set(), {}
        self.server.unserved, self.server.meetings = {}, {}
        self.server.patch, self.server.stub = self.patch, self
        self.answers, self.requests, self.writes = self.server.answers, self.server.requests, self.server.writes
        self.milestones, self.issues, self.pulls = {}, {}, {}
        # (repo, number) -> its id on the host; (repo, number) -> its sub-issues, each (repo, number).
        self.ids, self.subs = {}, {}
        # repo -> the enabled issue types it offers; a repo absent offers none.
        self.types = {}
        # (repo, number) -> the body edits, newest first, as GitHub's GraphQL userContentEdits,
        # edits_page to a page; rate_limited answers the next GraphQL queries RATE_LIMITED.
        self.edits, self.edits_page, self.rate_limited, self.graphql_queries = {}, 100, 0, 0
        # The id of the last comment made; (repo, login) -> the author_association of login's text in repo.
        self.comment_ids, self.associations = 0, {}
        self.server.posts["/graphql"] = self.graphql
        self.server.posts["/stub/gh"] = lambda data: (200, self.gh(data))
        # Repos refusing a draft PR, as GitHub does a private repo on a free plan.
        self.no_drafts = set()
        # The login of the token, author of each PR the API makes; a login ending in [bot] is a bot's.
        self.login = "alice"
        # The agents' bot, author of each write a minted token makes; the login a write acts as.
        self.bot, self.acting = None, None
        # The app's installations by account; whether the app is installed on each repo added.
        self.installations, self.everywhere = {}, False
        # The token of gh's stored login, None for none; tokens answered 401.
        self.stored, self.revoked = None, set()
        # A PR's node id -> (repo, number); owner/repo -> its id, which its next pages name.
        self.nodes, self.repo_ids = {}, {}
        self.now, self.dateless = None, False
        self.answers["/user"] = lambda params: {"login": self.login,
                                                "type": "Bot" if self.login.endswith("[bot]") else "User"}
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        # Each request's (method, path, Authorization header); the tokens POST access_tokens minted, and
        # minted token -> the owner of its installation.
        self.authorizations, self.minted, self.minted_for = [], [], {}
        # The folders of XDG_CONFIG_HOME and XDG_CACHE_HOME env() names, empty at first.
        self.xdg = Path(tempfile.mkdtemp(prefix="epicycle-xdg."))
        # owner/repo -> the bare repo git_remote serves; each git request's (method, path, Authorization).
        self.remotes, self.git_requests, self.connects = {}, [], []
        # owner/repo of a fork -> (its bare repo, its upstream's), which merge-upstream fast-forwards.
        self.forks = {}
        self.git_url = self.url + GIT.rstrip("/")
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        shutil.rmtree(self.xdg, ignore_errors=True)

    def down(self, down=True):
        """Answers every request 503 while down."""
        self.server.down = down

    def cut(self, cut=True):
        """Closes each GET's answer halfway through its body while cut."""
        self.server.cut = cut

    def refuse(self, path, status=500):
        """Answers each PATCH, POST, PUT and DELETE of path status; None answers them again."""
        if status is None:
            self.server.refused.pop(path, None)
        else:
            self.server.refused[path] = status

    def deny(self, path, status=403, message="denied", after=0, headers=None):
        """Answers each GET of path, past the first after, status and message, with headers; None answers them
        again."""
        if status is None:
            self.server.denied.pop(path, None)
        else:
            self.server.denied[path] = [status, {"message": message}, after, headers or {}]

    def patch(self, path, data):
        """Updates the entry at path with data, a milestone number taking that milestone, a PR's
        base branch its base, and stamps it at now; an issues entry of a PR updates its pulls
        entry too, a pulls entry its state on its issues entry."""
        if "/pulls/" in path and "base" in data:
            data = dict(data, base=dict(self.answers[path]["base"], ref=data["base"]))
        repo, _, rest = path.removeprefix("/repos/").rpartition("/issues/")
        if "milestone" in data and rest.isdigit():
            found = next((m for m in self.milestones.get(repo, ()) if m["number"] == data["milestone"]), None)
            data = dict(data, milestone={"title": found["title"], "number": found["number"]} if found else None)
        if "status" in data and rest.isdigit():
            ended = {"Done": "completed", "Not planned": "not_planned"}
            data = dict(data, status={"name": data["status"]}, state="closed" if data["status"] in ended else "open",
                        state_reason=ended.get(data["status"]))
        elif data.get("state") == "closed" and "status" in self.answers[path] and rest.isdigit():
            data = dict(data, status={"name": "Not planned" if data.get("state_reason") == "not_planned" else "Done"})
        if self.now is not None and rest.isdigit():
            data = dict(data, updated_at=self.now)
        if "body" in data and rest.isdigit():
            self.record(repo, int(rest), data["body"], self.now or "2026-01-01T00:00:00Z", self.actor())
        self.answers[path].update(data)
        pull = self.pulls.get(repo, {}).get(int(rest)) if rest.isdigit() else None
        if pull is not None:
            pull.update({name: value for name, value in data.items() if name in pull})
        repo, _, rest = path.removeprefix("/repos/").rpartition("/pulls/")
        if "state" in data and rest.isdigit() and int(rest) in self.issues.get(repo, {}):
            self.issues[repo][int(rest)]["state"] = data["state"]

    def create_pull(self, repo, data):
        """POST /repos/<repo>/pulls: a new PR of the token's login, numbered after the repo's items;
        422 for a draft where the repo refuses one and for a head and base an open PR holds."""
        if data.get("draft") and repo in self.no_drafts:
            return 422, {"message": "Validation Failed",
                         "errors": [{"message": "Draft pull requests are not supported in this repository."}]}
        if any(entry["state"] == "open" and entry["head"] == {"ref": data["head"], "repo": {"full_name": repo}}
               and entry["base"]["ref"] == data["base"] for entry in self.pulls.get(repo, {}).values()):
            return 422, {"message": "Validation Failed", "errors": [{"message": "A pull request already exists"}]}
        number = max(self.issues.get(repo, {0: None})) + 1
        self.pull(repo, number, self.actor(), base=data["base"], head=data["head"], draft=bool(data.get("draft")),
                  title=data.get("title", ""), body=data.get("body", ""))
        return 201, self.pulls[repo][number]

    def create_issue(self, repo, data):
        """POST /repos/<repo>/issues: a new issue of the token's login, numbered after the repo's items,
        its type the one data names; 422 for a type repo's enabled issue types lack."""
        kind = data.get("type")
        if kind is not None and kind not in self.types.get(repo, ()):
            return 422, {"message": "Validation Failed", "errors": [{"message": f"type {kind} is not offered"}]}
        number = max(self.issues.get(repo, {0: None})) + 1
        milestone = next((m["title"] for m in self.milestones.get(repo, ()) if m["number"] == data.get("milestone")),
                         None)
        self.issue(repo, number, self.actor(), title=data.get("title", ""), body=data.get("body", ""),
                   milestone=milestone)
        self.issues[repo][number]["type"] = {"name": kind} if kind else None
        return 201, self.issues[repo][number]

    def issue_types(self, repo, *names, enabled=True):
        """The issue types repo offers, by name, each enabled where enabled."""
        self.types[repo] = names if enabled else ()
        self.answers[f"/repos/{repo}/issue-types"] = [{"id": index, "name": name, "is_enabled": enabled}
                                                      for index, name in enumerate(names, 1)]

    def by_id(self, path):
        """path with /repos/<owner>/<repo> named /repositories/<id>, as GitHub's next pages name it."""
        match = re.match(r"/repos/([^/]+/[^/]+)(.*)", path)
        if match is None:
            return path
        number = self.repo_ids.setdefault(match.group(1), 500 + len(self.repo_ids))
        return f"/repositories/{number}{match.group(2)}"

    def by_name(self, path):
        """path with /repositories/<id> named /repos/<owner>/<repo>."""
        match = re.match(r"/repositories/([0-9]+)(.*)", path)
        names = {number: repo for repo, number in self.repo_ids.items()}
        return f"/repos/{names[int(match.group(1))]}{match.group(2)}" if match and int(match.group(1)) in names \
            else path

    def actor(self):
        """The login the current write acts as."""
        return self.acting or self.login

    def cli(self, folder):
        """Writes folder/gh, a stub gh asking this stub; the PATH holding it."""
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

    def gh(self, data):
        """{status, stdout, stderr} of gh run with data's args, data's token the one its environment
        holds: gh auth token prints that token, else host.stored, else fails."""
        args = data["args"]
        token = data["token"] or self.stored
        if args == ["auth", "token"] and token:
            return {"status": 0, "stdout": f"{token}\n", "stderr": ""}
        if args == ["auth", "token"]:
            return {"status": 1, "stdout": "", "stderr": "no oauth token found for github.com\n"}
        return {"status": 1, "stdout": "", "stderr": f"stub gh: unknown command: {' '.join(args)}\n"}

    def assignees(self, repo, number, data, add):
        """POST and DELETE /repos/<repo>/issues/<n>/assignees: adds or removes data's logins."""
        entry = self.issues[repo][number]
        held = [held["login"] for held in entry["assignees"]]
        logins = held + [login for login in data["assignees"] if login not in held] if add \
            else [login for login in held if login not in data["assignees"]]
        entry["assignees"] = [user(login) for login in logins]
        if number in self.pulls.get(repo, {}):
            self.pulls[repo][number]["assignees"] = entry["assignees"]
        return (201 if add else 200), entry

    def env(self, token="token"):
        config, cache, gh = self.xdg / "config", self.xdg / "cache", self.xdg / "gh"
        for folder in (config, cache, gh):
            folder.mkdir(exist_ok=True)
        return {"EPICYCLE_GITHUB_API": self.url, "GH_TOKEN": token, "XDG_CONFIG_HOME": str(config),
                "XDG_CACHE_HOME": str(cache), "GH_CONFIG_DIR": str(gh)}

    def app_env(self, number=1):
        """The environment naming the app numbered number by its ID and the throwaway key's text."""
        return {"EPICYCLE_APP": str(number), "EPICYCLE_APP_KEY": app_key()}

    def app(self, number=1, slug="agents", owner="alice", installed=(), expires=3600, bot=4100):
        """The agents' app numbered number: GET /app answers its slug and owner, GET /users/<slug>[bot] its
        bot, numbered bot; each repo of installed answers its installation, one per owner, whose POST of
        access_tokens mints a token expiring expires seconds after now. installed=True installs it on each
        repo the stub serves, and on each repo added later."""
        self.answers["/app"] = {"id": number, "slug": slug, "owner": user(owner)}
        self.bot_app(slug, owner, number)
        self.answers[f"/users/{slug}%5Bbot%5D"] = {"login": f"{slug}[bot]", "id": bot, "type": "Bot"}
        self.bot = f"{slug}[bot]"
        for path in [path for path in self.answers if re.fullmatch(r"/repos/[^/]+/[^/]+/installation", path)]:
            del self.answers[path]
        self.everywhere = installed is True
        if installed is True:
            installed = [path[len("/repos/"):] for path in self.answers if re.fullmatch(r"/repos/[^/]+/[^/]+", path)]
        self.installations, self.expires = {}, expires
        for account in sorted({repo.split("/")[0] for repo in installed}):
            self.installation(account)
        for repo in installed:
            self.install(repo)

    def installation(self, account):
        """The app's installation on account, whose POST of access_tokens mints a token expiring
        self.expires seconds after now."""
        number = 100 + len(self.installations)
        self.installations[account] = {"id": number, "account": user(account), "app_slug": self.answers["/app"]["slug"]}
        self.server.posts[f"/app/installations/{number}/access_tokens"] = lambda data: self.mint(self.expires, account)

    def install(self, repo):
        """The installation of the app on repo's owner covering repo."""
        account = repo.split("/")[0]
        if account not in self.installations:
            self.installation(account)
        self.answers[f"/repos/{repo}/installation"] = self.installations[account]

    def conversion(self, code, number, slug, pem, owner=None):
        """POST /app-manifests/<code>/conversions: the app the manifest flow created, numbered number, with
        its slug, key's text pem and owner (default: the token's login)."""
        self.server.posts[f"/app-manifests/{code}/conversions"] = lambda data: (201, {
            "id": number, "slug": slug, "name": slug, "pem": pem, "owner": user(owner or self.login),
            "html_url": f"https://github.com/apps/{slug}"})

    def bot_app(self, slug, owner, number=2):
        """GET /apps/<slug>: the app of slug, owned by owner."""
        self.answers[f"/apps/{slug}"] = {"id": number, "slug": slug, "owner": user(owner)}

    def git_remote(self, repo, path):
        """Serves the bare repo at path as git_url/<repo>.git."""
        self.remotes[repo] = Path(path)

    def serve_git(self, handler):
        """Answers a git smart HTTP request through git http-backend; a push's requests take a Basic
        password among self.minted, else 401."""
        path, _, query = handler.path.partition("?")
        auth = handler.headers.get("Authorization")
        self.git_requests.append((handler.command, handler.path, auth))
        match = re.fullmatch(r"([^/]+/[^/]+)\.git(/.*)", path[len(GIT):])
        remote = self.remotes.get(match.group(1)) if match else None
        body = handler.rfile.read(int(handler.headers.get("Content-Length", 0)))
        if remote is None:
            handler.answer(404, {"message": "Not Found"})
            return
        password = None
        if auth and auth.startswith("Basic "):
            password = base64.b64decode(auth[len("Basic "):]).decode().partition(":")[2]
        if "git-receive-pack" in handler.path and password not in self.minted:
            handler.send_response(401)
            handler.send_header("WWW-Authenticate", 'Basic realm="stub"')
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_PROJECT_ROOT=str(remote.parent), GIT_HTTP_EXPORT_ALL="1", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=str(GITCONFIG), PATH_INFO="/" + remote.name + match.group(2),
                   QUERY_STRING=query, REQUEST_METHOD=handler.command, REMOTE_USER="stub", REMOTE_ADDR="127.0.0.1",
                   CONTENT_TYPE=handler.headers.get("Content-Type", ""), CONTENT_LENGTH=str(len(body)),
                   HTTP_CONTENT_ENCODING=handler.headers.get("Content-Encoding", ""))
        run = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True)
        head, _, answer = run.stdout.partition(b"\r\n\r\n")
        headers = [line.partition(":") for line in head.decode().split("\r\n") if line]
        status = next((int(value.split()[0]) for key, _, value in headers if key.lower() == "status"), 200)
        handler.send_response(status)
        for key, _, value in headers:
            if key.lower() != "status":
                handler.send_header(key, value.strip())
        handler.send_header("Content-Length", str(len(answer)))
        handler.end_headers()
        handler.wfile.write(answer)

    def mint(self, expires, account=None):
        """POST /app/installations/<id>/access_tokens: the next token of the installation on account,
        expiring expires seconds after now."""
        now = datetime.datetime.strptime(self.now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc) \
            if self.now else datetime.datetime.now(datetime.timezone.utc)
        self.minted.append(f"ghs_minted{len(self.minted) + 1}")
        self.minted_for[self.minted[-1]] = account
        stamp = (now + datetime.timedelta(seconds=expires)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return 201, {"token": self.minted[-1], "expires_at": stamp}

    def issue(self, repo, number, author, title="", body="", assignees=(), milestone=None, state="open",
              created=None):
        """An issue, created and stamped at created (default: now, else 2026-01-01), its body unedited;
        milestone names the title of one of repo's milestones, or any title."""
        self.edits.pop((repo, number), None)
        number_of = next((m["number"] for m in self.milestones.get(repo, ()) if m["title"] == milestone), 0)
        created = created or self.now or "2026-01-01T00:00:00Z"
        entry = self.answers[f"/repos/{repo}/issues/{number}"] = {
            "number": number, "title": title, "body": body, "state": state, "user": user(author),
            "assignees": [user(login) for login in assignees], "labels": [], "comments": 0,
            "milestone": {"title": milestone, "number": number_of} if milestone else None,
            "created_at": created, "updated_at": created, "repository_url": f"{self.url}/repos/{repo}",
            "id": self.ids.setdefault((repo, number), 1000 + len(self.ids)),
            "author_association": self.associated(repo, author)}
        self.issues.setdefault(repo, {})[number] = entry
        comments = f"/repos/{repo}/issues/{number}/comments"
        self.answers.setdefault(comments, [])
        self.server.posts[comments] = lambda data: self.post_comment(repo, number, data)
        self.server.posts[f"/repos/{repo}/issues/{number}/sub_issues"] = lambda data: self.add_sub(repo, number, data)
        self.server.patches[f"/repos/{repo}/issues/{number}/sub_issues/priority"] = \
            lambda data: self.move_sub(repo, number, data)
        self.server.deletes[f"/repos/{repo}/issues/{number}/sub_issue"] = lambda data: self.remove_sub(repo, number, data)
        self.answers.setdefault(f"/repos/{repo}/issues/{number}/events", [])
        assignees = f"/repos/{repo}/issues/{number}/assignees"
        self.server.posts[assignees] = lambda data: self.assignees(repo, number, data, True)
        self.server.deletes[assignees] = lambda data: self.assignees(repo, number, data, False)

    def set_status(self, repo, number, name="Backlog", refused=False):
        """Gives issue repo#number the status name; refused: each write of its status answers 422."""
        self.edit(repo, number, status={"name": name})
        path = f"/repos/{repo}/issues/{number}"
        (self.server.status_refused.add if refused else self.server.status_refused.discard)(path)

    def status_name(self, repo, number):
        return self.answers[f"/repos/{repo}/issues/{number}"]["status"]["name"]

    def listed_issues(self, repo, params):
        """repo's PRs and issues in the state (default open), of the milestone number and stamped
        at or after the since params name; by number, highest first, or by stamp with sort=updated."""
        state = params.get("state", "open")
        found = [entry for _, entry in sorted(self.issues.get(repo, {}).items(), reverse=True)
                 if state in ("all", entry["state"]) and entry["updated_at"] >= params.get("since", "")
                 and ("milestone" not in params
                      or str((entry["milestone"] or {}).get("number")) == params["milestone"])]
        if params.get("sort") == "updated":
            found.sort(key=lambda entry: entry["updated_at"], reverse=params.get("direction") != "asc")
        return found

    def edit(self, repo, number, time=None, editor=None, **fields):
        """Sets fields of the PR or issue, its pulls entry too, and stamps it at time (default:
        now, else 2026-01-01); merged=True merges a PR; a body edit is editor's (default: the token's
        login)."""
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
            pull.update({name: value for name, value in fields.items() if name in pull}, updated_at=time)

    def record(self, repo, number, body, time, editor):
        """Records editor's body edit at time; the first records the original body too, its author's,
        as GitHub does. GraphQL names a bot editor without [bot]."""
        entry = self.issues[repo][number]
        edits = self.edits.setdefault((repo, number), [])

        def actor(login):
            bot = login.endswith("[bot]")
            return {"login": login.removesuffix("[bot]"), "__typename": "Bot" if bot else "User"}

        if not edits:
            edits.append({"editedAt": entry["created_at"], "diff": entry["body"], "editor": actor(entry["user"]["login"])})
        edits.insert(0, {"editedAt": time, "diff": body, "editor": actor(editor)})

    def graphql(self, data):
        """POST /graphql: a mutation marking a PR ready or returning it to draft, by its node id, refused
        where the repo refuses drafts; else the body and a page of body edits of the item the variables
        name, after the cursor after."""
        if self.rate_limited:
            self.rate_limited -= 1
            return 200, {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}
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
        return 200, {"data": {"repository": {"issueOrPullRequest": {
            "body": entry["body"], "userContentEdits": {
                "nodes": edits[start:end], "pageInfo": {"hasNextPage": end < len(edits), "endCursor": str(end)}}}}}}

    def mutation(self, data):
        """POST /graphql of markPullRequestReadyForReview or convertPullRequestToDraft."""
        draft = "convertPullRequestToDraft" in data["query"]
        found = self.nodes.get(data["variables"].get("id"))
        if found is None:
            return 200, {"data": None, "errors": [{"type": "NOT_FOUND", "message": "Could not resolve to a node"}]}
        repo, number = found
        if draft and repo in self.no_drafts:
            return 200, {"data": None, "errors": [{"message": "Draft pull requests are not supported in this "
                                                              "repository."}]}
        self.pulls[repo][number]["draft"] = self.issues[repo][number]["draft"] = draft
        name = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
        return 200, {"data": {name: {"pullRequest": {"isDraft": draft}}}}

    def stamp(self, repo, number, time):
        """Stamps the item at time, where that is later than its stamp."""
        for entry in (self.issues[repo][number], self.pulls.get(repo, {}).get(number)):
            if entry is not None and entry.get("updated_at", "") < time:
                entry["updated_at"] = time

    def event(self, repo, number, kind, time=None, actor=None, assigner=None, assignee=None, **fields):
        """An event of the item by actor (default: the login the current write acts as), stamping it:
        closed, reopened, merged, assigned, renamed, …. An assignment by assigner (default: actor)
        of the login assignee (default: the assigner) answers as GitHub does: its actor the assignee."""
        time = time or self.now
        doer = user(assigner or actor or self.actor())
        if kind in ("assigned", "unassigned"):
            assignee = user(assignee) if assignee else doer
            fields.update(assigner=doer, assignee=assignee)
            doer = assignee
        self.answers[f"/repos/{repo}/issues/{number}/events"].append(
            {"event": kind, "created_at": time, "actor": doer, **fields})
        self.stamp(repo, number, time)

    def pull(self, repo, number, author, base="main", head="feature", head_repo=None, draft=False, merged=False,
             sha=None, merge_commit=None, **fields):
        """A PR; head_repo names the repo of a fork's head (default: repo); a merged PR is closed, its
        merge_commit_sha merge_commit. Its head commit sha (default: one of the PR's own) is committed at
        its creation, with no checks and no workflow file."""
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
            "number": number, "node_id": node, "draft": draft, "base": {"ref": base, "repo": {"full_name": repo}},
            "head": {"ref": head, "sha": sha, "repo": {"full_name": head_repo or repo}}, "merged_at": merged_at,
            "merge_commit_sha": merge_commit,
            **{name: entry[name] for name in ("state", "title", "body", "user", "assignees", "milestone",
                                              "created_at", "updated_at", "author_association")}}
        self.answers.setdefault(f"/repos/{repo}/pulls/{number}/reviews", [])
        self.answers.setdefault(f"/repos/{repo}/pulls/{number}/comments", [])
        requested = f"/repos/{repo}/pulls/{number}/requested_reviewers"
        self.answers[requested] = {"users": [], "teams": []}
        self.server.posts[requested] = lambda data: self.request_review(repo, number, data)
        self.commit(repo, sha, entry["created_at"])

    def request_review(self, repo, number, data):
        """POST /repos/<repo>/pulls/<n>/requested_reviewers: adds data's logins, refusing the PR's
        author 422 as GitHub does."""
        pull = self.pulls[repo][number]
        if pull["user"]["login"] in data.get("reviewers", ()):
            return 422, {"message": "Review cannot be requested from pull request author."}
        held = self.answers[f"/repos/{repo}/pulls/{number}/requested_reviewers"]["users"]
        held += [user(login) for login in data.get("reviewers", ()) if user(login) not in held]
        pull["requested_reviewers"] = held
        return 201, pull

    def reviewers(self, repo, number):
        """The logins of the PR's pending review requests."""
        return [held["login"] for held in self.answers[f"/repos/{repo}/pulls/{number}/requested_reviewers"]["users"]]

    def commit(self, repo, sha, time, workflows=None):
        """A commit at time with no checks; workflows, where given, are the files of
        .github/workflows at every head of repo: names, or a dict of name -> text, each file's
        contents answered."""
        self.answers[f"/repos/{repo}/commits/{sha}"] = {"sha": sha, "commit": {"committer": {"date": time}}}
        self.answers.setdefault(f"/repos/{repo}/commits/{sha}/check-runs", {"total_count": 0, "check_runs": []})
        self.answers.setdefault(f"/repos/{repo}/commits/{sha}/status", {"state": "pending", "statuses": []})
        if workflows is not None:
            self.answers[f"/repos/{repo}/contents/.github/workflows"] = [
                {"name": name, "path": f".github/workflows/{name}", "type": "file"} for name in workflows]
            for name, text in (workflows.items() if isinstance(workflows, dict) else ()):
                self.answers[f"/repos/{repo}/contents/.github/workflows/{name}"] = {
                    "name": name, "path": f".github/workflows/{name}", "type": "file", "encoding": "base64",
                    "content": base64.b64encode(text.encode()).decode()}

    def push(self, repo, number, sha, pusher, time=None):
        """pusher's push of the commit sha as the PR's new head at time (default: now), stamping the PR."""
        time = time or self.now
        self.commit(repo, sha, time)
        self.answers[f"/repos/{repo}/commits/{sha}"].update(author=user(pusher), committer=user(pusher))
        self.pulls[repo][number]["head"]["sha"] = sha
        self.stamp(repo, number, time)

    def check_run(self, repo, sha, name, status="completed", conclusion="success", time=None):
        """Adds or updates the head's check run name."""
        runs = self.answers[f"/repos/{repo}/commits/{sha}/check-runs"]["check_runs"]
        run = next((run for run in runs if run["name"] == name), None)
        if run is None:
            run = {"name": name}
            runs.append(run)
            self.answers[f"/repos/{repo}/commits/{sha}/check-runs"]["total_count"] = len(runs)
        run.update(status=status, conclusion=conclusion if status == "completed" else None,
                   completed_at=(time or self.now) if status == "completed" else None)

    def status(self, repo, sha, context, state, time=None):
        """Sets the head's commit status of context: pending, success, failure or error."""
        statuses = self.answers[f"/repos/{repo}/commits/{sha}/status"]["statuses"]
        statuses[:] = [status for status in statuses if status["context"] != context]
        statuses.append({"context": context, "state": state, "updated_at": time or self.now})

    def required(self, repo, branch, ruleset=(), protection=(), protection_checks=()):
        """The status checks branch requires: ruleset's contexts by a ruleset rule, protection's by
        its branch protection's contexts, protection_checks' by its checks. Each answer's path holds
        branch percent-encoded, a / included."""
        quoted = urllib.parse.quote(branch, safe="")
        self.answers[f"/repos/{repo}/rules/branches/{quoted}"] = [
            {"type": "pull_request", "parameters": {}},
            {"type": "required_status_checks",
             "parameters": {"required_status_checks": [{"context": name} for name in ruleset]}}]
        self.answers[f"/repos/{repo}/branches/{quoted}"] = {
            "name": branch, "protected": bool(protection or protection_checks),
            "protection": {"required_status_checks": {
                "contexts": list(protection), "checks": [{"context": name, "app_id": None}
                                                         for name in protection_checks]}}}

    def settings(self, repo, branch="main", sha="f" * 40, merged=True, reported=(), rules=(), bypass=(),
                 protection=None, limits=(ADMIN_ROLE,), approval=APPROVAL, limit_rules=(), limit_enforcement="active",
                 actions_approve=False, workflow_permissions="read", **fields):
        """repo's settings, the kit's where unnamed: fields override the repo answer's, None leaving
        one out; branch, the default; merged numbers the PR last merged into it (True: after the repo's
        items; None: none), its head sha reporting the check runs reported, each required by ruleset 1;
        rules, further rule types of ruleset 1, whose bypass list is bypass (None: left out of its
        answer); limits, the bypass list of ruleset 0, agent limits (None: no such ruleset), which a
        POST's numbering leaves out: its pull_request rule's parameters approval (None: no such rule),
        then its further rule types limit_rules, given on the branch while limit_enforcement is active;
        protection, overriding fields of the branch's protection answer, False for an unprotected branch;
        actions_approve, whether its Actions approve pull requests, its workflows' default token
        workflow_permissions, read or write. A POST of a ruleset creates it, its rules given on the default
        branch; a PUT of the Actions workflow permissions sets the fields it holds."""
        answer = self.answers[f"/repos/{repo}"]
        answer.update(default_branch=branch, allow_merge_commit=True, allow_squash_merge=False,
                      allow_rebase_merge=False, allow_auto_merge=False, delete_branch_on_merge=True, has_issues=True)
        self.server.posts[f"/repos/{repo}/rulesets"] = lambda data: self.create_ruleset(repo, data)
        self.answers[f"/repos/{repo}/rulesets"] = lambda params: [
            {field: entry[field] for field in ("id", "name", "source_type", "enforcement", "target") if field in entry}
            for entry in self.rulesets(repo)
            if params.get("includes_parents") != "false" or entry["source_type"] == "Repository"]
        answer.update(fields)
        for name in [name for name, value in answer.items() if value is None]:
            del answer[name]
        workflow = f"/repos/{repo}/actions/permissions/workflow"
        self.answers[workflow] = {"default_workflow_permissions": workflow_permissions,
                                  "can_approve_pull_request_reviews": actions_approve}
        self.server.puts[workflow] = lambda data: self.update_workflow(workflow, data)
        quoted = urllib.parse.quote(branch, safe="")
        limit = [] if approval is None else [{"type": "pull_request", "parameters": dict(approval)}]
        limit += [{"type": kind} for kind in limit_rules]
        self.answers[f"/repos/{repo}/rules/branches/{quoted}"] = [
            {"type": kind, "parameters": {}, "ruleset_id": 1} for kind in rules] + [
            {"type": rule["type"], "parameters": rule.get("parameters", {}), "ruleset_id": 0} for rule in limit
            if limits is not None and limit_enforcement == "active"] + [
            {"type": "required_status_checks", "ruleset_id": 1,
             "parameters": {"required_status_checks": [{"context": name} for name in reported]}}]
        self.answers[f"/repos/{repo}/rulesets/1"] = {"id": 1, "source_type": "Repository", **({} if bypass is None else {
            "bypass_actors": [{"actor_type": actor, "bypass_mode": "always"} for actor in bypass]})}
        self.answers.pop(f"/repos/{repo}/rulesets/0", None)
        if limits is not None:
            self.answers[f"/repos/{repo}/rulesets/0"] = {
                "id": 0, "name": "agent limits", "source_type": "Repository", "enforcement": limit_enforcement,
                "target": "branch", "bypass_actors": list(limits), "rules": limit,
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}}
            self.server.puts[f"/repos/{repo}/rulesets/0"] = lambda data: self.update_ruleset(repo, 0, data)
        self.answers[f"/repos/{repo}/branches/{quoted}"] = {"name": branch, "protected": True,
                                                            "protection": {"required_status_checks": {"contexts": []}}}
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
            "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False},
            "enforce_admins": {"enabled": True}, **(protection or {})}
        for name in [name for name, value in self.answers[path].items() if value is None]:
            del self.answers[path][name]

    def update_workflow(self, path, data):
        """PUT /repos/<repo>/actions/permissions/workflow: sets the fields data holds; 204."""
        self.answers[path].update(data)
        return 204, None

    def rulesets(self, repo):
        """repo's ruleset answers, by id."""
        prefix = f"/repos/{repo}/rulesets/"
        return sorted((entry for path, entry in self.answers.items() if path.startswith(prefix)),
                      key=lambda entry: entry["id"])

    def org_ruleset(self, repo, name):
        """A ruleset of repo's organization named name, giving no rule; its repo path refuses a PUT."""
        number = 1 + max((entry["id"] for entry in self.rulesets(repo)), default=0)
        self.answers[f"/repos/{repo}/rulesets/{number}"] = {
            "id": number, "name": name, "source_type": "Organization", "enforcement": "active", "target": "branch",
            "bypass_actors": [], "conditions": {}, "rules": []}

    def create_ruleset(self, repo, data):
        """POST /repos/<repo>/rulesets: a ruleset numbered after repo's, its rules given on the default
        branch while it is active and includes it; 422 for a name another of the repo's own rulesets
        holds, as GitHub answers."""
        if any(entry.get("name") == data.get("name") for entry in self.rulesets(repo)
               if entry["source_type"] == "Repository"):
            return 422, {"message": "Validation Failed", "errors": ["Name must be unique"]}
        number = 1 + max((entry["id"] for entry in self.rulesets(repo)), default=0)
        self.server.puts[f"/repos/{repo}/rulesets/{number}"] = lambda data: self.update_ruleset(repo, number, data)
        return self.update_ruleset(repo, number, data, 201)

    def update_ruleset(self, repo, number, data, status=200):
        """PUT /repos/<repo>/rulesets/<id>: replaces the ruleset, its rules given on the default branch
        while it is an active branch ruleset including it."""
        self.answers[f"/repos/{repo}/rulesets/{number}"] = dict(data, id=number, source_type="Repository")
        branch = urllib.parse.quote(self.answers[f"/repos/{repo}"]["default_branch"], safe="")
        path = f"/repos/{repo}/rules/branches/{branch}"
        include = ((data.get("conditions") or {}).get("ref_name") or {}).get("include") or ()
        given = data.get("enforcement") == "active" and data.get("target") == "branch" \
            and ("~DEFAULT_BRANCH" in include or "~ALL" in include)
        self.answers[path] = [rule for rule in self.answers[path] if rule.get("ruleset_id") != number] + [
            {"type": rule["type"], "parameters": rule.get("parameters", {}), "ruleset_id": number}
            for rule in data["rules"] if given]
        return status, dict(data, id=number, source_type="Repository")

    def listed_pulls(self, repo, params):
        """repo's PRs in the state (default open) and of the head (owner:branch) and base params name."""
        state = params.get("state", "open")
        return [entry for _, entry in sorted(self.pulls.get(repo, {}).items(), reverse=True)
                if state in ("all", entry["state"]) and params.get("base", entry["base"]["ref"]) == entry["base"]["ref"]
                and ("head" not in params or params["head"] == f"{entry['head']['repo']['full_name'].split('/')[0]}:"
                     f"{entry['head']['ref']}")]

    def milestone(self, repo, number, title, description="", state="open"):
        self.milestones.setdefault(repo, []).append(
            {"number": number, "title": title, "description": description, "state": state})

    def sub_issues(self, repo, number, *refs):
        """The sub-issues of repo#number: refs, each (owner/repo, number), in order."""
        self.subs[(repo, number)] = list(refs)
        self.answers[f"/repos/{repo}/issues/{number}/sub_issues"] = lambda params: [
            self.answers[f"/repos/{other}/issues/{n}"] for other, n in self.subs[(repo, number)]]

    def sub_ref(self, data):
        """The (repo, number) of the issue whose id data's sub_issue_id names; None for none."""
        return next((ref for ref, held in self.ids.items() if held == data.get("sub_issue_id")), None)

    def add_sub(self, repo, number, data):
        """POST /repos/<repo>/issues/<n>/sub_issues: adds the issue sub_issue_id names last; 422 for an
        unknown id or one already listed."""
        ref = self.sub_ref(data)
        if ref is None or ref in self.subs.get((repo, number), ()):
            return 422, {"message": "Validation Failed"}
        if (repo, number) not in self.subs:
            self.sub_issues(repo, number)
        self.subs[(repo, number)].append(ref)
        return 201, self.issues[repo][number]

    def move_sub(self, repo, number, data):
        """PATCH /repos/<repo>/issues/<n>/sub_issues/priority: moves the sub-issue sub_issue_id names
        ahead of before_id's, or after after_id's; 422 for an id it lacks."""
        subs = self.subs.get((repo, number), [])
        ref = self.sub_ref(data)
        anchor = self.sub_ref({"sub_issue_id": data.get("before_id", data.get("after_id"))})
        if ref not in subs or anchor not in subs:
            return 422, {"message": "Validation Failed"}
        subs.remove(ref)
        subs.insert(subs.index(anchor) + ("after_id" in data), ref)
        return 200, self.issues[repo][number]

    def remove_sub(self, repo, number, data):
        """DELETE /repos/<repo>/issues/<n>/sub_issue: removes the sub-issue sub_issue_id names; 404 for
        one it lacks."""
        ref = self.sub_ref(data)
        if ref not in self.subs.get((repo, number), ()):
            return 404, {"message": "Not Found"}
        self.subs[(repo, number)].remove(ref)
        return 200, self.issues[repo][number]

    def post_comment(self, repo, number, data):
        """POST /repos/<repo>/issues/<n>/comments: a comment of the login the write acts as, at now."""
        self.comment(repo, number, self.actor(), data["body"], self.now or "2026-01-01T00:00:00Z")
        return 201, self.answers[f"/repos/{repo}/issues/{number}/comments"][-1]

    def repo(self, repo, private=False, default="main", fork=False, push=True, parent=None):
        """A repo, its default branch default, a fork where fork, a fork of the repo parent where given,
        the token's user writing to it where push, its lists of PRs, issues and milestones answered,
        empty at first, its Actions approving no pull request. A fork answers a POST of merge-upstream
        (merge_upstream)."""
        self.answers[f"/repos/{repo}"] = {"full_name": repo, "private": private, "default_branch": default,
                                          "visibility": "private" if private else "public",
                                          "fork": fork or parent is not None,
                                          "permissions": {"admin": False, "maintain": False, "push": push,
                                                          "pull": True},
                                          **({"parent": {"full_name": parent}} if parent else {})}
        if fork or parent is not None:
            self.server.posts[f"/repos/{repo}/merge-upstream"] = lambda data: self.merge_upstream(repo, data)
        self.answers[f"/repos/{repo}/issues"] = lambda params: self.listed_issues(repo, params)
        self.answers[f"/repos/{repo}/pulls"] = lambda params: self.listed_pulls(repo, params)
        self.server.posts[f"/repos/{repo}/pulls"] = lambda data: self.create_pull(repo, data)
        self.server.posts[f"/repos/{repo}/issues"] = lambda data: self.create_issue(repo, data)
        self.answers[f"/repos/{repo}/milestones"] = lambda params: [
            entry for entry in self.milestones.get(repo, ()) if params.get("state", "open") in ("all", entry["state"])]
        self.answers[f"/repos/{repo}/actions/secrets"] = {"total_count": 0, "secrets": []}
        self.answers[f"/repos/{repo}/environments"] = {"total_count": 0, "environments": []}
        self.answers[f"/repos/{repo}/actions/permissions/workflow"] = {
            "default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}
        if self.everywhere:
            self.install(repo)

    def forkable(self, upstream, fork, unserved=0, held=False, parentless=False):
        """A POST of /repos/<upstream>/forks makes fork, a fork of upstream with its issues off, created
        now, answering 202 its repo answer; its default branch answers the first unserved GETs 404.
        held: the POST answers fork, which the stub serves, as it stands; parentless: the POST's answer
        leaves out the parent."""
        def make(data):
            if not held:
                self.repo(fork, default=self.answers[f"/repos/{upstream}"]["default_branch"], parent=upstream)
                self.answers[f"/repos/{fork}"].update(has_issues=False, created_at=self.now or datetime.datetime.now(
                    datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
                self.served(fork, unserved)
            answer = self.answers[f"/repos/{fork}"]
            return 202, {k: v for k, v in answer.items() if k != "parent"} if parentless else answer
        self.server.posts[f"/repos/{upstream}/forks"] = make

    def served(self, repo, unserved=0):
        """repo's default branch, answering the first unserved GETs 404."""
        default = self.answers[f"/repos/{repo}"]["default_branch"]
        branch = f"/repos/{repo}/branches/{default}"
        self.answers[branch] = {"name": default, "commit": {"sha": "f" * 40}}
        self.server.unserved[branch] = unserved

    def fork_remotes(self, repo, fork, upstream):
        """Has merge-upstream of the fork repo fast-forward a branch of the bare repo fork to the
        bare repo upstream's."""
        self.forks[repo] = Path(fork), Path(upstream)

    def merge_upstream(self, repo, data):
        """POST /repos/<repo>/merge-upstream: fast-forwards data's branch of the fork's bare repo to
        upstream's, as fork_remotes names them; 409 where it cannot."""
        branch = data.get("branch")
        if repo not in self.forks:
            return 200, {"message": "This branch is not behind the upstream", "merge_type": "none"}
        fork, upstream = self.forks[repo]
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(GITCONFIG))
        run = subprocess.run(["git", "push", "-q", str(fork), f"refs/heads/{branch}:refs/heads/{branch}"],
                             cwd=upstream, env=env, capture_output=True, text=True)
        if run.returncode != 0:
            return 409, {"message": "There are merge conflicts"}
        return 200, {"message": f"Successfully fetched and fast-forwarded from upstream {branch}",
                     "merge_type": "fast-forward"}

    def secret(self, repo, name, environment=None):
        """An Actions secret of repo, or of its environment."""
        place = f"/environments/{urllib.parse.quote(environment, safe='')}" if environment else "/actions"
        secrets = self.answers[f"/repos/{repo}{place}/secrets"]
        secrets["secrets"].append({"name": name, "created_at": "2026-01-01T00:00:00Z"})
        secrets["total_count"] = len(secrets["secrets"])

    def environment(self, repo, name, policies=None, protected=False):
        """An environment of repo deploying from any branch; from protected branches where protected;
        from policies alone where given, each (name, type): branch or tag. Its secrets list is empty."""
        policy = None if policies is None and not protected else {
            "protected_branches": protected, "custom_branch_policies": not protected}
        listed = self.answers[f"/repos/{repo}/environments"]
        listed["environments"].append({"id": len(listed["environments"]) + 1, "name": name,
                                       "deployment_branch_policy": policy})
        listed["total_count"] = len(listed["environments"])
        quoted = urllib.parse.quote(name, safe="")
        entries = [{"id": number, "name": rule, "type": kind} for number, (rule, kind) in enumerate(policies or (), 1)]
        self.answers[f"/repos/{repo}/environments/{quoted}/deployment-branch-policies"] = {
            "total_count": len(entries), "branch_policies": entries}
        self.answers[f"/repos/{repo}/environments/{quoted}/secrets"] = {"total_count": 0, "secrets": []}

    def file(self, repo, path, text=""):
        """The file path of repo, at every ref."""
        self.answers[f"/repos/{repo}/contents/{path}"] = {
            "name": path.rpartition("/")[2], "path": path, "type": "file", "encoding": "base64",
            "content": base64.b64encode(text.encode()).decode()}

    def between(self, path, action):
        """Runs action once before the next PATCH of path applies."""
        self.server.between.setdefault(path, []).append(action)

    def meet(self, path, count=2, timeout=5):
        """Holds each of the next count GETs of path until all have come, or for timeout seconds;
        serves each request in a thread of its own from then on."""
        self.server.threaded = True
        self.server.meetings[path] = [threading.Barrier(count, timeout=timeout), count]

    def after_read(self, path, action):
        """Runs action once after the next GET of path."""
        self.server.after.setdefault(path, []).append(action)

    def comment(self, repo, number, author, body, time):
        """A comment, stamping the item; a PATCH of /repos/<repo>/issues/comments/<id> rewrites it."""
        self.comment_ids += 1
        entry = {"id": self.comment_ids, "user": user(author), "body": body, "created_at": time,
                 "author_association": self.associated(repo, author)}
        self.answers[f"/repos/{repo}/issues/{number}/comments"].append(entry)
        self.answers[f"/repos/{repo}/issues/comments/{self.comment_ids}"] = entry
        self.stamp(repo, number, time)

    def review(self, repo, number, author, body, time, state="COMMENTED"):
        """A review, stamping the PR."""
        self.answers[f"/repos/{repo}/pulls/{number}/reviews"].append(
            {"user": user(author), "body": body, "submitted_at": time, "state": state,
             "author_association": self.associated(repo, author)})
        self.stamp(repo, number, time)

    def review_comment(self, repo, number, author, body, time, path="file.py", line=1):
        """An inline review comment, stamping the PR."""
        self.answers[f"/repos/{repo}/pulls/{number}/comments"].append(
            {"user": user(author), "body": body, "created_at": time, "path": path, "line": line,
             "author_association": self.associated(repo, author)})
        self.stamp(repo, number, time)

    def association(self, repo, login, value):
        """value: OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, …"""
        self.associations[(repo, login)] = value

    def associated(self, repo, login):
        return self.associations.get((repo, login), "NONE")

    def permission(self, repo, login, role):
        """role: admin, maintain, write, triage, read or none."""
        legacy = {"maintain": "write", "triage": "read"}.get(role, role)
        self.answers[f"/repos/{repo}/collaborators/{login}/permission"] = {"permission": legacy, "role_name": role}

    def permission_requests(self, repo, login):
        return sum(path == f"/repos/{repo}/collaborators/{login}/permission" for path in self.requests)
