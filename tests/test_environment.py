"""The environment table: each variable's read and the copy a child process takes."""

from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import environment  # noqa: E402


class VariableTest(unittest.TestCase):
    def test_a_variable_unset_or_empty_reads_as_its_default_and_one_holding_no_default_as_the_empty_string(
        self,
    ) -> None:
        with mock.patch.dict(os.environ, {"EPICYCLE_GITHUB_GIT": "", "EPICYCLE_MODELS": ""}):
            os.environ.pop("EPICYCLE_GITHUB_API", None)
            os.environ.pop("EPICYCLE_AGENT", None)
            self.assertEqual(environment.GITHUB_GIT.read(), "https://github.com")
            self.assertEqual(environment.GITHUB_API.read(), "https://api.github.com")
            self.assertEqual(environment.MODELS.read(), "")
            self.assertEqual(environment.AGENT.read(), "")

    def test_a_read_takes_the_process_environment_as_it_stands_at_the_call(self) -> None:
        with mock.patch.dict(os.environ, {"EPICYCLE_MODELS": "first"}):
            self.assertEqual(environment.MODELS.read(), "first")
            os.environ["EPICYCLE_MODELS"] = "second"
            self.assertEqual(environment.MODELS.read(), "second")

    def test_the_copy_a_child_process_takes_holds_the_process_environment_less_the_names_given(
        self,
    ) -> None:
        with mock.patch.dict(os.environ, {"EPICYCLE_MODELS": "a", "EPICYCLE_AGENT": "1"}):
            taken = environment.copy(without=("EPICYCLE_MODELS",))
            self.assertNotIn("EPICYCLE_MODELS", taken)
            self.assertEqual(taken["EPICYCLE_AGENT"], "1")
            self.assertEqual(environment.copy(), dict(os.environ))
            self.assertIsNot(environment.copy(), os.environ)


class AgentSessionTest(unittest.TestCase):
    def test_epicycle_agent_or_claude_codes_variable_makes_an_agent_session(self) -> None:
        for held, expected in (
            ({}, False),
            ({"EPICYCLE_AGENT": " "}, False),
            ({"EPICYCLE_AGENT": "1"}, True),
            ({"CLAUDECODE": "1"}, True),
            ({"EPICYCLE_AGENT": "1", "CLAUDECODE": "1"}, True),
        ):
            with self.subTest(held=held), mock.patch.dict(os.environ, held, clear=True):
                self.assertIs(environment.agent_session(), expected)


class SecretTest(unittest.TestCase):
    def test_a_secret_shows_its_source_and_only_reveal_gives_its_text(self) -> None:
        secret = environment.Secret(" ghp_made\n", "GH_TOKEN")
        self.assertEqual(secret.reveal(), "ghp_made")
        for shown in (
            str(secret),
            repr(secret),
            f"{secret}",
            str([secret]),
            str(ValueError(secret)),
        ):
            with self.subTest(shown):
                self.assertIn("<token of GH_TOKEN>", shown)
                self.assertNotIn("ghp_made", shown)

    def test_secrets_of_one_text_are_equal_and_share_a_hash(self) -> None:
        first, second = (environment.Secret("ghp_made", source) for source in ("one", "two"))
        self.assertEqual(first, second)
        self.assertEqual({first: 1}[second], 1)
        self.assertNotEqual(first, environment.Secret("ghp_other", "one"))
        self.assertNotEqual(first, "ghp_made")

    def test_a_malformed_text_is_refused_by_its_source_and_not_shown(self) -> None:
        for text in (
            "",
            " \n",
            "ghp made",
            "ghp\nmade",
            "ghp\x00made",
            "ghp\x7fmade",
            "ghp_mad\u00e9",
        ):
            with self.subTest(text=text):
                with self.assertRaises(ValueError) as caught:
                    environment.Secret(text, "GH_TOKEN")
                self.assertIn("GH_TOKEN", str(caught.exception))
                self.assertNotIn("ghp", str(caught.exception))

    def test_a_token_variable_unset_or_blank_gives_no_token(self) -> None:
        for held, text in ((None, None), ("", None), (" \n", None), (" ghp_made\r\n", "ghp_made")):
            with self.subTest(held=held), mock.patch.dict(os.environ):
                os.environ.pop("GH_TOKEN", None)
                if held is not None:
                    os.environ["GH_TOKEN"] = held
                token = environment.GH_TOKEN.token()
                self.assertEqual(token and token.reveal(), text)


class TableTest(unittest.TestCase):
    def test_the_module_imports_os_alone(self) -> None:
        source = (ROOT / "lib" / "epicycle" / "environment.py").read_text()
        self.assertEqual(re.findall(r"^(?:import|from) (\S+)", source, re.M), ["__future__", "os"])


if __name__ == "__main__":
    unittest.main()
