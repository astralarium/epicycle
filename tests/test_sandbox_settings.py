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


class SandboxSettingsTest(KitTest):
    def setUp(self) -> None:
        super().setUp()
        self.ws = self.consumer().parent.parent
        self.lock = lock_folder(self.env["EPICYCLE_CACHE"])
        self.claude = self.ws / harness.CLAUDE_SETTINGS

    def allowed(self) -> list[str]:
        return json.loads(self.claude.read_text())["sandbox"]["filesystem"]["allowWrite"]

    def write(self, env: Mapping[str, str] | None = None) -> str:
        """Writes the harness; returns the output."""
        epc = release_epc(test_epicycle.TMP, self.release)
        return test_epicycle.write_harness(self.ws, epc, env or self.env)

    def doctor(
        self, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = test_epicycle.run(
            release_epc(test_epicycle.TMP, self.release),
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
        self.write()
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
                self.write(env)
                self.assertEqual(self.allowed(), [str(folder)])
                self.assertTrue(folder.is_dir())

    def test_epc_doctor_names_a_missing_allow_entry(self) -> None:
        data = json.loads(self.claude.read_text())
        data["sandbox"]["filesystem"]["allowWrite"] = []
        self.claude.write_text(json.dumps(data, indent=2) + "\n")
        result = self.doctor(ok=False)
        self.assertIn(
            f"epc doctor: failed: the harness's {harness.CLAUDE_SETTINGS} lacks the sandbox.filesystem.allowWrite "
            f"entry {self.lock}; run `epc sync`\n",
            result.stderr,
        )
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 1)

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
