"""epc agent token and the agents' app against a stub GitHub API on 127.0.0.1, signing with a
throwaway RSA key."""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))
from hoststub import HostStub  # noqa: E402
from epicycle import agent, config, harness  # noqa: E402
from test_epicycle import isolated_env  # noqa: E402

REPO = "owner/repo"
MINT = "/app/installations/{}/access_tokens"


def setUpModule():
    global KEYS
    KEYS = Path(tempfile.mkdtemp(prefix="epicycle-keys."))
    subprocess.run(["openssl", "genrsa", "-out", str(KEYS / "app.pem"), "2048"], check=True, capture_output=True)
    subprocess.run(["openssl", "rsa", "-in", str(KEYS / "app.pem"), "-pubout", "-out", str(KEYS / "app.pub")],
                   check=True, capture_output=True)


def tearDownModule():
    shutil.rmtree(KEYS)


def decoded(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class AgentCase(unittest.TestCase):
    """The stub host, a scratch folder holding a copy of the app's key, mode 600, and the user's
    config folder of the stub's environment."""

    def setUp(self):
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.scratch = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.key = self.scratch / "app.pem"
        shutil.copy(KEYS / "app.pem", self.key)
        self.key.chmod(0o600)
        self.env = dict(isolated_env(os.environ), **self.host.env())
        self.user_config = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        self.cache = Path(self.env["XDG_CACHE_HOME"]) / "epicycle" / "agent"

    def configure(self, app=1, key=None):
        """The user's config naming app and key (default: the copy of the app's key)."""
        self.user_config.mkdir(parents=True, exist_ok=True)
        (self.user_config / "agent.json").write_text(json.dumps({"app": app, "key": str(key or self.key)}))

    def workspace(self, *names, agent=None):
        """A workspace of the repos names, each on github.com/owner, with its agent field where given."""
        data = {"repos": {name: {"remotes": {"origin": f"https://github.com/owner/{name}.git"}} for name in names}}
        if agent is not None:
            data["agent"] = agent
        (self.scratch / "ws").mkdir()
        (self.scratch / "ws" / "epicycle.json").write_text(json.dumps(data))
        return self.scratch / "ws"

    def epc(self, *args, cwd=None, env=None, ok=True):
        run = subprocess.run([sys.executable, "-B", str(ROOT / "bin" / "epc"), "agent", "token", *args],
                             cwd=cwd or self.scratch, env=dict(self.env, **(env or {})), capture_output=True,
                             text=True, timeout=60)
        self.assertEqual(run.returncode == 0, ok, run.stdout + run.stderr)
        if not ok:
            self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
            self.assertTrue(run.stderr.startswith("epc agent token: "), run.stderr)
        return run

    def jwts(self):
        """The bearer token of each request to the stub."""
        return [header.split(" ", 1)[1] for _, _, header in self.host.authorizations if header]

    def claims(self, token):
        return json.loads(decoded(token.split(".")[1]))


class TokenTest(AgentCase):
    def test_epc_agent_token_prints_the_token_the_host_mints_for_the_installation_on_the_repos_owner(self):
        self.configure()
        self.host.app(installed=["another/thing", REPO])
        run = self.epc("-R", REPO)
        self.assertEqual(run.stdout, "ghs_minted1\n")
        self.assertIn("/repos/owner/repo/installation", self.host.requests)
        self.assertEqual([path for path, _ in self.host.writes], [MINT.format(101)])

    def test_epc_agent_token_signs_a_jwt_that_verifies_as_rs256_against_the_apps_key_issued_60_seconds_back_expiring_within_ten_minutes_the_apps_id_its_issuer(
            self):
        self.configure(app=42)
        self.host.app(42, installed=[REPO])
        before = int(time.time())
        self.epc("-R", REPO)
        after = int(time.time())
        token = [header for method, path, header in self.host.authorizations if method == "POST"][0]
        self.assertTrue(token.startswith("Bearer "))
        head, claims, signature = token.split(" ", 1)[1].split(".")
        self.assertEqual(json.loads(decoded(head)), {"alg": "RS256", "typ": "JWT"})
        (self.scratch / "signed").write_text(f"{head}.{claims}")
        (self.scratch / "signature").write_bytes(decoded(signature))
        verified = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(KEYS / "app.pub"), "-signature",
                                   str(self.scratch / "signature"), str(self.scratch / "signed")],
                                  capture_output=True, text=True)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        claims = json.loads(decoded(claims))
        self.assertEqual(claims["iss"], "42")
        self.assertTrue(before - 60 <= claims["iat"] <= after - 60, claims)
        self.assertTrue(after < claims["exp"] <= before + 600, claims)

    def test_epc_agent_token_prints_a_cached_token_holding_more_than_five_minutes_and_mints_none(self):
        self.configure()
        self.host.app(installed=[REPO], expires=360)
        self.assertEqual(self.epc("-R", REPO).stdout, "ghs_minted1\n")
        self.assertEqual(self.epc("-R", REPO).stdout, "ghs_minted1\n")
        self.assertEqual(self.host.minted, ["ghs_minted1"])
        self.assertEqual(len(self.host.authorizations), 2)

    def test_epc_agent_token_mints_a_new_token_within_five_minutes_of_the_cached_ones_expiry(self):
        self.configure()
        self.host.app(installed=[REPO], expires=290)
        self.assertEqual(self.epc("-R", REPO).stdout, "ghs_minted1\n")
        self.assertEqual(self.epc("-R", REPO).stdout, "ghs_minted2\n")

    def test_epc_agent_token_keeps_its_cache_in_a_folder_of_mode_700_each_file_of_mode_600(self):
        self.configure()
        self.host.app(installed=[REPO, "owner/other"])
        self.epc("-R", REPO)
        self.epc("-R", "owner/other")
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)
        files = sorted(self.cache.iterdir())
        self.assertEqual(len(files), 2)
        for path in files:
            with self.subTest(path=path.name):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_epc_agent_token_prints_the_token_it_mints_where_its_cache_cannot_be_written(self):
        self.configure()
        self.host.app(installed=[REPO])
        blocked = self.scratch / "cache-file"
        blocked.write_text("a file where the cache folder goes\n")
        env = {"XDG_CACHE_HOME": str(blocked)}
        self.assertEqual(self.epc("-R", REPO, env=env).stdout, "ghs_minted1\n")
        self.assertEqual(self.epc("-R", REPO, env=env).stdout, "ghs_minted2\n")

    def test_epc_agent_token_mints_for_the_checkouts_origin_else_the_workspaces_first_repo(self):
        self.configure()
        self.host.app(installed=["owner/one", "owner/two"])
        ws = self.workspace("one", "two")
        checkout = ws / "main" / "two"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True, env=self.env)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/owner/two.git"], cwd=checkout,
                       check=True, env=self.env)
        self.epc(cwd=checkout)
        self.epc(cwd=ws)
        self.assertEqual([path for path in self.host.requests if path.endswith("/installation")],
                         ["/repos/owner/two/installation", "/repos/owner/one/installation"])

    def test_epc_agent_token_takes_the_app_a_workspaces_epicycle_json_names_over_the_users_config(self):
        self.configure(app=1, key=self.scratch / "missing.pem")
        self.host.app(2, installed=["owner/one"])
        ws = self.workspace("one", agent={"app": 2, "key": "../app.pem"})
        self.epc(cwd=ws)
        self.assertEqual({self.claims(token)["iss"] for token in self.jwts()}, {"2"})

    def test_epc_agent_token_takes_epicycle_app_and_epicycle_app_key_over_the_workspace_and_the_users_config(self):
        self.configure(app=1, key=self.scratch / "missing.pem")
        self.host.app(3, installed=["owner/one"])
        ws = self.workspace("one", agent={"app": 2, "key": "missing.pem"})
        self.epc(cwd=ws, env={"EPICYCLE_APP": "3", "EPICYCLE_APP_KEY": self.key.read_text()})
        self.assertEqual({self.claims(token)["iss"] for token in self.jwts()}, {"3"})


class RefusalTest(AgentCase):
    def test_epc_agent_token_refuses_without_an_app_naming_epc_agent_setup_and_the_cloud_secrets_in_one_line(self):
        run = self.epc("-R", REPO, ok=False)
        for named in ("epc agent setup", "EPICYCLE_APP ", "EPICYCLE_APP_KEY"):
            with self.subTest(named=named):
                self.assertIn(named, run.stderr)
        self.assertEqual(self.host.requests, [])

    def test_epc_agent_token_refuses_an_unreadable_key_naming_its_path(self):
        missing = self.scratch / "missing.pem"
        self.configure(key=missing)
        self.host.app(installed=[REPO])
        self.assertIn(str(missing), self.epc("-R", REPO, ok=False).stderr)
        self.assertEqual(self.host.requests, [])

    def test_epc_agent_token_refuses_a_key_wider_than_600_naming_its_chmod(self):
        self.configure()
        self.key.chmod(0o644)
        self.host.app(installed=[REPO])
        self.assertIn(f"chmod 600 {self.key}", self.epc("-R", REPO, ok=False).stderr)
        self.assertEqual(self.host.requests, [])

    def test_epc_agent_token_refuses_where_openssl_is_missing_from_path(self):
        self.configure()
        self.host.app(installed=[REPO])
        tools = self.scratch / "tools"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        run = self.epc("-R", REPO, env={"PATH": str(tools)}, ok=False)
        self.assertIn("openssl", run.stderr)
        self.assertEqual(self.host.requests, [])

    def test_epc_agent_token_refuses_a_repo_the_installation_leaves_out_naming_the_install_page(self):
        self.configure()
        self.host.app(slug="team-agents", installed=[REPO])
        run = self.epc("-R", "owner/elsewhere", ok=False)
        self.assertIn("owner/elsewhere", run.stderr)
        self.assertIn("https://github.com/apps/team-agents/installations/new", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_agent_token_names_the_hosts_answer_where_a_mint_fails(self):
        self.configure()
        self.host.app(installed=[REPO])
        self.host.refuse(MINT.format(100), 403)
        self.assertIn("403 refused", self.epc("-R", REPO, ok=False).stderr)
        self.assertFalse(self.cache.exists())

    def test_epc_agent_token_refuses_a_user_config_holding_no_valid_json_naming_its_fix(self):
        self.user_config.mkdir(parents=True)
        (self.user_config / "agent.json").write_text("{nope")
        run = self.epc("-R", REPO, ok=False)
        self.assertIn(str(self.user_config / "agent.json"), run.stderr)
        self.assertIn("fix its JSON, or delete it and run epc agent setup", run.stderr)

    def test_epc_agent_token_names_the_keys_path_or_epicycle_app_key_where_openssl_cannot_sign(self):
        self.host.app(installed=[REPO])
        self.key.write_text("no key\n")
        self.configure()
        run = self.epc("-R", REPO, ok=False)
        self.assertIn(f"openssl cannot sign with the app's key {self.key}: ", run.stderr)
        run = self.epc("-R", REPO, env={"EPICYCLE_APP": "1", "EPICYCLE_APP_KEY": "no key\n"}, ok=False)
        self.assertIn("openssl cannot sign with the app's key EPICYCLE_APP_KEY: ", run.stderr)
        self.assertEqual(self.host.requests, [])

    def test_epc_agent_token_names_a_refused_jwt_for_a_401_and_the_hosts_answer_for_any_other_failed_installation_read(
            self):
        self.configure()
        self.host.app(installed=[REPO])
        path = f"/repos/{REPO}/installation"
        for status, said in ((401, "the host refused the app's JWT: 401 Bad credentials"),
                             (503, f"the host gave no installation for {REPO}: 503 unavailable")):
            with self.subTest(status=status):
                self.host.deny(path, status, "Bad credentials" if status == 401 else "unavailable")
                self.assertIn(said, self.epc("-R", REPO, ok=False).stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_agent_token_refuses_a_mint_answer_holding_no_token_and_caches_none(self):
        self.configure()
        self.host.app(installed=[REPO])
        for minted in (None, "", 7):
            with self.subTest(token=minted):
                self.host.server.posts[MINT.format(100)] = \
                    lambda data, minted=minted: (201, {"token": minted, "expires_at": "2099-01-01T00:00:00Z"})
                self.assertIn(f"the host minted no token for {REPO}: malformed answer",
                              self.epc("-R", REPO, ok=False).stderr)
        self.assertFalse(self.cache.exists())

    def test_epc_agent_token_refuses_a_key_wider_than_600_while_its_cache_holds_a_token(self):
        self.configure()
        self.host.app(installed=[REPO])
        self.epc("-R", REPO)
        self.key.chmod(0o644)
        self.assertIn(f"chmod 600 {self.key}", self.epc("-R", REPO, ok=False).stderr)


class AppTest(AgentCase):
    def test_the_agents_bot_is_the_apps_slug_with_bot_and_the_apps_owner_is_the_user(self):
        self.host.app(7, slug="team-agents", owner="carol")
        with mock.patch.dict(os.environ, dict(self.host.env(), EPICYCLE_APP="7",
                                              EPICYCLE_APP_KEY=self.key.read_text())):
            self.assertEqual(agent.identity(agent.find_app(None, {})), ("team-agents[bot]", "carol"))

    def test_the_workspaces_epicycle_json_refuses_an_agent_field_without_app_or_key(self):
        for entry, problem in (({"app": 2}, "agent.key is required"), ({"key": "app.pem"}, "agent.app is required"),
                               ("app.pem", "agent must be an object")):
            with self.subTest(entry=entry):
                data = {"repos": {"one": {"remotes": {"origin": "https://github.com/owner/one.git"}}}, "agent": entry}
                self.assertIn(problem, "; ".join(config.workspace_problems(data)))
                ws = self.scratch / "ws"
                shutil.rmtree(ws, ignore_errors=True)
                ws.mkdir()
                (ws / "epicycle.json").write_text(json.dumps(data))
                self.assertIn(problem, self.epc(cwd=ws, ok=False).stderr)
        self.assertEqual(config.workspace_problems({"repos": {}, "agent": {"app": 2, "key": "app.pem"}}), [])

    def test_the_tests_run_epc_with_no_app_of_the_developers_config_and_no_token_of_its_cache(self):
        home = Path.home()
        developer = {Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config"),
                     Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache")}
        for label, env in (("isolated_env", isolated_env(os.environ)), ("HostStub.env", self.host.env())):
            for variable in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
                with self.subTest(env=label, variable=variable):
                    folder = Path(env[variable])
                    self.assertTrue(folder.is_dir())
                    self.assertNotIn(folder, developer)
                    self.assertFalse((folder / "epicycle" / "agent.json").exists())
                    self.assertFalse((folder / "epicycle" / "agent").exists())
        self.assertIn("epc agent setup", self.epc("-R", REPO, ok=False).stderr)


class EnvTest(AgentCase):
    def agent_env(self, cwd):
        run = subprocess.run([sys.executable, "-B", str(ROOT / "bin" / "epc"), "agent", "env"], cwd=cwd, env=self.env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout.splitlines()

    def test_epc_agent_env_prints_epicycle_agent_and_path_with_the_shims_folder_first_where_an_app_is_configured(self):
        self.configure()
        ws = self.workspace("one")
        folder = ws.resolve() / ".claude" / "shims"
        self.assertEqual(self.agent_env(ws), ["export EPICYCLE_AGENT=1", f'export PATH={folder}:"$PATH"'])
        (self.scratch / "session.env").write_text("\n".join(self.agent_env(ws)) + "\n")
        read = subprocess.run(["sh", "-c", '. ./session.env; printf "%s\\n" "$PATH"'], cwd=self.scratch, env=self.env,
                              capture_output=True, text=True, check=True).stdout
        self.assertEqual(read.strip().split(os.pathsep), [str(folder), *self.env["PATH"].split(os.pathsep)])

    def test_epc_agent_env_prints_epicycle_agent_alone_without_an_app(self):
        self.assertEqual(self.agent_env(self.workspace("one")), ["export EPICYCLE_AGENT=1"])


class ShimTest(AgentCase):
    """The gh shim of a workspace of the repo one, loading this kit's lib, ahead of a gh printing its
    GH_TOKEN and arguments."""

    def setUp(self):
        super().setUp()
        self.configure()
        self.ws = self.workspace("one").resolve()
        shim = self.ws / harness.GH_SHIM
        shim.parent.mkdir(parents=True)
        shim.write_text(harness.GH_SHIM_TEXT.format(lib=os.path.relpath(ROOT / "lib", self.ws)))
        shim.chmod(0o755)
        tools = self.scratch / "tools"
        tools.mkdir()
        (tools / "gh").write_text('#!/bin/sh\nprintf "%s\\n" "$GH_TOKEN" "$*"\n')
        (tools / "gh").chmod(0o755)
        self.env["PATH"] = os.pathsep.join((str(shim.parent), str(tools), self.env["PATH"]))

    def checkout(self, repo):
        """A checkout in the workspace whose origin is github.com/<repo>."""
        folder = self.ws / "main" / repo.split("/")[1]
        subprocess.run(["git", "init", "-q", str(folder)], check=True, env=self.env)
        subprocess.run(["git", "remote", "add", "origin", f"https://github.com/{repo}.git"], cwd=folder, check=True,
                       env=self.env)
        return folder

    def gh(self, *args, cwd=None):
        """(the token gh ran with, the account it was minted for); asserts gh got args and the shim printed
        nothing."""
        run = subprocess.run(["gh", *args], cwd=cwd or self.ws, env=self.env, capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stderr, "")
        token, given = run.stdout.splitlines()
        self.assertEqual(given, " ".join(args))
        return token, self.host.minted_for.get(token)

    def test_the_gh_shim_runs_the_next_gh_on_path_with_the_token_of_the_repo_r_names(self):
        self.host.app(installed=["owner/one", "other/thing"])
        self.assertEqual(self.gh("pr", "view", "1", "-R", "other/thing")[1], "other")
        self.assertEqual(self.gh("pr", "view", "1", "--repo=other/thing")[1], "other")
        self.assertEqual(self.gh("-R", "owner/one", "issue", "list")[1], "owner")

    def test_the_gh_shim_takes_the_token_of_the_repo_a_gh_api_path_names(self):
        self.host.app(installed=["owner/one", "other/thing"])
        self.assertEqual(self.gh("api", "repos/other/thing/pulls")[1], "other")
        self.assertEqual(self.gh("api", "-H", "Accept: x", "/repos/other/thing")[1], "other")

    def test_the_gh_shim_takes_the_token_of_the_cwds_origin_where_the_command_names_no_repo(self):
        self.host.app(installed=["owner/one", "other/thing"])
        checkout = self.checkout("other/thing")
        self.assertEqual(self.gh("pr", "list", cwd=checkout)[1], "other")
        self.assertEqual(self.gh("api", "repos/{owner}/{repo}/pulls", cwd=checkout)[1], "other")
        self.assertEqual(self.gh("search", "issues", "x")[1], "owner")

    def test_the_gh_shim_takes_the_token_of_the_cwds_origin_for_a_repo_the_installation_leaves_out(self):
        self.host.app(installed=["other/thing"])
        self.assertEqual(self.gh("pr", "view", "1", "-R", "owner/elsewhere", cwd=self.checkout("other/thing"))[1],
                         "other")

    def test_the_gh_shim_runs_a_local_gh_command_with_the_sessions_own_token_and_mints_none(self):
        self.host.app(installed=["owner/one"])
        for args in (["--version"], ["help"], ["config", "set", "editor", "vim"], ["alias", "list"],
                     ["extension", "list"], ["completion", "-s", "zsh"], ["pr", "view", "--help"]):
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args), (self.env["GH_TOKEN"], None))
        self.assertEqual(self.host.requests, [])

    def test_the_gh_shim_mints_for_an_extensions_exec_and_a_help_option_given_as_another_options_value(self):
        self.host.app(installed=["owner/one"])
        for args in (["extension", "exec", "tool"], ["ext", "exec", "tool"], ["pr", "comment", "3", "-b", "-h"],
                     ["issue", "comment", "3", "--body", "--help"]):
            with self.subTest(args=args):
                token, owner = self.gh(*args)
                self.assertNotEqual(token, self.env["GH_TOKEN"])
                self.assertEqual(owner, "owner")

    def test_the_gh_shim_gives_gh_a_token_the_host_refuses_where_the_workspaces_epicycle_json_fails_printing_the_refusal(
            self):
        self.host.app(installed=["owner/one"])
        (self.ws / "epicycle.json").write_text("{nope")
        run = subprocess.run(["gh", "pr", "view", "1"], cwd=self.ws, env=self.env, capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines()[0], agent.NO_TOKEN)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertTrue(run.stderr.startswith("epc gh shim: "), run.stderr)
        self.assertIn("epicycle.json", run.stderr)

    def test_the_gh_shim_gives_gh_a_token_other_than_the_users_where_the_mint_fails_printing_the_refusal(self):
        self.host.app(installed=["owner/one"])
        self.host.refuse(MINT.format(100), 403)
        run = subprocess.run(["gh", "pr", "view", "1"], cwd=self.ws, env=self.env, capture_output=True, text=True,
                             timeout=60)
        token = run.stdout.splitlines()[0]
        self.assertNotEqual(token, self.env["GH_TOKEN"])
        self.assertEqual(token, agent.NO_TOKEN)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("epc gh shim: the host minted no token for owner/one: 403 refused", run.stderr)


if __name__ == "__main__":
    unittest.main()
