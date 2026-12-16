"""The environments the tests pass to git and epc: each resolves the lock's folder under a temporary
folder, whatever cache folder its caller holds, and each built on the host stub runs the tests' epc.
Each module is imported afresh under a caller holding a cache folder and a turn's marker of its own;
each epc helper's environment is read as the helper passes it to subprocess.run. DEVELOPMENT.md's Tests
section states them."""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BIN = str(ROOT / "tests" / "bin")
EPC = str(ROOT / "bin" / "epc")
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import layout, lock  # noqa: E402

MODULE_LEVEL = ("test_epicycle", "test_hooks", "test_layout", "test_guard", "test_shims", "test_commit_message",
                "test_tracking")
HOST_STUB = ("test_tracking", "test_items", "test_plan_add", "test_epic", "test_watch")
OWN = "/own/bin"

# (module, class, the helper's call, the PATH entry the call puts first, from the case): each epc call
# the host stub's tests build, the tokenless call of test_watch as its test makes it.
HELPER_CALLS = (
    ("test_tracking", "HostCase", lambda case: case.epc(ok=False), None),
    ("test_tracking", "HostCase", lambda case: case.epc(ok=False, env={"PATH": f"{OWN}{os.pathsep}{os.defpath}"}),
     lambda case: OWN),
    ("test_items", "HostCase", lambda case: case.epc(), None),
    ("test_items", "HostCase", lambda case: case.epc(env={"PATH": f"{OWN}{os.pathsep}{os.defpath}"}),
     lambda case: OWN),
    ("test_plan_add", "PlanAddTest", lambda case: case.epc(ok=False), None),
    ("test_epic", "EpicTest", lambda case: case.epc(ok=False), None),
    ("test_epic", "EpicTest", lambda case: case.epc(ok=False, gh=True), lambda case: str(case.scratch / "bin")),
    ("test_epic", "EpicTest", lambda case: case.epc(ok=False, token=False), lambda case: str(case.scratch / "bin")),
    ("test_watch", "WatchTest", lambda case: case.test_epc_watch_exits_1_without_a_token(),
     lambda case: "/nonexistent"),
)


def load(name):
    """The test module name, imported afresh under the environment of the moment."""
    spec = importlib.util.spec_from_file_location(f"fresh_{name}", HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def lock_folder(env):
    """The lock's folder the launcher resolves in env."""
    with mock.patch.dict(os.environ, env, clear=True):
        return Path(layout.cache_folder()) / lock.FOLDER


def epc_envs(call, case):
    """The environment of each epc call call(case) makes, as it passes it to subprocess.run."""
    envs, run = [], subprocess.run

    def record(command, *args, **kwargs):
        if EPC in command:
            envs.append(kwargs["env"])
        return run(command, *args, **kwargs)

    with mock.patch.object(subprocess, "run", record):
        call(case)
    return envs


class EnvironmentsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.caller = Path(tempfile.mkdtemp(prefix="epicycle-caller.")).resolve()
        held = cls.caller / "epicycle"
        caller = {"EPICYCLE_CACHE": str(held), "XDG_CACHE_HOME": str(cls.caller / "xdg"),
                  lock.MARKER: f"{os.getpid()}:{held / lock.FOLDER / lock.CHECK}"}
        cls.modules, cls.calls = {}, []
        with mock.patch.dict(os.environ, caller):
            for name in dict.fromkeys(MODULE_LEVEL + HOST_STUB):
                cls.modules[name] = load(name)
            for module, name, call, first in HELPER_CALLS:
                case = getattr(cls.modules[module], name)()
                case.setUp()
                try:
                    envs = epc_envs(call, case)
                    cls.calls.append((f"{module}.{name}", envs, first and first(case),
                                      case.host.env()["XDG_CACHE_HOME"]))
                finally:
                    case.doCleanups()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.caller, ignore_errors=True)

    def assert_temporary(self, env, where):
        folder = lock_folder(env)
        self.assertTrue(folder.is_relative_to(Path(tempfile.gettempdir()).resolve()), (where, folder))
        self.assertFalse(folder.is_relative_to(self.caller), (where, folder))
        self.assertNotIn(lock.MARKER, env, where)

    def test_each_module_level_environment_of_the_tests_resolves_the_locks_folder_under_a_temporary_folder_whatever_cache_folder_its_caller_holds(self):
        for name in MODULE_LEVEL:
            with self.subTest(module=name):
                self.assert_temporary(self.modules[name].ENV, name)

    def test_each_environment_test_tracking_test_items_test_plan_add_test_epic_and_test_watch_build_for_epc_holds_tests_bin_first_on_path_and_a_cache_folder_under_a_temporary_folder(self):
        self.assertEqual(self.modules["test_tracking"].ENV["PATH"].split(os.pathsep)[0], BIN)
        for where, envs, _, _ in self.calls:
            with self.subTest(where=where):
                self.assertEqual(len(envs), 1)
                self.assertEqual(envs[0]["PATH"].split(os.pathsep)[0], BIN)
                self.assert_temporary(envs[0], where)

    def test_an_epc_helper_keeps_tests_bin_first_on_path_where_its_call_passes_a_path_of_its_own(self):
        own = [(where, envs, first) for where, envs, first, _ in self.calls if first]
        self.assertEqual(len(own), 5)
        for where, envs, first in own:
            with self.subTest(where=where, first=first):
                self.assertEqual(envs[0]["PATH"].split(os.pathsep)[:2], [BIN, first])

    def test_a_cache_folder_the_host_stubs_environment_holds_stands_in_the_environments_built_on_it(self):
        for where, envs, _, cache in self.calls:
            with self.subTest(where=where):
                self.assertEqual(envs[0]["XDG_CACHE_HOME"], cache)
                self.assertNotIn("EPICYCLE_CACHE", envs[0])


class DevelopmentTest(unittest.TestCase):
    def test_development_md_states_each_test_environments_cache_folder_and_epc(self):
        text = (ROOT / "DEVELOPMENT.md").read_text(encoding="utf-8")
        section = text[text.index("\n## Tests\n"):]
        said = " ".join(section[:section.index("\n## ", 1)].split())
        for phrase in ("`tests/run-tests` gives each job a cache folder of its own under its temporary root as "
                       "`XDG_CACHE_HOME` and drops `EPICYCLE_CACHE` and the marker `EPICYCLE_TURN`",
                       "a module-level `ENV` names one of its own",
                       "an environment built on the host stub (`tests/hoststub.py`) takes the stub's",
                       "`isolated_env` of `tests/test_epicycle.py`",
                       "hold `tests/bin` first on `PATH`: its `epc` runs the working tree's `bin/epc` for a fixture's "
                       "hooks", *(f"`tests/{name}.py`" for name in HOST_STUB)):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, said)


if __name__ == "__main__":
    unittest.main()
