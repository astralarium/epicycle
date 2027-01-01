"""bin/epc doctor on a repo's config, the config's checks and a fixture repo's hooks."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from cases import KitTest
from kit import ENV
from kit import KIT_BIN
from kit import git
from kit import restricted_path
from kit import run

from epicycle import config as kit_config
from epicycle import launcher


class EpicycleTest(KitTest):
    def test_a_fixture_commit_runs_its_hooks_with_no_epc_on_the_callers_path(self) -> None:
        path = self.consumer()
        self.edit_config(path, check={"commit": "test -f passes"})
        path_only = restricted_path(self.dir / "path")
        env = dict(ENV, PATH=f"{KIT_BIN}{os.pathsep}{path_only}")
        (path / "work.txt").write_text("work\n")
        git("add", "work.txt", cwd=path)
        refused = run("git", "commit", "-qm", "feat: add work", cwd=path, env=env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("pre-commit: the check `test -f passes` failed", refused.stderr)
        (path / "passes").touch()
        run("git", "commit", "-qm", "feat: add work", cwd=path, env=env)

    def test_doctor_names_the_locks_refusal_with_a_cache_that_cannot_be_written(
        self,
    ) -> None:
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache directory would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        path = self.consumer()
        lock = Path(os.path.realpath(blocked)) / "lock"
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: the check lock failed: epc: cannot write {lock}: ", result.stderr
        )
        self.assertIn(f"; allow writes to {lock}\n", result.stderr)
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 1)

    def test_doctor_names_a_config_it_cannot_read_or_check_without_a_traceback(self) -> None:
        path = self.consumer()
        for text, named in (
            ("{", "epicycle.json is not valid JSON"),
            ("[" * 200_000, "epicycle.json is not valid JSON"),
            ("[]", "epicycle.json must be a JSON object"),
            ('{"minimum_version": 1}', "epicycle.json: minimum_version 1 is not a release version"),
            ('{"checkout": {"setup": ""}}', "epicycle.json: checkout.setup must be a non-empty"),
        ):
            with self.subTest(text=text):
                (path / "epicycle.json").write_text(text)
                result = self.epc(path, "doctor", ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_epc_doctor_names_a_field_outside_the_schema_as_unknown(self) -> None:
        path = self.consumer()
        self.edit_config(path, extra=True)
        stderr = self.epc(path, "doctor", ok=False).stderr
        self.assertIn(
            "epc doctor: failed: main/consumer: epicycle.json: unknown field 'extra'", stderr
        )
        self.assertEqual(stderr.count("epc doctor: failed: "), 1)


class ConfigProblemsTest(unittest.TestCase):
    def test_an_invalid_config_field_is_named(self) -> None:
        cases: tuple[tuple[dict[str, object], str], ...] = (
            (
                {"check": []},
                "check must be a command or an object with [commit], [task] and [feature]",
            ),
            (
                {"check": ""},
                "check must be a command or an object with [commit], [task] and [feature]",
            ),
            (
                {"check": {"skip": "true"}},
                "unknown field 'check.skip'; check has commit, task, feature",
            ),
            ({"checkout": {"setup": ""}}, "checkout.setup must be a non-empty string"),
            (
                {"check": "true", "skils": []},
                "unknown field 'skils'; epicycle.json has minimum_version, check, checkout",
            ),
            (
                {"minimum_version": "0.3.0"},
                "minimum_version '0.3.0' is not a release version (vMAJOR.MINOR.PATCH)",
            ),
        )
        for data, problem in cases:
            with self.subTest(data=data):
                (found,) = kit_config.problems(data)
                self.assertIn(problem, found)

    def test_a_minimum_version_newer_than_the_running_release_is_refused_with_the_upgrade(
        self,
    ) -> None:
        for minimum, own, refused in (
            ("v0.2.9", "v0.3.0", False),
            ("v0.3.0", "v0.3.0", False),
            ("v0.10.0", "v0.9.0", True),
            ("v0.3.0", "v0.3.0rc7", True),
            ("v0.3.0rc7", "v0.3.0", False),
            (None, "v0.3.0", False),
            ("v9.0.0", None, False),
        ):
            data = {"minimum_version": minimum} if minimum else {}
            with (
                self.subTest(minimum=minimum, own=own),
                mock.patch.object(launcher, "own_release", return_value=own),
            ):
                found = kit_config.too_new({**data, "future": 1})
                self.assertEqual(found is not None, refused)
                if found:
                    for named in (
                        str(minimum),
                        str(own),
                        "`pipx install --force epicycle`",
                        "`uv tool install --force epicycle`",
                    ):
                        self.assertIn(named, found)
                    self.assertEqual(kit_config.problems({**data, "future": 1}), [found])
