"""The agents' app and its tokens against a stub GitHub API on 127.0.0.1."""

from __future__ import annotations

import contextlib
import html.parser
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

from cases import AGENT
from cases import AgentCase
from cases import decoded
from cases import keys
from hoststub import Handler
from kit import MINT
from kit import REPO
from kit import ROOT
from kit import agent_cache
from kit import guard_input

from epicycle import agent
from epicycle import cli
from epicycle import config
from epicycle import environment
from epicycle import guard
from epicycle import items
from epicycle import layout
from epicycle import lock
from epicycle import provider
from epicycle import style
from epicycle import tracking

CONVERSION = "/app-manifests/code1/conversions"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nstub\n-----END RSA PRIVATE KEY-----\n"
KIT_URL = "https://github.com/astralarium/epicycle"
# Requests to the local page, past any proxy of the environment.
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class TokenTest(AgentCase):
    def test_agent_token_returns_the_token_the_host_mints_for_the_installation_on_the_repos_owner(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=["another/thing", REPO])
        self.assertEqual(self.token(REPO), "ghs_minted1")
        self.assertIn("/repos/owner/repo/installation", self.host.requests)
        self.assertEqual([path for path, _ in self.host.writes], [MINT.format(101)])

    def test_a_token_is_asked_for_with_the_permissions_of_epc_alone(self) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        self.host.installations["owner"]["permissions"]["administration"] = "write"
        self.token(REPO)
        [(_, asked)] = self.host.writes
        self.assertEqual(asked["permissions"], agent.PERMISSIONS)

    def test_a_token_is_asked_for_without_permissions_where_the_installation_lists_none(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        del self.host.installations["owner"]["permissions"]
        self.assertEqual(self.token(REPO), "ghs_minted1")
        [(_, asked)] = self.host.writes
        self.assertNotIn("permissions", asked)

    def test_a_write_gets_its_token_where_the_installation_grants_less_than_epc_asks_for(
        self,
    ) -> None:
        self.configure()
        self.user_config.chmod(0o700)
        self.host.app(installed=[REPO])
        held = self.host.installations["owner"]["permissions"]
        del held["checks"]
        held["pull_requests"] = "read"
        self.host.issue(REPO, 7, "alice")
        ws = self.workspace(REPO)
        path = ws / "epicycle.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "user": "alice"}))
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "issue", "needs", f"{REPO}#7"]
            + ["--ask", "name", "Choose the name"],
            cwd=ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        [asked] = [data for path, data in self.host.writes if path == MINT.format(100)]
        self.assertEqual(asked["permissions"], held)
        with mock.patch.dict(os.environ, self.env, clear=True):
            [finding] = agent.doctor(ws, [("repo", REPO)])
        self.assertIn("checks: read", finding.text)
        self.assertIn("pull_requests: write", finding.text)
        self.assertIn("https://github.com/settings/installations/100", finding.text)

    def test_agent_token_signs_a_jwt_that_verifies_as_rs256_against_the_apps_key_issued_60_seconds_back_expiring_within_ten_minutes_the_apps_id_its_issuer(
        self,
    ) -> None:
        self.configure(app=42)
        self.host.app(42, installed=[REPO])
        before = int(time.time())
        self.token(REPO)
        after = int(time.time())
        token = [header for method, path, header in self.host.authorizations if method == "POST"][0]
        self.assertTrue(token.startswith("Bearer "))
        head, claims, signature = token.split(" ", 1)[1].split(".")
        self.assertEqual(json.loads(decoded(head)), {"alg": "RS256", "typ": "JWT"})
        (self.scratch / "signed").write_text(f"{head}.{claims}")
        (self.scratch / "signature").write_bytes(decoded(signature))
        verified = subprocess.run(
            [
                "openssl",
                "dgst",
                "-sha256",
                "-verify",
                str(keys() / "app.pub"),
                "-signature",
                str(self.scratch / "signature"),
                str(self.scratch / "signed"),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        claims = json.loads(decoded(claims))
        self.assertEqual(claims["iss"], "42")
        self.assertTrue(before - 60 <= claims["iat"] <= after - 60, claims)
        self.assertTrue(after < claims["exp"] <= before + 600, claims)

    def test_agent_token_returns_a_cached_token_holding_more_than_five_minutes_and_mints_none(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=[REPO], expires=360)
        self.assertEqual(self.token(REPO), "ghs_minted1")
        self.assertEqual(self.token(REPO), "ghs_minted1")
        self.assertEqual(self.host.minted, ["ghs_minted1"])
        self.assertEqual(len(self.host.authorizations), 2)

    def test_agent_token_mints_a_new_token_within_five_minutes_of_the_cached_ones_expiry(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=[REPO], expires=290)
        self.assertEqual(self.token(REPO), "ghs_minted1")
        self.assertEqual(self.token(REPO), "ghs_minted2")

    def test_agent_token_mints_a_new_token_over_a_malformed_cache(self) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        self.token(REPO)
        path = next(self.cache.iterdir())
        held = json.loads(path.read_text())
        cases = (
            {"token": "two words"},
            {"token": ""},
            {"token": 7},
            {"expires_at": "never"},
            {"repos": None},
        )
        for count, fields in enumerate(cases, 2):
            with self.subTest(fields=fields):
                path.write_text(json.dumps({**held, **fields}))
                self.assertEqual(self.token(REPO), f"ghs_minted{count}")

    def test_agent_token_keeps_its_cache_in_a_folder_of_mode_700_each_file_of_mode_600(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=[REPO, "another/thing"])
        self.token(REPO)
        self.token("another/thing")
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)
        files = sorted(self.cache.iterdir())
        self.assertEqual(len(files), 2)
        for path in files:
            with self.subTest(path=path.name):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_agent_token_returns_the_token_it_mints_where_its_cache_cannot_be_written(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        blocked = self.scratch / "cache-file"
        blocked.write_text("a file where the cache folder goes\n")
        env = {"XDG_CACHE_HOME": str(blocked)}
        self.assertEqual(self.token(REPO, env=env), "ghs_minted1")
        self.assertEqual(self.token(REPO, env=env), "ghs_minted2")

    def test_the_default_repo_is_the_checkouts_origin_else_the_workspaces_first_repo(
        self,
    ) -> None:
        ws = self.workspace("one", "two")
        checkout = ws / "main" / "two"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True, env=self.env)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/owner/two.git"],
            cwd=checkout,
            check=True,
            env=self.env,
        )
        self.assertEqual(self.default_repo(checkout), "owner/two")
        self.assertEqual(self.default_repo(ws), "owner/one")
        away = {"away": {"remotes": {"origin": "https://gitlab.com/owner/away.git"}}}
        for repos in ({}, away):
            with self.subTest(repos=repos):
                (ws / "epicycle.json").write_text(json.dumps({"repos": repos}))
                with self.assertRaisesRegex(agent.Failure, "lists no repo on GitHub"):
                    self.default_repo(ws)

    def test_below_a_home_folder_that_is_a_repository_the_default_repo_is_the_workspaces(
        self,
    ) -> None:
        ws = self.workspace("one")
        home = ws.parent
        for args in (("init", "-q"), ("remote", "add", "origin", "https://github.com/me/dot.git")):
            subprocess.run(["git", *args], cwd=home, check=True, env=self.env)
        with mock.patch.dict(os.environ, dict(self.env, HOME=str(home)), clear=True):
            self.assertEqual(agent.default_repo(ws, agent.workspace_config(ws)[1]), "owner/one")
            self.assertEqual(items.default_repo(ws)[1], "owner/one")
            self.assertEqual(items.default_repo(home)[1], "me/dot")
            plain = home / "plain"
            plain.mkdir()
            self.assertIsNone(layout.checkout_root(plain))

    def test_the_default_repo_is_the_workspace_entrys_where_the_checkouts_origin_is_a_proxy(
        self,
    ) -> None:
        ws = self.workspace("one", "two")
        checkout = ws / "main" / "two"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True, env=self.env)
        subprocess.run(
            ["git", "remote", "add", "origin", "http://127.0.0.1:9/git/owner/two"],
            cwd=checkout,
            check=True,
            env=self.env,
        )
        self.assertEqual(self.default_repo(checkout), "owner/two")

    def test_agent_token_takes_the_app_a_workspaces_epicycle_json_names_over_the_users_config(
        self,
    ) -> None:
        self.configure(app=1, key=self.scratch / "missing.pem")
        self.host.app(2, installed=["owner/one"])
        ws = self.workspace("one", agent={"app": 2, "key": "../app.pem"})
        self.token("owner/one", cwd=ws)
        self.assertEqual({self.claims(token)["iss"] for token in self.jwts()}, {"2"})


class OpenedTest(AgentCase):
    """The repos that a token of the app opens."""

    ONE, TWO = "owner/one", "owner/two"

    def setUp(self) -> None:
        super().setUp()
        self.configure()

    def asked(self) -> list[list[str]]:
        """The sorted repositories of each request for a token."""
        return [
            sorted(data["repositories"], key=str.lower)
            for path, data in self.host.writes
            if "/app/" in path
        ]

    def test_a_token_is_asked_for_with_the_workspaces_repos_of_that_owner_alone(self) -> None:
        self.host.app(installed=[self.ONE, self.TWO, "owner/unlisted", "other/thing"])
        ws = self.workspace("one", "other/thing", "Owner/Two")
        held = self.token(self.ONE, ws)
        self.assertEqual(self.asked(), [["one", "Two"]])
        self.assertEqual(self.host.minted_repos[held], {self.ONE, self.TWO})

    def test_a_token_opens_the_other_repos_where_the_app_is_left_out_of_one(self) -> None:
        self.host.app(installed=[self.ONE, "owner/three"])
        ws = self.workspace("one", "two", "three")
        self.assertEqual(self.token(self.ONE, ws), "ghs_minted1")
        self.assertEqual(self.asked(), [["one", "three", "two"], ["one", "three"]])
        self.assertIn(agent.install_page("agents"), self.refused(self.TWO, ws))
        self.host.requests.clear()
        for repo in (self.ONE, "owner/three"):
            self.assertEqual(self.token(repo, ws), "ghs_minted1")
        self.assertEqual(self.host.requests, [])
        self.host.install(self.TWO)
        self.assertEqual(self.token(self.TWO, ws), "ghs_minted2")
        self.assertEqual(self.token(self.ONE, ws), "ghs_minted2")

    def move(self, old: str, new: str) -> None:
        to = f"{self.host.url}/repos/{new}/installation"
        self.host.deny(f"/repos/{old}/installation", 301, headers={"Location": to})

    def test_a_moved_repo_is_left_out_and_its_refusal_names_the_remote_to_correct(self) -> None:
        old = "owner/old"
        for moved in ("owner/new", "other/old"):
            with self.subTest(moved=moved):
                self.host.app(installed=[self.ONE, moved])
                self.host.writes.clear()
                self.move(old, moved)
                ws = self.workspace("one", "old")
                said = self.refused(old, ws)
                self.assertIn(f"{old} moved", said)
                self.assertIn("epicycle.json and in its checkout", said)
                self.assertEqual(self.asked(), [])
                held = self.token(self.ONE, ws)
                self.assertEqual(self.host.minted_repos[held], {self.ONE})
                self.assertEqual(self.asked(), [["old", "one"], ["one"]])
                shutil.rmtree(self.cache)

    def test_a_token_opens_the_other_repos_where_the_host_refuses_to_tell_of_one(self) -> None:
        self.host.app(installed=[self.ONE])
        self.host.deny(f"/repos/{self.TWO}/installation", 403)
        ws = self.workspace("one", "two")
        held = self.token(self.ONE, ws)
        self.assertEqual(self.host.minted_repos[held], {self.ONE})
        self.assertIn(self.TWO, self.refused(self.TWO, ws))

    def test_doctor_and_the_note_on_new_forks_give_a_moved_repo_its_tokens_refusal(self) -> None:
        old = "owner/old"
        self.host.app(installed=[self.ONE, "owner/new"])
        self.move(old, "owner/new")
        ws = self.workspace("one", "old")
        said = self.refused(old, ws)
        self.user_config.chmod(0o700)
        with mock.patch.dict(os.environ, self.env, clear=True):
            findings = agent.doctor(ws, [("one", self.ONE), ("old", old)])
            with self.assertRaises(provider.HostError) as caught:
                agent.uninstalled(ws, [self.ONE, old])
        self.assertEqual(findings, [style.Finding(style.NEEDS, said, "old")])
        self.assertEqual(str(caught.exception), said)

    def test_a_redirected_write_to_a_listed_repo_names_the_workspaces_config(self) -> None:
        self.host.app(installed=[self.ONE])
        ws = self.workspace("one")
        self.host.refuse(f"/repos/{self.ONE}/pulls", 307)
        with mock.patch.dict(os.environ, self.env, clear=True):
            session = provider.session_of(provider.PROVIDERS[0], ws)
            with self.assertRaises(provider.HostError) as caught:
                session.get(f"{self.host.url}/repos/{self.ONE}/pulls", "POST", {})
        self.assertIn(f"{self.ONE} moved", str(caught.exception))
        self.assertIn(config.CONFIG, str(caught.exception))

    def test_outside_a_workspace_the_refusal_of_a_moved_repo_names_the_clones_origin(self) -> None:
        old = "owner/old"
        self.host.app(installed=["owner/new"])
        self.move(old, "owner/new")
        clone = self.scratch / "clone"
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        url = f"https://github.com/{old}.git"
        subprocess.run(["git", "remote", "add", "origin", url], cwd=clone, check=True)
        said = self.refused(old, clone)
        self.assertIn(f"{old} moved", said)
        self.assertIn("the clone's origin", said)
        self.assertNotIn(config.CONFIG, said)

    def test_threads_whose_shared_token_the_host_refused_make_one_new_token(self) -> None:
        self.host.app(installed=[self.ONE, self.TWO])
        ws = self.workspace("one", "two")
        blocked = self.scratch / "blocked"
        blocked.write_text("a file where the cache folder goes\n")
        repos = [self.ONE, self.TWO] * 3
        start = threading.Barrier(len(repos), timeout=30)
        with mock.patch.dict(os.environ, {**self.env, "XDG_CACHE_HOME": str(blocked)}, clear=True):
            tokens = agent.Tokens(provider.PROVIDERS[0], ws)
            refused = tokens.token(self.ONE, True)

            def renewed(repo: str) -> str:
                start.wait()
                self.assertTrue(tokens.renew(repo, refused))
                return tokens.token(repo, True).reveal()

            with ThreadPoolExecutor(len(repos)) as pool:
                found = set(pool.map(renewed, repos))
        self.assertEqual(self.host.minted, ["ghs_minted1", "ghs_minted2"])
        self.assertEqual(found, {"ghs_minted2"})

    def test_a_refused_token_is_replaced_by_the_one_another_process_cached(self) -> None:
        self.host.app(installed=[self.ONE])
        ws = self.workspace("one")
        with mock.patch.dict(os.environ, self.env, clear=True):
            here, there = (agent.Tokens(provider.PROVIDERS[0], ws) for _ in range(2))
            refused = here.token(self.ONE, True)
            self.assertEqual(there.token(self.ONE, True), refused)
            for tokens in (here, there):
                self.assertTrue(tokens.renew(self.ONE, refused))
                self.assertEqual(tokens.token(self.ONE, True).reveal(), "ghs_minted2")
        self.assertEqual(self.host.minted, ["ghs_minted1", "ghs_minted2"])

    def test_an_installation_counts_for_the_repos_of_its_own_account(self) -> None:
        self.host.app(installed=[self.ONE, "other/thing"])
        path = f"/repos/{self.TWO}/installation"
        self.host.answers[path] = self.host.installations["other"]
        self.assertIn(self.TWO, self.refused(self.TWO, self.workspace("one", "two")))
        self.assertEqual(self.asked(), [])

    def test_a_second_refusal_of_a_token_ends_with_the_hosts_reason_and_caches_none(self) -> None:
        self.host.app(installed=[self.ONE])
        self.host.refuse(MINT.format(100), agent.LEFT_OUT)
        said = self.refused(self.ONE, self.workspace("one", "two"))
        self.assertIn(f"cannot get a token for {self.ONE}: {agent.LEFT_OUT} ", said)
        self.assertEqual(self.asked(), [["one", "two"], ["one"]])
        self.assertFalse(self.cache.exists())

    def test_workspaces_share_a_token_where_they_list_the_same_repos_of_its_owner(self) -> None:
        self.host.app(installed=[self.ONE, self.TWO, "other/thing"])
        ws = self.workspace("one")
        for repos, folder, token in (
            (("one",), "ws", "ghs_minted1"),
            (("one", "two"), "ws", "ghs_minted2"),
            (("one",), "apart", "ghs_minted1"),
            (("two", "one", "other/thing"), "apart", "ghs_minted2"),
        ):
            with self.subTest(repos=repos, folder=folder):
                ws = self.workspace(*repos, folder=folder)
                self.assertEqual(self.token(self.ONE, ws), token)

    def test_lookups_at_once_without_a_cache_make_one_token_for_each_owner(self) -> None:
        self.host.app(installed=[self.ONE, self.TWO, "other/thing"])
        ws = self.workspace("one", "two", "other/thing")
        blocked = self.scratch / "blocked"
        blocked.write_text("a file where the cache folder goes\n")
        repos = [self.ONE, self.TWO, "other/thing"] * 4
        start = threading.Barrier(len(repos), timeout=30)
        with mock.patch.dict(os.environ, {**self.env, "XDG_CACHE_HOME": str(blocked)}, clear=True):
            tokens = agent.Tokens(provider.PROVIDERS[0], ws)

            def lookup(repo: str) -> str:
                start.wait()
                return tokens.token(repo, True).reveal()

            with ThreadPoolExecutor(len(repos)) as pool:
                found = list(pool.map(lookup, repos))
        self.assertEqual(sorted(self.asked()), [["one", "two"], ["thing"]])
        self.assertEqual(
            [self.host.minted_for[token] for token in found],
            [repo.split("/")[0] for repo in repos],
        )
        self.assertEqual(len(self.host.requests), 2)

    def test_lookups_waiting_on_a_failed_one_take_its_failure_and_a_later_one_asks_again(
        self,
    ) -> None:
        self.host.app(installed=[self.ONE, self.TWO])
        ws = self.workspace("one", "two")
        waiting = 4
        begun, turn = threading.Semaphore(0), threading.Lock()
        entry = mock.MagicMock()
        entry.__enter__.side_effect = lambda: (begun.release(), turn.acquire())
        entry.__exit__.side_effect = lambda *_: turn.release()
        mint, calls = agent.mint, []

        def failing(*args: object) -> agent.Grant:
            """Fails the first call once every other lookup waits."""
            calls.append(args)
            for _ in range(waiting + 1 if len(calls) == 1 else 0):
                self.assertTrue(begun.acquire(timeout=30))
            raise agent.Failure("away", provider.HostError("the host is away", 503))

        with mock.patch.dict(os.environ, self.env, clear=True):
            tokens = agent.Tokens(provider.PROVIDERS[0], ws)

            def lookup(repo: str) -> str:
                with self.assertRaises(provider.HostError) as caught:
                    tokens.token(repo, True)
                return str(caught.exception)

            tokens.turn = entry
            with (
                mock.patch.object(agent, "mint", failing),
                ThreadPoolExecutor(waiting + 1) as pool,
            ):
                first = pool.submit(lookup, self.ONE)
                rest = [pool.submit(lookup, self.TWO) for _ in range(waiting)]
                said = {found.result() for found in (first, *rest)}
            self.assertEqual(said, {"away"})
            self.assertEqual(len(calls), 1)
            with mock.patch.object(agent, "mint", mint):
                self.assertEqual(tokens.token(self.ONE, True).reveal(), "ghs_minted1")


class ApiTokenTest(AgentCase):
    """The token that `epc api` reads with."""

    LISTED, OTHER = "owner/repo", "other/tools"

    def read(self, ws: Path, path: str) -> str:
        """The token that the host gets with a GET of path."""
        self.host.answers[f"/{path}"] = []
        agent.ACCOUNT_USERS.clear()
        with mock.patch.dict(os.environ, self.env, clear=True):
            items.show_api(path, cwd=ws, out=io.StringIO())
        _, _, header = self.host.authorizations[-1]
        return str(header).removeprefix("Bearer ")

    def test_a_repo_that_the_workspace_does_not_list_is_read_with_the_apps_token(self) -> None:
        self.configure()
        self.host.app(installed=[self.LISTED])
        ws = self.workspace("repo")
        for path in (f"repos/{self.OTHER}/releases", f"repos/{self.LISTED}/releases", "meta"):
            with self.subTest(path):
                self.assertEqual(self.read(ws, path), "ghs_minted1")
        # A token that the host refuses gives way to a new one.
        self.host.revoked.add("ghs_minted1")
        self.assertEqual(self.read(ws, "meta"), "ghs_minted2")

    def test_a_repo_that_the_workspace_does_not_list_is_read_with_the_accounts_token(
        self,
    ) -> None:
        tools = self.scratch / "tools"
        tools.mkdir()
        self.env["PATH"] = self.host.cli(tools)
        self.host.stored = "gho_stored"
        self.host.account()
        ws = self.workspace("repo", agent={"account": "octo-agent"})
        self.assertEqual(self.read(ws, f"repos/{self.OTHER}/releases"), "gho_account")

    def test_an_account_without_a_token_is_refused_and_not_read_with_the_users(self) -> None:
        tools = self.scratch / "tools"
        tools.mkdir()
        self.env["PATH"] = self.host.cli(tools)
        self.host.stored = "gho_stored"
        ws = self.workspace("repo", agent={"account": "octo-agent"})
        with self.assertRaisesRegex(items.Failure, "octo-agent.*gh auth login"):
            self.read(ws, f"repos/{self.OTHER}/releases")
        sent = [path for _, path, _ in self.host.authorizations]
        self.assertNotIn(f"/repos/{self.OTHER}/releases", sent)

    def test_a_path_that_names_no_repo_is_read_with_the_token_of_a_listed_repo_on_github(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=[self.LISTED])
        ws = self.workspace("repo")
        away = {"remotes": {"origin": "https://gitlab.com/owner/away.git"}}
        config_file = ws / "epicycle.json"
        listed = json.loads(config_file.read_text())["repos"]
        config_file.write_text(json.dumps({"repos": {"away": away, **listed}}))
        self.assertEqual(self.read(ws, "meta"), "ghs_minted1")
        config_file.write_text(json.dumps({"repos": {"away": away}}))
        with self.assertRaisesRegex(items.Failure, "epc repo add"):
            self.read(ws, "meta")

    def test_a_workspace_config_that_breaks_its_schema_gives_no_token(self) -> None:
        ws = self.workspace("repo")
        path = ws / "epicycle.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "other": 1}))
        with self.assertRaises(config.ConfigError):
            self.read(ws, "meta")
        self.assertEqual(self.host.authorizations, [])


class CacheFolderTest(AgentCase):
    def setUp(self) -> None:
        super().setUp()
        self.target = Path(os.path.realpath(self.scratch)) / "target"
        self.target.mkdir()
        self.link = self.scratch / "link"
        self.link.symlink_to(self.target)

    def test_the_agents_cache_is_the_agent_folder_of_epicycle_cache_else_of_xdg_cache_home_epicycle_else_of_home_cache_epicycle(
        self,
    ) -> None:
        home = {"HOME": str(self.link / "home")}
        cases = (
            (
                {
                    "EPICYCLE_CACHE": str(self.link / "own"),
                    "XDG_CACHE_HOME": str(self.link / "xdg"),
                    **home,
                },
                self.target / "own" / "agent",
            ),
            (
                {"XDG_CACHE_HOME": str(self.link / "xdg"), **home},
                self.target / "xdg" / "epicycle" / "agent",
            ),
            (home, self.target / "home" / ".cache" / "epicycle" / "agent"),
        )
        for env, expected in cases:
            with self.subTest(variables=sorted(env)):
                self.assertEqual(agent_cache(env), expected)

    def test_the_agents_cache_and_the_check_lock_resolve_one_cache_folder_under_every_setting_of_the_two_variables(
        self,
    ) -> None:
        for own in (None, self.link / "own"):
            for xdg in (None, self.link / "xdg"):
                env = {
                    "HOME": str(self.link / "home"),
                    **({"EPICYCLE_CACHE": str(own)} if own else {}),
                    **({"XDG_CACHE_HOME": str(xdg)} if xdg else {}),
                }
                with (
                    self.subTest(variables=sorted(env)),
                    mock.patch.dict(os.environ, env, clear=True),
                ):
                    folder = layout.cache_folder()
                    self.assertEqual(agent.cache_folder(), folder / "agent")
                    self.assertEqual(lock.lock_paths()[0], folder / "lock")
                    self.assertEqual(folder, Path(os.path.realpath(folder)))


class RefusalTest(AgentCase):
    def test_without_an_app_a_claude_code_session_refuses_a_write_and_writes_nothing(
        self,
    ) -> None:
        ws = self.workspace(REPO)
        path = ws / "epicycle.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "user": "alice"}))
        self.host.issue(REPO, 7, "alice")
        self.host.stored = "token"
        tools = self.scratch / "tools"
        tools.mkdir()
        self.host.cli(tools)
        found = f"{tools}{os.pathsep}{self.env['PATH']}"
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "issue", "needs", f"{REPO}#7"]
            + ["--ask", "name", "Choose the name"],
            cwd=ws,
            env=dict(self.env, CLAUDE_CODE_CHILD_SESSION="1", PATH=found),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("epc agent setup", run.stderr)
        self.assertEqual({path for path, _ in self.host.writes}, {"/stub/gh"})  # `gh auth token`

    def test_agent_token_refuses_without_an_app_naming_epc_agent_setup_in_one_line(self) -> None:
        self.assertIn("epc agent setup", self.refused(REPO))
        self.assertEqual(self.host.requests, [])

    def test_agent_token_refuses_an_unreadable_key_naming_its_path(self) -> None:
        missing = self.scratch / "missing.pem"
        self.configure(key=missing)
        self.host.app(installed=[REPO])
        self.assertIn(str(missing), self.refused(REPO))
        self.assertEqual(self.host.requests, [])

    def test_agent_token_refuses_a_key_wider_than_600_naming_its_chmod(self) -> None:
        self.configure()
        self.key.chmod(0o644)
        self.host.app(installed=[REPO])
        self.assertIn(f"chmod 600 {self.key}", self.refused(REPO))
        self.assertEqual(self.host.requests, [])

    def test_agent_token_refuses_where_openssl_is_missing_from_path(self) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        tools = self.scratch / "tools"
        tools.mkdir()
        git = shutil.which("git")
        assert git is not None
        (tools / "git").symlink_to(git)
        self.assertIn("openssl", self.refused(REPO, env={"PATH": str(tools)}))
        self.assertEqual(self.host.requests, [])

    def test_agent_token_refuses_a_repo_the_installation_leaves_out_naming_the_install_page(
        self,
    ) -> None:
        self.configure()
        self.host.app(slug="team-agents", installed=[REPO])
        message = self.refused("owner/elsewhere")
        self.assertIn("owner/elsewhere", message)
        self.assertIn("https://github.com/apps/team-agents/installations/new", message)
        self.assertEqual(self.host.writes, [])

    def test_agent_token_names_the_hosts_answer_where_a_mint_fails(self) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        for status, said in ((403, "refused"), (401, "check the app's ID and key")):
            with self.subTest(status=status):
                self.host.refuse(MINT.format(100), status)
                self.assertIn(said, self.refused(REPO))
        self.assertFalse(self.cache.exists())

    def test_agent_token_refuses_a_user_config_holding_no_valid_json_naming_its_fix(
        self,
    ) -> None:
        self.user_config.mkdir(parents=True)
        (self.user_config / "agent.json").write_text("{nope")
        message = self.refused(REPO)
        self.assertIn(str(self.user_config / "agent.json"), message)
        self.assertIn("fix its JSON, or delete the file and run `epc agent setup`", message)

    def test_agent_token_names_the_keys_path_where_openssl_cannot_sign(self) -> None:
        self.host.app(installed=[REPO])
        self.key.write_text("no key\n")
        self.configure()
        message = self.refused(REPO)
        self.assertIn(f"openssl cannot sign with the app's key {self.key}: ", message)
        self.assertEqual(self.host.requests, [])

    def test_agent_token_names_a_refused_jwt_for_a_401_and_the_hosts_answer_for_any_other_failed_installation_read(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        path = f"/repos/{REPO}/installation"
        for status, said in (
            (
                401,
                "Bad credentials: GitHub refused the app's token; check the app's ID and key",
            ),
            (503, f"cannot read the installation for {REPO}: 503 "),
        ):
            with self.subTest(status=status):
                self.host.deny(path, status, "Bad credentials" if status == 401 else "unavailable")
                self.assertIn(said, self.refused(REPO))
        self.assertEqual(self.host.writes, [])

    def test_agent_token_refuses_a_mint_answer_holding_no_token_and_caches_none(self) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        for minted in (None, "", 7, "two words"):
            with self.subTest(token=minted):
                self.host.server.posts[MINT.format(100)] = lambda data, minted=minted: (
                    201,
                    {"token": minted, "expires_at": "2099-01-01T00:00:00Z"},
                )
                self.assertIn(
                    f"cannot get a token for {REPO}: malformed answer",
                    self.refused(REPO),
                )
        self.assertFalse(self.cache.exists())

    def test_agent_token_refuses_a_key_wider_than_600_while_its_cache_holds_a_token(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=[REPO])
        self.token(REPO)
        self.key.chmod(0o644)
        self.assertIn(f"chmod 600 {self.key}", self.refused(REPO))


class AccountTest(AgentCase):
    ACCOUNT = "octo-agent"
    LOGIN = "`gh auth login` as that account"

    def setUp(self) -> None:
        super().setUp()
        tools = self.scratch / "tools"
        tools.mkdir()
        self.env["PATH"] = self.host.cli(tools)
        self.host.stored = "gho_stored"
        self.addCleanup(agent.REFUSED.clear)

    def account_config(self, login: str = ACCOUNT) -> None:
        self.user_config.mkdir(parents=True, exist_ok=True)
        (self.user_config / "agent.json").write_text(json.dumps({"account": login}))

    def account_workspace(self) -> Path:
        return self.workspace("one", agent={"account": self.ACCOUNT})

    def resolved(self, ws: Path, repo: str | None, write: bool, **env: str) -> str:
        """The token a request takes, or its refusal; gh's logins are read anew."""
        agent.ACCOUNT_USERS.clear()
        agent.ENV_USERS.clear()
        with mock.patch.dict(os.environ, {**self.env, **env}):
            try:
                return agent.Tokens(provider.PROVIDERS[0], ws).token(repo, write).reveal()
            except provider.HostError as error:
                return str(error)

    def test_find_identity_takes_the_workspaces_agent_field_then_the_machines_agent_json(
        self,
    ) -> None:
        app: dict[str, object] = {"app": 7, "key": str(self.key)}
        account: dict[str, object] = {"account": self.ACCOUNT}
        machines: tuple[Callable[[], None], ...] = (
            lambda: (self.user_config / "agent.json").unlink(missing_ok=True),
            self.configure,
            lambda: self.account_config("other-agent"),
        )
        nobody, machine_app, other = None, agent.App(1, self.key), agent.Account("other-agent")
        for number, (field, found) in enumerate(
            (
                (None, (nobody, machine_app, other)),
                (account, (agent.Account(self.ACCOUNT),) * 3),
                (app, (agent.App(7, self.key),) * 3),
            )
        ):
            ws = self.workspace("one", agent=field, folder=f"ws{number}")
            for make, expected in zip(machines, found):
                make()
                with (
                    self.subTest(field=field, expected=expected),
                    mock.patch.dict(os.environ, self.env),
                ):
                    self.assertEqual(agent.has_identity(ws), expected is not None)
                    if expected is None:
                        with self.assertRaises(agent.NoApp):
                            agent.find_identity(*agent.workspace_agent(ws))
                    else:
                        self.assertEqual(agent.find_identity(*agent.workspace_agent(ws)), expected)

    def test_an_account_of_agent_json_that_is_the_workspaces_user_is_refused(self) -> None:
        ws = self.workspace("one")
        path = ws / "epicycle.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "user": "Octo-Agent"}))
        self.account_config()
        self.host.account()
        for write in (False, True):
            line = self.resolved(ws, "owner/one", write)
            for value in ("user", "Octo-Agent", "agent.json", str(path)):
                self.assertIn(value, line)
        self.assertEqual(self.host.requests, [])

    def test_agent_json_refuses_an_account_beside_an_app_and_a_malformed_login(self) -> None:
        self.user_config.mkdir(parents=True, exist_ok=True)
        for entry in ({"account": "a b"}, {"account": "octo", "app": 1}, {}, []):
            (self.user_config / "agent.json").write_text(json.dumps(entry))
            with self.subTest(entry=entry), mock.patch.dict(os.environ, self.env):
                with self.assertRaises(agent.Failure) as caught:
                    agent.find_identity(None, {})
                self.assertIn(str(self.user_config / "agent.json"), str(caught.exception))
                self.assertNotIsInstance(caught.exception, agent.NoApp)

    def test_account_user_takes_ghs_login_of_that_name_else_gh_token_where_it_is_that_logins(
        self,
    ) -> None:
        self.host.accounts["gho_own"] = {"login": "Octo-Agent", "id": 4200}
        self.host.accounts["gho_other"] = {"login": "someone", "id": 7}
        for name, held, variable, found in (
            ("gh's", "gho_own", "gho_other", "gho_own"),
            ("GH_TOKEN's", None, "gho_own", "gho_own"),
            ("another's", None, "gho_other", None),
            ("another's under the name", "gho_other", "gho_other", None),
            ("one the host refuses", "gho_revoked", "gho_own", "gho_own"),
            ("none", None, "", None),
        ):
            agent.ACCOUNT_USERS.clear()
            self.host.revoked.add("gho_revoked")
            self.host.gh_users = {self.ACCOUNT: held} if held else {}
            env = {**self.env, "GH_TOKEN": variable, "EPICYCLE_AGENT": "1"}
            with self.subTest(name), mock.patch.dict(os.environ, env):
                if found:
                    user = agent.account_user(self.ACCOUNT)
                    self.assertEqual((user.token.reveal(), user.number), (found, 4200))
                    self.assertNotIn(found, repr(user))
                    continue
                with self.assertRaises(agent.NoLogin) as caught:
                    agent.account_user(self.ACCOUNT)
                self.assertIn(self.ACCOUNT, str(caught.exception))
                self.assertIn(self.LOGIN, str(caught.exception))
        self.assertEqual([path for path, _ in self.host.writes if path != "/stub/gh"], [])

    def test_an_agent_is_told_to_ask_the_user_for_a_step_of_theirs_and_a_person_to_run_it(
        self,
    ) -> None:
        ws = self.account_workspace()
        for agents in ("1", ""):
            env = {**self.env, "EPICYCLE_AGENT": agents, "CLAUDE_CODE_CHILD_SESSION": ""}
            agent.ACCOUNT_USERS.clear()
            with self.subTest(agent=agents), mock.patch.dict(os.environ, env):
                with self.assertRaises(agent.NoLogin) as caught:
                    agent.account_user(self.ACCOUNT)
                refused = agent.Tokens(provider.PROVIDERS[0], ws).refused_fix()
                for line in (str(caught.exception), refused):
                    self.assertIn(self.LOGIN, line)
                host = provider.PROVIDERS[0]
                steps = (str(caught.exception), refused, host.no_token(), agent.no_app())
                for line in steps:
                    self.assertEqual("ask the user to run" in line, bool(agents), line)
                    self.assertEqual(line.count("ask the user"), bool(agents), line)
                # A line that speaks to the user in an agent's session too.
                for line in (host.token_fix(to_user=True), agent.no_app(to_user=True)):
                    self.assertNotIn("ask the user", line)

    def gh_calls(self) -> int:
        return sum(path == "/stub/gh" for path, _ in self.host.writes)

    def test_a_401_asks_gh_again_and_repeats_the_request_with_another_token(self) -> None:
        ws = self.account_workspace()
        self.host.repo("owner/one")
        host = provider.PROVIDERS[0]
        env = {**self.env, "EPICYCLE_AGENT": "1"}

        def user(token: str) -> None:
            self.host.stored = token

        def account(token: str) -> None:
            self.host.account(token=token)

        for name, login_as, path, repo, step in (
            ("the user's", user, "/user", None, "`gh auth login`"),
            ("the account's", account, "/repos/owner/one", "owner/one", self.LOGIN),
        ):
            agent.ACCOUNT_USERS.clear()
            self.host.revoked = set()
            login_as("gho_first")
            with self.subTest(name), mock.patch.dict(os.environ, env):
                session = provider.Session(host, tokens=agent.Tokens(host, ws))
                session.get(host.base() + path)
                login_as("gho_second")
                self.host.revoked = {"gho_first"}
                before = self.gh_calls()
                session.get(host.base() + path)
                self.assertEqual(self.gh_calls() - before, 1)
                assert session.tokens is not None
                self.assertEqual(session.tokens.token(repo, False).reveal(), "gho_second")

                self.host.revoked.add("gho_second")
                before = self.gh_calls()
                with self.assertRaises(provider.HostError) as caught:
                    session.get(host.base() + path)
                line = str(caught.exception)
                self.assertEqual(caught.exception.status, 401)
                self.assertEqual((line.count("401"), line.count(step)), (1, 1), line)
                self.assertNotIn("gho_", line)
                self.assertEqual(self.gh_calls() - before, 1)

    def fake_gh(self, script: str) -> dict[str, str]:
        """An agent session's environment whose gh runs script."""
        folder = Path(tempfile.mkdtemp(dir=self.scratch))
        (folder / "gh").write_text(f"#!/bin/sh\n{script}\n")
        (folder / "gh").chmod(0o755)
        path = f"{folder}:{os.environ.get('PATH', '')}"
        return {**self.env, "PATH": path, "EPICYCLE_AGENT": "1"}

    def test_a_failing_gh_is_asked_once_for_requests_refused_together_and_anew_for_a_later_one(
        self,
    ) -> None:
        ws = self.account_workspace()
        self.host.repo("owner/one")
        host = provider.PROVIDERS[0]
        token, broken, log = (self.scratch / name for name in ("token", "broken", "log"))
        env = self.fake_gh(
            f"echo >>{log}\n"
            f"if [ -e {broken} ]; then sleep 0.5; echo 'keyring locked' >&2; exit 1; fi\n"
            f"cat {token}"
        )

        def calls() -> int:
            return len(log.read_text().splitlines())

        def cause(session: provider.Session, path: str) -> str:
            with self.assertRaises(provider.HostError) as caught:
                session.get(host.base() + path)
            return str(caught.exception)

        for name, path in (("the user's", "/user"), ("the account's", "/repos/owner/one")):
            agent.ACCOUNT_USERS.clear()
            self.host.revoked = set()
            self.host.stored = "gho_first"
            self.host.account(token="gho_first")
            token.write_text("gho_first")
            broken.unlink(missing_ok=True)
            with self.subTest(name), mock.patch.dict(os.environ, env):
                session = provider.Session(host, tokens=agent.Tokens(host, ws))
                session.get(host.base() + path)
                assert session.tokens is not None
                self.host.revoked = {"gho_first"}
                broken.touch()

                together, renew = threading.Barrier(8), session.tokens.renew

                def at_once(repo: str | None, refused: environment.Secret | None) -> bool:
                    together.wait(10)
                    return renew(repo, refused)

                before = calls()
                with (
                    mock.patch.object(session.tokens, "renew", at_once),
                    ThreadPoolExecutor(8) as pool,
                ):
                    lines = list(pool.map(lambda _: cause(session, path), range(8)))
                self.assertEqual(calls() - before, 1)
                for line in lines:
                    self.assertIn("keyring locked", line)
                    self.assertNotIn("gho_", line)

                broken.unlink()
                self.host.stored = "gho_second"
                self.host.account(token="gho_second")
                token.write_text("gho_second")
                session.get(host.base() + path)

                self.host.revoked.add("gho_second")
                broken.touch()
                session.tokens.refusals = {}
                before = calls()
                for _ in range(5):
                    self.assertIn("keyring locked", cause(session, path))
                self.assertEqual(calls() - before, 1)

    def test_a_write_refused_while_gh_fails_marks_no_run_and_can_be_tried_again(self) -> None:
        ws = self.account_workspace()
        self.host.repo("owner/one")
        self.host.issue("owner/one", 7, "alice", body="Text.")
        path = "/repos/owner/one/issues/7"
        token, broken, log = (self.scratch / name for name in ("token", "broken", "log"))
        env = self.fake_gh(
            f"echo >>{log}\n"
            f"if [ -e {broken} ]; then echo 'keyring locked' >&2; exit 1; fi\n"
            f"cat {token}"
        )
        self.host.stored = "gho_first"
        self.host.account(token="gho_first")
        token.write_text("gho_first")
        agent.ACCOUNT_USERS.clear()
        host = provider.PROVIDERS[0]
        calls = []

        def expire() -> None:
            self.host.revoked = {"gho_first"}
            broken.touch()
            calls.append(len(log.read_text().splitlines()))

        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(provider, "UNSETTLED", []) as unsettled,
        ):
            session = provider.Session(host, tokens=agent.Tokens(host, ws))
            self.host.after_read(path, expire)
            with self.assertRaises(provider.HostError) as caught:
                session.edit_body("owner/one", 7, lambda held: f"{held} Ours.", claim=True)
        self.assertEqual((caught.exception.sent, unsettled), (401, []))
        self.assertFalse(host.refused(caught.exception))
        self.assertIn("keyring locked", str(caught.exception))
        self.assertNotIn("gho_", str(caught.exception))
        self.assertEqual(len(log.read_text().splitlines()) - calls[0], 1)
        self.assertEqual(self.host.answers[path]["body"], "Text.")

    def test_an_account_without_a_login_is_asked_of_gh_once_by_each_tokens(self) -> None:
        ws = self.account_workspace()
        self.host.repo("owner/one")
        self.host.repo("owner/other")
        log = self.scratch / "log"
        env = self.fake_gh(
            f'echo >>{log}\ncase "$*" in *--user*) echo "no oauth token found" >&2; exit 1;; '
            "*) echo gho_stored;; esac"
        )
        agent.ACCOUNT_USERS.clear()
        host = provider.PROVIDERS[0]

        def asked(reads: int) -> int:
            log.write_text("")
            session = provider.Session(host, tokens=agent.Tokens(host, ws))
            for _ in range(reads):
                for repo in ("owner/one", "owner/other"):
                    session.get(f"{host.base()}/repos/{repo}")
            return len(log.read_text().splitlines())

        with mock.patch.dict(os.environ, {**env, "GH_TOKEN": ""}):
            once = asked(1)
            self.assertEqual((asked(20), asked(20)), (once, once))
        self.assertLessEqual(once, 2)

    def test_a_gh_that_fails_gives_its_cause_and_asks_for_no_first_login(self) -> None:
        ws = self.workspace("one")
        for name, script, limit, cause in (
            ("outlasts the limit", "exec sleep 30", 0.5, "0.5 s"),
            (
                "has an expired login",
                "echo gho_printed; echo 'the login has expired' >&2; echo more >&2; exit 1",
                provider.GH_TIMEOUT,
                "the login has expired",
            ),
        ):
            with (
                self.subTest(name),
                mock.patch.dict(os.environ, self.fake_gh(script)),
                mock.patch.object(provider, "GH_TIMEOUT", limit),
            ):
                with self.assertRaises(provider.HostError) as caught:
                    agent.Tokens(provider.PROVIDERS[0], ws)
                line = str(caught.exception)
                self.assertIn(cause, line)
                for absent in ("GH_TOKEN", "gh auth login", "gho_", "more"):
                    self.assertNotIn(absent, line)

    def test_where_gh_fails_the_accounts_gh_token_serves_else_ghs_cause_shows(self) -> None:
        self.host.accounts["gho_own"] = {"login": self.ACCOUNT, "id": 4200}
        env = self.fake_gh("exec sleep 30")
        with mock.patch.object(provider, "GH_TIMEOUT", 0.5):
            for held, found in (("gho_own", True), ("", False)):
                agent.ACCOUNT_USERS.clear()
                with (
                    self.subTest(held=held),
                    mock.patch.dict(os.environ, {**env, "GH_TOKEN": held}),
                ):
                    if found:
                        self.assertEqual(agent.account_user(self.ACCOUNT).token.reveal(), held)
                        continue
                    with self.assertRaises(agent.Failure) as caught:
                        agent.account_user(self.ACCOUNT)
                    self.assertNotIsInstance(caught.exception, agent.NoLogin)
                    self.assertIn("0.5 s", str(caught.exception))
                    self.assertTrue(agent.holds_login(provider.PROVIDERS[0], self.ACCOUNT))

    def test_the_user_of_gh_token_is_read_once_a_run_while_gh_is_asked_again(self) -> None:
        self.host.accounts["gho_own"] = {"login": "alice", "id": 1}
        log = self.scratch / "log"
        env = self.fake_gh(f"echo >>{log}; echo 'no oauth token found' >&2; exit 1")
        agent.ACCOUNT_USERS.clear()
        agent.ENV_USERS.clear()
        with (
            mock.patch.dict(os.environ, {**env, "GH_TOKEN": "gho_own"}),
            mock.patch.object(
                provider.Session, "get", autospec=True, side_effect=provider.Session.get
            ) as get,
        ):
            for _ in range(5):
                with self.assertRaises(agent.NoLogin):
                    agent.account_user(self.ACCOUNT)
        self.assertEqual((len(log.read_text().splitlines()), get.call_count), (5, 1))

    def test_epc_doctor_names_the_failure_of_the_active_login_not_of_the_accounts(self) -> None:
        ws = self.account_workspace()
        account = self.host.account()
        env = self.fake_gh(
            f'case "$*" in *--user*) echo {account};; *) echo "keyring locked" >&2; exit 1;; esac'
        )
        agent.ACCOUNT_USERS.clear()
        with mock.patch.dict(os.environ, env):
            [finding] = agent.doctor(ws, [("one", "owner/one")])
        self.assertIn("keyring locked", finding.text)
        self.assertNotIn(self.ACCOUNT, finding.text)
        self.assertNotIn(account, finding.text)

    def test_account_user_reads_a_login_once_a_run_and_raises_a_failure_of_the_host(self) -> None:
        self.host.account()
        with mock.patch.dict(os.environ, self.env):
            for status in (403, 404, 500):
                self.host.deny("/user", status)
                with (
                    self.subTest(status=status),
                    mock.patch("time.sleep"),
                    self.assertRaises(agent.Failure) as caught,
                ):
                    agent.account_user(self.ACCOUNT)
                self.assertNotIsInstance(caught.exception, agent.NoLogin)
            self.host.deny("/user", None)
            del self.host.requests[:]
            for _ in range(2):
                agent.account_user(self.ACCOUNT)
        self.assertEqual(self.host.requests, ["/user"])

    def test_a_gh_token_the_host_names_no_user_for_leaves_a_read_the_users_token(self) -> None:
        ws = self.account_workspace()
        self.host.deny("/user", 403)
        env = {"EPICYCLE_AGENT": "1", "GH_TOKEN": "ghs_app"}
        self.assertEqual(self.resolved(ws, "owner/one", False, **env), "gho_stored")
        self.assertIn(self.LOGIN, self.resolved(ws, "owner/one", True, **env))

    def test_a_request_takes_the_accounts_token_for_a_listed_repo_alone(self) -> None:
        ws = self.account_workspace()
        self.host.account()
        for env in ({}, {"EPICYCLE_AGENT": "1"}, {"CLAUDE_CODE_CHILD_SESSION": "1"}):
            user = "gho_stored" if env else self.env["GH_TOKEN"]
            with self.subTest(env=env):
                for write in (False, True):
                    self.assertEqual(self.resolved(ws, "Owner/One", write, **env), "gho_account")
                self.assertEqual(self.resolved(ws, "other/lib", False, **env), user)
                self.assertEqual(self.resolved(ws, None, False, **env), user)
                self.assertIn("epc repo add", self.resolved(ws, "other/lib", True, **env))

    def test_an_unlisted_repo_stays_unread_where_ghs_active_login_is_the_accounts(self) -> None:
        ws = self.account_workspace()
        self.host.stored = self.host.account()
        line = self.resolved(ws, "other/lib", False, EPICYCLE_AGENT="1")
        self.assertIn("other/lib", line)
        self.assertNotIn("gho_account", line)

    def upstream_workspace(self) -> Path:
        """A workspace of the user alice, whose repo owner/one lists the upstream up/one."""
        ws = self.account_workspace()
        path = ws / "epicycle.json"
        data = json.loads(path.read_text())
        data["repos"]["one"]["remotes"]["upstream"] = "https://github.com/up/one.git"
        path.write_text(json.dumps({**data, "user": "alice"}))
        return ws

    def test_the_accounts_token_reads_a_listed_upstream_where_gh_holds_no_login_of_the_user(
        self,
    ) -> None:
        ws = self.upstream_workspace()
        account = self.host.account()
        switch, login = "`gh auth switch --user alice`", "`gh auth login` as alice"
        for name, active, alice, read, fix in (
            ("no login", None, False, account, ""),
            ("the account's alone", account, False, account, login),
            ("the account's active beside the user's", account, True, switch, switch),
            ("the user's active", "gho_stored", True, "gho_stored", None),
        ):
            with self.subTest(name):
                self.host.stored = active
                self.host.gh_users.pop("alice", None)
                if alice:
                    self.host.gh_users["alice"] = "gho_stored"
                env = {"EPICYCLE_AGENT": "1", "GH_TOKEN": account}
                found = self.resolved(ws, "Up/One", False, **env)
                if read in (account, "gho_stored"):
                    self.assertEqual(found, read)
                else:
                    self.assertIn(read, found)
                    self.assertNotIn("post", found)
                refusal = self.resolved(ws, "up/one", True, **env)
                self.assertIn("give the user the text to post there", refusal)
                other = self.resolved(ws, "other/lib", False, **env)
                if fix is None:
                    self.assertEqual(other, "gho_stored")
                else:
                    self.assertIn("epc repo add", other)
                    self.assertIn(fix, other)

    def test_a_read_of_a_repo_the_cloud_session_lacks_names_the_session_to_open(self) -> None:
        ws = self.upstream_workspace()
        self.host.deny(
            "/repos/up/one", 403, "GitHub access to up/one is not enabled for this session"
        )
        env = {**self.env, **self.host.cloud_env("cse_first")}
        with mock.patch.dict(os.environ, env):
            session = provider.session_of(provider.PROVIDERS[0], ws)
            with self.assertRaises(provider.HostError) as caught:
                session.repo("up/one")
        said = str(caught.exception)
        self.assertIn("open a session with up/one too", said)
        self.assertNotIn("not enabled", said)

    def test_in_a_cloud_session_a_missing_identity_login_or_token_names_its_setup(self) -> None:
        ws = self.upstream_workspace()
        host = provider.PROVIDERS[0]
        with mock.patch.dict(os.environ, {**self.env, "EPICYCLE_AGENT": "1"}):
            here = agent.no_app(), host.no_token(), agent.Tokens(host, ws).refused_fix()
        for line in here:
            self.assertRegex(line, "`(gh auth login|epc agent setup)`")
        with mock.patch.dict(os.environ, {**self.env, **self.host.cloud_env("cse_first")}):
            tokens = agent.Tokens(host, ws)
            lines = [agent.no_app(), host.no_token(), tokens.refused_fix()]
        env = {**self.host.cloud_env("cse_first"), "GH_TOKEN": "gho_other"}
        lines += [self.resolved(ws, repo, False, **env) for repo in ("owner/one", "up/one", None)]
        bare = self.workspace("two")
        env["XDG_CONFIG_HOME"] = str(self.scratch / "none")
        with mock.patch.dict(os.environ, {**self.env, **env}):
            command = "gh pr comment 3 -b hi"
            lines.append(guard.check(command, str(bare), guard.Checkouts()) or "")
        for line in lines:
            with self.subTest(line):
                self.assertIn(provider.CLOUD_SESSIONS, line)
                self.assertNotRegex(line, "gh auth|agent setup")

    def test_epc_doctor_names_the_switch_where_ghs_active_login_is_the_accounts(self) -> None:
        ws = self.upstream_workspace()
        account = self.host.account()
        self.host.gh_users["alice"] = "gho_stored"
        with mock.patch.dict(os.environ, {**self.env, "GH_TOKEN": ""}):
            path = ws / "epicycle.json"
            data = json.loads(path.read_text())
            for active, user, lines in (
                (account, "alice", 1),
                (account, None, 1),
                ("gho_stored", "alice", 0),
                (None, "alice", 0),
            ):
                with self.subTest(active=active, user=user):
                    path.write_text(json.dumps({**data, "user": user}))
                    self.host.stored = active
                    findings = agent.doctor(ws, [("one", "owner/one")])
                    self.assertEqual(len(findings), lines)
                    for finding in findings:
                        self.assertEqual(finding.kind, style.NEEDS)
                        switch = f"gh auth switch --user {user or '<login>'}"
                        self.assertEqual(finding.command, switch)
                        self.assertIn(f"`{switch}`", finding.text)

    def test_a_terminal_whose_variable_holds_the_accounts_token_names_the_variable(self) -> None:
        ws = self.upstream_workspace()
        account = self.host.account()
        self.host.stored = self.host.gh_users["alice"] = "gho_stored"
        for name in provider.TOKEN_VARIABLES:
            env = {
                "GH_TOKEN": "",
                "EPICYCLE_AGENT": "",
                "CLAUDE_CODE_CHILD_SESSION": "",
                name: account,
            }
            with self.subTest(name):
                for repo in ("other/lib", "up/one"):
                    line = self.resolved(ws, repo, False, **env)
                    self.assertIn(f"unset {name}", line)
                    self.assertNotIn("gh auth switch", line)
                with mock.patch.dict(os.environ, {**self.env, **env}):
                    self.assertEqual(agent.doctor(ws, [("one", "owner/one")]), [])

    def test_without_a_login_of_the_account_a_read_takes_the_users_token_and_a_write_is_refused(
        self,
    ) -> None:
        ws = self.account_workspace()
        for env in ({}, {"EPICYCLE_AGENT": "1"}):
            user = "gho_stored" if env else self.env["GH_TOKEN"]
            with self.subTest(env=env):
                self.assertEqual(self.resolved(ws, "owner/one", False, **env), user)
                line = self.resolved(ws, "owner/one", True, **env)
                self.assertIn(self.ACCOUNT, line)
                self.assertIn(self.LOGIN, line)

    def test_where_the_account_is_the_only_login_a_request_naming_no_repo_takes_its_token(
        self,
    ) -> None:
        ws = self.account_workspace()
        self.host.stored = None
        self.host.gh_users = {}
        self.host.accounts["gho_own"] = {"login": self.ACCOUNT, "id": 4200}
        env = {"EPICYCLE_AGENT": "1", "GH_TOKEN": "gho_own"}
        self.assertEqual(self.resolved(ws, None, False, **env), "gho_own")

    def test_epc_doctor_names_an_account_gh_holds_no_login_of(self) -> None:
        ws = self.account_workspace()
        with mock.patch.dict(os.environ, self.env):
            for held in (False, True):
                agent.ACCOUNT_USERS.clear()
                if held:
                    self.host.account()
                findings = agent.doctor(ws, [("one", "owner/one")])
                self.assertEqual(len(findings), 0 if held else 1)
                if not held:
                    [finding] = findings
                    self.assertEqual(finding.kind, style.NEEDS)
                    self.assertIn(self.ACCOUNT, finding.text)
                    self.assertIn(self.LOGIN, finding.text)

    def test_the_guard_passes_a_gh_write_in_a_workspace_with_an_account(self) -> None:
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "guard"],
            input=guard_input("gh pr comment 3 -b hi", self.account_workspace()),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((run.returncode, run.stderr), (0, ""))


class MissingAppTest(AgentCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.app(installed=[REPO])
        for path in ("/app", f"/repos/{REPO}/installation"):
            self.host.deny(path, 404, "Integration not found")

    def test_a_command_with_a_configured_app_the_host_lacks_fails_in_one_line_naming_the_app_and_epc_agent_setup(
        self,
    ) -> None:
        ws = self.workspace("repo", agent={"app": 1, "key": str(self.key)})
        plain = self.workspace("repo", folder="plain")
        config_file = self.user_config / "agent.json"
        field = ws.resolve() / "epicycle.json"
        sources = (
            (
                "the user's config",
                plain,
                f"the agents' app in {config_file}; correct its app and key, "
                "or delete the file and run `epc agent setup`",
            ),
            (
                "the workspace's agent field",
                ws,
                f"the agents' app in the agent field of {field}; correct that "
                "field, or run `epc agent setup` and set the field to the new app",
            ),
        )
        self.configure()
        for label, cwd, said in sources:
            with self.subTest(source=label):
                message = self.refused(REPO, cwd=cwd)
                self.assertIn(f"GitHub has no app 1, {said}", message)
        self.host.issue(REPO, 7, "alice", title="The title")
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "issue", "view", f"{REPO}#7"],
            cwd=plain,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(f"GitHub has no app 1, the agents' app in {config_file}; ", run.stderr)
        self.assertIn("epc agent setup", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_a_read_taking_a_404_as_none_refuses_with_a_configured_app_the_host_lacks(self) -> None:
        self.configure()
        with mock.patch.dict(os.environ, self.env):
            session = provider.session_of(provider.PROVIDERS[0], self.workspace("repo"))
            with self.assertRaises(provider.HostError) as caught:
                session.holds(REPO, "README.md", "main")
        self.assertIsInstance(caught.exception, provider.Refused)
        self.assertIn("GitHub has no app 1, ", str(caught.exception))

    def test_epc_doctor_counts_a_configured_app_the_host_lacks_as_a_problem_naming_epc_agent_setup(
        self,
    ) -> None:
        self.configure()
        self.user_config.chmod(0o700)
        with mock.patch.dict(os.environ, self.env):
            [finding] = agent.doctor(self.scratch, [("repo", REPO)])
        self.assertEqual(finding.kind, style.FAILED)
        self.assertIn("GitHub has no app 1, ", finding.text)
        self.assertIn("epc agent setup", finding.text)


class ListedTest(AgentCase):
    """The workspace's repos take the app's token."""

    LISTED, OTHER, UPSTREAM = "owner/repo", "other/tools", "source/repo"

    def setUp(self) -> None:
        super().setUp()
        self.configure()
        self.host.app(installed=[self.LISTED, self.OTHER, self.UPSTREAM])
        self.ws = self.workspace("repo")
        self.list_repos({"repo": self.LISTED})
        patched = mock.patch.dict(os.environ, self.env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)

    def list_repos(self, repos: dict[str, str]) -> None:
        data = {
            name: {
                "remotes": {
                    "origin": f"https://github.com/{repo}.git",
                    "upstream": f"https://github.com/{self.UPSTREAM}.git",
                }
            }
            for name, repo in repos.items()
        }
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": data}))

    def name_user(self, login: object) -> None:
        path = self.ws / "epicycle.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "user": login}))

    def checkout(self, repo: str) -> Path:
        folder = self.scratch / "checkout"
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
        url = f"https://github.com/{repo}.git"
        subprocess.run(["git", "remote", "add", "origin", url], cwd=folder, check=True)
        return folder

    def session(self, cwd: Path | None = None) -> tuple[provider.Session, agent.Tokens]:
        session = provider.session_of(provider.PROVIDERS[0], cwd or self.ws)
        assert session.tokens is not None
        return session, session.tokens

    def refusal(self, tokens: agent.Tokens, repo: str | None) -> str:
        with self.assertRaises(provider.HostError) as caught:
            tokens.token(repo, True)
        return str(caught.exception)

    def test_a_repo_is_listed_in_any_letter_case_and_none_outside_a_workspace_and_checkout(
        self,
    ) -> None:
        self.assertTrue(agent.lists(self.ws, self.LISTED.upper()))
        self.assertFalse(agent.lists(self.scratch, self.LISTED))

    def test_an_entry_that_breaks_its_schema_lists_the_repo_of_its_origin(self) -> None:
        origin = f"https://github.com/{self.OTHER}.git"
        for entry, listed in (
            ({"remotes": {"origin": origin}, "other": 1}, True),
            ({"remotes": {"origin": origin, "upstream": 3}, "check": {"task": 3}}, True),
            ({"remotes": {"origin": 3}}, False),
            ({"remotes": {}}, False),
            ("tools", False),
        ):
            with self.subTest(entry=entry):
                self.list_repos({"repo": self.LISTED})
                data = json.loads((self.ws / "epicycle.json").read_text())
                data["repos"]["tools"] = entry
                (self.ws / "epicycle.json").write_text(json.dumps(data))
                self.assertTrue(agent.lists(self.ws, self.LISTED))
                self.assertEqual(agent.lists(self.ws, self.OTHER), listed)

    def test_the_epc_repo_add_a_refusal_names_takes_a_folder_name_the_workspace_leaves_free(
        self,
    ) -> None:
        url = f"https://github.com/{self.OTHER}.git"
        for held, argument in (
            ([], url),
            (["Tools"], f"other-tools={url}"),
            (["tools", "other-tools"], f"other-tools-2={url}"),
        ):
            with self.subTest(held=held):
                self.list_repos(dict.fromkeys(held, self.LISTED))
                self.assertIn(
                    f"run `epc repo add {argument}`", str(agent.unlisted(self.ws, self.OTHER))
                )
        with self.subTest("no folder name is left for it"):
            self.assertIn("../..", str(agent.unlisted(self.ws, "../..")))

    def test_an_unlisted_repo_takes_the_users_token_for_a_read_and_refuses_a_write_naming_epc_repo_add_but_for_an_upstream(
        self,
    ) -> None:
        tokens = self.session()[1]
        for repo in (self.OTHER, self.UPSTREAM):
            with self.subTest(repo=repo):
                self.assertEqual(tokens.token(repo, False).reveal(), self.env["GH_TOKEN"])
                added = repo == self.OTHER
                refusals = [self.refusal(tokens, repo)]
                self.assertFalse(tokens.renew(repo, tokens.token(repo, False)))
                refusals.append(self.refused(repo, cwd=self.ws))
                for refusal in refusals:
                    self.assertIn(repo, refusal)
                    self.assertEqual("run `epc repo add " in refusal, added, refusal)
        self.assertEqual(self.host.minted, [])

    def test_a_refused_write_words_its_step_for_an_agent_or_a_person(self) -> None:
        tokens = self.session()[1]
        add = "`epc repo add https://github.com/other/tools.git`"
        upstream = {}
        for agents in ("1", ""):
            env = {"EPICYCLE_AGENT": agents, "CLAUDE_CODE_CHILD_SESSION": ""}
            with self.subTest(agent=agents), mock.patch.dict(os.environ, env):
                refusal = self.refusal(tokens, self.OTHER)
                self.assertIn(add, refusal)
                self.assertEqual("ask the user" in refusal, bool(agents), refusal)
                upstream[agents] = self.refusal(tokens, self.UPSTREAM)
                self.assertNotIn("epc repo add", upstream[agents])
        self.assertNotEqual(upstream["1"], upstream[""])

    def test_a_refused_read_of_an_upstream_names_the_login_and_no_text_to_post(self) -> None:
        tools = self.scratch / "tools"
        tools.mkdir()
        env = {"PATH": self.host.cli(tools), "EPICYCLE_AGENT": "1", "GH_TOKEN": ""}
        self.host.stored = None
        with mock.patch.dict(os.environ, env):
            tokens = self.session()[1]
            with self.assertRaises(provider.HostError) as caught:
                tokens.token(self.UPSTREAM, False)
        line = str(caught.exception)
        self.assertIn(self.UPSTREAM, line)
        self.assertIn("ask the user to run `gh auth login`", line)
        self.assertNotIn("post", line)

    def test_a_refused_write_that_a_command_reports_is_left_out_at_its_end_and_its_twin_is_not(
        self,
    ) -> None:
        refused = mock.patch.object(agent, "REFUSED", [])
        refused.start()
        self.addCleanup(refused.stop)
        session = self.session()[0]
        pull = provider.Details(
            *(self.OTHER, 7, "pr", "open", "alice", "title", ""),
            *((), "", "", False),
        )

        def end() -> tuple[int, str]:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                return cli.refused_writes("sync", 0), err.getvalue()

        def report() -> None:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                tracking.write_base(session, pull, "main", "done")
            self.assertIn(self.OTHER, out.getvalue())

        report()
        self.assertEqual(end(), (0, ""))
        with self.assertRaises(provider.Refused) as twin:
            session.comment(self.OTHER, 7, "text")
        report()
        self.assertEqual(agent.REFUSED, [twin.exception])
        status, said = end()
        self.assertEqual(status, 1)
        self.assertIn(str(twin.exception), said)

    def test_an_unlisted_repo_is_refused_as_one_after_the_host_refused_the_apps_jwt(self) -> None:
        tokens = self.session()[1]
        tokens.refusals = {agent.JWT: provider.HostError("the host refused the JWT", 401)}
        self.assertIn("the JWT", self.refusal(tokens, self.LISTED))
        self.assertIn(f"{self.OTHER}; run `epc repo add ", self.refusal(tokens, self.OTHER))

    def test_outside_a_workspace_the_checkouts_origin_alone_takes_the_apps_token(self) -> None:
        tokens = self.session(self.checkout(self.OTHER))[1]
        self.assertEqual(self.host.minted_for.get(tokens.token(self.OTHER, True).reveal()), "other")
        refusal = self.refusal(tokens, self.LISTED)
        self.assertIn(f"{self.LISTED}'s workspace or checkout", refusal)
        self.assertNotIn("epc repo add", refusal)
        self.assertEqual(len(self.host.minted), 1)

    def test_a_repo_added_to_the_workspace_takes_the_apps_token_in_the_same_run(self) -> None:
        tokens = self.session()[1]
        self.refusal(tokens, self.OTHER)
        self.list_repos({"repo": self.LISTED, "tools": self.OTHER})
        self.assertEqual(self.host.minted_for.get(tokens.token(self.OTHER, True).reveal()), "other")

    def test_only_the_user_and_the_apps_bot_are_core_in_an_unlisted_repo(self) -> None:
        self.host.bot_app("helper", "carol")
        for repo in (self.LISTED, self.OTHER):
            self.host.permission(repo, "carol", "admin")
        session = self.session()[0]
        for author, core in (
            ("alice", True),
            ("agents[bot]", True),
            ("carol", False),
            ("helper[bot]", False),
        ):
            with self.subTest(author=author):
                self.assertEqual(session.trusted(self.OTHER, author), core)
        self.assertTrue(session.trusted(self.LISTED, "carol"))
        self.assertEqual(
            [path for path in self.host.requests if path.startswith(f"/repos/{self.OTHER}")], []
        )

    def test_without_the_app_only_the_user_is_core_in_an_unlisted_repo(self) -> None:
        (self.user_config / "agent.json").unlink()
        self.host.login = "dana"
        self.host.permission(self.OTHER, "carol", "admin")
        session = self.session()[0]
        self.assertTrue(session.trusted(self.OTHER, "dana"))
        self.assertFalse(session.trusted(self.OTHER, "carol"))

    def test_the_workspaces_user_field_gives_and_takes_no_trust(self) -> None:
        self.host.permission(self.LISTED, "erin", "read")
        for app, own in ((True, "alice"), (False, "dana")):
            if not app:
                (self.user_config / "agent.json").unlink()
                self.host.login = own
            self.list_repos({"repo": self.LISTED})
            for user in (None, "erin", ["erin"]):
                if user:
                    self.name_user(user)
                session = self.session()[0]
                if not isinstance(user, list):
                    self.assertEqual(session.user, user)
                for repo in (self.LISTED, self.OTHER):
                    with self.subTest(app=app, user=user, repo=repo):
                        self.assertTrue(session.trusted(repo, own))
                        self.assertFalse(session.trusted(repo, "erin"))


class AppTest(AgentCase):
    def test_the_agents_bot_is_the_apps_slug_with_bot_beside_its_owners_login(self) -> None:
        self.host.app(7, slug="team-agents", owner="carol")
        with mock.patch.dict(os.environ, {**self.host.env(), **self.host.app_env(7)}):
            self.assertEqual(
                agent.identity(agent.find_app(None, {})), ("team-agents[bot]", "carol")
            )

    def test_the_workspaces_epicycle_json_refuses_an_agent_field_without_app_or_key(self) -> None:
        for entry, problem in (
            ({"app": 2}, "agent.key is required"),
            ({"key": "app.pem"}, "agent.app is required"),
            ("app.pem", "agent must be an object"),
        ):
            with self.subTest(entry=entry):
                data = {
                    "repos": {"one": {"remotes": {"origin": "https://github.com/owner/one.git"}}},
                    "agent": entry,
                }
                self.assertIn(problem, "; ".join(config.workspace_problems(data)))
                ws = self.scratch / "ws"
                shutil.rmtree(ws, ignore_errors=True)
                ws.mkdir()
                (ws / "epicycle.json").write_text(json.dumps(data))
                self.assertIn(problem, self.refused(REPO, cwd=ws))
        self.assertEqual(
            config.workspace_problems({"repos": {}, "agent": {"app": 2, "key": "app.pem"}}), []
        )

    def test_the_workspaces_user_is_one_github_login_and_not_the_agents_account(self) -> None:
        account = {"account": "Octo-Agent"}
        for data, words in (
            ({"user": "alice"}, ()),
            ({"user": "alice", "agent": account}, ()),
            ({"user": "octo-agent", "agent": account}, ("user", "agent.account")),
            ({"user": ""}, ("user",)),
            ({"user": "agents[bot]"}, ("user",)),
            ({"user": "alice, bob"}, ("user",)),
            ({"user": ["alice"]}, ("user",)),
        ):
            with self.subTest(data=data):
                found = config.workspace_problems({"repos": {}, **data})
                self.assertEqual(len(found), 1 if words else 0, found)
                for word in words:
                    self.assertIn(word, found[0])
        self.assertIn("'user'", "; ".join(config.problems({"user": "alice"})))

    def test_gh_login_gives_the_login_of_a_person_and_nothing_else(self) -> None:
        tools, bare = self.scratch / "tools", self.scratch / "bare"
        tools.mkdir()
        bare.mkdir()
        self.env["PATH"] = self.host.cli(tools)
        person = self.host.answers["/user"]
        for row, changed, expected in (
            ("a person", {}, "alice"),
            ("a bot", {}, None),
            ("the agents' account in another case", self.host.account_env("ALICE"), None),
            ("no gh", {"PATH": str(bare)}, None),
            ("no token", {"GH_TOKEN": ""}, None),
            ("a refused token", {"GH_TOKEN": "revoked"}, None),
            ("a host out of reach", {"EPICYCLE_GITHUB_API": "http://127.0.0.1:9"}, None),
            ("a malformed answer", {}, None),
        ):
            with self.subTest(row=row):
                self.host.login = "agents[bot]" if row == "a bot" else "alice"
                self.host.revoked = {"revoked"}
                self.host.answers["/user"] = (
                    (lambda params: []) if row == "a malformed answer" else person
                )
                said = io.StringIO()
                with (
                    mock.patch.dict(os.environ, {**self.env, **changed}, clear=True),
                    contextlib.redirect_stdout(said),
                    contextlib.redirect_stderr(said),
                ):
                    self.assertEqual(agent.gh_login(self.scratch), expected)
                self.assertEqual(said.getvalue(), "")

    def test_the_tests_run_epc_with_no_app_of_the_developers_config_and_no_token_of_its_cache(
        self,
    ) -> None:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        cache = agent_cache(os.environ)
        for label, env in (
            ("HostStub.env", self.host.env()),
            ("AgentCase.env", self.env),
        ):
            with self.subTest(env=label):
                folder = Path(env["XDG_CONFIG_HOME"])
                self.assertTrue(folder.is_dir())
                self.assertNotEqual(folder, config)
                self.assertFalse((folder / "epicycle" / "agent.json").exists())
                own = agent_cache(env)
                self.assertFalse(own.exists())
                self.assertNotEqual(own, cache)
                self.assertNotIn(cache, own.parents)
        self.assertIn("epc agent setup", self.refused(REPO))


class EnvTest(AgentCase):
    CLAUDE = {"CLAUDE_CODE_CHILD_SESSION": "1"}

    def agent_run(self, cwd: Path, session: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in self.env.items() if not k.startswith("CLAUDE")}
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "agent", "env"],
            cwd=cwd,
            env=dict(env, **session),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return run

    def agent_env(self, cwd: Path, session: dict[str, str] | None = None) -> list[str]:
        return self.agent_run(cwd, session or {}).stdout.splitlines()

    def models_line(self, cwd: Path, session: dict[str, str]) -> list[str]:
        return [line for line in self.agent_env(cwd, session) if "EPICYCLE_MODELS" in line]

    def test_epc_agent_env_in_a_claude_code_session_of_a_workspace_with_no_models_field_prints_the_built_in_table(
        self,
    ) -> None:
        ws = self.workspace("one")
        self.assertEqual(
            self.models_line(ws, self.CLAUDE),
            ["export EPICYCLE_MODELS='sm=haiku md=sonnet lg=opus xl=fable'"],
        )

    def test_epc_agent_env_in_a_claude_code_session_applies_the_models_overrides_over_the_built_in_table(
        self,
    ) -> None:
        ws = self.workspace("one", models={"lg": "fable"})
        self.assertEqual(
            self.models_line(ws, self.CLAUDE),
            ["export EPICYCLE_MODELS='sm=haiku md=sonnet lg=fable xl=fable'"],
        )

    def test_epc_agent_env_in_a_claude_code_session_outside_a_workspace_prints_the_built_in_table(
        self,
    ) -> None:
        self.assertEqual(
            self.models_line(self.scratch, self.CLAUDE),
            ["export EPICYCLE_MODELS='sm=haiku md=sonnet lg=opus xl=fable'"],
        )

    def test_epc_agent_env_in_a_session_of_no_known_harness_prints_no_models_line(self) -> None:
        ws = self.workspace("one", models={"lg": "fable"})
        folder = ws.resolve() / ".epicycle" / "shims"
        self.assertEqual(
            self.agent_env(ws), ["export EPICYCLE_AGENT=1", f'export PATH={folder}:"$PATH"']
        )

    def test_the_models_line_sourced_by_sh_sets_epicycle_models_to_its_pairs(self) -> None:
        (self.scratch / "session.env").write_text(
            "\n".join(self.agent_env(self.scratch, self.CLAUDE)) + "\n"
        )
        read = subprocess.run(
            ["sh", "-c", '. ./session.env; printf "%s" "$EPICYCLE_MODELS"'],
            cwd=self.scratch,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(read, "sm=haiku md=sonnet lg=opus xl=fable")

    def test_the_models_line_quotes_a_model_name_holding_a_single_quote_for_sh(self) -> None:
        ws = self.workspace("one", models={"lg": "a'b"})
        (self.scratch / "session.env").write_text("\n".join(self.agent_env(ws, self.CLAUDE)) + "\n")
        read = subprocess.run(
            ["sh", "-c", '. ./session.env; printf "%s" "$EPICYCLE_MODELS"'],
            cwd=self.scratch,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(read, "sm=haiku md=sonnet lg=a'b xl=fable")

    def test_epc_agent_env_warns_fix_the_file_where_the_workspace_config_fails_to_read(
        self,
    ) -> None:
        ws = self.workspace("one")
        err, out = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, dict(self.CLAUDE)),
            mock.patch.object(config, "read_object", side_effect=config.ConfigError("unreadable")),
            contextlib.redirect_stderr(err),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(agent.env(ws), 0)
        self.assertIn("fix the file", err.getvalue())
        self.assertNotIn("harness field", err.getvalue())
        self.assertIn(
            "export EPICYCLE_MODELS='sm=haiku md=sonnet lg=opus xl=fable'",
            out.getvalue().splitlines(),
        )

    def test_epc_agent_env_with_a_harness_field_breaking_its_schema_prints_the_built_in_table_and_warns_on_stderr(
        self,
    ) -> None:
        ws = self.workspace("one", models={"xs": "haiku"})
        run = self.agent_run(ws, self.CLAUDE)
        self.assertIn(
            "export EPICYCLE_MODELS='sm=haiku md=sonnet lg=opus xl=fable'", run.stdout.splitlines()
        )
        self.assertIn("export EPICYCLE_AGENT=1", run.stdout.splitlines())
        self.assertIn("harness.claude.models.xs", run.stderr)
        self.assertIn("fix the harness field", run.stderr)
        self.assertEqual(len(run.stderr.strip().splitlines()), 1)

    def test_epc_agent_env_keeps_the_workspaces_models_where_an_agents_effort_is_wrong(
        self,
    ) -> None:
        ws = self.workspace("one", models={"xl": "opus"})
        data = json.loads((ws / "epicycle.json").read_text())
        data["harness"]["claude"]["agents"] = {"reviewer": {"effort": "huge"}}
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.assertEqual(
            self.models_line(ws, self.CLAUDE),
            ["export EPICYCLE_MODELS='sm=haiku md=sonnet lg=opus xl=opus'"],
        )

    def test_the_workspace_config_refuses_a_harness_field_breaking_its_shape_naming_the_field(
        self,
    ) -> None:
        sizes, agents, levels = (
            ", ".join(names) for names in (config.SIZES, config.KIT_AGENTS, config.EFFORTS)
        )
        for entry, field, known in (
            ([], "harness", "claude"),
            ({"other": {}}, "harness.other", "claude"),
            ({"claude": []}, "harness.claude", "models, agents"),
            ({"claude": {"size": {}}}, "harness.claude.size", "models, agents"),
            ({"claude": {"models": []}}, "harness.claude.models", sizes),
            ({"claude": {"models": {"xs": "m"}}}, "harness.claude.models.xs", sizes),
            ({"claude": {"models": {"lg": ""}}}, "harness.claude.models.lg", ""),
            ({"claude": {"models": {"lg": "a b"}}}, "harness.claude.models.lg", ""),
            ({"claude": {"models": {"lg": 3}}}, "harness.claude.models.lg", ""),
            ({"claude": {"agents": []}}, "harness.claude.agents", agents),
            ({"claude": {"agents": {"critic": {}}}}, "harness.claude.agents.critic", agents),
            ({"claude": {"agents": {"planner": "low"}}}, "harness.claude.agents.planner", "effort"),
            (
                {"claude": {"agents": {"planner": {"model": "m"}}}},
                "harness.claude.agents.planner.model",
                "effort",
            ),
            (
                {"claude": {"agents": {"planner": {"effort": "huge"}}}},
                "harness.claude.agents.planner.effort",
                levels,
            ),
        ):
            with self.subTest(entry=entry):
                (found,) = config.workspace_problems({"repos": {}, "harness": entry})
                self.assertRegex(found, rf"(?<![\w.]){re.escape(field)}(?![\w.])")
                self.assertIn(known, found)
        settings = {"models": {"lg": "opus"}, "agents": {"planner": {"effort": "max"}}}
        for entry in ({}, {"claude": {}}, {"claude": settings}):
            with self.subTest(entry=entry):
                self.assertEqual(config.workspace_problems({"repos": {}, "harness": entry}), [])

    def test_the_workspace_config_names_harness_among_the_fields_it_holds(self) -> None:
        found = "; ".join(config.workspace_problems({"repos": {}, "other": 1}))
        self.assertIn("repos, user, agent, harness", found)

    def test_epc_agent_env_prints_epicycle_agent_and_path_with_the_shims_folder_first_where_an_app_is_configured(
        self,
    ) -> None:
        self.configure()
        ws = self.workspace("one")
        folder = ws.resolve() / ".epicycle" / "shims"
        self.assertEqual(
            self.agent_env(ws), ["export EPICYCLE_AGENT=1", f'export PATH={folder}:"$PATH"']
        )
        (self.scratch / "session.env").write_text("\n".join(self.agent_env(ws)) + "\n")
        read = subprocess.run(
            ["sh", "-c", '. ./session.env; printf "%s\\n" "$PATH"'],
            cwd=self.scratch,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(
            read.strip().split(os.pathsep), [str(folder), *self.env["PATH"].split(os.pathsep)]
        )

    def test_epc_agent_env_leads_path_with_the_shims_folder_without_an_app(self) -> None:
        ws = self.workspace("one")
        folder = ws.resolve() / ".epicycle" / "shims"
        self.assertEqual(
            self.agent_env(ws), ["export EPICYCLE_AGENT=1", f'export PATH={folder}:"$PATH"']
        )
        self.assertEqual(self.agent_env(self.scratch), ["export EPICYCLE_AGENT=1"])

    def test_epc_agent_env_keeps_the_workspaces_shim_on_path_where_its_config_cannot_be_read(
        self,
    ) -> None:
        ws = self.workspace("one").resolve()
        checkout = ws / "main" / "one"
        for folder in (ws, checkout):
            (folder / ".epicycle" / "shims").mkdir(parents=True)
            (folder / ".epicycle" / "shims" / "gh").touch()
        (checkout / ".git").mkdir()
        (ws / "epicycle.json").write_text("{")
        for cwd in (ws, checkout):
            with self.subTest(cwd.name):
                self.assertIn(
                    f'export PATH={ws / ".epicycle" / "shims"}:"$PATH"', self.agent_env(cwd)
                )


class Form(html.parser.HTMLParser):
    def __init__(self, page: str) -> None:
        super().__init__()
        self.action, self.fields = None, {}
        self.feed(page)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "form":
            self.action = values.get("action")
        elif tag == "input":
            self.fields[values.get("name")] = values.get("value")


class SetupTest(AgentCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.login = "carol"
        self.opened = self.scratch / "opened"
        browser = self.scratch / "browser"
        browser.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" >> {shlex.quote(str(self.opened))}\n')
        browser.chmod(0o755)
        self.env["BROWSER"] = str(browser)
        self.pem = self.user_config / "carol-epicycle.pem"

    def setup(
        self, *args: str, state: str | None = None, code: str | None = "code1", ok: bool = True
    ) -> tuple[str, str, dict[str, Any], str | None]:
        """(the run's output, its errors, the manifest its page posts, the form's action):
        follows the redirect with code, None for none, and the page's state, else state.
        """
        process = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "agent", "setup", *args],
            cwd=self.scratch,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        timer = threading.Timer(60, process.kill)
        timer.start()
        self.addCleanup(timer.cancel)
        assert process.stdout is not None
        first = process.stdout.readline()
        found = re.search(r"http://127\.0\.0\.1:[0-9]+/", first)
        if found is None:
            self.fail(first + "".join(process.communicate()))
        self.page = found.group(0)
        with LOCAL.open(self.page, timeout=30) as response:
            form = Form(response.read().decode())
        data = json.loads(form.fields["manifest"])
        assert form.action is not None
        given = state or urllib.parse.parse_qs(urllib.parse.urlsplit(form.action).query)["state"][0]
        query = {"state": given} if code is None else {"code": code, "state": given}
        try:
            LOCAL.open(
                f"{data['redirect_url']}?{urllib.parse.urlencode(query)}", timeout=30
            ).close()
        except urllib.error.HTTPError as error:
            error.close()
        out, err = process.communicate(timeout=60)
        self.assertEqual(process.returncode == 0, ok, first + out + err)
        if not ok:
            self.assertEqual(len(err.splitlines()), 1, err)
            self.assertTrue(err.startswith("epc agent setup: "), err)
        return first + out, err, data, form.action

    def opened_urls(self) -> list[str]:
        return self.opened.read_text().splitlines() if self.opened.exists() else []

    def test_epc_agent_setup_posts_a_manifest_naming_the_app_user_epicycle_with_its_description_public_and_no_events(
        self,
    ) -> None:
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        _, _, data, action = self.setup()
        assert action is not None
        self.assertTrue(action.startswith("https://github.com/settings/apps/new?state="), action)
        self.assertEqual(data["name"], "carol-epicycle")
        self.assertEqual(
            data["description"],
            f"Agent workflow on behalf of https://github.com/carol via {KIT_URL}",
        )
        self.assertIs(data["public"], True)
        self.assertEqual(data["default_events"], [])

    def test_epc_agent_setups_manifest_holds_url_naming_the_kits_repo_and_redirect_url_naming_its_local_page(
        self,
    ) -> None:
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        _, _, data, _ = self.setup()
        self.assertEqual(data["url"], KIT_URL)
        self.assertEqual(data["redirect_url"], f"{self.page}callback")

    def test_epc_agent_setup_asks_for_the_permissions_decisions_permissions_and_no_other(
        self,
    ) -> None:
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        _, _, data, _ = self.setup()
        self.assertEqual(
            data["default_permissions"],
            {
                "contents": "write",
                "issues": "write",
                "pull_requests": "write",
                "workflows": "write",
                "actions": "read",
                "checks": "read",
                "statuses": "read",
                "metadata": "read",
            },
        )

    def test_epc_agent_setup_names_the_app_user_epicycle_name_for_a_given_name(self) -> None:
        self.host.conversion("code1", 9, "carol-epicycle-second", PEM)
        _, _, data, _ = self.setup("second")
        self.assertEqual(data["name"], "carol-epicycle-second")
        self.assertTrue((self.user_config / "carol-epicycle-second.pem").is_file())

    def test_epc_agent_setup_takes_the_apps_slug_from_the_conversion_where_it_differs_from_the_name_posted(
        self,
    ) -> None:
        self.host.conversion("code1", 9, "carol-agents", PEM)
        out, _, data, _ = self.setup()
        self.assertEqual(data["name"], "carol-epicycle")
        key = self.user_config / "carol-agents.pem"
        self.assertEqual(key.read_text(), PEM)
        self.assertFalse(self.pem.exists())
        self.assertEqual(
            json.loads((self.user_config / "agent.json").read_text()), {"app": 9, "key": str(key)}
        )
        self.assertIn("https://github.com/apps/carol-agents/installations/new", out)

    def test_epc_agent_setup_stores_the_converted_key_at_mode_600_in_a_folder_of_mode_700(
        self,
    ) -> None:
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        self.setup()
        self.assertEqual(self.pem.read_text(), PEM)
        self.assertEqual(self.pem.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.user_config.stat().st_mode & 0o777, 0o700)

    def test_epc_agent_setup_says_it_set_the_new_app_as_the_default_in_the_users_config(
        self,
    ) -> None:
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        out, _, _, _ = self.setup()
        self.assertEqual(
            json.loads((self.user_config / "agent.json").read_text()),
            {"app": 9, "key": str(self.pem)},
        )
        self.assertIn(f"Set as your default app in {self.user_config / 'agent.json'}.", out)
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(agent.find_app(None, {}), agent.App(9, self.pem))

    def test_epc_agent_setup_keeps_the_users_config_naming_another_app_and_says_how_to_use_the_new_one(
        self,
    ) -> None:
        self.configure(app=1)
        held = (self.user_config / "agent.json").read_text()
        self.host.conversion("code1", 9, "carol-epicycle-second", PEM)
        out, _, _, _ = self.setup("second")
        self.assertEqual((self.user_config / "agent.json").read_text(), held)
        key = self.user_config / "carol-epicycle-second.pem"
        self.assertEqual(key.read_text(), PEM)
        text = " ".join(out.split())
        self.assertIn(f"ID 9; its key: {key}.", text)
        kept = next(line for line in out.splitlines() if "Your default is still" in line)
        self.assertIn(str(self.user_config / "agent.json"), kept)
        self.assertIn(
            f'To use this app in a workspace, add "agent": {{"app": 9, "key": "{key}"}} to its epicycle.json.',
            out,
        )
        self.assertNotIn("Set as your default app", out)

    def test_epc_agent_setup_rewrites_an_agent_json_naming_the_key_it_replaces(self) -> None:
        self.user_config.mkdir(parents=True)
        self.pem.write_text("a deleted app's key\n")
        self.pem.chmod(0o600)
        self.configure(app=1, key=self.pem)
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        out, _, _, _ = self.setup()
        self.assertEqual(self.pem.read_text(), PEM)
        self.assertEqual(
            json.loads((self.user_config / "agent.json").read_text()),
            {"app": 9, "key": str(self.pem)},
        )
        self.assertIn(f"Set as your default app in {self.user_config / 'agent.json'}.", out)

    def test_epc_agent_setup_refuses_in_an_agent_session_alone_and_sends_no_request_there(
        self,
    ) -> None:
        for name in ("EPICYCLE_AGENT", "CLAUDE_CODE_CHILD_SESSION"):
            with self.subTest(name):
                run = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "bin" / "epc"), "agent", "setup", "second"],
                    cwd=self.scratch,
                    env={**self.env, name: "1"},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertIn("ask the user to run `epc agent setup second`", run.stderr)
                self.assertEqual(self.host.authorizations, [])
                self.assertEqual(self.opened_urls(), [])
                self.assertFalse(self.pem.exists())
        # A terminal of an editor has CLAUDECODE alone, and a person types there.
        self.env = {**self.env, "CLAUDECODE": "1"}
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        self.setup("second")

    def test_epc_agent_setup_refuses_an_app_another_account_owns_storing_nothing(self) -> None:
        self.host.conversion("code1", 66, "mallory-app", PEM, owner="mallory")
        _, err, _, _ = self.setup(ok=False)
        self.assertIn("the new app mallory-app belongs to mallory, not to carol", err)
        self.assertFalse(self.user_config.exists())

    def test_epc_agent_setup_refuses_a_redirect_whose_state_differs_storing_nothing(self) -> None:
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        _, err, _, _ = self.setup(state="forged", ok=False)
        self.assertIn("redirect", err)
        self.assertIn("run `epc agent setup` again", err)
        self.assertEqual(self.host.writes, [])
        self.assertFalse(self.user_config.exists())

    def test_epc_agent_setup_names_the_hosts_answer_where_the_conversion_fails_storing_nothing(
        self,
    ) -> None:
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        self.host.refuse(CONVERSION, 422)
        _, err, _, _ = self.setup(ok=False)
        self.assertIn("GitHub did not hand over the app: 422 refused", err)
        self.assertEqual([path for path, _ in self.host.writes], [CONVERSION])
        self.assertFalse(self.user_config.exists())

    def test_epc_agent_setup_leaves_the_code_out_of_the_hosts_answer(self) -> None:
        code = "dummy/code="
        quoted = urllib.parse.quote(code, safe="")
        said = {"message": f"No {code} at /app-manifests/{quoted}/conversions"}
        self.host.server.posts[f"/app-manifests/{quoted}/conversions"] = lambda data: (422, said)
        _, err, _, _ = self.setup(code=code, ok=False)
        self.assertIn("422 No <secret> at ", err)
        self.assertNotIn(code, err)
        self.assertNotIn(quoted, err)

    def test_epc_agent_setup_refused_before_the_conversion_names_its_rerun_alone(self) -> None:
        for case, options in (
            ("conversion", {}),
            ("state", {"state": "forged"}),
            ("code", {"code": None}),
        ):
            with self.subTest(case=case):
                self.host.conversion("code1", 66, "carol-epicycle", PEM)
                self.host.refuse(CONVERSION, 422 if case == "conversion" else None)
                _, err, _, _ = self.setup(ok=False, **options)
                self.assertTrue(err.rstrip().endswith("; run `epc agent setup` again"), err)
                self.assertNotIn("delete the app", err)

    def test_epc_agent_setup_refused_after_the_conversion_names_the_app_to_delete_then_the_rerun(
        self,
    ) -> None:
        self.host.conversion("code1", 66, "mallory-app", PEM, owner="mallory")
        _, err, _, _ = self.setup(ok=False)
        self.assertIn(
            "; delete the app at https://github.com/settings/apps/mallory-app, then run `epc agent setup` "
            "again",
            err,
        )

    def test_epc_agent_setup_refused_for_an_unreadable_conversion_answer_names_the_app_to_delete_then_the_rerun(
        self,
    ) -> None:
        cases = (
            (
                "missing pem",
                {"slug": "carol-epicycle"},
                "https://github.com/settings/apps/carol-epicycle, then",
            ),
            (
                "invalid slug",
                {"slug": "carol epicycle", "pem": PEM},
                "https://github.com/settings/apps, then",
            ),
        )
        for case, fields, page in cases:
            with self.subTest(case=case):
                body = {"id": 9, "owner": {"login": "carol"}, **fields}
                self.host.server.posts[CONVERSION] = lambda data, body=body: (201, body)
                _, err, _, _ = self.setup(ok=False)
                self.assertIn("GitHub's answer with the app is malformed; delete the app", err)
                self.assertIn(f"{page} run `epc agent setup` again", err)
                self.assertFalse(self.user_config.exists())

    def test_epc_agent_setup_refused_for_an_unread_conversion_answer_names_the_app_to_delete_if_any_then_the_rerun(
        self,
    ) -> None:
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        sent = Handler.answer

        def answer(
            handler: Handler, status: int, data: object, headers: dict[str, str] | None = None
        ) -> None:
            if handler.path.partition("?")[0] != CONVERSION:
                return sent(handler, status, data, headers)
            handler.send_response(201)
            handler.send_header("Content-Length", "6")
            handler.end_headers()
            handler.wfile.write(b"<html>")

        with mock.patch.object(Handler, "answer", answer):
            _, err, _, _ = self.setup(ok=False)
        self.assertIn("cannot read GitHub's answer with the app", err)
        self.assertIn(
            "; delete the app GitHub created, if any, at https://github.com/settings/apps, then run `epc "
            "agent setup` again",
            err,
        )
        self.assertFalse(self.user_config.exists())

    def test_epc_agent_setup_names_the_failed_conversion_without_its_url(self) -> None:
        sent = Handler.answer

        def refuse(handler: Handler) -> None:
            handler.send_response(404)
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        def end(handler: Handler) -> None:
            handler.close_connection = True

        for case, reply, said in (
            ("refused", refuse, "GitHub did not hand over the app: 404; run"),
            ("ended", end, "cannot read GitHub's answer with the app; delete"),
        ):

            def answer(
                handler: Handler,
                status: int,
                data: object,
                headers: dict[str, str] | None = None,
                reply: Callable[[Handler], None] = reply,
            ) -> None:
                if handler.path.partition("?")[0] == CONVERSION:
                    reply(handler)
                else:
                    sent(handler, status, data, headers)

            self.host.conversion("code1", 9, "carol-epicycle", PEM)
            with self.subTest(case), mock.patch.object(Handler, "answer", answer):
                _, err, _, _ = self.setup(ok=False)
                self.assertIn(said, err)
                for part in (self.host.url, "app-manifests", "code1", "conversions"):
                    self.assertNotIn(part, err)

    def test_epc_agent_setup_refuses_a_malformed_gh_token_naming_it(self) -> None:
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), "agent", "setup"],
            cwd=self.scratch,
            env={**self.env, "GH_TOKEN": "two words"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertRegex(run.stderr, r"\Aepc agent setup: .*GH_TOKEN.*\n\Z")
        self.assertNotIn("two words", run.stderr)
        self.assertEqual(self.host.authorizations, [])

    def test_epc_agent_setup_opens_the_apps_install_page_and_prints_its_url(self) -> None:
        self.host.conversion("code1", 9, "carol-epicycle", PEM)
        out, _, _, _ = self.setup()
        install = "https://github.com/apps/carol-epicycle/installations/new"
        self.assertEqual(self.opened_urls(), [self.page, install])
        self.assertIn(f"Install the app on the workspace's repos: {install}\n", out)


class AgentFieldTest(unittest.TestCase):
    def test_an_agent_field_holds_an_app_and_its_key_or_an_account_never_both(self) -> None:
        app = {"app": 2, "key": "app.pem"}
        for value, named in (
            ({"account": "Octo-Agent2"}, ()),
            (app, ()),
            ({**app, "account": AGENT}, ("remove account", "remove app and key")),
            ({"key": "app.pem", "account": AGENT}, ("remove account", "remove key")),
            ({"account": AGENT, "other": 1}, ("agent.other",)),
            ({"account": "agents[bot]"}, ("agent.account", config.ACCOUNT_SHAPE)),
            ({"account": [AGENT]}, ("agent.account", config.ACCOUNT_SHAPE)),
            ({"account": None}, ("agent.account", config.ACCOUNT_SHAPE)),
            (AGENT, (config.AGENT_SHAPE, config.ACCOUNT_SHAPE)),
            ({}, (config.AGENT_SHAPE, config.ACCOUNT_SHAPE)),
            ({"acount": AGENT}, ("agent.acount", config.AGENT_SHAPE, config.ACCOUNT_SHAPE)),
        ):
            with self.subTest(value=value):
                found = config.workspace_problems({"repos": {}, "agent": value})
                self.assertEqual(len(found), 1 if named else 0, found)
                for word in named:
                    self.assertIn(word, found[0])


class AppPermissionsTest(unittest.TestCase):
    def test_a_lacked_and_an_extra_permission_are_each_worded_apart(self) -> None:
        lacking = {k: v for k, v in agent.PERMISSIONS.items() if k != "checks"}
        for asked, words in (
            (lacking, "does not ask for checks: read"),
            (
                {**lacking, "administration": "write"},
                "asks for administration: write; does not ask for checks: read",
            ),
        ):
            with self.subTest(words):
                [finding] = agent.permission_lines("agents", {"permissions": asked}, "PAGE")
                line = finding.text
                self.assertIn(f" agents {words}; ", line)
                self.assertTrue(line.endswith(" PAGE"), line)
