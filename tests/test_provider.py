"""The provider's requests: a refusal's text and the command for a scope the token lacks."""

from __future__ import annotations

import json
import os
import re
import sys
import unittest
import urllib.parse
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

import hoststub
from hoststub import HostStub

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from epicycle import environment  # noqa: E402
from epicycle import epic  # noqa: E402
from epicycle import provider  # noqa: E402

TOKEN = environment.Secret("token", "the test")

REPO = "owner/consumer"


def holds(lines: Sequence[str], *values: str) -> None:
    """Asserts lines is one line, holding each value."""
    assert len(lines) == 1, lines
    missing = [value for value in values if value not in lines[0]]
    assert not missing, f"{missing} not in {lines[0]}"


class SessionCase(unittest.TestCase):
    """A Session of the host stub, without a workspace."""

    def setUp(self) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(REPO)
        patched = mock.patch.dict(os.environ, self.host.env())
        patched.start()
        self.addCleanup(patched.stop)

    @property
    def session(self) -> provider.Session:
        """A Session that has read nothing."""
        return provider.Session(provider.GitHub(), TOKEN)


class OriginTest(unittest.TestCase):
    def test_an_origin_on_github_gives_its_repo(self) -> None:
        cases = {
            "https://github.com/owner/repo": "owner/repo",
            "https://github.com/owner/repo.git": "owner/repo",
            "https://github.com/owner/repo/": "owner/repo",
            "https://user@github.com/owner/repo.git": "owner/repo",
            "github.com/owner/repo": "owner/repo",
            "https://github.com/o.w-n/re_po.js.git": "o.w-n/re_po.js",
            "git@github.com:owner/repo.git": "owner/repo",
            "org-1234567@github.com:owner/repo.git": "owner/repo",
            "github.com:owner/repo.git": "owner/repo",
            "me@github.com:owner/repo": "owner/repo",
            "ssh://git@github.com/owner/repo": "owner/repo",
            "ssh://git@github.com:22/owner/repo.git": "owner/repo",
            "ssh://git@ssh.github.com:443/owner/repo.git": "owner/repo",
            "ssh://git@github.com:owner/repo": None,
            "https://github.com/owner/repo?tab=readme": None,
            "https://github.com/owner/re po": None,
            "https://github.com/owner/repo/tree": None,
            "https://example.com/github.com/owner/repo": None,
        }
        for url, repo in cases.items():
            with self.subTest(url):
                self.assertEqual(provider.GitHub().repo(url), repo)


class RefusalTest(SessionCase):
    """The text of a HostError for a request that the host refuses."""

    PATH = f"/repos/{REPO}/issues/7"
    # Its form in a URL differs.
    SECRET = environment.Secret("dummy/token=", "the test")

    def refused(self, status: int, body: object, path: str = PATH) -> str:
        """The error of a PATCH of path that the host answers with status and body."""
        self.host.server.patches[path] = lambda data: (status, body)
        with self.assertRaises(provider.HostError) as caught:
            self.session.get(self.host.url + path, "PATCH", {"title": "A title"})
        return str(caught.exception)

    def test_a_refusal_gives_the_status_the_url_and_the_hosts_reasons(self) -> None:
        errors = [{"message": "No commits between a and b"}, {"code": "custom"}, "Base is gone"]
        said = self.refused(422, {"message": "Validation Failed", "errors": errors})
        self.assertRegex(said, r"\A422 ")
        for part in (
            self.host.url + self.PATH,
            "Validation Failed",
            "No commits between a and b",
            "Base is gone",
        ):
            self.assertIn(part, said)

    def test_a_reason_stands_once_beside_the_status_line_and_the_url(self) -> None:
        url = self.host.url + self.PATH
        for reason, end in (("Not Found", url), ("issues", f"{url}: issues")):
            with self.subTest(reason):
                said = self.refused(404, {"message": reason})
                self.assertEqual(said, f"404 Not Found from {end}")

    def test_a_refusal_without_a_json_object_gives_the_status_and_the_url(self) -> None:
        for detail in ("", "<html>", "[" * 100_000, '"text"', '{"message": 7, "errors": 8}'):
            with self.subTest(detail[:30]):
                self.assertEqual(provider.refusal_reason(detail), "")
        self.assertRegex(
            self.refused(502, None), rf"\A502 .* from {re.escape(self.host.url + self.PATH)}\Z"
        )

    def test_a_reason_with_a_line_break_and_an_escape_code_is_one_escaped_line(self) -> None:
        said = self.refused(403, {"message": "No\n\x1b[31maccess\x07"})
        self.assertIn(r"No\n\x1b[31maccess\x07", said)
        self.assertTrue(said.isprintable())

    def test_a_redirected_write_of_a_repo_says_that_the_repo_moved(self) -> None:
        for status in (301, 307, 308):
            with self.subTest(status):
                said = self.refused(status, {"message": "Moved Permanently"}, f"/repos/{REPO}")
                self.assertIn(f"{REPO} moved to another name or owner; correct its remote", said)
                self.assertNotIn("epicycle.json", said)

    def test_a_redirected_write_of_an_issue_names_both_moves_and_the_check(self) -> None:
        said = self.refused(301, {"message": "Moved Permanently"})
        self.assertIn(
            f"the issue moved to another repo, or {REPO} to another name or owner; "
            "open the issue on GitHub",
            said,
        )

    def test_a_redirected_post_fails_and_no_get_follows_it(self) -> None:
        path = f"/repos/{REPO}/issues/7/comments"
        for status in (301, 302, 303):
            with self.subTest(status):
                self.host.refuse(path, status, {"Location": "/repos/owner/new/issues/7/comments"})
                with self.assertRaises(provider.HostError) as caught:
                    self.session.comment(REPO, 7, "A comment")
                self.assertEqual(caught.exception.status, status)
                self.assertIn("another name or owner", str(caught.exception))
                self.assertEqual(self.host.server.requests, [])

    def test_a_read_that_answers_another_number_is_refused_naming_the_new_place(self) -> None:
        def entry(repo: str, number: int) -> dict[str, object]:
            url = f"{self.host.url}/repos/{repo}"
            return {"number": number, "state": "open", "repository_url": url}

        self.host.server.answers[self.PATH] = entry("owner/new", 13)
        for read in (self.session.details, self.session.item):
            with self.subTest(read.__name__), self.assertRaises(provider.HostError) as caught:
                read(REPO, 7)
            self.assertIn("owner/new#13", str(caught.exception))
            self.assertTrue(caught.exception.lasting)
            self.assertIn(caught.exception.status, epic.GONE)
        # A renamed repo keeps the number.
        self.host.server.answers[self.PATH] = entry("owner/new", 7)
        self.assertEqual(self.session.details(REPO, 7).number, 7)

    def test_a_read_whose_redirects_do_not_end_claims_no_move(self) -> None:
        self.host.deny(self.PATH, 302, "Found", headers={"Location": self.PATH})
        with self.assertRaises(provider.HostError) as caught:
            self.session.get(self.host.url + self.PATH)
        self.assertEqual(caught.exception.status, 302)
        self.assertNotIn("another name", str(caught.exception))

    def test_a_refusals_text_leaves_out_the_requests_token(self) -> None:
        token = self.SECRET.reveal()
        quoted = urllib.parse.quote(token, safe="")
        escaped = "".join(f"\\u{ord(c):04x}" for c in token)
        for case, phrase, headers, body in (
            ("the message", "Bad Request", {}, json.dumps({"message": f"Got Bearer {token}."})),
            ("an error", "Bad Request", {}, json.dumps({"errors": [{"message": token}]})),
            ("a quoted token", "Bad Request", {}, json.dumps({"message": f"?t={quoted}&u"})),
            ("an escaped token", "Bad Request", {}, f'{{"message": "Got {escaped}"}}'),
            ("the status line", f"Got {token}", {}, ""),
            ("a header", "Forbidden", {"X-Accepted-OAuth-Scopes": token}, ""),
        ):

            def reply(
                handler: hoststub.Handler,
                phrase: str = phrase,
                headers: Mapping[str, str] = headers,
                body: str = body,
            ) -> None:
                handler.send_response(403, phrase)
                for name, value in {**headers, "X-OAuth-Scopes": "gist"}.items():
                    handler.send_header(name, value)
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body.encode())

            session = provider.Session(provider.GitHub(), self.SECRET)
            with (
                self.subTest(case),
                mock.patch.object(hoststub.Handler, "do_PATCH", reply),
                mock.patch.object(provider.GitHub, "token_variable", return_value=None),
                self.assertRaises(provider.HostError) as caught,
            ):
                session.get(self.host.url + self.PATH, "PATCH", {})
            error = caught.exception
            with mock.patch.object(provider.GitHub, "token_variable", return_value=None):
                fix = provider.GitHub().scope_fix(error)
            for text in (str(error), error.without_url(), str(fix)):
                self.assertNotIn(token, text)
                self.assertNotIn(quoted, text)
            self.assertIn("<secret>", f"{error}{fix}")

    def test_an_error_after_an_answer_leaves_out_the_requests_token(self) -> None:
        token = self.SECRET.reveal()
        session = provider.Session(provider.GitHub(), self.SECRET)
        errors = {"errors": [{"type": "X", "message": f"Got {token}"}]}

        def answered(handler: hoststub.Handler) -> None:
            handler.send_response(200)
            handler.send_header("Link", f'<http://other.invalid/?t={token}>; rel="next"')
            handler.send_header("Content-Length", "2")
            handler.end_headers()
            handler.wfile.write(b"[]")

        def garbled(handler: hoststub.Handler) -> None:
            handler.wfile.write(f"{token}\r\n".encode())
            handler.close_connection = True

        url = self.host.url + self.PATH
        self.host.server.posts["/graphql"] = lambda data: (200, errors)
        for case, reply, call in (
            ("the next page", answered, lambda: session.get(url, "PATCH", {})),
            ("no HTTP answer", garbled, lambda: session.get(url, "PATCH", {})),
            (
                "GraphQL",
                garbled,
                lambda: session.graphql(REPO, (f"{self.host.url}/graphql", {"query": "{ a }"})),
            ),
        ):
            with (
                self.subTest(case),
                mock.patch.object(hoststub.Handler, "do_PATCH", reply),
                self.assertRaises(provider.HostError) as caught,
            ):
                call()
            self.assertNotIn(token, str(caught.exception))
            self.assertIn("<secret>", str(caught.exception))

    def test_a_graphql_refusal_gives_each_reason_on_one_line(self) -> None:
        errors = [{"type": "X", "message": "First\nreason"}, {"message": "Second"}]
        host = provider.GitHub()
        said = str(host.graphql_error("https://host.invalid/graphql", errors, {}))
        for part in ("https://host.invalid/graphql", "First", "reason", "Second"):
            self.assertIn(part, said)
        self.assertTrue(said.isprintable())


class LastingTest(SessionCase):
    def test_a_failure_lasts_where_epc_decides_it_or_the_host_refuses_for_good(self) -> None:
        self.host.server.answers[f"/repos/{REPO}"] = []
        with self.assertRaises(provider.HostError) as malformed:
            self.session.repo(REPO)
        for name, error, lasting in (
            ("a refusal", provider.Refused("no token"), True),
            ("a refused write", provider.Refused("agents cannot write", 403), True),
            ("a malformed answer", malformed.exception, True),
            ("a limit", provider.HostError("wait", 403, "rate limit"), False),
            ("403", provider.HostError("denied", 403), True),
            ("500", provider.HostError("down", 500), False),
        ):
            with self.subTest(name):
                self.assertEqual(error.lasting, lasting)


class ScopeFixTest(unittest.TestCase):
    def setUp(self) -> None:
        kept = mock.patch.dict(os.environ)
        kept.start()
        self.addCleanup(kept.stop)
        for name in provider.TOKEN_VARIABLES:
            os.environ.pop(name, None)
        session = mock.patch.object(provider.environment, "agent_session", return_value=False)
        self.session = session.start()
        self.addCleanup(session.stop)

    def fix(self, status: int, held: str | None, accepted: str) -> str | None:
        """scope_fix of an answer of status with the scopes held, None for no such header."""
        headers = {"X-Accepted-OAuth-Scopes": accepted}
        if held is not None:
            headers["X-OAuth-Scopes"] = held
        return provider.GitHub().scope_fix(provider.HostError("refused", status, headers=headers))

    def test_a_command_is_named_only_where_the_token_holds_none_of_the_accepted_scopes(
        self,
    ) -> None:
        for status, held, accepted, scope in (
            (403, "repo, read:org", "admin:org", "admin:org"),
            (404, "gist", "admin:org, write:org", "admin:org"),
            (403, "admin:org", "write:org", None),
            (403, "admin:org", "read:org", None),
            (403, "write:org", "read:org", None),
            (403, "repo", "public_repo", None),
            (403, "repo", "repo:status", None),
            (403, "user", "read:user", None),
            (403, "gist", "admin:org, gist", None),
            (403, "gist", "", None),
            (403, None, "admin:org", None),
            (422, "gist", "admin:org", None),
        ):
            with self.subTest(status=status, held=held, accepted=accepted):
                found = self.fix(status, held, accepted)
                if scope is None or found is None:
                    self.assertIs(found, scope)
                else:
                    command = f"`gh auth refresh -h github.com -s {scope}`"
                    holds([found], command, "`epc doctor --fix`")

    def test_a_token_from_a_variable_gets_no_command_outside_an_agent_session(self) -> None:
        for name in ("GH_TOKEN", "GITHUB_TOKEN"):
            for session in (False, True):
                with self.subTest(name, session=session), mock.patch.dict(os.environ, {name: "t"}):
                    self.session.return_value = session
                    self.assertEqual(self.fix(403, "gist", "repo") is not None, session)

    def test_a_token_answered_with_empty_scopes_gets_no_command(self) -> None:
        self.assertIsNone(self.fix(403, "", "admin:org"))


class LastMergedTest(SessionCase):
    def test_the_pr_merged_last_is_read_with_whether_its_head_has_a_check(self) -> None:
        self.assertIsNone(self.session.last_merged(REPO, "main"))
        self.host.pull(REPO, 3, "alice", state="closed")
        self.assertIsNone(self.session.last_merged(REPO, "main"))
        self.host.pull(REPO, 1, "alice", merged=True)
        self.host.pull(REPO, 2, "alice", merged=True)
        self.host.pulls[REPO][1]["updated_at"] = "2026-03-01T00:00:00Z"
        self.host.pulls[REPO][2]["merged_at"] = "2026-02-01T00:00:00Z"
        self.assertEqual(self.session.last_merged(REPO, "main"), (2, False))
        self.host.check_run(REPO, f"{2:040x}", "ci")
        self.host.pull(REPO, 4, "alice", base="release", merged=True)
        self.host.pulls[REPO][4]["merged_at"] = "2026-04-01T00:00:00Z"
        self.assertEqual(self.session.last_merged(REPO, "main"), (2, True))


class PassingChecksTest(SessionCase):
    def merged(self, repo: str, number: int, runs: list[tuple[str, dict[str, Any]]]) -> None:
        """A PR merged into main of repo, the later the higher its number, with runs on its head."""
        self.host.pull(repo, number, "alice", merged=True)
        self.host.pulls[repo][number]["merged_at"] = f"2026-02-0{number}T00:00:00Z"
        sha = f"{number:040x}"
        for name, fields in runs:
            if name == "status":
                self.host.status(repo, sha, "ci/status", "success")
                continue
            self.host.check_run(repo, sha, name, **fields)
            if suite := fields.get("suite"):
                self.host.workflow_run(repo, sha, suite, 9, suite, "pull_request", "feature")

    def test_a_check_qualifies_where_actions_passed_it_on_each_judged_pr(self) -> None:
        test, lint = ("test", {}), ("lint", {})
        both = [test, lint]

        def lint_as(conclusion: str) -> list[tuple[str, dict[str, Any]]]:
            return [test, ("lint", {"conclusion": conclusion})]

        replaced = [("test", {"conclusion": "failure", "suite": 1}), ("test", {"suite": 2})]
        late = [test, ("deploy", {"started": "2026-03-01T00:00:00Z"})]
        other = [test, ("scan", {"app": "scanner"}), ("status", {})]
        # (the runs of each merged PR, the oldest first; qualifying; others; judged PRs)
        rows = (
            ("no merged PR", [], [], [], 0),
            ("one PR", [both], ["lint", "test"], [], 1),
            ("five of six", [[test], *[both] * 5], ["lint", "test"], [], 5),
            ("missing on one", [both, [test], both, both, both], ["test"], ["lint"], 5),
            ("failed on one", [lint_as("failure"), both], ["test"], ["lint"], 2),
            ("skipped on one", [lint_as("skipped"), both], ["test"], ["lint"], 2),
            ("neutral", [lint_as("neutral")], ["test"], ["lint"], 1),
            ("replaced by a later run", [replaced], ["test"], [], 1),
            ("another app and a status", [other], ["test"], ["scan"], 1),
            ("started after the merge", [late], ["test"], [], 1),
            ("four without a run", [[], [("status", {})], [], [], both], [], ["lint", "test"], 5),
            ("a last PR without a check", [both, []], [], [], 2),
        )
        for number, (name, prs, checks, others, judged) in enumerate(rows):
            repo = f"owner/row{number}"
            self.host.repo(repo)
            for pr, runs in enumerate(prs, start=1):
                self.merged(repo, pr, runs)
            with self.subTest(name):
                found = self.session.passing_checks(repo, "main")
                self.assertEqual([check for check, _ in found.checks], checks)
                self.assertEqual({app for _, app in found.checks}, {15368} if checks else set())
                self.assertEqual((list(found.others), found.judged), (others, judged))


class RequiresCheckTest(SessionCase):
    def test_a_ruleset_or_the_classic_protection_of_the_branch_requires_a_check(self) -> None:
        def rule(kind: str, **parameters: object) -> dict[str, object]:
            return {"type": kind, "parameters": parameters, "ruleset_id": 7}

        checks = "required_status_checks"
        rules, branch = f"/repos/{REPO}/rules/branches/main", f"/repos/{REPO}/branches/main"
        review = rule("pull_request", required_approving_review_count=1)
        for name, listed, contexts, required in (
            ("neither", [], [], False),
            ("other rules", [review, rule(checks, **{checks: []})], [], False),
            (
                "a check in a ruleset",
                [review, rule(checks, **{checks: [{"context": "ci"}]})],
                [],
                True,
            ),
            (
                "a workflow in a ruleset",
                [rule("workflows", workflows=[{"path": "ci.yml"}])],
                [],
                True,
            ),
            ("the classic protection", [review], ["ci"], True),
        ):
            with self.subTest(name):
                self.host.answers[rules] = listed
                self.host.answers[branch] = {"protection": {checks: {"contexts": contexts}}}
                self.assertIs(self.session.requires_check(REPO, "main"), required)


if __name__ == "__main__":
    unittest.main()
