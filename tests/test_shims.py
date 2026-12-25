"""The repo's hook shims (lib/epicycle/hooks.py) and `epc hook` (bin/epc)."""

from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
LIB = ROOT / "lib"
BOOTSTRAP = ROOT / "packaging" / "epicycle_bootstrap.py"
KIT_PATHS = ("bin", "hooks", "lib", "blocks")
NAMES = ("pre-commit", "commit-msg", "pre-push", "post-checkout", "post-commit", "post-merge")
sys.path.insert(0, str(LIB))
from epicycle import config  # noqa: E402
from epicycle import hooks as kit_hooks  # noqa: E402
from epicycle import launcher  # noqa: E402
from epicycle import layout  # noqa: E402

# The cache folder ENV names, empty at first: git and epc take their turns there.
CACHE = tempfile.mkdtemp(prefix="epicycle-cache.")
atexit.register(shutil.rmtree, CACHE, True)
ENV = {
    k: v
    for k, v in os.environ.items()
    if not k.startswith(("GIT_", "EPICYCLE_", "KIT_"))
    and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")
}
ENV.update(
    GIT_CONFIG_GLOBAL=str(GITCONFIG),
    GIT_CONFIG_NOSYSTEM="1",
    XDG_CONFIG_HOME=os.devnull,
    GIT_AUTHOR_NAME="test",
    GIT_AUTHOR_EMAIL="test@example.invalid",
    GIT_COMMITTER_NAME="test",
    GIT_COMMITTER_EMAIL="test@example.invalid",
    XDG_CACHE_HOME=CACHE,
)

CHECK = 'echo "check $(pwd -P)" >>"$KIT_TEST_LOG"'
# A version folder's hook: logs its version, then runs the kit's hook beside it.
LOGGING_HOOK = """#!/bin/sh
echo "{version} {name} $(pwd -P)" >>"$KIT_TEST_LOG"
exec "$0.kit" "$@"
"""
EPC = """#!/bin/sh
PYTHONPATH="{lib}" exec "{python}" -B "{bootstrap}" "$@"
"""
# The shim every kit version writes and checks, byte for byte: a frozen interface.
FROZEN_SHIM = (
    b"#!/bin/sh\n"
    b"# Written by epc: runs the {name} hook of the kit version the checkout pins.\n"
    b'command -v epc >/dev/null 2>&1 || { echo "{name}: epc is missing from PATH; install it: '
    b'pipx install epicycle" >&2; exit 1; }\n'
    b'exec epc hook {name} "$@"\n'
)
STUB_LFS = """#!/bin/sh
echo "git-lfs $*" >>"$KIT_TEST_LFS_LOG"
"""
LFS_HOOK = """#!/bin/sh
command -v git-lfs >/dev/null 2>&1 || { printf >&2 "\\n%s\\n\\n" "This repository is configured for Git LFS but \
'git-lfs' was not found on your path. If you no longer wish to use Git LFS, remove this hook by deleting the \
'{name}' file in the hooks directory (set by 'core.hookspath'; usually '.git/hooks')."; exit 2; }
git lfs {name} "$@"
"""
WRITE_SHIMS = """import sys
sys.path.insert(0, sys.argv[1])
from epicycle import config, hooks
try:
    hooks.write_shims(sys.argv[2])
except config.ConfigError as error:
    print(error, file=sys.stderr)
    sys.exit(1)
"""


def run(
    *args: object, cwd: Path, env: Mapping[str, str], check: bool = True
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(a) for a in args], cwd=cwd, env=env, capture_output=True, text=True
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"{' '.join(map(str, args))} exited {result.returncode} in {cwd}:\n"
            f"{result.stdout}{result.stderr}"
        )
    return result


# setUpModule's folder.
TMP: Path


def setUpModule() -> None:
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-shims.")).resolve()


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class ShimTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        tools = self.dir / "tools"
        tools.mkdir()
        (tools / "epc").write_text(EPC.format(lib=LIB, python=sys.executable, bootstrap=BOOTSTRAP))
        (tools / "git-lfs").write_text(STUB_LFS)
        for tool in ("epc", "git-lfs"):
            (tools / tool).chmod(0o755)
        self.log = self.dir / "hooks.log"
        self.lfs_log = self.dir / "lfs.log"
        self.env = dict(
            ENV,
            PATH=f"{tools}{os.pathsep}{ENV.get('PATH', '')}",
            KIT_TEST_LOG=str(self.log),
            KIT_TEST_LFS_LOG=str(self.lfs_log),
            EPICYCLE_REMOTE=str(self.dir / "absent.git"),
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_ARCHIVE=f"file://{self.dir}/absent/{{commit}}.tar.gz",
        )

    def git(
        self, *args: object, cwd: Path, env: Mapping[str, str] | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return run("git", *args, cwd=cwd, env=env or self.env, check=check)

    def workspace(
        self,
        version: str = "v2.0.0",
        pin: str | None = "v1.0.0",
        entry: Mapping[str, object] | None = None,
    ) -> Path:
        ws = self.dir / "ws"
        (ws / "main" / "app").mkdir(parents=True)
        remotes = {"origin": "https://example.invalid/app.git"}
        repo = {"remotes": remotes, "managed": True, **(entry or {})}
        (ws / "epicycle.json").write_text(json.dumps({"repos": {"app": repo}, "version": version}))
        for name in ("v1.0.0", "v2.0.0"):
            self.version_folder(ws, name)
        main = ws / "main" / "app"
        self.git("init", "-q", "-b", "main", main, cwd=ws)
        if pin:
            self.pin(main, pin)
        (main / "README.md").write_text("# app\n")
        self.git("add", "-A", cwd=main)
        self.git("commit", "-q", "-m", "chore: start", cwd=main)
        return ws

    def pin(self, checkout: Path, version: str) -> None:
        (checkout / "epicycle.json").write_text(
            json.dumps({"version": version, "check": {"commit": CHECK}})
        )

    def version_folder(self, ws: Path, version: str) -> None:
        folder = ws / ".epicycle" / version
        for path in KIT_PATHS:
            shutil.copytree(
                ROOT / path, folder / path, ignore=shutil.ignore_patterns("__pycache__")
            )
        for name in NAMES:
            hook = folder / "hooks" / name
            hook.rename(hook.with_name(f"{name}.kit"))
            hook.write_text(LOGGING_HOOK.format(version=version, name=name))
            hook.chmod(0o755)

    def write_shims(self, checkout: Path, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = run(
            sys.executable,
            "-B",
            "-c",
            WRITE_SHIMS,
            LIB,
            checkout,
            cwd=checkout,
            env=self.env,
            check=False,
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def hooks_dir(self, checkout: Path) -> Path:
        common = self.git("rev-parse", "--git-common-dir", cwd=checkout).stdout.strip()
        return (checkout / common).resolve() / "hooks"

    def commit(
        self, checkout: Path, ok: bool = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = self.git(
            "commit", "-q", "--allow-empty", "-m", "chore: x", cwd=checkout, env=env, check=False
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def logged(self) -> list[str]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return lines

    def test_two_worktrees_of_one_repo_pinned_at_different_versions_each_run_their_own_versions_hooks_through_the_same_shims(
        self,
    ) -> None:
        ws = self.workspace(pin="v1.0.0")
        main, feature = ws / "main" / "app", ws / "feat/data" / "app"
        self.write_shims(main)
        self.git("worktree", "add", "-q", "-b", "feat/data", feature, cwd=main)
        self.pin(feature, "v2.0.0")
        self.git("commit", "-q", "-am", "chore: pin v2.0.0", cwd=feature)
        self.logged()
        self.commit(main)
        self.commit(feature)
        self.assertEqual(
            self.logged(),
            [
                f"v1.0.0 pre-commit {main}",
                f"check {main}",
                f"v1.0.0 commit-msg {main}",
                f"v1.0.0 post-commit {main}",
                f"v2.0.0 pre-commit {feature}",
                f"check {feature}",
                f"v2.0.0 commit-msg {feature}",
                f"v2.0.0 post-commit {feature}",
            ],
        )
        self.assertEqual(self.hooks_dir(main), self.hooks_dir(feature))

    def test_a_worktree_made_with_git_worktree_add_runs_the_hooks_with_no_further_step(
        self,
    ) -> None:
        ws = self.workspace(pin="v1.0.0")
        main, feature = ws / "main" / "app", ws / "feat/data" / "app"
        self.write_shims(main)
        self.git("worktree", "add", "-q", "-b", "feat/data", feature, cwd=main)
        self.assertEqual(self.logged(), [f"v1.0.0 post-checkout {feature}"])
        self.commit(feature)
        self.assertEqual(
            self.logged(),
            [
                f"v1.0.0 pre-commit {feature}",
                f"check {feature}",
                f"v1.0.0 commit-msg {feature}",
                f"v1.0.0 post-commit {feature}",
            ],
        )
        self.assertEqual(self.git("status", "--porcelain", cwd=feature).stdout, "")

    def test_a_commit_from_a_subfolder_runs_the_pinned_versions_pre_commit(self) -> None:
        main = self.workspace(pin="v1.0.0") / "main" / "app"
        self.write_shims(main)
        (main / "docs").mkdir()
        self.commit(main / "docs")
        self.assertIn(f"v1.0.0 pre-commit {main}", self.logged())

    def test_a_checkout_of_a_commit_from_before_the_kit_runs_no_hook_and_prints_nothing(
        self,
    ) -> None:
        main = self.workspace(pin=None) / "main" / "app"
        self.pin(main, "v1.0.0")
        self.git("add", "-A", cwd=main)
        self.git("commit", "-q", "-m", "chore: take the kit", cwd=main)
        self.write_shims(main)
        switched = self.git(
            "-c", "advice.detachedHead=false", "switch", "-q", "--detach", "HEAD~1", cwd=main
        )
        committed = self.commit(main)
        self.assertEqual(
            [r.stdout + r.stderr for r in (switched, committed)],
            ["", ""],
        )
        self.assertEqual(self.logged(), [])
        self.git("switch", "-q", "main", cwd=main)
        self.assertEqual(self.logged(), [f"v1.0.0 post-checkout {main}"])

    def test_a_shim_without_epc_on_path_refuses_naming_the_install(self) -> None:
        ws = self.workspace()
        main = ws / "main" / "app"
        self.write_shims(main)
        tools = self.dir / "git-alone"
        tools.mkdir()
        real = shutil.which("git", path=ENV.get("PATH"))
        assert real is not None
        (tools / "git").symlink_to(real)
        result = self.commit(main, ok=False, env=dict(self.env, PATH=str(tools)))
        self.assertEqual(
            result.stderr,
            "pre-commit: epc is missing from PATH; install it: pipx install epicycle\n",
        )
        self.assertEqual(self.logged(), [])

    def test_the_shims_hold_the_frozen_bytes_every_kit_version_writes(self) -> None:
        ws = self.workspace()
        self.write_shims(ws / "main" / "app")
        for name in NAMES:
            with self.subTest(name):
                self.assertEqual(
                    (self.hooks_dir(ws / "main" / "app") / name).read_bytes(),
                    FROZEN_SHIM.replace(b"{name}", name.encode()),
                )

    def test_a_commit_in_a_linked_worktree_inside_the_primary_checkout_runs_the_version_that_worktree_pins(
        self,
    ) -> None:
        ws = self.workspace(pin="v1.0.0")
        main, inner = ws / "main" / "app", ws / "main" / "app" / ".wt" / "in"
        self.write_shims(main)
        self.git("worktree", "add", "-q", "-b", "feat/in", inner, cwd=main)
        self.pin(inner, "v2.0.0")
        self.logged()
        self.commit(inner)
        self.assertEqual(
            self.logged(),
            [
                f"v2.0.0 pre-commit {inner}",
                f"check {inner}",
                f"v2.0.0 commit-msg {inner}",
                f"v2.0.0 post-commit {inner}",
            ],
        )

    def test_a_linked_worktree_outside_the_workspace_commits_and_pushes_under_its_repos_hooks(
        self,
    ) -> None:
        self.runs_the_hooks_outside_the_workspace()

    def test_a_linked_worktree_outside_the_workspace_runs_the_hooks_under_the_reftable_ref_format(
        self,
    ) -> None:
        made = self.git(
            "init", "-q", "--ref-format=reftable", self.dir / "reftable", cwd=self.dir, check=False
        )
        if made.returncode != 0:
            self.skipTest(f"this git lacks the reftable ref format: {made.stderr.strip()}")
        self.env = dict(self.env, GIT_DEFAULT_REF_FORMAT="reftable")
        self.runs_the_hooks_outside_the_workspace()
        admin = self.dir / "ws" / "main" / "app" / ".git" / "worktrees" / "beside"
        self.assertEqual((admin / "HEAD").read_text().strip(), "ref: refs/heads/.invalid")

    def runs_the_hooks_outside_the_workspace(self) -> None:
        ws = self.workspace(pin="v1.0.0")
        main, beside = ws / "main" / "app", self.dir / "beside"
        remote = self.dir / "remote.git"
        self.git("init", "-q", "--bare", "-b", "main", remote, cwd=self.dir)
        self.git("remote", "add", "origin", str(remote), cwd=main)
        self.git("push", "-q", "origin", "main", cwd=main)
        self.write_shims(main)
        self.git("worktree", "add", "-q", "-b", "fix/b", beside, cwd=main)
        self.logged()
        self.commit(beside)
        self.assertEqual(
            self.logged(),
            [
                f"v1.0.0 pre-commit {beside}",
                f"check {beside}",
                f"v1.0.0 commit-msg {beside}",
                f"v1.0.0 post-commit {beside}",
            ],
        )
        refused = self.git("commit", "-q", "--allow-empty", "-m", "bad", cwd=beside, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("header must be", refused.stderr)
        pushed = self.git("push", "origin", "HEAD:main", cwd=beside, check=False)
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("pre-push: refusing an update of main on origin", pushed.stderr)

    def test_an_unmanaged_repos_worktree_outside_the_workspace_without_epicycle_json_runs_no_hook(
        self,
    ) -> None:
        ws = self.workspace(pin=None, entry={"managed": False})
        main, beside = ws / "main" / "app", self.dir / "beside"
        self.write_shims(main)
        self.git("worktree", "add", "-q", "-b", "fix/b", beside, cwd=main)
        self.logged()
        self.git("commit", "-q", "--allow-empty", "-m", "bad", cwd=beside)
        self.assertEqual(self.logged(), [])

    def test_epc_hook_outside_a_workspace_refuses_naming_epc_setup(self) -> None:
        project = self.dir / "project"
        self.git("init", "-q", "-b", "main", project, cwd=self.dir)
        self.pin(project, "v1.0.0")
        result = run(
            sys.executable,
            "-B",
            ROOT / "bin" / "epc",
            "hook",
            "pre-commit",
            cwd=project,
            env=self.env,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "epc hook: runs inside a workspace; run `epc setup`\n")
        self.assertEqual(self.logged(), [])

    def test_epc_hook_in_a_checkout_holding_no_epicycle_json_runs_the_git_lfs_pass_through_and_no_check(
        self,
    ) -> None:
        ws = self.workspace(version="v1.0.0", pin=None, entry={"check": CHECK})
        main = ws / "main" / "app"
        (main / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
        self.git("add", ".gitattributes", cwd=main)
        self.git("commit", "-q", "-m", "chore: track data with Git LFS", cwd=main)
        self.write_shims(main)
        self.commit(main)
        self.assertEqual(self.logged(), [])
        self.assertEqual(self.lfs_log.read_text(), "git-lfs post-commit\n")

    def test_writing_the_shims_unsets_core_hookspath_and_prints_the_value_it_held(self) -> None:
        main = self.workspace() / "main" / "app"
        self.git("config", "core.hooksPath", ".githooks", cwd=main)
        result = self.write_shims(main)
        self.assertEqual(result.stdout, "unset core.hooksPath, which held .githooks\n")
        self.assertEqual(
            self.git("config", "--get", "core.hooksPath", cwd=main, check=False).stdout, ""
        )

    def test_writing_the_shims_replaces_git_lfss_hook_files_and_stops_at_another_hook_file_naming_it(
        self,
    ) -> None:
        main = self.workspace() / "main" / "app"
        hooks = self.hooks_dir(main)
        hooks.mkdir(exist_ok=True)
        for name in ("pre-push", "post-merge"):
            (hooks / name).write_text(LFS_HOOK.replace("{name}", name))
        own = "#!/bin/sh\necho own\n"
        (hooks / "commit-msg").write_text(own)
        result = self.write_shims(main, ok=False)
        self.assertEqual(
            result.stderr,
            f"{hooks / 'commit-msg'} is a hook of the repo's own; move it aside, "
            f"then write the shims again\n",
        )
        self.assertEqual((hooks / "pre-push").read_text(), LFS_HOOK.replace("{name}", "pre-push"))
        self.assertFalse((hooks / "pre-commit").exists())
        (hooks / "commit-msg").unlink()
        self.write_shims(main)
        for name in ("pre-push", "post-merge"):
            self.assertIn(f"exec epc hook {name} ", (hooks / name).read_text())

    def test_writing_the_shims_a_second_time_changes_no_file(self) -> None:
        main = self.workspace() / "main" / "app"
        self.write_shims(main)
        git_dir = main / ".git"

        def files() -> dict[str, tuple[bytes, int, int]]:
            return {
                p.relative_to(git_dir).as_posix(): (
                    p.read_bytes(),
                    p.stat().st_mode,
                    p.stat().st_mtime_ns,
                )
                for p in [git_dir / "config", *sorted((git_dir / "hooks").iterdir())]
            }

        before = files()
        result = self.write_shims(main)
        self.assertEqual(result.stdout, "")
        self.assertEqual(files(), before)

    def test_only_a_managed_repos_epicycle_json_picks_the_version_that_runs_its_hooks(self) -> None:
        ws = self.workspace(version="v2.0.0", pin="v1.0.0")
        data = json.loads((ws / "epicycle.json").read_text())
        for managed, version in ((True, "v1.0.0"), (False, "v2.0.0")):
            with self.subTest(managed=managed):
                data["repos"]["app"]["managed"] = managed
                (ws / "epicycle.json").write_text(json.dumps(data))
                with mock.patch.object(launcher, "version_folder", lambda folder, *_: folder):
                    tree = launcher.kit_tree(ws / "main" / "app", launcher.HOOK)
                self.assertEqual(tree.name, version)

    def test_the_kits_own_tree_is_a_managed_repos_or_one_of_the_kits_origin_awaiting_the_answer(
        self,
    ) -> None:
        ws = self.dir / "ws"
        for name in ("other", "kit"):
            (ws / "main" / name / "bin").mkdir(parents=True)
            (ws / "main" / name / "bin" / "epc").write_text("")
            (ws / "main" / name / "epicycle.json").write_text("{}")
        (ws / "main" / "kit" / "epicycle.json").write_text('{"version": "v1.0.0"}')
        ours = {"remotes": {"origin": "git@github.com:Up/kit.git"}}
        theirs = {"remotes": {"origin": "https://example.invalid/other.git"}}
        accepted, left = {"managed": True}, {"managed": False}
        with mock.patch.dict(os.environ, EPICYCLE_REMOTE="https://github.com/up/kit"):
            for other, kit, primary in (
                (left, accepted, "kit"),
                (theirs, accepted, "kit"),
                (theirs, ours, "kit"),
                (accepted, ours, "other"),
                (theirs, {**ours, **left}, None),
                (left, theirs, None),
            ):
                found = layout.Workspace(ws, {"other": other, "kit": kit}, "main")
                with self.subTest(other=other, kit=kit):
                    if primary:
                        self.assertEqual(launcher.kit_primary(found), ws / "main" / primary)
                        continue
                    named = (
                        "kit"
                        if "remotes" in kit and kit["remotes"] == ours["remotes"]
                        else "<repo>"
                    )
                    with self.assertRaisesRegex(launcher.Failure, f"`epc repo manage {named}`"):
                        launcher.kit_primary(found)

    def test_a_shim_missing_edited_or_turned_aside_is_named_with_the_fix(self) -> None:
        main = self.workspace() / "main" / "app"
        hooks = self.hooks_dir(main)
        fix = "run `epc sync`"
        self.write_shims(main)

        def problems() -> list[str]:
            with mock.patch.dict(os.environ, self.env, clear=True):
                return kit_hooks.shim_problems(main)

        with self.subTest("whole shims"):
            self.assertEqual(problems(), [])
        (hooks / "post-merge").unlink()
        (hooks / "commit-msg").write_text((hooks / "commit-msg").read_text() + "# edited\n")
        self.git("config", "core.hooksPath", ".git/hooks", cwd=main)
        self.assertEqual(
            problems(),
            [
                f"the shim {hooks / 'commit-msg'} differs from this kit version's; {fix}",
                f"the shim {hooks / 'post-merge'} is missing; {fix}",
                f"core.hooksPath is .git/hooks, which turns the shims aside; {fix}",
            ],
        )

    def test_a_core_hookspath_of_a_worktree_or_an_included_file_is_named_with_its_own_fix(
        self,
    ) -> None:
        main = self.workspace() / "main" / "app"
        self.write_shims(main)
        included = self.hooks_dir(main).parent / "extra"
        included.write_text("[core]\n\thooksPath = /included\n")

        def problems() -> list[str]:
            with mock.patch.dict(os.environ, self.env, clear=True):
                return kit_hooks.shim_problems(main)

        self.git("config", "include.path", included, cwd=main)
        (named,) = problems()
        self.assertIn(str(included), named)
        self.assertNotIn("run `", named)
        self.git("config", "--unset", "include.path", cwd=main)
        self.git("config", "extensions.worktreeConfig", "true", cwd=main)
        self.git("config", "--worktree", "core.hooksPath", "/of-the-worktree", cwd=main)
        (named,) = problems()
        subprocess.run(
            named.partition("run `")[2].rstrip("`"), shell=True, check=True, env=self.env
        )
        self.assertEqual(problems(), [])

    def test_a_users_core_hookspath_is_named_with_the_install_and_overridden_in_a_managed_repo(
        self,
    ) -> None:
        main = self.workspace() / "main" / "app"
        self.write_shims(main)
        keep = partial(kit_hooks.keep_shims, managed=True)
        personal = self.dir / "gitconfig"
        personal.write_text("[core]\n\thooksPath = /elsewhere\n")
        env = dict(self.env, GIT_CONFIG_GLOBAL=str(personal))
        for own, act in (
            (None, kit_hooks.write_shims),
            (".husky/_", kit_hooks.write_shims),
            ("", kit_hooks.write_shims),
            (None, keep),
            (".husky/_", keep),
        ):
            with self.subTest(own=own, act=act):
                self.git("config", "--unset-all", "core.hooksPath", cwd=main, check=False)
                if own is not None:
                    self.git("config", "core.hooksPath", own, cwd=main)
                out = io.StringIO()
                with mock.patch.dict(os.environ, env, clear=True):
                    (named,) = kit_hooks.shim_problems(main)
                    with contextlib.redirect_stdout(out):
                        act(main)
                    self.assertEqual(kit_hooks.shim_problems(main), [])
                self.assertIn("run `epc sync`", named)
                self.assertIn("/elsewhere", out.getvalue())
        self.git("config", "--unset-all", "core.hooksPath", cwd=main)
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(kit_hooks.hooks_path_source(main), ("", ""))
        with mock.patch.dict(os.environ, env, clear=True):
            kit_hooks.keep_shims(main, managed=False)
        self.assertEqual(
            self.git("config", "core.hooksPath", cwd=main, env=env).stdout.strip(), "/elsewhere"
        )

    def test_keeping_the_shims_raises_only_where_a_failed_unset_leaves_the_value(self) -> None:
        main = self.workspace() / "main" / "app"
        lock = self.hooks_dir(main).parent / "config.lock"

        def released(_: float) -> None:
            lock.unlink(missing_ok=True)

        def unset_elsewhere(_: float) -> None:
            released(_)
            self.git("config", "--unset", "core.hooksPath", cwd=main)

        for case, meanwhile, raises in (
            ("a lock released", released, False),
            ("the value unset by another process", unset_elsewhere, False),
            ("a lock held", lambda _: None, True),
        ):
            with self.subTest(case):
                lock.unlink(missing_ok=True)
                self.git("config", "core.hooksPath", ".husky/_", cwd=main)
                lock.touch()
                with mock.patch.dict(os.environ, self.env, clear=True):
                    with mock.patch("time.sleep", meanwhile):
                        with contextlib.redirect_stdout(io.StringIO()):
                            if raises:
                                with self.assertRaisesRegex(config.ConfigError, "--unset-all"):
                                    kit_hooks.keep_shims(main, managed=True)
                                continue
                            kit_hooks.keep_shims(main, managed=True)
                held = self.git("config", "--get", "core.hooksPath", cwd=main, check=False)
                self.assertEqual(held.stdout, "")


if __name__ == "__main__":
    unittest.main()
