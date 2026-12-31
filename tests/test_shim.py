"""The gh shim (lib/epicycle/shim.py) against a stub GitHub API and a stub gh."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cases import AgentCase
from kit import MINT
from kit import ROOT

from epicycle import agent
from epicycle import harness
from epicycle import privacy
from epicycle import shim


class AccountCheckTest(AgentCase):
    def test_account_check_passes_a_known_read_and_a_command_on_listed_repos_alone(self) -> None:
        ws = self.workspace("one", agent={"account": "octo-agent"})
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
                            shim.account_check(shlex.split(command), folder, ws)
                        else:
                            with self.assertRaises(agent.Unlisted):
                                shim.account_check(shlex.split(command), folder, ws)
        with mock.patch.dict(os.environ, {**self.env, "GH_REPO": "far/lib"}):
            with self.assertRaises(agent.Unlisted):
                shim.account_check(["pr", "comment", "1", "-b", "hi"], listed, ws)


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
                self.assertTrue(shim.local(args))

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
                self.assertFalse(shim.local(args))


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
                self.assertEqual(shim.command_repo(shlex.split(command)), repo)

    def test_command_repo_refuses_a_repo_it_cannot_read(self) -> None:
        for text in ("gitlab.com/other/tools", "https://gitlab.com/other/tools", "tools", "a/b?c"):
            for args, held in ((["pr", "view", "1", "-R", text], ""), (["pr", "view", "1"], text)):
                with (
                    self.subTest(args=args, GH_REPO=held),
                    mock.patch.dict(os.environ, {"GH_REPO": held}),
                    self.assertRaises(agent.Unlisted) as caught,
                ):
                    shim.command_repo(args)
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
                text = "".join(text for _, text in shim.gh_text(shlex.split(command)))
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
                self.assertEqual(shim.gh_text(shlex.split(command)), [])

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
                text = "\n".join(text for _, text in shim.gh_text(list(args)))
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
        tools = self.scratch / "tools"
        tools.mkdir()
        (tools / "gh").write_text('#!/bin/sh\nprintf "%s\\n" "$GH_TOKEN" "$*"\n')
        (tools / "gh").chmod(0o755)
        # An installed epc, whose Python is not the python3 of PATH.
        epc = shlex.join([sys.executable, "-B", str(ROOT / "bin" / "epc")])
        (tools / "epc").write_text(f'#!/bin/sh\nexec {epc} "$@"\n')
        (tools / "epc").chmod(0o755)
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

    def test_the_gh_shim_runs_under_epcs_python_passing_gh_its_arguments_and_status(self) -> None:
        tools = self.scratch / "tools"
        (tools / "python3").write_text("#!/bin/sh\necho 'python3 is 3.9.6' >&2\nexit 1\n")
        (tools / "python3").chmod(0o755)
        self.assertEqual(self.gh("--version"), (shim.NO_TOKEN, None))
        (tools / "gh").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 7\n')
        run = subprocess.run(
            ["gh", "help", "two words", ""],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((run.returncode, run.stdout), (7, "help\ntwo words\n\n"), run.stderr)

    def test_the_gh_shims_script_answers_git_where_epc_does_not_start(self) -> None:
        self.host.app(installed=["owner/one"])
        path = self.ws / harness.GH_SHIM
        tools = self.scratch / "tools"
        for name in ("git", "openssl"):
            found = shutil.which(name, path=self.env["PATH"])
            assert found is not None
            (tools / name).symlink_to(found)
        # No folder of the machine's PATH, so that only these stubs can be gh.
        env = dict(self.env, PATH=os.pathsep.join((str(path.parent), str(tools))))
        stubs = {name: (tools / name).read_text() for name in ("epc", "gh")}
        mode = path.stat().st_mode
        get, other = "auth git-credential get", "--version"
        old = "#!/bin/sh\necho 'invalid choice' >&2\nexit 2\n"
        broken = "#!/nowhere/interpreter\n"
        silent = "#!/bin/sh\nexit 1\n"
        killed = "#!/bin/sh\nkill -KILL $$\n"
        for name, epc, gh, command, status, quits, said in (
            ("both work", stubs["epc"], stubs["gh"], get, 0, False, ""),
            ("gh fails without an answer", stubs["epc"], silent, get, 0, False, ""),
            ("gh is killed", stubs["epc"], killed, get, 1, True, ""),
            ("no epc", None, stubs["gh"], get, 1, True, "`pipx install epicycle`"),
            ("no epc", None, stubs["gh"], other, 1, False, "`pipx install epicycle`"),
            ("epc exits 2", old, stubs["gh"], get, 1, True, "invalid choice"),
            ("epc exits 2", old, stubs["gh"], other, 2, False, "invalid choice"),
            ("epc has no interpreter", broken, stubs["gh"], get, 1, True, ""),
            ("no gh", stubs["epc"], None, get, 1, True, "epc gh shim: "),
            ("gh cannot start", stubs["epc"], broken, get, 1, True, "epc gh shim: "),
            ("gh cannot start", stubs["epc"], broken, other, 1, False, "epc gh shim: "),
        ):
            for tool, script in (("epc", epc), ("gh", gh)):
                (tools / tool).unlink(missing_ok=True)
                if script is not None:
                    (tools / tool).write_text(script)
                    (tools / tool).chmod(0o755)
            with self.subTest(name, command=command):
                run = subprocess.run(
                    ["gh", *command.split()],
                    cwd=self.ws,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(run.returncode, status, run.stderr)
                self.assertEqual("quit=1" in run.stdout.splitlines(), quits, run.stdout)
                self.assertIn(said, run.stderr)
        self.assertEqual(path.stat().st_mode, mode)
        # A system error of the shim, here an openssl that does not start.
        (tools / "openssl").unlink()
        (tools / "openssl").write_text(broken)
        (tools / "openssl").chmod(0o755)
        (tools / "epc").write_text(stubs["epc"])
        shutil.rmtree(self.cache, True)
        run = subprocess.run(
            ["gh", "pr", "view", "1"],
            cwd=self.ws,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertTrue(run.stderr.startswith("epc gh shim: "), run.stderr)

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
                self.assertEqual((run.returncode, run.stdout), (1, ""), run.stderr)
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
                self.assertIn("source/tool; ", run.stderr)
                self.assertIn("`epc repo add ", run.stderr)
        self.assertEqual(self.host.minted, [])

    def test_the_gh_shim_mints_for_a_command_that_may_reach_the_host_and_none_for_a_local_one(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        for args in (["--version"], ["config", "list"], ["pr", "comment", "--help"]):
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args), (shim.NO_TOKEN, None))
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
            ("auth git-credential get", outside, shim.NO_TOKEN, 0),
            ("config list", self.ws, shim.NO_TOKEN, 0),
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
            self.env["EPICYCLE_AGENT"] = "1"
            for command, status, out in (
                ("pr view 1", 1, []),
                ("pr comment 1 -b hi -R owner/one", 1, []),
                ("auth git-credential get", 0, [shim.NO_TOKEN]),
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
                self.assertIn("ask the user to run `gh auth login` as that account", run.stderr)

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

    def test_the_gh_shim_runs_a_local_command_and_git_credential_alone_where_the_token_fails(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        self.host.refuse(MINT.format(100), 403)
        config = self.ws / "epicycle.json"
        for name, data, said, local_said in (
            ("the mint", config.read_text(), "cannot get a token for owner/one: 403 ", 0),
            ("epicycle.json", "{nope", "epicycle.json", 1),
        ):
            config.write_text(data)
            for command, status, out, lines in (
                ("pr view 1", 1, [], 1),
                ("pr comment 1 -b hi", 1, [], 1),
                ("auth status", 1, [], 1),
                ("auth git-credential get", 0, [shim.NO_TOKEN], 1),
                ("--version", 0, [shim.NO_TOKEN], local_said),
            ):
                with self.subTest(name, command=command):
                    run = subprocess.run(
                        ["gh", *command.split()],
                        cwd=self.ws,
                        env=self.env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(run.returncode, status, run.stderr)
                    self.assertEqual(run.stdout.splitlines()[:1], out)
                    errors = run.stderr.splitlines()
                    self.assertEqual(len(errors), lines, run.stderr)
                    for line in errors:
                        self.assertTrue(line.startswith("epc gh shim: "), line)
                        self.assertIn(said, line)

    def test_the_gh_shim_in_a_deleted_folder_runs_a_local_command_and_refuses_another(
        self,
    ) -> None:
        self.host.app(installed=["owner/one"])
        for command, status, out, lines in (
            ("pr view 1", 1, [], 1),
            ("auth status", 1, [], 1),
            ("auth git-credential get", 1, ["quit=1"], 1),
            ("--version", 0, [shim.NO_TOKEN], 0),
        ):
            with self.subTest(command):
                folder = self.scratch / "gone"
                folder.mkdir()
                run = subprocess.run(
                    ["gh", *command.split()],
                    cwd=folder,
                    # Runs in the child, after its chdir.
                    preexec_fn=folder.rmdir,
                    env=dict(self.env, PATH=f"relative{os.pathsep}{self.env['PATH']}"),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(run.returncode, status, run.stderr)
                self.assertEqual(run.stdout.splitlines()[:1], out)
                # sh can print a line of its own ahead.
                said = [line for line in run.stderr.splitlines() if line.startswith("epc")]
                self.assertEqual(len(said), lines, run.stderr)
                self.assertNotIn("Traceback", run.stderr)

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
