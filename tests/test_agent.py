"""The agents' app and its tokens against a stub GitHub API on 127.0.0.1."""

from __future__ import annotations

import ast
import base64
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
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))
from hoststub import Handler  # noqa: E402
from hoststub import HostStub  # noqa: E402
from test_epicycle import guard_input  # noqa: E402
from test_epicycle import isolated_env  # noqa: E402

from epicycle import agent  # noqa: E402
from epicycle import cli  # noqa: E402
from epicycle import config  # noqa: E402
from epicycle import guard  # noqa: E402
from epicycle import harness  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import lock  # noqa: E402
from epicycle import privacy  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import style  # noqa: E402
from epicycle import tracking  # noqa: E402

REPO = "owner/repo"
AGENT = "octo-agent"
MINT = "/app/installations/{}/access_tokens"
CONVERSION = "/app-manifests/code1/conversions"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nstub\n-----END RSA PRIVATE KEY-----\n"
KIT_URL = "https://github.com/astralarium/epicycle"
# Requests to the local page, past any proxy of the environment.
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# setUpModule's folder of the app's key pair.
KEYS: Path


def setUpModule() -> None:
    global KEYS
    KEYS = Path(tempfile.mkdtemp(prefix="epicycle-keys."))
    subprocess.run(
        ["openssl", "genrsa", "-out", str(KEYS / "app.pem"), "2048"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["openssl", "rsa", "-in", str(KEYS / "app.pem"), "-pubout", "-out", str(KEYS / "app.pub")],
        check=True,
        capture_output=True,
    )


def tearDownModule() -> None:
    shutil.rmtree(KEYS)


def decoded(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def agent_cache(env: Mapping[str, str]) -> Path:
    with mock.patch.dict(os.environ, env, clear=True):
        return agent.cache_folder()


class AgentCase(unittest.TestCase):
    def setUp(self) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.scratch = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.key = self.scratch / "app.pem"
        shutil.copy(KEYS / "app.pem", self.key)
        self.key.chmod(0o600)
        self.env = dict(isolated_env(os.environ), **self.host.env())
        self.user_config = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        self.cache = agent_cache(self.env)

    def configure(self, app: int = 1, key: str | Path | None = None) -> None:
        self.user_config.mkdir(parents=True, exist_ok=True)
        (self.user_config / "agent.json").write_text(
            json.dumps({"app": app, "key": str(key or self.key)})
        )

    def workspace(
        self,
        *repos: str,
        agent: dict[str, object] | None = None,
        models: dict[str, str] | None = None,
        folder: str = "ws",
    ) -> Path:
        """A workspace of repos, each an owner/repo, or a name of owner's."""
        data = {
            "repos": {
                repo.split("/")[-1]: {
                    "remotes": {
                        "origin": f"https://github.com/{repo if '/' in repo else f'owner/{repo}'}.git"
                    }
                }
                for repo in repos
            }
        }
        if agent is not None:
            data["agent"] = agent
        if models is not None:
            data["harness"] = {"claude": {"models": models}}
        (self.scratch / folder).mkdir(exist_ok=True)
        (self.scratch / folder / "epicycle.json").write_text(json.dumps(data))
        return self.scratch / folder

    def token(
        self, repo: str, cwd: Path | None = None, env: Mapping[str, str] | None = None
    ) -> str:
        """agent.token of repo in cwd, else in a workspace of repo."""
        cwd = cwd or self.workspace(repo, folder="listing")
        with mock.patch.dict(os.environ, dict(self.env, **(env or {})), clear=True):
            return agent.token(repo, cwd).reveal()

    def default_repo(self, cwd: Path) -> str:
        with mock.patch.dict(os.environ, self.env, clear=True):
            return agent.default_repo(cwd, agent.workspace_config(cwd)[1])

    def refused(
        self, repo: str, cwd: Path | None = None, env: Mapping[str, str] | None = None
    ) -> str:
        """The refusal's message, one line."""
        with self.assertRaises(config.ConfigError) as caught:
            self.token(repo, cwd, env)
        message = str(caught.exception)
        self.assertEqual(len(message.splitlines()), 1, message)
        return message

    def jwts(self) -> list[str]:
        return [header.split(" ", 1)[1] for _, _, header in self.host.authorizations if header]

    def claims(self, token: str) -> dict[str, Any]:
        return json.loads(decoded(token.split(".")[1]))


class TokenTest(AgentCase):
    def test_agent_token_returns_the_token_the_host_mints_for_the_installation_on_the_repos_owner(
        self,
    ) -> None:
        self.configure()
        self.host.app(installed=["another/thing", REPO])
        self.assertEqual(self.token(REPO), "ghs_minted1")
        self.assertIn("/repos/owner/repo/installation", self.host.requests)
        self.assertEqual([path for path, _ in self.host.writes], [MINT.format(101)])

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
                str(KEYS / "app.pub"),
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
            env=dict(self.env, CLAUDECODE="1", PATH=found),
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
        self.assertIn(
            "fix its JSON, or ask the user to delete the file and run `epc agent setup`", message
        )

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
        for env in ({}, {"EPICYCLE_AGENT": "1"}):
            user = "gho_stored" if env else self.env["GH_TOKEN"]
            with self.subTest(env=env):
                for write in (False, True):
                    self.assertEqual(self.resolved(ws, "Owner/One", write, **env), "gho_account")
                self.assertEqual(self.resolved(ws, "other/lib", False, **env), user)
                self.assertEqual(self.resolved(ws, None, False, **env), user)
                self.assertIn("epc repo add", self.resolved(ws, "other/lib", True, **env))

    def test_account_check_passes_a_known_read_and_a_command_on_listed_repos_alone(self) -> None:
        ws = self.account_workspace()
        listed, unlisted = self.scratch / "listed", self.scratch / "unlisted"
        for folder, repo in ((listed, "owner/one"), (unlisted, "far/lib")):
            for args in (["init", "-q"], ["remote", "add", "origin", f"git@github.com:{repo}.git"]):
                folder.mkdir(exist_ok=True)
                subprocess.run(["git", *args], cwd=folder, check=True, env=self.env)
        url, one = "https://github.com/far/lib", "https://github.com/owner/one"
        reads = (
            "pr view 1 -R far/lib",
            f"issue view {url}/issues/1",
            "pr checks 1",
            "pr diff 1",
            "pr checkout 1",
            "co 1",
            "run watch 1",
            "release download v1",
            "repo view far/lib",
            "repo clone far/lib",
            "search issues x",
            "status",
            "gist list",
            "browse 1",
            "extension list",
            "project item-list 1 --owner owner",
            "project field-list 1 --owner owner",
            "api user",
            "api -X GET search/issues -f q=x",
            "api graphql -f query='query { viewer { login } }' -F n=1",
            "release verify v1",
            "rs check main",
            "at verify x -o o",
        )
        # Where the checkout's repo decides.
        own = (
            "pr comment 1 -b hi",
            f"pr comment 1 -b {url}/pull/2",
            "pr edit 1 --add-label bug",
            "issue develop 1 --name fix --base feat/x",
            "workflow run release",
            "run rerun 1",
            "secret set NAME -b value",
            "label clone far/lib",
            "repo edit --default-branch feat/x",
            "repo edit --homepage https://example.com/docs",
            "repo edit --description 'Tools for CI/CD'",
            "repo sync --branch feat/x",
            "repo sync --source far/lib",
            "repo deploy-key add keys/one.pub",
            "api repos/{owner}/{repo}/issues -f title=x",
        )
        named = (
            "pr comment 1 -b hi -R Owner/One",
            f"pr edit --add-label bug {one}/pull/1",
            "repo edit owner/one --homepage https://example.com/docs",
            "repo sync owner/one --source up/stream",
            "api repos/owner/one/issues -f title=x",
            "issue transfer 1 owner/one",
        )
        refused = (
            "pr comment 1 -b hi -R far/lib",
            f"pr comment {url}/pull/1 -b hi",
            f"pr edit --add-label bug {url}/pull/1",
            f"pr edit --add-label bug http://www.github.com/far/lib/pull/1 -R {one}",
            f"issue lock -r spam {url}/issues/1",
            "issue transfer 1 far/lib",
            "issue transfer 1 owner/one -R far/lib",
            "issue develop 1 --branch-repo far/lib",
            "repo edit --add-topic cli far/lib",
            "repo edit github.com/far/lib",
            "repo delete one",
            "repo deploy-key add k.pub -R far/lib",
            "repo create owner/one",
            "repo fork owner/one",
            "secret set NAME --org owner",
            "variable set NAME -b x -o owner",
            "secret set NAME --user",
            "secret set NAME -u",
            "gist create a.txt",
            "ssh-key add k.pub",
            f"project item-add 1 --owner owner --url {one}/issues/1",
            "extension-command list",
            "api user/repos -f name=x",
            "api repositories/1/issues -f title=x",
            "api repos/far/lib/issues -f title=x",
            "api graphql -f query='mutation { x }'",
            "api graphql -F query=@query.graphql",
            "api graphql --input query.json",
        )
        for commands, folders in (
            (reads, (ws, listed, unlisted)),
            (own, (listed,)),
            (named, (ws, listed)),
            (refused, ()),
        ):
            for command in commands:
                for folder in (ws, listed, unlisted):
                    if commands is named and folder == unlisted:
                        continue
                    with (
                        self.subTest(command, folder=folder.name),
                        mock.patch.dict(os.environ, {**self.env, "GH_REPO": ""}),
                    ):
                        if folder in folders:
                            agent.account_check(shlex.split(command), folder, ws)
                        else:
                            with self.assertRaises(agent.Unlisted):
                                agent.account_check(shlex.split(command), folder, ws)
        with mock.patch.dict(os.environ, {**self.env, "GH_REPO": "far/lib"}):
            with self.assertRaises(agent.Unlisted):
                agent.account_check(["pr", "comment", "1", "-b", "hi"], listed, ws)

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
                self.assertIn("give the user a draft", self.resolved(ws, "up/one", True, **env))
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
            env = {"GH_TOKEN": "", "EPICYCLE_AGENT": "", "CLAUDECODE": "", name: account}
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
                "or ask the user to delete the file and run `epc agent setup`",
            ),
            (
                "the workspace's agent field",
                ws,
                f"the agents' app in the agent field of {field}; correct that "
                "field, or ask the user to run `epc agent setup` and set the field to the new app",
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
        # A failure of the host with that text is no refused write.
        same = provider.HostError(str(twin.exception), 403)
        self.assertEqual(tracking.unwritten(pull, "repo#7.1", twin.exception, "epc sync"), [])
        self.assertEqual(len(tracking.unwritten(pull, "repo#7.1", same, "epc sync")), 1)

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

    def test_the_tests_run_epc_with_no_app_of_the_developers_config_and_no_token_of_its_cache(
        self,
    ) -> None:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        cache = agent_cache(os.environ)
        for label, env in (
            ("isolated_env", isolated_env(os.environ)),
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
    CLAUDE = {"CLAUDECODE": "1"}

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
        folder = ws.resolve() / ".claude" / "shims"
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
        folder = ws.resolve() / ".claude" / "shims"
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
        folder = ws.resolve() / ".claude" / "shims"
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
            (folder / ".claude" / "shims").mkdir(parents=True)
            (folder / ".claude" / "shims" / "gh").touch()
        (checkout / ".git").mkdir()
        (ws / "epicycle.json").write_text("{")
        for cwd in (ws, checkout):
            with self.subTest(cwd.name):
                self.assertIn(
                    f'export PATH={ws / ".claude" / "shims"}:"$PATH"', self.agent_env(cwd)
                )


class LocalTest(unittest.TestCase):
    def test_local_holds_for_a_gh_command_that_acts_on_no_repo(self) -> None:
        for args in (
            ["--version"],
            ["help"],
            ["config", "set", "editor", "vim"],
            ["alias", "list"],
            ["completion", "-s", "zsh"],
            ["pr", "view", "--help"],
            ["repo", "edit", "--help"],
            ["auth", "token", "--help"],
        ):
            with self.subTest(args=args):
                self.assertTrue(agent.local(args))

    def test_local_fails_for_an_extension_and_an_h_or_help_given_as_an_options_value(
        self,
    ) -> None:
        for args in (
            ["extension", "exec", "tool"],
            ["ext", "exec", "tool"],
            ["extension", "list"],
            ["auth", "token", "-h", "github.com"],
            ["auth", "status", "-h", "github.com"],
            ["pr", "comment", "3", "-b", "-h"],
            ["issue", "comment", "3", "--body", "--help"],
            ["repo", "edit", "-h", "https://example.com"],
            ["repo", "create", "x", "-h", "https://example.com"],
            ["repo", "-R", "owner/one", "edit", "-h", "https://example.com"],
            ["repo", "new", "x", "-h", "https://example.com"],
        ):
            with self.subTest(args=args):
                self.assertFalse(agent.local(args))


class CommandRepoTest(unittest.TestCase):
    def test_command_repo_reads_the_repo_a_gh_command_names(self) -> None:
        url = "https://github.com/other/tools"
        for command, held, repo in (
            ("pr view 1 -R other/tools", "", "other/tools"),
            ("-R other/tools pr view 1", "", "other/tools"),
            ("pr -Rother/tools view 1", "", "other/tools"),
            ("pr view 1 -R=other/tools", "", "other/tools"),
            ("pr view 1 --repo=other/tools.git", "", "other/tools"),
            ("pr view 1 -R github.com/other/tools", "", "other/tools"),
            (f"pr view 1 -R {url}", "", "other/tools"),
            (f"pr view 1 -R {url}.git", "", "other/tools"),
            ("pr view 1 -R git@github.com:other/tools.git", "", "other/tools"),
            ("pr view 1 -R owner/one", "other/tools", "owner/one"),
            ("pr view 1", "other/tools", "other/tools"),
            ("pr view 1", url, "other/tools"),
            (f"pr comment {url}/pull/1 -b hi", "", "other/tools"),
            (f"issue close {url}/issues/1#top", "", "other/tools"),
            (f"pr comment {url}/pull/1 -b hi -R owner/one", "owner/one", "other/tools"),
            (f"issue close -c done {url}/issues/1", "owner/one", "other/tools"),
            ("repo sync --branch feat/x", "", None),
            ("repo sync --source far/lib", "", None),
            ("repo edit --default-branch feat/x", "", None),
            ("repo rename tools", "owner/one", "owner/one"),
            ("api repos/other/tools/issues -f title=x", "owner/one", "other/tools"),
            ("api -H Accept:x https://api.github.com/repos/other/tools", "", "other/tools"),
            ("api repos/{owner}/{repo}/pulls", "other/tools", "other/tools"),
            ("pr view 1", "", None),
            ("api graphql -f query=x", "", None),
            ("pr comment 1 -b --repo=other/tools", "", None),
            ("issue comment 1 --body -Rother/tools", "", None),
            (f"issue comment 1 -b {url}/issues/2", "", None),
            ("pr comment 1 -- -R other/tools", "", None),
        ):
            with (
                self.subTest(command=command, GH_REPO=held),
                mock.patch.dict(os.environ, {"GH_REPO": held}),
            ):
                self.assertEqual(agent.command_repo(shlex.split(command)), repo)

    def test_command_repo_refuses_a_repo_it_cannot_read(self) -> None:
        for text in ("gitlab.com/other/tools", "https://gitlab.com/other/tools", "tools", "a/b?c"):
            for args, held in ((["pr", "view", "1", "-R", text], ""), (["pr", "view", "1"], text)):
                with (
                    self.subTest(args=args, GH_REPO=held),
                    mock.patch.dict(os.environ, {"GH_REPO": held}),
                    self.assertRaises(agent.Unlisted) as caught,
                ):
                    agent.command_repo(args)
                self.assertIn(text, str(caught.exception))


class GhTextTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix="epicycle-"))
        self.enterContext(contextlib.chdir(folder))
        Path("body.md").write_text("acme")
        Path("data.json").write_text('{"title": "acme"}')

    def test_gh_text_reads_titles_bodies_and_notes_from_options_fields_and_files(self) -> None:
        for command in (
            "issue comment 1 --body acme",
            "issue comment 1 --body=acme",
            "issue comment 1 -b=acme",
            "issue comment 1 -Fbody.md",
            "issue close 1 -c acme",
            "-R o/r pr edit 1 -Bmain -t acme",
            "pr -R o/r edit 1 --body-file=body.md",
            "pr new -dt acme",
            "pr review 1 --comment --body acme",
            "pr merge 1 -sdb acme",
            "release create v1 -dn acme",
            "discussion create -c general --title acme",
            "api repos/o/r/issues -f title=acme",
            "api repos/o/r/issues -Fbody=@body.md",
            "api repos/o/r/issues --input data.json",
        ):
            with self.subTest(command):
                text = "".join(text for _, text in agent.gh_text(shlex.split(command)))
                self.assertEqual(text.strip("="), "acme")

    def test_gh_text_leaves_out_a_read_and_what_is_no_title_body_or_note(self) -> None:
        for command in (
            "issue list --search acme",
            "issue comment 1 -R acme/app",
            "api -X=GET search/issues -f title=acme",
            "pr create -H feat/acme -B acme -l acme",
            "issue develop 1 -b feat/acme -n acme",
            "discussion create -c acme",
            "repo sync o/r -b acme",
            "repo create o/x -t acme",
            "secret set HOST -b x.acme.io",
            "project close 1 --format json -t acme",
        ):
            with self.subTest(command):
                self.assertEqual(agent.gh_text(shlex.split(command)), [])

    def test_the_text_of_a_gh_api_write_is_each_string_it_sends_and_a_read_has_none(self) -> None:
        sent = {"labels": ["acme"], "position": 3, "nested": [{"note": "moon"}]}
        mutation = "mutation($b: String!) { addComment(input: {body: $b}) { clientMutationId } }"
        query = 'query($o: String!) { repository(owner: $o, name: "x") { id } }'
        for name, text in (
            ("sent.json", json.dumps(sent)),
            ("write.json", json.dumps({"query": mutation, "variables": {"b": "acme"}})),
            ("read.json", json.dumps({"query": query, "variables": {"o": "acme"}})),
            ("write.graphql", mutation),
            ("read.graphql", query),
        ):
            Path(name).write_text(text)
        issues = ("api", "repos/o/r/issues")
        graphql = ("api", "graphql")
        for args, words in (
            ((*issues, "-f", "title=acme", "-f", "labels[]=moon"), ("acme", "moon")),
            ((*issues, "-F", "note=@body.md"), ("acme",)),
            ((*issues, "--input", "sent.json"), ("acme", "moon")),
            ((*graphql, "-f", 'query=mutation { a(b: "acme") { c } }'), ("acme",)),
            ((*graphql, "-f", f"query={mutation}", "-f", "b=acme"), ("acme",)),
            ((*graphql, "-F", "query=@write.graphql", "-f", "b=acme"), ("acme",)),
            ((*graphql, "--input", "write.json"), ("acme",)),
            ((*graphql, "-F", "query=@-", "-f", "b=acme"), ("acme",)),
            ((*graphql, "-f", f"query={query}", "-f", "o=acme"), ()),
            ((*graphql, "-F", "query=@read.graphql", "-f", "o=acme"), ()),
            ((*graphql, "--input", "read.json"), ()),
            (("api", "-X", "GET", "search/issues", "-f", "q=acme"), ()),
            (("api", "repos/acme/r/issues"), ()),
        ):
            with self.subTest(args=args):
                text = "\n".join(text for _, text in agent.gh_text(list(args)))
                for word in words:
                    self.assertIn(word, text)
                self.assertEqual(bool(text), bool(words), text)


class ShimTest(AgentCase):
    def setUp(self) -> None:
        super().setUp()
        self.configure()
        self.ws = self.workspace("one", "other/thing", "elsewhere").resolve()
        shim = self.ws / harness.GH_SHIM
        shim.parent.mkdir(parents=True)
        shim.write_text(harness.GH_SHIM_TEXT)
        shim.chmod(0o755)
        (self.ws / ".epicycle").mkdir()
        (self.ws / harness.KIT_COPY).symlink_to(ROOT)
        tools = self.scratch / "tools"
        tools.mkdir()
        (tools / "gh").write_text('#!/bin/sh\nprintf "%s\\n" "$GH_TOKEN" "$*"\n')
        (tools / "gh").chmod(0o755)
        self.env["PATH"] = os.pathsep.join((str(shim.parent), str(tools), self.env["PATH"]))

    def checkout(self, repo: str) -> Path:
        folder = self.ws / "main" / repo.split("/")[1]
        subprocess.run(["git", "init", "-q", str(folder)], check=True, env=self.env)
        subprocess.run(
            ["git", "remote", "add", "origin", f"https://github.com/{repo}.git"],
            cwd=folder,
            check=True,
            env=self.env,
        )
        return folder

    def gh(self, *args: str, cwd: Path | None = None) -> tuple[str, str | None]:
        """(the token gh ran with, the account it was minted for);
        asserts gh got args and the shim printed nothing.
        """
        run = subprocess.run(
            ["gh", *args],
            cwd=cwd or self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stderr, "")
        token, given = run.stdout.splitlines()
        self.assertEqual(given, " ".join(args))
        return token, self.host.minted_for.get(token)

    def test_the_gh_shim_refuses_a_write_holding_a_private_term_and_runs_a_read_naming_one(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        listed = self.ws / privacy.LIST
        listed.parent.mkdir(exist_ok=True)
        listed.write_text("eternal-moon\n")
        (self.ws / "body.md").write_text("For Eternal-Moon.\n")

        def refused(*args: str) -> str:
            run = subprocess.run(
                ["gh", *args],
                cwd=self.ws,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual((run.returncode, run.stdout), (1, ""))
            self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
            return run.stderr

        (self.ws / "sent.json").write_text('{"labels": ["eternal-moon"]}')
        unread = ("api", "graphql", "-F", "query=@-", "-f", "owner=eternal-moon")
        for args, place in (
            (("issue", "comment", "1", "--body", "For Eternal-Moon."), "--body"),
            (("pr", "edit", "1", "--body-file", "body.md"), "--body-file"),
            (("api", "repos/owner/one/issues", "-f", "labels[]=eternal-moon"), "labels[]"),
            (("api", "repos/owner/one/issues", "--input", "sent.json"), "--input"),
            (unread, "owner"),
        ):
            with self.subTest(args=args):
                said = refused(*args)
                self.assertIn(f"{place} has the private term 'eternal-moon'", said)
                self.assertEqual("`-f query=<query>`" in said, args is unread, said)
        self.assertEqual(self.host.requests, [])
        self.gh("issue", "list", "--search", "eternal-moon")
        self.gh("issue", "comment", "1", "--body", "eternal-moons")
        listed.write_bytes(b"\xff\n")
        self.assertIn(privacy.LIST, refused("issue", "comment", "1", "--body", "text"))
        self.gh("issue", "list")
        listed.unlink()
        self.gh("issue", "comment", "1", "--body", "eternal-moon")

    def test_the_gh_shim_leaves_a_body_on_standard_input_or_a_pipe_to_gh(self) -> None:
        self.host.app(installed=["owner/one"])
        listed = self.ws / privacy.LIST
        listed.parent.mkdir(exist_ok=True)
        listed.write_text("acme\n")
        gh = self.scratch / "tools" / "gh"
        gh.write_text('#!/bin/sh\nwhile [ "$1" != -F ]; do shift; done\nexec cat "$2"\n')
        (self.ws / "body.md").write_text("acme\n")
        for source in ("- <body.md", "/dev/stdin <body.md", "<(echo acme)"):
            with self.subTest(source):
                run = subprocess.run(
                    ["bash", "-c", f"gh issue comment 1 -F {source}"],
                    cwd=self.ws,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual((run.returncode, run.stdout), (0, "acme\n"), run.stderr)

    def test_the_gh_shim_on_a_python_below_3_11_is_refused_in_one_line(self) -> None:
        stubbed = (
            "import runpy, sys; sys.version_info = (3, 9, 6, 'final', 0); "
            "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
        )
        run = subprocess.run(
            [sys.executable, "-B", "-c", stubbed, str(self.ws / harness.GH_SHIM), "pr", "list"],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((run.returncode, run.stdout), (1, ""), run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("3.11", run.stderr)
        self.assertIn("3.9.6", run.stderr)

    def test_the_gh_shim_parses_on_python_3_9(self) -> None:
        ast.parse((self.ws / harness.GH_SHIM).read_text(), feature_version=(3, 9))

    def test_the_gh_shim_runs_the_next_gh_on_path_with_the_token_of_the_repo_r_names(self) -> None:
        self.host.app(installed=["owner/one", "other/thing"])
        self.assertEqual(self.gh("pr", "view", "1", "-R", "other/thing")[1], "other")
        self.assertEqual(self.gh("pr", "view", "1", "--repo=other/thing")[1], "other")
        self.assertEqual(self.gh("-R", "owner/one", "issue", "list")[1], "owner")

    def test_the_gh_shim_takes_the_token_of_the_repo_a_gh_api_path_names(self) -> None:
        self.host.app(installed=["owner/one", "other/thing"])
        self.assertEqual(self.gh("api", "repos/other/thing/pulls")[1], "other")
        self.assertEqual(self.gh("api", "-H", "Accept: x", "/repos/other/thing")[1], "other")

    def test_the_gh_shim_takes_the_token_of_the_cwds_origin_where_the_command_names_no_repo(
        self,
    ) -> None:
        self.host.app(installed=["owner/one", "other/thing"])
        checkout = self.checkout("other/thing")
        self.assertEqual(self.gh("pr", "list", cwd=checkout)[1], "other")
        self.assertEqual(self.gh("api", "repos/{owner}/{repo}/pulls", cwd=checkout)[1], "other")
        self.assertEqual(self.gh("search", "issues", "x")[1], "owner")

    def test_the_gh_shim_takes_the_token_of_the_cwds_origin_for_a_repo_the_installation_leaves_out(
        self,
    ) -> None:
        self.host.app(installed=["other/thing"])
        self.assertEqual(
            self.gh("pr", "view", "1", "-R", "owner/elsewhere", cwd=self.checkout("other/thing"))[
                1
            ],
            "other",
        )

    def test_the_gh_shim_runs_a_read_of_an_unlisted_repo_with_the_token_of_a_listed_one(
        self,
    ) -> None:
        self.host.app(installed=["owner/one", "other/thing", "source/tool"])
        read = ("pr", "view", "1", "-R", "source/tool")
        self.assertEqual(self.gh(*read)[1], "owner")
        self.assertEqual(self.gh(*read, cwd=self.checkout("other/thing"))[1], "other")
        unlisted = self.checkout("source/tool")
        self.assertEqual(self.gh(*read, cwd=unlisted)[1], "owner")
        self.assertEqual(self.gh("pr", "view", "1", cwd=unlisted)[1], "owner")

    def test_the_gh_shim_runs_a_read_with_the_token_of_the_first_listed_repo_that_gives_one(
        self,
    ) -> None:
        self.host.app(installed=["owner/new", "other/thing"])
        to = f"{self.host.url}/repos/owner/new/installation"
        self.host.deny("/repos/owner/one/installation", 301, headers={"Location": to})
        for repo in ("source/tool", "owner/one"):
            with self.subTest(repo=repo):
                self.assertEqual(self.gh("pr", "view", "1", "-R", repo)[1], "other")
        self.host.deny("/repos/owner/one/installation", 403)
        self.assertEqual(self.gh("pr", "view", "1", "-R", "source/tool")[1], "other")

    def test_the_gh_shim_names_why_no_listed_repo_gives_a_read_its_token_and_asks_once_for_each(
        self,
    ) -> None:
        self.host.app(installed=[])
        checkout = self.checkout("owner/one")
        for args in (["-R", "source/tool"], []):
            with self.subTest(args=args):
                self.host.requests.clear()
                run = subprocess.run(
                    ["gh", "pr", "view", "1", *args],
                    cwd=checkout,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertIn("not installed on owner/one", run.stderr)
                self.assertNotIn("epc repo add", run.stderr)
                asked = [path for path in map(str, self.host.requests) if "installation" in path]
                self.assertEqual(len(asked), 3, asked)

    def test_the_gh_shim_runs_a_read_of_an_unlisted_repo_beside_an_entry_on_another_host(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        path = self.ws / "epicycle.json"
        repos = json.loads(path.read_text())["repos"]
        first = {"away": {"remotes": {"origin": "https://gitlab.com/owner/away.git"}}}
        path.write_text(json.dumps({"repos": {**first, **repos}}))
        self.assertEqual(self.gh("pr", "view", "1", "-R", "source/tool")[1], "owner")

    def test_the_gh_shim_refuses_a_write_to_an_unlisted_repo_naming_epc_repo_add_running_no_gh(
        self,
    ) -> None:
        self.host.app(installed=["owner/one", "source/tool"])
        write = ["pr", "comment", "1", "-b", "hi"]
        for args, cwd in (
            ([*write, "-R", "source/tool"], self.ws),
            (["api", "-X", "POST", "repos/source/tool/issues"], self.ws),
            (["pr", "comment", "https://github.com/source/tool/pull/1", "-b", "hi"], self.ws),
            (write, self.checkout("source/tool")),
        ):
            with self.subTest(args=args):
                run = subprocess.run(
                    ["gh", *args], cwd=cwd, env=self.env, capture_output=True, text=True, timeout=60
                )
                self.assertEqual((run.returncode, run.stdout), (1, ""))
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertIn("source/tool; run `epc repo add ", run.stderr)
        self.assertEqual(self.host.minted, [])

    def test_the_gh_shim_mints_for_a_command_that_may_reach_the_host_and_none_for_a_local_one(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        for args in (["--version"], ["config", "list"], ["pr", "comment", "--help"]):
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args), (agent.NO_TOKEN, None))
        self.assertEqual(self.host.requests, [])
        for args in (
            ["extension", "exec", "tool"],
            ["extension", "list"],
            ["auth", "token", "-h", "github.com"],
        ):
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args)[1], "owner")

    def test_the_gh_shim_runs_the_gh_auth_forms_that_read_the_apps_token_and_refuses_the_others(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        for args in (["auth", "token"], ["auth", "git-credential", "get"]):
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args)[1], "owner")
        for args, given in (
            (["auth", "status"], "auth status --active"),
            (["auth", "status", "--active=false"], "auth status --active=false --active"),
            (["auth", "token", "--user", "alice"], None),
            (["auth", "token", "--user=alice"], None),
            (["auth", "token", "-u", "alice"], None),
            (["auth", "token", "-ualice"], None),
            (["auth", "token", "--secure-storage"], None),
            (["auth", "switch"], None),
            (["auth", "login"], None),
        ):
            with self.subTest(args=args):
                run = subprocess.run(
                    ["gh", *args],
                    cwd=self.ws,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if given:
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(run.stdout.splitlines()[1], given)
                    continue
                self.assertEqual((run.returncode, run.stdout), (1, ""))
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertIn("`gh auth status`", run.stderr)

    def test_the_gh_shim_runs_a_read_with_the_sessions_login_where_no_app_is_configured(
        self,
    ) -> None:
        (self.user_config / "agent.json").unlink()
        query = "query { viewer { login } }"
        (self.ws / "q.graphql").write_text(query)
        (self.ws / "q.json").write_text(json.dumps({"query": query}))
        for args in (
            ["pr", "view", "1"],
            ["config", "list"],
            ["pr", "comment", "--help"],
            ["label", "clone", "--help"],
            ["repo", "deploy-key", "list"],
            ["api", "graphql", "-F", "query=@q.graphql"],
            ["api", "graphql", "--input", "q.json"],
            ["auth", "token", "--user", "alice"],
        ):
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args), (self.env["GH_TOKEN"], None))
        self.assertEqual(self.host.requests, [])

    def test_the_gh_shim_gives_the_accounts_token_for_a_listed_repo_and_for_a_read(self) -> None:
        (self.user_config / "agent.json").write_text(json.dumps({"account": "octo-agent"}))
        self.host.account()
        self.host.stored = "gho_stored"
        stub = self.scratch / "stub"
        stub.mkdir()
        self.host.cli(stub)
        fake = self.scratch / "tools" / "gh"
        asked = (
            f'[ "$1 $2 $3" = "auth token --hostname" ] && exec {shlex.quote(str(stub / "gh"))} "$@"'
        )
        fake.write_text(f"#!/bin/sh\n{asked}\n" + fake.read_text().partition("\n")[2])
        outside = self.scratch / "outside"
        subprocess.run(["git", "init", "-q", str(outside)], check=True, env=self.env)
        origin = "https://github.com/far/lib.git"
        subprocess.run(
            ["git", "remote", "add", "origin", origin], cwd=outside, check=True, env=self.env
        )
        account = "gho_account"
        for command, cwd, token, status in (
            ("pr comment 1 -b hi", self.checkout("owner/one"), account, 0),
            ("pr view 1 -R far/lib", self.ws, account, 0),
            ("pr comment 1 -b hi -R far/lib", self.ws, None, 1),
            ("gist unknown", self.ws, None, 1),
            ("auth token", self.ws, None, 1),
            ("auth status", self.ws, account, 0),
            ("auth status -t", self.ws, None, 1),
            ("auth status -at", self.ws, None, 1),
            ("auth status --show-token", self.ws, None, 1),
            ("auth git-credential get", self.ws, account, 0),
            ("auth token --user alice", self.ws, None, 1),
            ("auth git-credential get", outside, agent.NO_TOKEN, 0),
            ("config list", self.ws, agent.NO_TOKEN, 0),
        ):
            with self.subTest(command, outside=cwd == outside):
                run = subprocess.run(
                    [self.ws / harness.GH_SHIM, *shlex.split(command)],
                    cwd=cwd,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(run.returncode, status, run.stdout + run.stderr)
                self.assertEqual(run.stdout.splitlines()[:1], [token] if token else [])
                self.assertNotIn(account, run.stderr)
        with self.subTest("without a login of the account"):
            self.host.gh_users.clear()
            for command, status, out in (
                ("pr view 1", 0, [agent.NO_TOKEN]),
                ("pr comment 1 -b hi -R owner/one", 1, []),
            ):
                run = subprocess.run(
                    ["gh", *command.split()],
                    cwd=self.ws,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual((run.returncode, run.stdout.splitlines()[:1]), (status, out))
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertIn("octo-agent; run `gh auth login` as that account", run.stderr)

    def test_the_gh_shim_in_a_session_without_the_app_refuses_a_write_in_one_line_naming_epc_agent_setup(
        self,
    ) -> None:
        (self.user_config / "agent.json").unlink()
        mutation = "mutation { a }"
        (self.ws / "m.graphql").write_text(mutation)
        (self.ws / "m.json").write_text(json.dumps({"query": mutation}))
        no_app = agent.no_app()
        for args, said in (
            (["pr", "comment", "1", "-b", "hi"], no_app),
            (["repo", "new", "x", "-h", "https://example.com"], no_app),
            (["project", "item-add", "3", "--owner", "o", "--url", "u"], "gh project may"),
            (["label", "clone", "o/r"], "gh label may"),
            (["api", "graphql", "-F", "query=@m.graphql"], "gh api graphql may"),
            (["api", "graphql", "--input", "m.json"], "gh api graphql may"),
            (["api", "graphql", "-F", "query=@absent"], "gh api graphql may"),
            (["api", "graphql", "--input", "absent"], "gh api graphql may"),
        ):
            with self.subTest(args=args):
                run = subprocess.run(
                    ["gh", *args],
                    cwd=self.ws,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stdout, "")
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertIn(f"epc gh shim: {said}", run.stderr)
                self.assertIn("epc agent setup", run.stderr)
                self.assertEqual("`-f query=<query>`" in run.stderr, "graphql" in args)
        self.assertEqual(self.host.requests, [])

    def test_the_gh_shim_gives_a_read_a_token_the_host_refuses_where_the_workspaces_epicycle_json_fails_printing_the_refusal(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        (self.ws / "epicycle.json").write_text("{nope")
        run = subprocess.run(
            ["gh", "pr", "view", "1"],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines()[0], agent.NO_TOKEN)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertTrue(run.stderr.startswith("epc gh shim: "), run.stderr)
        self.assertIn("epicycle.json", run.stderr)

    def test_the_gh_shim_gives_a_read_a_token_other_than_the_users_where_the_mint_fails_printing_the_refusal(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        self.host.refuse(MINT.format(100), 403)
        run = subprocess.run(
            ["gh", "pr", "view", "1"],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        token = run.stdout.splitlines()[0]
        self.assertNotEqual(token, self.env["GH_TOKEN"])
        self.assertEqual(token, agent.NO_TOKEN)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("epc gh shim: cannot get a token for owner/one: 403 ", run.stderr)

    def test_the_gh_shim_refuses_a_write_where_the_mint_fails_in_one_line_running_no_gh(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        self.host.refuse(MINT.format(100), 403)
        run = subprocess.run(
            ["gh", "pr", "comment", "1", "-b", "hi"],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stdout, "")
        self.assertRegex(
            run.stderr, r"\Aepc gh shim: cannot get a token for owner/one: 403 .*: refused\n\Z"
        )

    def test_the_gh_shim_refuses_a_write_where_the_workspaces_epicycle_json_fails_in_one_line_running_no_gh(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        (self.ws / "epicycle.json").write_text("{nope")
        run = subprocess.run(
            ["gh", "pr", "comment", "1", "-b", "hi"],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stdout, "")
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertTrue(run.stderr.startswith("epc gh shim: "), run.stderr)
        self.assertIn("epicycle.json", run.stderr)

    def test_the_gh_shim_refuses_a_write_to_a_repo_the_installation_leaves_out_naming_the_install_page_running_no_gh(
        self,
    ) -> None:
        self.host.app(installed=["other/thing"])
        checkout = self.checkout("other/thing")
        for args, cwd, repo in (
            (["pr", "comment", "1", "-b", "hi"], self.ws, "owner/one"),
            (
                ["pr", "comment", "1", "-b", "hi", "-R", "owner/elsewhere"],
                checkout,
                "owner/elsewhere",
            ),
        ):
            with self.subTest(args=args):
                run = subprocess.run(
                    ["gh", *args], cwd=cwd, env=self.env, capture_output=True, text=True, timeout=60
                )
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stdout, "")
                self.assertEqual(
                    run.stderr,
                    f"epc gh shim: the agents' app agents is not installed on {repo}; "
                    f"install the app at {agent.install_page('agents')}\n",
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

    def test_epc_agent_setup_refuses_in_an_agent_session_and_sends_no_request(self) -> None:
        for name in ("EPICYCLE_AGENT", "CLAUDECODE"):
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


if __name__ == "__main__":
    unittest.main()
