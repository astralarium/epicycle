"""The provider's requests: a refusal's text and the command for a scope the token lacks."""

from __future__ import annotations

import json
import os
import re
import unittest
import urllib.parse
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import asdict
from dataclasses import replace
from typing import Any
from unittest import mock

import hoststub
import kit  # noqa: F401
from cases import SessionCase
from cases import TaskCase
from hoststub import FOOTER
from kit import ISSUE
from kit import PROVIDER_REPO as REPO
from kit import TOKEN
from kit import holds

from epicycle import doctor
from epicycle import environment
from epicycle import epic
from epicycle import provider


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

    def test_a_403_that_names_a_rate_limit_is_no_refusal_and_no_empty_answer(self) -> None:
        session, sha = self.session, "a" * 40
        for path in (
            f"/repos/{REPO}/actions/runs",
            f"/repos/{REPO}/issue-types",
            f"/repos/{REPO}/collaborators/bot/permission",
        ):
            self.host.deny(path, 403, headers={"Retry-After": "60"})
        for read in (
            lambda: session.workflow_runs(REPO, sha),
            lambda: session.issue_types(REPO),
        ):
            with self.assertRaises(provider.HostError) as caught:
                read()
            error = caught.exception
            self.assertTrue(error.limited)
            self.assertEqual(str(error).count("403 Forbidden"), 1, str(error))
            self.assertNotRegex(str(error), r"\b429\b")
            self.assertRegex(error.without_url(), r"\A403 ")
        self.assertTrue(doctor.can_write(session, REPO, ["bot"], None))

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


class BodyWriteTest(SessionCase):
    PATH = f"/repos/{REPO}/issues/7"
    PEER = "Text.\n\nPeer."

    def opened(self, body: str = "Text.") -> None:
        self.host.issue(REPO, 7, "alice", body=body)
        self.host.edits.clear()
        self.host.queries.clear()

    def body(self) -> str:
        return self.host.answers[self.PATH]["body"]

    def peer(self, body: str = PEER) -> None:
        """Another writer's edit ahead of the next write."""
        self.host.between(self.PATH, lambda: self.host.edit(REPO, 7, editor="bob", body=body))

    def add(self) -> bool:
        return self.session.edit_body(REPO, 7, lambda held: held + "\n\nOurs.")

    def sizes(self) -> list[int]:
        return [variables["size"] for _, variables in self.host.queries]

    def test_a_new_comment_is_posted_to_a_url_without_a_query(self) -> None:
        self.opened()
        session = self.session
        with mock.patch.object(session, "get", wraps=session.get) as get:
            session.comment(REPO, 7, "Noted.")
        self.assertNotIn("?", get.call_args.args[0])

    def test_a_write_reads_five_past_edits_and_a_hundred_where_those_lack_the_edit_below_it(
        self,
    ) -> None:
        self.opened()
        self.add()
        self.assertEqual(self.sizes(), [5])
        self.opened()
        self.peer()

        def repeated(data: dict[str, Any]) -> tuple[int, object]:
            del self.host.server.patches[self.PATH]
            self.host.patch(self.PATH, data)
            for _ in range(5):
                self.host.edit(REPO, 7, editor="third", body=data["body"])
            return 200, self.host.answers[self.PATH]

        self.host.server.patches[self.PATH] = repeated
        self.add()
        self.assertEqual(self.sizes(), [5, 100, 5])
        self.assertEqual(self.body(), f"{self.PEER}\n\nOurs.")

    def test_a_write_made_and_answered_502_still_keeps_an_edit_made_in_between(self) -> None:
        self.host.lose_answer(self.PATH)
        for name, body, write, left in (
            ("an edit", "Text.", self.add, f"{self.PEER}\n\nOurs."),
            (
                "a footer drop",
                f"Text.{FOOTER}",
                lambda: self.session.drop_footer(REPO, 7),
                self.PEER,
            ),
        ):
            with self.subTest(name):
                self.opened(body)
                self.peer(self.PEER + (FOOTER if FOOTER in body else ""))
                write()
                self.assertEqual(self.body(), left)

    def test_another_writers_edit_put_back_and_answered_502_leaves_the_run_settled(self) -> None:
        self.host.lose_answer(self.PATH)
        self.opened()
        self.peer()

        def ours(held: str) -> str:
            if held == self.PEER:
                raise provider.Refused("not on this text")
            return f"{held}\n\nOurs."

        with (
            mock.patch.object(provider, "UNSETTLED", []) as unsettled,
            self.assertRaises(provider.Refused),
        ):
            self.session.edit_body(REPO, 7, ours)
        self.assertEqual((self.body(), unsettled), (self.PEER, []))

    def test_a_write_not_made_fails(self) -> None:
        self.host.refuse(self.PATH, 502)
        for name, body, write in (
            ("an edit", "Text.", self.add),
            ("a footer drop", f"Text.{FOOTER}", lambda: self.session.drop_footer(REPO, 7)),
        ):
            with self.subTest(name):
                self.opened(body)
                with self.assertRaises(provider.HostError) as caught:
                    write()
                self.assertEqual(caught.exception.status, 502)
                self.assertEqual(self.body(), body)

    def test_a_write_not_made_fails_where_nothing_can_be_read_or_only_an_old_edit_has_it(
        self,
    ) -> None:
        self.host.refuse(self.PATH, 502)

        def unreadable() -> None:
            self.opened()
            self.host.deny(self.PATH, 502, after=1)
            self.host.refuse("/graphql", 502)

        def ticked_back() -> None:
            self.opened()
            self.host.edit(REPO, 7, time="2026-01-02T00:00:00Z", body="Other.")

        def ticked_back_under_a_peer() -> None:
            ticked_back()
            self.host.after_read(self.PATH, lambda: self.host.edit(REPO, 7, body=self.PEER))

        def undone_in_a_second() -> None:
            self.host.now = "2026-01-02T00:00:00Z"
            self.host.issue(REPO, 7, "alice", body="Text.")
            self.host.edit(REPO, 7, body="Other.")
            self.host.now = "2026-01-02T00:05:00Z"

        def undone_under_a_peer() -> None:
            undone_in_a_second()
            self.host.after_read(self.PATH, lambda: self.host.edit(REPO, 7, body=self.PEER))

        def footed() -> None:
            self.opened()
            self.host.edit(REPO, 7, body=f"Text.{FOOTER}")

        def untick() -> bool:
            return self.session.edit_body(REPO, 7, lambda held: "Text.")

        for name, arrange, write, left in (
            ("unreadable", unreadable, self.add, "Text."),
            ("an old edit", ticked_back, untick, "Other."),
            ("an old edit under a peer's", ticked_back_under_a_peer, untick, self.PEER),
            ("an old edit of the last second", undone_in_a_second, untick, "Other."),
            ("such an edit under a peer's", undone_under_a_peer, untick, self.PEER),
            ("a footer drop", footed, lambda: self.session.drop_footer(REPO, 7), f"Text.{FOOTER}"),
        ):
            with self.subTest(name):
                self.host.deny(self.PATH, None)
                self.host.refuse("/graphql", None)
                self.host.now = None
                arrange()
                with self.assertRaises(provider.HostError) as caught:
                    write()
                self.assertEqual(caught.exception.status, 502)
                self.assertEqual(self.body(), left)

    def test_a_repair_not_made_fails_though_it_reads_as_the_other_writers_edit(self) -> None:
        def ticked(held: str) -> str:
            return held if "Ours." in held else f"{held}\n\nOurs."

        for name, body, write, peer in (
            (
                "an edit that both make",
                "Text.",
                lambda: self.session.edit_body(REPO, 7, ticked),
                "Text.\n\nOurs.\n\nPeer.",
            ),
            (
                "a footer drop",
                f"Text.{FOOTER}",
                lambda: self.session.drop_footer(REPO, 7),
                self.PEER,
            ),
        ):
            with self.subTest(name):
                self.host.now = None
                self.opened(body)
                self.host.now = "2026-01-02T00:00:00Z"
                self.peer(peer)

                def first_alone(data: dict[str, Any]) -> tuple[int, object]:
                    self.host.server.patches[self.PATH] = under_a_third
                    self.host.patch(self.PATH, data)
                    return 200, self.host.answers[self.PATH]

                def under_a_third(_: dict[str, Any]) -> tuple[int, object]:
                    self.host.edit(REPO, 7, editor="third", body="Third.")
                    return 502, {"message": "Server Error"}

                self.host.server.patches[self.PATH] = first_alone
                with (
                    mock.patch.object(provider, "UNSETTLED", []) as unsettled,
                    self.assertRaises(provider.HostError) as caught,
                ):
                    write()
                self.assertEqual(caught.exception.status, 502)
                self.assertEqual((self.body(), unsettled), ("Third.", [f"{REPO}#7"]))

    def test_a_write_made_and_answered_502_under_another_writers_edit_counts_as_made(
        self,
    ) -> None:
        later = self.PEER + "\n\nLater."
        for name, body, write, before, after, left, marked in (
            ("after it", "Text.", self.add, None, lambda made: made + "\n\nPeer.",
             "Text.\n\nOurs.\n\nPeer.", False),
            ("put back after it", "Text.", self.add, None, lambda made: "Text.", "Text.", False),
            ("before it, put back after it", "Text.", self.add, self.PEER, lambda made: "Text.",
             "Text.", True),
            ("before and after it", "Text.", self.add, self.PEER, lambda made: later, later, True),
            (
                "after a footer drop",
                f"Text.{FOOTER}",
                lambda: self.session.drop_footer(REPO, 7),
                None,
                lambda made: self.PEER,
                self.PEER,
                False,
            ),
        ):  # fmt: skip
            with self.subTest(name):
                # In the second of the read, these two cannot be told from an older edit.
                apart = FOOTER in body or left == "Text."
                self.host.now = None if apart else "2026-01-02T00:00:00Z"
                self.opened(body)
                self.host.now = "2026-01-02T00:00:00Z"
                if before:
                    self.peer(before)

                def answered(
                    data: dict[str, Any], after: Callable[[str], str] = after
                ) -> tuple[int, object]:
                    del self.host.server.patches[self.PATH]
                    self.host.patch(self.PATH, data)
                    self.host.edit(REPO, 7, editor="bob", body=after(data["body"]))
                    return 502, {"message": "Server Error"}

                self.host.server.patches[self.PATH] = answered
                with mock.patch.object(provider, "UNSETTLED", []) as unsettled:
                    write()
                self.assertEqual((self.body(), bool(unsettled)), (left, marked))


class UnansweredWriteTest(TaskCase):
    def test_epc_task_add_and_issue_edit_go_on_where_the_write_is_made_and_answered_502(
        self,
    ) -> None:
        self.feature()
        self.host.lose_answer(ISSUE)
        self.assertEqual(self.epc("task", "add", "12", "--title", "Fix x").stdout, "repo#12.3\n")
        old, new = self.section("old.md", "The first."), self.section("new.md", "The only one.")
        self.epc("issue", "edit", "repo#12", "--old", old, "--new", new)
        body = self.host.answers[ISSUE]["body"]
        self.assertIn("`#12.3` Fix x: Planned", body)
        self.assertIn("The only one.", body)

    def test_epc_task_add_whose_write_is_not_made_fails_naming_the_rerun(self) -> None:
        self.feature()
        self.host.refuse(ISSUE, 502)
        run = self.epc("task", "add", "12", "--title", "Fix x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("run `epc task add 12 --title 'Fix x'` again", run.stderr)


class StatusTest(SessionCase):
    def test_an_issue_in_draft_advances(self) -> None:
        self.host.issue(REPO, 7, "alice")
        self.host.set_status(REPO, 7, "Draft")
        self.assertTrue(self.session.advance(self.session.details(REPO, 7), "In review"))
        self.assertEqual(self.host.status_name(REPO, 7), "In review")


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


class CheckStateTest(unittest.TestCase):
    def test_each_word_of_a_run_and_of_a_status_has_one_state(self) -> None:
        host = provider.GitHub()
        # (GitHub's word, the state of a completed run with it)
        ended: dict[str | None, str] = {
            "success": "passed",
            "neutral": "passed",
            "failure": "failed",
            "error": "failed",
            "timed_out": "failed",
            "startup_failure": "failed",
            "action_required": "failed",
            "stale": "failed",
            "invented": "failed",
            None: "failed",
            "skipped": "skipped",
            "cancelled": "cancelled",
        }
        for word, state in ended.items():
            with self.subTest(word):
                run = host.check_run({"status": "completed", "conclusion": word})
                self.assertEqual((run.state, run.result), (state, word or ""))
                self.assertEqual(host.status({"state": word}).state, state)
        for word in ("queued", "in_progress", "waiting", "requested", "pending", "invented"):
            with self.subTest("not ended", word=word):
                self.assertEqual(host.check_run({"status": word}).state, "pending")
        self.assertEqual(host.status({"state": "pending"}).state, "pending")


class FiltersTest(unittest.TestCase):
    def test_each_filter_keeps_the_items_that_have_what_it_names(self) -> None:
        item = provider.Details(
            repo="owner/repo",
            number=7,
            kind="pr",
            state="draft",
            author="Alice",
            title="A stale check",
            body="Of the Gate.",
            assignees=("Bob",),
            base="main",
            head="feature",
            fork=True,
            labels=("Bug", "ui"),
        )
        # (the filters beside kind pr and state all, whether the item meets them)
        rows: tuple[tuple[dict[str, Any], bool], ...] = (
            ({"kind": "issue"}, False),
            ({"state": "open"}, True),
            ({"state": "draft"}, True),
            ({"state": "closed"}, False),
            ({"state": "merged"}, False),
            ({"labels": ("bug", "UI")}, True),
            ({"labels": ("bug", "docs")}, False),
            ({"author": "alice"}, True),
            ({"author": "bob"}, False),
            ({"assignee": "bob"}, True),
            ({"assignee": "alice"}, False),
            ({"words": ("STALE", "gate")}, True),
            ({"words": ("stale", "merge")}, False),
            ({"base": "main"}, True),
            ({"base": "Main"}, False),
            ({"head": "feature"}, True),
            ({"head": "feat"}, False),
        )
        for filters, met in rows:
            with self.subTest(filters):
                held = replace(provider.Filters(kind="pr", state="all"), **filters)
                self.assertEqual(held.meets(item), met)
        # (the state asked for, the items' states that meet it)
        for state, states in (
            ("open", {"open", "draft"}),
            ("draft", {"draft"}),
            ("closed", {"closed"}),
            ("merged", {"merged"}),
            ("all", {"open", "draft", "closed", "merged"}),
        ):
            with self.subTest(state=state):
                held = provider.Filters(kind="pr", state=state)
                every = ("open", "draft", "closed", "merged")
                self.assertEqual({s for s in every if held.meets(replace(item, state=s))}, states)

    def test_the_request_names_only_filters_that_the_host_takes_in_the_same_sense(self) -> None:
        # (the filters, what the query names beside its sort and page)
        rows: tuple[tuple[dict[str, Any], dict[str, str]], ...] = (
            ({"kind": "issue"}, {"state": "open"}),
            (
                {"kind": "issue", "labels": ("bug", "a,b"), "author": "bob", "assignee": "eve"},
                {"state": "open", "labels": "bug"},
            ),
            (
                {"kind": "pr", "state": "merged", "base": "main", "head": "f", "author": "bob"},
                {"state": "closed", "base": "main"},
            ),
            ({"kind": "pr", "state": "draft", "labels": ("bug",)}, {"state": "open"}),
        )
        for filters, named in rows:
            with self.subTest(filters):
                url = provider.GitHub().list_url("owner/repo", provider.Filters(**filters))
                query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
                shared = {"sort": "created", "direction": "desc", "per_page": "100"}
                self.assertEqual(query, {**shared, **named})


class RefTest(unittest.TestCase):
    def test_each_form_of_an_items_name_gives_the_ref_that_prints_it(self) -> None:
        url = "https://github.com/owner/repo"
        for text, printed in (
            ("7", "#7"),
            ("#7", "#7"),
            ("owner/repo#7", "owner/repo#7"),
            (f"{url}/pull/7", "owner/repo#7"),
            (f"{url}/issues/7#issuecomment-1", "owner/repo#7"),
            (url, None),
            ("repo#7", None),
            ("https://github.com/owner/rep%6f/issues/7", None),
        ):
            with self.subTest(text):
                ref = provider.GitHub().ref(text)
                self.assertEqual(None if ref is None else str(ref), printed)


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
        self.host.check_run(REPO, f"{2:040x}", "ci", suite=1)
        # GitHub's runs still name a deleted fork; its PR does not.
        self.host.workflow_run(REPO, f"{2:040x}", 1, 7, 1, "pull_request", "x", head_repo="m/r")
        self.host.pulls[REPO][2]["head"]["repo"] = None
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


class RecordTest(SessionCase):
    def test_a_pr_reads_the_same_from_both_builders_and_is_a_forks_by_the_repos_id(self) -> None:
        self.host.pull(REPO, 7, "alice", head="feat/one", title="One", body="Text.")
        entry = self.host.pulls[REPO][7]
        own = entry["head"]["repo"]
        for name, change, head_repo, fork in (
            ("its own branch", lambda: None, REPO, False),
            ("renamed", lambda: self.host.rename(REPO, "owner/renamed"), "owner/renamed", False),
            (
                "a fork",
                lambda: entry["head"].update(repo={**own, "id": 9, "full_name": "m/r"}),
                "m/r",
                True,
            ),
            ("a fork that is gone", lambda: entry["head"].update(repo=None), "", True),
        ):
            with self.subTest(name):
                change()
                listed = self.session.pull(REPO, 7)
                read = self.session.details(REPO, 7)
                # The id is the issues entry's alone.
                self.assertEqual(asdict(read), asdict(listed) | {"id": read.id})
                self.assertEqual((read.head_repo, read.fork), (head_repo, fork))

    def test_an_item_that_changes_between_two_pages_is_read_once_and_none_is_lacking(self) -> None:
        for number in range(1, 151):
            self.host.issue(REPO, number, "alice", created=at(number))
        self.host.now = at(300)

        def change() -> None:
            self.host.now = at(400)
            self.host.edit(REPO, 30, title="Changed")

        self.host.after_read(f"/repos/{REPO}/issues", change)
        found, read = self.session.stamped(REPO, at(0))
        self.assertEqual(sorted(item.number for item, _ in found), list(range(1, 151)))
        self.assertEqual(dict((item.number, stamp) for item, stamp in found)[30], at(400))
        self.assertEqual(read, at(300))

    def test_a_read_of_a_head_or_branch_goes_by_the_workflow_runs_of_its_own_repository(
        self,
    ) -> None:
        sha = f"{7:040x}"
        self.host.pull(REPO, 7, "alice", head="feat/one")
        self.host.pull(REPO, 8, "mallory", head="feat/one", head_repo="m/r", sha=sha)
        self.host.commit(REPO, sha, at(0))
        status = self.host.answers[f"/repos/{REPO}/commits/{sha}/status"]
        self.host.answers[f"/repos/{REPO}/commits/main/status"] = status
        self.host.check_run(REPO, sha, "build", time=at(0), suite=1)
        self.host.workflow_run(REPO, sha, 1, 7, 1, "push", "main")
        self.host.workflow_runs[-1].update(status="completed", conclusion="success")
        self.host.check_run(REPO, sha, "title", conclusion="failure", time=at(0), suite=2)
        self.host.workflow_run(REPO, sha, 2, 7, 2, "pull_request", "feat/one", head_repo="m/r")
        self.host.workflow_runs[-1].update(status="completed", conclusion="failure")
        # The watch's read of a PR, which is not the whole one.
        for number, verdict in ((7, "passed"), (8, "failed")):
            with self.subTest(number=number):
                found = self.session.checks(REPO, self.session.pull(REPO, number))
                self.assertEqual(found.verdict, verdict)
        found = self.session.branch_checks(REPO, "main")
        assert found is not None
        self.assertEqual(found.verdict, "passed")
        self.host.workflow_run(REPO, sha, 3, 8, 1, "push", "main")
        self.host.workflow_runs[-1].update(
            name="tests", status="completed", conclusion="startup_failure"
        )
        # (the refusal of the workflow runs, the verdict, the checks)
        for denied, verdict, names in (
            (None, "failed", ["build", "tests"]),
            (403, "failed", ["build", "title"]),
        ):
            with self.subTest(denied=denied):
                self.host.deny(f"/repos/{REPO}/actions/runs", denied)
                found = self.session.anew().branch_checks(REPO, "main")
                assert found is not None
                self.assertEqual(
                    (found.verdict, [run.name for run in found.runs]), (verdict, names)
                )

    def test_a_push_dates_a_head_unless_the_host_lists_none_or_refuses_the_read(self) -> None:
        sha = f"{7:040x}"
        self.host.now = at(0)
        self.host.pull(REPO, 7, "alice", head="feat/one")
        self.host.commit(REPO, sha, at(0), workflows=["ci.yml"])
        self.host.now = at(30)
        path = f"/repos/{REPO}/activity"
        self.host.activity(REPO, "feat/one", sha, at(5))
        self.host.activity(REPO, "feat/one", "a" * 40, at(28))
        self.host.activity(REPO, "feat/other", sha, at(29))
        pull = self.session.pull(REPO, 7)
        with self.subTest("another commit and another branch pushed later"):
            self.assertEqual(self.session.checks(REPO, pull).verdict, "passed")
        self.host.activity(REPO, "feat/one", sha, at(25))
        for name, denied, verdict in (
            ("pushed", None, "pending"),
            ("no access", (403, {}), "passed"),
            ("no such repo", (404, {}), "passed"),
            ("a rate limit", (403, {"Retry-After": "60"}), None),
            ("a server error", (502, {}), None),
        ):
            with self.subTest(name):
                self.host.deny(path, None)
                if denied:
                    self.host.deny(path, denied[0], headers=denied[1])
                if verdict is None:
                    with self.assertRaises(provider.HostError):
                        self.session.checks(REPO, pull)
                else:
                    self.assertEqual(self.session.checks(REPO, pull).verdict, verdict)
        with self.subTest("no token for the head's repo"):
            self.host.deny(path, None)
            tokens = mock.Mock()
            tokens.token.side_effect = lambda repo, write: token_of(repo)
            session = provider.Session(provider.GitHub(), tokens=tokens)
            fork = replace(pull, head_repo="m/r", fork=True)
            self.assertEqual(session.checks(REPO, fork).verdict, "passed")
            renamed = replace(pull, head_repo="m/r")
            self.assertEqual(session.checks(REPO, renamed).verdict, "pending")


def token_of(repo: str) -> environment.Secret:
    if repo == "m/r":
        raise provider.Refused("no token", 403)
    return TOKEN


def at(minute: int) -> str:
    return f"2026-01-01T{minute // 60:02d}:{minute % 60:02d}:00Z"
