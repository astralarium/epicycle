"""The PR status board: the provider seam."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from hoststub import Handler  # noqa: E402
from hoststub import HostStub  # noqa: E402

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import environment  # noqa: E402
from epicycle import provider  # noqa: E402

TOKEN = environment.Secret("token", "the test")


class StatusBoardTest(unittest.TestCase):
    def failure(self, url: str) -> provider.HostError:
        with (
            mock.patch.object(provider.time, "sleep"),
            self.assertRaises(provider.HostError) as raised,
        ):
            provider.Session(provider.GitHub(), TOKEN).get(url)
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)
        return raised.exception

    def test_the_provider_seam_names_github_as_its_one_provider(self) -> None:
        self.assertEqual([p.name for p in provider.PROVIDERS], ["GitHub"])
        self.assertNotRegex((ROOT / "bin" / "epc").read_text(encoding="utf-8"), r"[\"']gh[\"']")

    def test_the_provider_names_the_owner_and_repo_of_github_origins_alone(self) -> None:
        github = provider.GitHub()
        for url in (
            "https://github.com/owner/repo.git",
            "https://github.com/owner/repo",
            "git@github.com:owner/repo.git",
            "ssh://git@github.com/owner/repo.git",
            "https://user@github.com/owner/repo.git",
            "ssh://github.com/owner/repo.git",
            "github.com:owner/repo.git",
        ):
            self.assertEqual(github.repo(url), "owner/repo", url)
        for url in (
            "https://gitlab.com/owner/repo.git",
            "https://github.com.example.invalid/owner/repo.git",
            "/srv/repo.git",
            "https://github.com/owner",
            "",
        ):
            self.assertIsNone(github.repo(url), url)
        self.assertEqual(provider.provider("https://gitlab.com/owner/repo.git"), (None, None))

    def test_a_host_answer_cut_off_mid_read_raises_hosterror_naming_its_url(self) -> None:
        with HostStub() as host:
            host.cut()
            url = f"{host.url}/user"
            self.assertRegex(str(self.failure(url)), rf"^{re.escape(url)}: IncompleteRead\(")

    def test_an_answer_that_is_no_json_is_a_malformed_answer_of_its_url(self) -> None:
        def answer(handler: Handler) -> None:
            handler.send_response(200)
            handler.send_header("Content-Length", "6")
            handler.end_headers()
            handler.wfile.write(b"<html>")

        with HostStub() as host, mock.patch.object(Handler, "do_GET", answer):
            url = f"{host.url}/user"
            self.assertEqual(str(self.failure(url)), f"{url}: malformed answer")

    def test_a_redirect_takes_the_token_along_on_the_same_host_alone(self) -> None:
        with HostStub() as host, HostStub() as other:
            port = host.url.rpartition(":")[2]
            for target, held in (
                (host.url, "Bearer token"),
                (other.url, None),
                (f"http://localhost:{port}", None),
            ):
                seen = []

                def answer(
                    handler: Handler, target: str = target, seen: list[str | None] = seen
                ) -> None:
                    if handler.path == "/old":
                        handler.answer(301, {}, {"Location": f"{target}/new"})
                    else:
                        seen.append(handler.headers.get("Authorization"))
                        handler.answer(200, {})

                with self.subTest(target), mock.patch.object(Handler, "do_GET", answer):
                    provider.Session(provider.GitHub(), TOKEN).get(f"{host.url}/old")
                    self.assertEqual(seen, [held])

    def test_a_next_page_on_another_host_or_scheme_is_refused_unread(self) -> None:
        with HostStub() as host, HostStub() as other:
            for target in (other.url, host.url.replace("http:", "https:")):
                seen = []

                def answer(handler: Handler, target: str = target, seen: list[str] = seen) -> None:
                    seen.append(handler.path)
                    link = f'<{target}/next>; rel="next"'
                    handler.answer(200, [], {"Link": link} if handler.path == "/list" else {})

                with self.subTest(target), mock.patch.object(Handler, "do_GET", answer):
                    with self.assertRaises(provider.HostError) as raised:
                        provider.Session(provider.GitHub(), TOKEN).pages(f"{host.url}/list")
                    self.assertIn(target, str(raised.exception))
                    self.assertEqual(seen, ["/list"])

    def test_a_ports_default_written_out_names_the_same_host(self) -> None:
        for scheme, port in (("http", 80), ("https", 443)):
            with self.subTest(scheme):
                bare = provider.origin(f"{scheme}://host.invalid/a")
                self.assertEqual(provider.origin(f"{scheme}://host.invalid:{port}/b"), bare)
                self.assertNotEqual(provider.origin(f"{scheme}://host.invalid:8080/b"), bare)

    def test_a_next_page_or_redirect_that_does_not_parse_fails_in_one_line(self) -> None:
        def answer(handler: Handler) -> None:
            if handler.path == "/list":
                handler.answer(200, [], {"Link": f'<{target}>; rel="next"'})
            else:
                handler.answer(301, {}, {"Location": target})

        with HostStub() as host, mock.patch.object(Handler, "do_GET", answer):
            for target in ("http://[bad/x", "http://host.invalid:99999/x"):
                for path, said in (
                    ("/list", "malformed answer"),
                    ("/old", "the request could not be made"),
                ):
                    with self.subTest(target, path=path):
                        url = f"{host.url}{path}"
                        self.assertEqual(str(self.failure(url)), f"{url}: {said}")

    def test_a_request_that_cannot_be_made_names_its_url_alone(self) -> None:
        for url in ("http://a..invalid/user", "no-scheme/user"):
            with self.subTest(url):
                self.assertEqual(str(self.failure(url)), f"{url}: the request could not be made")

    def test_a_refused_host_answer_cut_off_mid_read_raises_hosterror_keeping_its_status_with_an_empty_detail(
        self,
    ) -> None:
        with HostStub() as host:
            host.deny("/user", 403, "a refusal long enough to cut")
            host.cut()
            with self.assertRaises(provider.HostError) as raised:
                provider.Session(provider.GitHub(), TOKEN).get(f"{host.url}/user")
        self.assertEqual((raised.exception.status, raised.exception.detail), (403, ""))


if __name__ == "__main__":
    unittest.main()
