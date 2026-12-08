"""A stub of GitHub's REST API on 127.0.0.1 for the tests of the provider seam.

Usage: with HostStub() as host: host.issue("owner/repo", 7, "alice", ...); then run epc with
host.env(), and with host.cli(folder) for a stub gh. host.requests holds each GET's path,
host.writes each PATCH's, POST's and DELETE's (path, data);
host.down() answers every request 503 until host.down(False); host.refuse(path, status) answers
each POST and PATCH of path status until host.refuse(path, None).

Environment: none.
"""

import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

# Entries per page where a request names no per_page.
PAGE = 30


def user(login):
    return {"login": login}


class Handler(BaseHTTPRequestHandler):
    """Answers a GET with server.answers[path], a callable's called with the query: a list paged
    by per_page and page with a Link header, any other value whole; 404 for a path it lacks. A
    PATCH updates the answer at its path through server.patch; a POST answers server.posts[path]
    called with its data, (status, answer); a DELETE answers server.deletes[path] alike.
    server.after[path] runs once after the next GET of
    path; server.down answers 503; server.refused[path] answers a POST or PATCH of path its status."""

    def unavailable(self):
        if self.server.down:
            self.send_response(503)
            self.end_headers()
        return self.server.down

    def do_GET(self):
        self.server.requests.append(self.path)
        if self.unavailable():
            return
        path, _, query = self.path.partition("?")
        params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}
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
                link = f'<http://127.0.0.1:{self.server.server_port}{path}?{following}>; rel="next"'
            data = data[(page - 1) * size:page * size]
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if link:
            self.send_header("Link", link)
        self.end_headers()
        self.wfile.write(body)
        for action in self.server.after.pop(path, ()):
            action()

    def do_PATCH(self):
        path = self.path.partition("?")[0]
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.unavailable():
            return
        self.server.writes.append((path, data))
        if path in self.server.refused:
            self.answer(self.server.refused[path], {"message": "refused"})
            return
        if path not in self.server.answers:
            self.send_response(404)
            self.end_headers()
            return
        self.server.patch(path, data)
        self.answer(200, self.server.answers[path])

    def do_POST(self):
        path = self.path.partition("?")[0]
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.unavailable():
            return
        self.server.writes.append((path, data))
        if path in self.server.refused:
            self.answer(self.server.refused[path], {"message": "refused"})
        elif path not in self.server.posts:
            self.send_response(404)
            self.end_headers()
        else:
            self.answer(*self.server.posts[path](data))

    def do_DELETE(self):
        path = self.path.partition("?")[0]
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.unavailable():
            return
        self.server.writes.append((path, data))
        if path not in self.server.deletes:
            self.send_response(404)
            self.end_headers()
        else:
            self.answer(*self.server.deletes[path](data))

    def answer(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class HostStub:
    """The stub server and builders of its answers, each in GitHub's shape."""

    def __init__(self):
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.server.answers, self.server.requests, self.server.writes, self.server.after = {}, [], [], {}
        self.server.down, self.server.posts, self.server.refused, self.server.deletes = False, {}, {}, {}
        self.server.patch = self.patch
        self.answers, self.requests, self.writes = self.server.answers, self.server.requests, self.server.writes
        self.milestones, self.issues, self.pulls = {}, {}, {}
        # Repos refusing a draft PR, as GitHub does a private repo on a free plan.
        self.no_drafts = set()
        # The login of the token, author of each PR the API makes; a login ending in [bot] is a bot's.
        self.login = "alice"
        self.answers["/user"] = lambda params: {"login": self.login,
                                                "type": "Bot" if self.login.endswith("[bot]") else "User"}
        self.server.posts["/stub/gh"] = lambda args: (200, self.gh(args))
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def down(self, down=True):
        """Answers every request 503 while down."""
        self.server.down = down

    def refuse(self, path, status=500):
        """Answers each POST and PATCH of path status; None answers them again."""
        if status is None:
            self.server.refused.pop(path, None)
        else:
            self.server.refused[path] = status

    def patch(self, path, data):
        """Updates the entry at path with data, a milestone number taking that milestone, a PR's
        base branch its base; an issues entry of a PR updates its pulls entry too."""
        if "/pulls/" in path and "base" in data:
            data = dict(data, base=dict(self.answers[path]["base"], ref=data["base"]))
        repo, _, rest = path.removeprefix("/repos/").rpartition("/issues/")
        if "milestone" in data and rest.isdigit():
            found = next((m for m in self.milestones.get(repo, ()) if m["number"] == data["milestone"]), None)
            data = dict(data, milestone={"title": found["title"], "number": found["number"]} if found else None)
        self.answers[path].update(data)
        pull = self.pulls.get(repo, {}).get(int(rest)) if rest.isdigit() else None
        if pull is not None:
            pull.update({name: value for name, value in data.items() if name in pull})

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
        self.pull(repo, number, self.login, base=data["base"], head=data["head"], draft=bool(data.get("draft")),
                  title=data.get("title", ""), body=data.get("body", ""))
        return 201, self.pulls[repo][number]

    def cli(self, folder):
        """Writes folder/gh, a stub gh asking this stub; the PATH holding it."""
        gh = folder / "gh"
        gh.write_text(f"""#!{sys.executable}
import json, os, sys, urllib.request
request = urllib.request.Request(os.environ["EPICYCLE_GITHUB_API"] + "/stub/gh", method="POST",
                                 data=json.dumps(sys.argv[1:]).encode())
with urllib.request.urlopen(request) as response:
    answer = json.load(response)
sys.stdout.write(answer["stdout"])
sys.stderr.write(answer["stderr"])
sys.exit(answer["status"])
""")
        gh.chmod(0o755)
        return f"{folder}:{os.environ.get('PATH', '')}"

    def gh(self, args):
        """{status, stdout, stderr} of gh run with args: gh pr ready --undo <n> --repo <repo>
        drafts the PR, refused where the repo refuses drafts."""
        if args[:3] == ["pr", "ready", "--undo"] and args[4:5] == ["--repo"]:
            repo, number = args[5], int(args[3])
            if repo in self.no_drafts:
                return {"status": 1, "stdout": "", "stderr": "GraphQL: Draft pull requests are not supported in "
                                                             "this repository. (convertPullRequestToDraft)\n"}
            self.pulls[repo][number]["draft"] = self.issues[repo][number]["draft"] = True
            return {"status": 0, "stdout": f"Pull request {repo}#{number} is converted to \"draft\"\n", "stderr": ""}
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
        return {"EPICYCLE_GITHUB_API": self.url, "GH_TOKEN": token}

    def issue(self, repo, number, author, title="", body="", assignees=(), milestone=None, state="open",
              created="2026-01-01T00:00:00Z"):
        """An issue; milestone names the title of one of repo's milestones, or any title."""
        number_of = next((m["number"] for m in self.milestones.get(repo, ()) if m["title"] == milestone), 0)
        entry = self.answers[f"/repos/{repo}/issues/{number}"] = {
            "number": number, "title": title, "body": body, "state": state, "user": user(author),
            "assignees": [user(login) for login in assignees], "labels": [], "comments": 0,
            "milestone": {"title": milestone, "number": number_of} if milestone else None,
            "created_at": created, "updated_at": "2026-01-01T00:00:00Z", "repository_url": f"{self.url}/repos/{repo}"}
        self.issues.setdefault(repo, {})[number] = entry
        self.answers.setdefault(f"/repos/{repo}/issues/{number}/comments", [])
        assignees = f"/repos/{repo}/issues/{number}/assignees"
        self.server.posts[assignees] = lambda data: self.assignees(repo, number, data, True)
        self.server.deletes[assignees] = lambda data: self.assignees(repo, number, data, False)

    def listed_issues(self, repo, params):
        """repo's PRs and issues in the state (default open) and of the milestone number params name."""
        state = params.get("state", "open")
        return [entry for _, entry in sorted(self.issues.get(repo, {}).items(), reverse=True)
                if state in ("all", entry["state"])
                and ("milestone" not in params or str((entry["milestone"] or {}).get("number")) == params["milestone"])]

    def pull(self, repo, number, author, base="main", head="feature", head_repo=None, draft=False, merged=False,
             **fields):
        """A PR; head_repo names the repo of a fork's head (default: repo); a merged PR is closed."""
        if merged:
            fields["state"] = "closed"
        self.issue(repo, number, author, **fields)
        entry = self.answers[f"/repos/{repo}/issues/{number}"]
        merged_at = "2026-01-02T00:00:00Z" if merged else None
        entry.update(pull_request={"merged_at": merged_at}, draft=draft)
        self.answers[f"/repos/{repo}/pulls/{number}"] = self.pulls.setdefault(repo, {})[number] = {
            "number": number, "draft": draft, "base": {"ref": base, "repo": {"full_name": repo}},
            "head": {"ref": head, "repo": {"full_name": head_repo or repo}}, "merged_at": merged_at,
            **{name: entry[name] for name in ("state", "title", "body", "user", "assignees", "milestone",
                                                       "created_at")}}
        self.answers.setdefault(f"/repos/{repo}/pulls/{number}/reviews", [])
        self.answers.setdefault(f"/repos/{repo}/pulls/{number}/comments", [])

    def listed_pulls(self, repo, params):
        """repo's PRs in the state (default open) and of the head (owner:branch) params name."""
        state = params.get("state", "open")
        return [entry for _, entry in sorted(self.pulls.get(repo, {}).items(), reverse=True)
                if state in ("all", entry["state"])
                and ("head" not in params or params["head"] == f"{entry['head']['repo']['full_name'].split('/')[0]}:"
                     f"{entry['head']['ref']}")]

    def milestone(self, repo, number, title, description="", state="open"):
        self.milestones.setdefault(repo, []).append(
            {"number": number, "title": title, "description": description, "state": state})

    def sub_issues(self, repo, number, *refs):
        """The sub-issues of repo#number: refs, each (owner/repo, number), in order."""
        self.answers[f"/repos/{repo}/issues/{number}/sub_issues"] = lambda params: [
            self.answers[f"/repos/{other}/issues/{n}"] for other, n in refs]

    def repo(self, repo, private=False):
        """A repo, its lists of PRs, issues and milestones answered, empty at first."""
        self.answers[f"/repos/{repo}"] = {"full_name": repo, "private": private,
                                          "visibility": "private" if private else "public"}
        self.answers[f"/repos/{repo}/issues"] = lambda params: self.listed_issues(repo, params)
        self.answers[f"/repos/{repo}/pulls"] = lambda params: self.listed_pulls(repo, params)
        self.server.posts[f"/repos/{repo}/pulls"] = lambda data: self.create_pull(repo, data)
        self.answers[f"/repos/{repo}/milestones"] = lambda params: [
            entry for entry in self.milestones.get(repo, ()) if params.get("state", "open") in ("all", entry["state"])]

    def after_read(self, path, action):
        """Runs action once after the next GET of path."""
        self.server.after.setdefault(path, []).append(action)

    def comment(self, repo, number, author, body, time):
        self.answers[f"/repos/{repo}/issues/{number}/comments"].append(
            {"user": user(author), "body": body, "created_at": time})

    def review(self, repo, number, author, body, time, state="COMMENTED"):
        self.answers[f"/repos/{repo}/pulls/{number}/reviews"].append(
            {"user": user(author), "body": body, "submitted_at": time, "state": state})

    def review_comment(self, repo, number, author, body, time, path="file.py", line=1):
        self.answers[f"/repos/{repo}/pulls/{number}/comments"].append(
            {"user": user(author), "body": body, "created_at": time, "path": path, "line": line})

    def permission(self, repo, login, role):
        """role: admin, maintain, write, triage, read or none."""
        legacy = {"maintain": "write", "triage": "read"}.get(role, role)
        self.answers[f"/repos/{repo}/collaborators/{login}/permission"] = {"permission": legacy, "role_name": role}

    def permission_requests(self, repo, login):
        return sum(path == f"/repos/{repo}/collaborators/{login}/permission" for path in self.requests)
