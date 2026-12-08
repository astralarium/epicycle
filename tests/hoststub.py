"""A stub of GitHub's REST API on 127.0.0.1 for the tests of the provider seam.

Usage: with HostStub() as host: host.issue("owner/repo", 7, "alice", ...); then run epc with
host.env(). host.requests holds each request's path.

Environment: none.
"""

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

# Entries per page where a request names no per_page.
PAGE = 30


def user(login):
    return {"login": login}


class Handler(BaseHTTPRequestHandler):
    """Answers a GET with server.answers[path]: a list paged by per_page and page with a Link
    header, any other value whole; 404 for a path it lacks."""

    def do_GET(self):
        self.server.requests.append(self.path)
        path, _, query = self.path.partition("?")
        params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}
        if path not in self.server.answers:
            self.send_response(404)
            self.end_headers()
            return
        data, link = self.server.answers[path], None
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

    def log_message(self, *args):
        pass


class HostStub:
    """The stub server and builders of its answers, each in GitHub's shape."""

    def __init__(self):
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.server.answers, self.server.requests = {}, []
        self.answers, self.requests = self.server.answers, self.server.requests
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def env(self, token="token"):
        return {"EPICYCLE_GITHUB_API": self.url, "GH_TOKEN": token}

    def issue(self, repo, number, author, title="", body="", assignees=(), milestone=None, state="open"):
        self.answers[f"/repos/{repo}/issues/{number}"] = {
            "number": number, "title": title, "body": body, "state": state, "user": user(author),
            "assignees": [user(login) for login in assignees], "labels": [], "comments": 0,
            "milestone": {"title": milestone} if milestone else None, "updated_at": "2026-01-01T00:00:00Z"}
        self.answers.setdefault(f"/repos/{repo}/issues/{number}/comments", [])

    def pull(self, repo, number, author, base="main", head="feature", head_repo=None, draft=False, **fields):
        """A PR; head_repo names the repo of a fork's head (default: repo)."""
        self.issue(repo, number, author, **fields)
        self.answers[f"/repos/{repo}/issues/{number}"].update(
            pull_request={"merged_at": None}, draft=draft)
        self.answers[f"/repos/{repo}/pulls/{number}"] = {
            "number": number, "draft": draft, "base": {"ref": base, "repo": {"full_name": repo}},
            "head": {"ref": head, "repo": {"full_name": head_repo or repo}}}
        self.answers.setdefault(f"/repos/{repo}/pulls/{number}/reviews", [])
        self.answers.setdefault(f"/repos/{repo}/pulls/{number}/comments", [])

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
