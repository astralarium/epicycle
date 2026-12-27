"""The lock folder's sandbox entries the harness writes and the check lock epc doctor takes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from collections.abc import Mapping
from pathlib import Path

import test_epicycle
from test_clone import snapshot
from test_epicycle import KIT_BIN
from test_epicycle import KitTest
from test_epicycle import release_epc

sys.path.insert(0, str(test_epicycle.ROOT / "lib"))
from epicycle import harness  # noqa: E402

HOLD_TIMEOUT = 30


def setUpModule() -> None:
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_epicycle.tearDownModule()


def lock_folder(cache: str | Path) -> Path:
    return Path(os.path.realpath(cache)) / "lock"


def roots_table(folder: Path) -> str:
    return f'[sandbox_workspace_write]\nwritable_roots = ["{folder}"]\n'


class SandboxSettingsTest(KitTest):
    def setUp(self) -> None:
        super().setUp()
        self.ws = self.consumer().parent.parent
        self.lock = lock_folder(self.env["EPICYCLE_CACHE"])
        self.claude = self.ws / harness.CLAUDE_SETTINGS
        self.codex = self.ws / harness.CODEX_CONFIG

    def allowed(self) -> list[str]:
        return json.loads(self.claude.read_text())["sandbox"]["filesystem"]["allowWrite"]

    def install(self) -> subprocess.CompletedProcess[str]:
        return self.epc(self.ws, "install")

    def doctor(
        self, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = test_epicycle.run(
            release_epc(test_epicycle.KIT, self.release),
            "doctor",
            cwd=self.ws,
            env=env or self.env,
            check=False,
        )
        if ok is not None:
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def path_epc(self, script: str) -> dict[str, str]:
        folder = self.dir / "path-epc"
        folder.mkdir(exist_ok=True)
        epc = folder / "epc"
        epc.write_text(f"#!/bin/sh\n{script}\n")
        epc.chmod(0o755)
        return dict(self.env, PATH=f"{folder}{os.pathsep}{self.env['PATH']}")

    def test_the_harness_writes_the_lock_folders_absolute_path_under_sandbox_filesystem_allowwrite_of_claude_settings_and_keeps_the_users_entries(
        self,
    ) -> None:
        self.assertEqual(self.allowed(), [str(self.lock)])
        self.assertTrue(self.lock.is_absolute())
        data = json.loads(self.claude.read_text())
        data["model"] = "own-model"
        data["sandbox"] = {
            "enabled": True,
            "filesystem": {"allowWrite": ["/own/folder"], "denyRead": ["/own/secret"]},
        }
        self.claude.write_text(json.dumps(data, indent=2) + "\n")
        self.install()
        data = json.loads(self.claude.read_text())
        self.assertEqual(data["model"], "own-model")
        self.assertEqual(
            data["sandbox"],
            {
                "enabled": True,
                "filesystem": {
                    "allowWrite": ["/own/folder", str(self.lock)],
                    "denyRead": ["/own/secret"],
                },
            },
        )

    def test_the_harness_adds_the_table_to_a_codex_config_toml_without_it_and_keeps_the_files_text(
        self,
    ) -> None:
        own = '# sandbox_workspace_write\nmodel = "own"\n\n[profiles.fast]\nmodel = "fast"'
        self.codex.write_text(own)
        self.install()
        self.assertEqual(self.codex.read_text(), own + "\n\n" + roots_table(self.lock))

    def test_the_harness_leaves_a_codex_config_naming_the_table_and_names_the_folder_to_add(
        self,
    ) -> None:
        for shape, text, reported in (
            ("no writable_roots", "sandbox_workspace_write.network_access = true\n", True),
            (
                "writable_roots lacking the lock folder",
                'sandbox_workspace_write = { writable_roots = ["/own"] }\n',
                True,
            ),
            (
                "writable_roots holding the lock folder",
                f'[sandbox_workspace_write]\nwritable_roots = ["/own", "{self.lock}"]\n',
                False,
            ),
            (
                "writable_roots holding the lock folder with a trailing slash",
                f'[sandbox_workspace_write]\nwritable_roots = ["{self.lock}/"]\n',
                False,
            ),
            ("the key is no table", f'sandbox_workspace_write = "{self.lock}"\n', True),
            (
                "the lock folder in a comment only",
                f'[sandbox_workspace_write]\nwritable_roots = ["/own"]  # "{self.lock}"\n',
                True,
            ),
            ("a config that does not parse", f'[sandbox_workspace_write\n"{self.lock}"\n', True),
        ):
            with self.subTest(shape):
                self.codex.write_text(text)
                result = self.install()
                self.assertEqual(self.codex.read_text(), text)
                doctor = self.doctor()
                for out in (result.stdout, doctor.stdout):
                    said = [line for line in out.splitlines() if harness.CODEX_CONFIG in line]
                    self.assertEqual(len(said), int(reported), out)
                    if reported:
                        self.assertIn(f'"{self.lock}"', said[0])

    def test_a_codex_config_holding_the_lock_folder_escaped_is_not_reported(self) -> None:
        env = dict(self.env, EPICYCLE_CACHE=str(self.dir / 'a"b'))
        self.codex.unlink()
        test_epicycle.run(
            release_epc(test_epicycle.KIT, self.release), "install", cwd=self.ws, env=env
        )
        self.assertIn('a\\"b', self.codex.read_text())
        result = test_epicycle.run(
            release_epc(test_epicycle.KIT, self.release), "install", cwd=self.ws, env=env
        )
        self.assertNotIn(harness.CODEX_CONFIG, result.stdout)

    def test_the_entry_follows_epicycle_cache_and_xdg_cache_home(self) -> None:
        cache = self.dir / "other-cache"
        xdg = self.dir / "xdg"
        for label, env, folder in (
            ("EPICYCLE_CACHE", dict(self.env, EPICYCLE_CACHE=str(cache)), lock_folder(cache)),
            (
                "XDG_CACHE_HOME",
                dict(
                    {k: v for k, v in self.env.items() if k != "EPICYCLE_CACHE"},
                    XDG_CACHE_HOME=str(xdg),
                ),
                lock_folder(xdg / "epicycle"),
            ),
        ):
            with self.subTest(variable=label):
                self.claude.write_text(json.dumps({}) + "\n")
                self.codex.unlink()
                test_epicycle.run(
                    release_epc(test_epicycle.KIT, self.release), "install", cwd=self.ws, env=env
                )
                self.assertEqual(self.allowed(), [str(folder)])
                self.assertEqual(self.codex.read_text(), roots_table(folder))
                self.assertTrue(folder.is_dir())

    def test_epc_doctor_names_a_missing_allow_entry_of_each_file(self) -> None:
        data = json.loads(self.claude.read_text())
        data["sandbox"]["filesystem"]["allowWrite"] = []
        self.claude.write_text(json.dumps(data, indent=2) + "\n")
        self.codex.write_text('model = "own"\n')
        result = self.doctor(ok=False)
        fix = "; run `epc install` at the workspace root\n"
        self.assertIn(
            f"epc doctor: failed: the harness's {harness.CLAUDE_SETTINGS} lacks the sandbox.filesystem.allowWrite "
            f"entry {self.lock}{fix}",
            result.stderr,
        )
        self.assertIn(
            f"epc doctor: failed: the harness's {harness.CODEX_CONFIG} lacks the table [sandbox_workspace_write] "
            f"holding the lock folder {self.lock} in writable_roots{fix}",
            result.stderr,
        )
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 2)
        self.codex.unlink()
        self.assertIn(
            f"epc doctor: failed: the harness's {harness.CODEX_CONFIG} is missing{fix}",
            self.doctor(ok=False).stderr,
        )

    def test_epc_doctor_reports_a_lock_that_refuses_in_one_line_holding_the_launchers_refusal(
        self,
    ) -> None:
        shutil.rmtree(self.lock)
        self.lock.write_text("")
        take = subprocess.run(
            [str(KIT_BIN / "epc"), "lock", "--", "true"],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(take.returncode, 75, take.stderr)
        (refusal,) = take.stderr.splitlines()
        self.assertIn(f"allow writes to {self.lock}", refusal)
        result = self.doctor(ok=False)
        lines = [line for line in result.stderr.splitlines() if "lock" in line]
        self.assertEqual(lines, [f"epc doctor: failed: the check lock refuses: {refusal}"])
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 1)

    def test_epc_doctor_passes_while_another_turn_is_held_within_its_two_seconds_and_leaves_the_queue(
        self,
    ) -> None:
        holder = subprocess.Popen(
            [str(KIT_BIN / "epc"), "lock", "--", "sleep", "60"],
            cwd=self.dir,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + HOLD_TIMEOUT
            while not (
                (self.lock / "holder").is_file() and (self.lock / "holder").read_text().strip()
            ):
                self.assertLess(time.monotonic(), deadline, "the holder's turn never started")
                time.sleep(0.05)
            pids = self.dir / "takes"
            env = self.path_epc(f'echo $$ >>"{pids}"; exec "{KIT_BIN / "epc"}" "$@"')
            started = time.monotonic()
            result = self.doctor(env=env)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 2)
            self.assertLess(elapsed, 2 + HOLD_TIMEOUT)
            self.assertIn("ok", result.stdout)
            (take,) = map(int, pids.read_text().split())
            with self.assertRaises(ProcessLookupError):
                os.kill(take, 0)
            self.assertIsNone(holder.poll())
        finally:
            holder.terminate()
            holder.wait(timeout=60)

    def test_epc_doctor_writes_nothing_in_the_workspace(self) -> None:
        shutil.rmtree(self.lock)
        before = snapshot(self.ws)
        self.doctor()
        self.assertEqual(snapshot(self.ws), before)
        self.assertTrue((self.lock / "check").is_file())


if __name__ == "__main__":
    unittest.main()
