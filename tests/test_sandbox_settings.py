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
from test_epicycle import EPC
from test_epicycle import KIT_BIN
from test_epicycle import KitTest

sys.path.insert(0, str(test_epicycle.ROOT / "lib"))
from epicycle import harness  # noqa: E402

UPGRADE = "epc lock: the installed epc holds no check lock; run `pipx upgrade epicycle`"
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
        result = test_epicycle.run(EPC, "doctor", cwd=self.ws, env=env or self.env, check=False)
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

    def test_the_harness_writes_codex_config_toml_holding_the_lock_folder_under_sandbox_workspace_write_writable_roots_where_the_file_is_missing(
        self,
    ) -> None:
        self.assertEqual(self.codex.read_text(), roots_table(self.lock))
        self.codex.unlink()
        self.install()
        self.assertEqual(self.codex.read_text(), roots_table(self.lock))

    def test_the_harness_adds_the_table_to_a_codex_config_toml_no_line_of_which_names_sandbox_workspace_write_and_keeps_the_files_text(
        self,
    ) -> None:
        own = 'model = "own"\n\n[profiles.fast]\nmodel = "fast"'
        self.codex.write_text(own)
        self.install()
        self.assertEqual(self.codex.read_text(), own + "\n\n" + roots_table(self.lock))

    def assert_reports(self, text: str, add: str) -> None:
        report = (
            f"{harness.CODEX_CONFIG} names sandbox_workspace_write and lacks the lock folder in its "
            f"writable_roots; the harness leaves it as it is: add {add}"
        )
        self.codex.write_text(text)
        result = self.install()
        self.assertEqual(self.codex.read_text(), text)
        self.assertIn(f"epc: {report}\n", result.stdout)
        doctor = self.doctor()
        self.assertIn(f"epc doctor: the harness: {report}\n", doctor.stdout)

    def test_the_harness_leaves_a_codex_config_toml_naming_sandbox_workspace_write_as_a_table_as_a_dotted_key_or_as_an_inline_table_and_reports_the_lines_to_add(
        self,
    ) -> None:
        line = f'to sandbox_workspace_write `writable_roots = ["{self.lock}"]`'
        entry = f'`"{self.lock}"` to its writable_roots'
        for shape, text, add in (
            ("table", "[sandbox_workspace_write]\nnetwork_access = true\n", line),
            ("dotted key", "sandbox_workspace_write.network_access = true\n", line),
            ("inline table", 'sandbox_workspace_write = { writable_roots = ["/own"] }\n', entry),
            (
                "table holding writable_roots",
                '[sandbox_workspace_write]\nwritable_roots = ["/own"]\n',
                entry,
            ),
        ):
            with self.subTest(shape=shape):
                self.assert_reports(text, add)

    def test_the_harness_reports_a_writable_roots_line_holding_a_near_miss_of_the_lock_folder_or_a_commented_out_one(
        self,
    ) -> None:
        entry = f'`"{self.lock}"` to its writable_roots'
        for shape, text, add in (
            (
                "longer name",
                f'[sandbox_workspace_write]\nwritable_roots = ["{self.lock}-old"]\n',
                entry,
            ),
            (
                "subfolder",
                f'[sandbox_workspace_write]\nwritable_roots = ["{self.lock}/check"]\n',
                entry,
            ),
            (
                "comment",
                f'[sandbox_workspace_write]\n# writable_roots = ["{self.lock}"]\n',
                f'to sandbox_workspace_write `writable_roots = ["{self.lock}"]`',
            ),
        ):
            with self.subTest(shape=shape):
                self.assert_reports(text, add)

    def test_the_harness_reports_nothing_for_a_codex_config_toml_whose_writable_roots_line_holds_the_lock_folder(
        self,
    ) -> None:
        shapes = {
            f"table, {quote} quotes": (
                f'model = "own"\n\n[sandbox_workspace_write]\n'
                f'writable_roots = ["/own", {quote}{self.lock}{quote}]\n'
            )
            for quote in ('"', "'")
        }
        shapes["dotted key"] = (
            f'model = "own"\nsandbox_workspace_write.writable_roots = ["/own", "{self.lock}"]\n'
        )
        shapes["inline table"] = (
            f"sandbox_workspace_write = {{ network_access = true, "
            f'writable_roots = ["/own", "{self.lock}"] }}\n'
        )
        for shape, text in shapes.items():
            with self.subTest(shape=shape):
                self.codex.write_text(text)
                result = self.install()
                self.assertEqual(self.codex.read_text(), text)
                self.assertNotIn("config.toml", result.stdout + result.stderr)
                doctor = self.doctor()
                self.assertNotIn("config.toml", doctor.stdout + doctor.stderr)

    def test_a_multi_line_writable_roots_array_holding_the_lock_folder_is_complete(self) -> None:
        text = (
            f'[sandbox_workspace_write]\nwritable_roots = [\n  "/own",  # own\n  "{self.lock}",\n]\n'
            "network_access = true\n"
        )
        self.codex.write_text(text)
        result = self.install()
        self.assertEqual(self.codex.read_text(), text)
        self.assertNotIn("config.toml", result.stdout + result.stderr)
        doctor = self.doctor()
        self.assertNotIn("config.toml", doctor.stdout + doctor.stderr)

    def test_a_codex_config_opening_with_a_byte_order_mark_and_the_sandbox_workspace_write_header_holds_the_lock_folder_its_writable_roots_holds(
        self,
    ) -> None:
        text = "﻿" + roots_table(self.lock)
        self.codex.write_text(text, encoding="utf-8")
        result = self.install()
        self.assertEqual(self.codex.read_text(encoding="utf-8"), text)
        self.assertNotIn("config.toml", result.stdout + result.stderr)
        doctor = self.doctor()
        self.assertNotIn("config.toml", doctor.stdout + doctor.stderr)

    def test_a_writable_roots_line_of_another_table_leaves_the_codex_config_incomplete(
        self,
    ) -> None:
        line = f'to sandbox_workspace_write `writable_roots = ["{self.lock}"]`'
        for shape, text in (
            (
                "a table after it",
                f"[sandbox_workspace_write]\nnetwork_access = true\n\n"
                f'[profiles.own]\nwritable_roots = ["{self.lock}"]\n',
            ),
            (
                "an inline table within it",
                f'sandbox_workspace_write = {{ own = {{ writable_roots = ["{self.lock}"] }} }}\n',
            ),
        ):
            with self.subTest(shape=shape):
                self.assert_reports(text, line)

    def test_a_rerun_of_the_harness_changes_neither_file(self) -> None:
        before = {
            path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (self.claude, self.codex)
        }
        result = self.install()
        self.assertEqual(
            {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before}, before
        )
        self.assertNotIn("settings.json", result.stdout)
        self.assertNotIn("config.toml", result.stdout)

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
                test_epicycle.run(EPC, "install", cwd=self.ws, env=env)
                self.assertEqual(self.allowed(), [str(folder)])
                self.assertEqual(self.codex.read_text(), roots_table(folder))
                self.assertTrue(folder.is_dir())

    def test_the_harness_creates_the_lock_folder_where_it_is_missing(self) -> None:
        self.assertTrue(self.lock.is_dir())
        shutil.rmtree(self.lock)
        self.install()
        self.assertTrue(self.lock.is_dir())

    def test_epc_doctor_names_a_missing_allow_entry_of_each_file(self) -> None:
        data = json.loads(self.claude.read_text())
        data["sandbox"]["filesystem"]["allowWrite"] = []
        self.claude.write_text(json.dumps(data, indent=2) + "\n")
        self.codex.write_text('model = "own"\n')
        result = self.doctor(ok=False)
        fix = "; run `epc install` at the workspace root\n"
        self.assertIn(
            f"epc doctor: the harness's {harness.CLAUDE_SETTINGS} lacks the sandbox.filesystem.allowWrite "
            f"entry {self.lock}{fix}",
            result.stderr,
        )
        self.assertIn(
            f"epc doctor: the harness's {harness.CODEX_CONFIG} lacks the table [sandbox_workspace_write] "
            f"holding the lock folder {self.lock} in writable_roots{fix}",
            result.stderr,
        )
        self.assertIn("epc doctor: 2 failed\n", result.stderr)
        self.codex.unlink()
        self.assertIn(
            f"epc doctor: the harness's {harness.CODEX_CONFIG} is missing{fix}",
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
        self.assertEqual(lines, [f"epc doctor: the check lock refuses: {refusal}"])
        self.assertIn("epc doctor: 1 failed\n", result.stderr)

    def test_epc_doctor_reports_the_upgrade_line_under_a_launcher_holding_no_lock(self) -> None:
        env = self.path_epc(f'exec python3 -B "{EPC}" "$@"')
        result = self.doctor(ok=False, env=env)
        self.assertIn(f"epc doctor: the check lock refuses: {UPGRADE}\n", result.stderr)
        self.assertIn("epc doctor: 1 failed\n", result.stderr)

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
