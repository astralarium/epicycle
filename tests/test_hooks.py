"""The kit's git hooks in consumer checkouts."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Mapping
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable
from typing import NamedTuple
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
KIT_PATHS = ("hooks", "bin", "lib", "blocks")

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

# Logs the checkout it runs in to the worktree's git dir.
# Fails under KIT_TEST_CHECK_FAIL; waits up to 20 s for the file KIT_TEST_CHECK_WAIT names,
# to hold a commit open.
CHECK = (
    'pwd -P >>"$(git rev-parse --absolute-git-dir)/check.log"; i=0; '
    'while [ -n "${KIT_TEST_CHECK_WAIT:-}" ] && [ ! -e "$KIT_TEST_CHECK_WAIT" ] && [ $i -lt 400 ]; '
    'do sleep 0.05; i=$((i + 1)); done; test -z "${KIT_TEST_CHECK_FAIL:-}"'
)
STUB_LFS = """#!/bin/sh
# Stub git-lfs: logs its arguments, and pre-push's stdin, to $KIT_TEST_LFS_LOG.
log=${KIT_TEST_LFS_LOG:-/dev/null}
echo "git-lfs $*" >>"$log"
if [ "$1" = pre-push ]; then cat >>"$log"; fi
"""


def config(**changes: object) -> dict[str, object]:
    """A change to None leaves its field out."""
    data = {"version": "", "commit": "", "check": {"commit": CHECK}}
    for key, value in changes.items():
        data[key] = value
    return {k: v for k, v in data.items() if v is not None}


def run(
    *args: object,
    cwd: str | Path,
    env: Mapping[str, str],
    check: bool = True,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(a) for a in args], cwd=cwd, env=env, capture_output=True, text=True, input=input
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"{' '.join(map(str, args))} exited {result.returncode} in {cwd}:\n"
            f"{result.stdout}{result.stderr}"
        )
    return result


def git(
    *args: object, cwd: str | Path, env: Mapping[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return run("git", *args, cwd=cwd, env=env or ENV, check=check)


def take_kit(checkout: Path, data: Mapping[str, object]) -> None:
    for path in KIT_PATHS:
        shutil.copytree(
            ROOT / path, checkout / ".epicycle" / path, ignore=shutil.ignore_patterns("__pycache__")
        )
    (checkout / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
    git("config", "core.hooksPath", ".epicycle/hooks", cwd=checkout)


def consumer(
    checkout: Path, data: Mapping[str, object], env: Mapping[str, str], branch: str = "main"
) -> None:
    """The commit skips the hooks."""
    git("init", "-q", "-b", branch, checkout, cwd=checkout.parent)
    take_kit(checkout, data)
    git("add", "-A", cwd=checkout)
    git("commit", "-q", "--no-verify", "-m", "chore: take epicycle", cwd=checkout, env=env)


# setUpModule's folder and stubs.
TMP: Path
STUBS: Path


def setUpModule() -> None:
    global TMP, STUBS
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-hooks.")).resolve()
    STUBS = TMP / "stubs"
    STUBS.mkdir()
    (STUBS / "git-lfs").write_text(STUB_LFS)
    (STUBS / "git-lfs").chmod(0o755)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


INSTALLED_LFS = shutil.which("git-lfs", path=ENV.get("PATH")) is not None


def case_env(base: Path, stub_lfs: bool = True, **extra: str) -> dict[str, str]:
    path = f"{STUBS}{os.pathsep}{ENV.get('PATH', '')}" if stub_lfs else ENV.get("PATH", "")
    return dict(ENV, PATH=path, KIT_TEST_LFS_LOG=str(base / "lfs.log"), **extra)


def lfs_log(base: Path) -> str:
    path = base / "lfs.log"
    return path.read_text() if path.exists() else ""


class Write(NamedTuple):
    path: str
    text: str


class HookCase(NamedTuple):
    """The sentence's first word names the hook it exercises."""

    sentence: str
    # Steps from a checkout on main holding the kit commit: git arguments or a Write.
    state: Sequence[list[str] | Write]
    args: list[str]
    # The refusal's stderr text up to a `:`, opening with the hook's name; None for success.
    refusal: Optional[str]
    # The bare remote's default branch.
    remote_head: str = "main"
    # The stub git-lfs first on PATH; otherwise the installed git-lfs runs.
    stub_lfs: bool = True
    # Variables for the command.
    env: tuple[tuple[str, str], ...] = ()
    # Whether the case directory (lfs.log, remote.git/, work/) shows the command's effect.
    verify: Optional[Callable[[Path], bool]] = None


COMMIT = ["commit", "-q", "--allow-empty", "-m", "chore: x"]
BASE = [["commit", "-q", "--allow-empty", "-m", "chore: base"]]
# BASE with main on the remote, pushed past the hooks.
MAIN_PUSHED = [*BASE, ["push", "-q", "--no-verify", "origin", "main"]]
MAIN_AHEAD = [*MAIN_PUSHED, COMMIT]
FEATURE = [
    *MAIN_PUSHED,
    ["switch", "-q", "-c", "epic/01-data"],
    ["commit", "-q", "--allow-empty", "-m", "feat: y"],
]
PUSHED = [*FEATURE, ["push", "-q", "-u", "origin", "epic/01-data"]]
REWRITTEN = [*PUSHED, ["commit", "-q", "--amend", "--allow-empty", "-m", "feat: y2"]]
ON_FEATURE = [["switch", "-q", "-c", "epic/01-data"]]
MESSAGE = "commit message"
FEATURE_PUSH = ["push", "-q", "-u", "origin", "epic/01-data"]
CHECK_FAILS = (("KIT_TEST_CHECK_FAIL", "1"),)
DEFAULT_MAIN = "pre-push: refusing an update of main on origin"
# The local remote HEAD names trunk while the remote's own HEAD names main.
TRUNK_AHEAD = [
    *MAIN_PUSHED,
    ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"],
    ["switch", "-q", "-c", "trunk"],
    COMMIT,
]
# master on a remote whose HEAD names master, pushed past the hooks, with no local remote HEAD.
MASTER_AHEAD = [
    ["switch", "-q", "-c", "master"],
    *BASE,
    ["push", "-q", "--no-verify", "origin", "master"],
    COMMIT,
]
# main on the remote; feat/x with a commit, and its task branch checked out with one more.
TASK_BRANCH = "task/feat/x/epicycle-1.1"
ON_TASK = [
    *MAIN_PUSHED,
    ["switch", "-q", "-c", "feat/x"],
    ["commit", "-q", "--allow-empty", "-m", "feat: x"],
    ["switch", "-q", "-c", TASK_BRANCH],
    ["commit", "-q", "--allow-empty", "-m", "feat: task"],
]
TASK_REFUSAL = f"pre-push: refusing refs/heads/{TASK_BRANCH} on origin"
LFS_ATTRIBUTES = "*.bin filter=lfs diff=lfs merge=lfs -text\n"
# FEATURE with a tracked .gitattributes setting filter=lfs in a subfolder.
NESTED_LFS = [
    *FEATURE,
    Write("assets/.gitattributes", LFS_ATTRIBUTES),
    ["add", "assets/.gitattributes"],
    ["commit", "-q", "--no-verify", "-m", "feat: track assets with Git LFS"],
]
# FEATURE with an untracked .gitattributes setting filter=lfs.
UNTRACKED_LFS = [*FEATURE, Write(".gitattributes", LFS_ATTRIBUTES)]
# FEATURE with a tracked .gitattributes naming filter=lfs only in a comment.
COMMENTED_LFS = [
    *FEATURE,
    Write(".gitattributes", "# filter=lfs is off here\n  # *.bin filter=lfs\n*.txt text\n"),
    ["add", ".gitattributes"],
    ["commit", "-q", "--no-verify", "-m", "chore: describe attributes"],
]


def lfs_got_the_pushed_branch(base: Path) -> bool:
    log = lfs_log(base)
    return f"git-lfs pre-push origin {base / 'remote.git'}" in log and any(
        line.startswith("refs/heads/epic/01-data ") for line in log.splitlines()
    )


def has_lfs_object(base: Path) -> bool:
    return any(path.is_file() for path in (base / "remote.git" / "lfs" / "objects").rglob("*"))


def lfs_untouched_by_push(base: Path) -> bool:
    return "pre-push" not in lfs_log(base)


NO_LFS = HookCase(
    "pre-push runs no git-lfs in a repo without a tracked .gitattributes setting filter=lfs",
    FEATURE,
    FEATURE_PUSH,
    None,
    verify=lfs_untouched_by_push,
)
HOOK_CASES = [
    HookCase("pre-commit takes a commit on a feature branch", ON_FEATURE, COMMIT, None),
    HookCase(
        "pre-commit refuses a commit whose check fails",
        [*ON_FEATURE, Write("code.txt", "a\n"), ["add", "code.txt"]],
        ["commit", "-q", "-m", "feat: add code"],
        "pre-commit",
        env=CHECK_FAILS,
    ),
    HookCase(
        "commit-msg takes a scope the config never lists",
        ON_FEATURE,
        ["commit", "-q", "--allow-empty", "-m", "feat(app): add a thing"],
        None,
    ),
    HookCase(
        "commit-msg refuses a scope with a space",
        ON_FEATURE,
        ["commit", "-q", "--allow-empty", "-m", "fix(my tool): mend a tool"],
        MESSAGE,
    ),
    HookCase(
        "commit-msg refuses a message outside the commit format",
        ON_FEATURE,
        ["commit", "-q", "--allow-empty", "-m", "x"],
        MESSAGE,
    ),
    HookCase(
        "commit-msg refuses a Task trailer outside the form, naming the form",
        ON_FEATURE,
        ["commit", "-q", "--allow-empty", "-m", "feat: add a thing", "-m", "Task: 54.1"],
        f"{MESSAGE}: the `Task:` trailer `54.1` names no task; write `Task",
    ),
    HookCase(
        "commit-msg takes a Task trailer naming a task",
        ON_FEATURE,
        ["commit", "-q", "--allow-empty", "-m", "feat: add a thing", "-m", "Task: my-lib#54.1"],
        None,
    ),
    HookCase(
        "pre-push refuses an update of the remote's default branch named by its remote HEAD",
        TRUNK_AHEAD,
        ["push", "-q", "origin", "trunk"],
        "pre-push: refusing an update of trunk on origin",
    ),
    HookCase(
        "pre-push refuses an update of a default branch named master on a remote without a local remote HEAD",
        MASTER_AHEAD,
        ["push", "-q", "origin", "master"],
        "pre-push: refusing an update of master on origin",
        remote_head="master",
    ),
    HookCase(
        "pre-push refuses an update of the remote's default branch",
        MAIN_AHEAD,
        ["push", "-q", "origin", "main"],
        DEFAULT_MAIN,
    ),
    HookCase(
        "pre-push refuses an update of the remote's default branch",
        MAIN_PUSHED,
        ["push", "-q", "origin", "--delete", "main"],
        DEFAULT_MAIN,
    ),
    HookCase(
        "pre-push refuses an update of the remote's default branch",
        FEATURE,
        ["push", "-q", "origin", "epic/01-data:main"],
        DEFAULT_MAIN,
    ),
    HookCase(
        "pre-push refuses a push whose remote ref is refs/heads/task/feat/x/epicycle-1.1, from HEAD",
        ON_TASK,
        ["push", "-q", "-u", "origin", "HEAD"],
        TASK_REFUSAL,
    ),
    HookCase(
        "pre-push refuses a push whose remote ref is refs/heads/task/feat/x/epicycle-1.1, from a refspec",
        ON_TASK,
        ["push", "-q", "origin", f"feat/x:refs/heads/{TASK_BRANCH}"],
        TASK_REFUSAL,
    ),
    HookCase(
        "pre-push refuses a push whose remote ref is refs/heads/task/feat/x/epicycle-1.1, from --all",
        ON_TASK,
        ["push", "-q", "--all", "origin"],
        TASK_REFUSAL,
    ),
    HookCase(
        "pre-push passes a push of feat/x beside a local task branch it leaves out",
        ON_TASK,
        ["push", "-q", "-u", "origin", "feat/x"],
        None,
    ),
    HookCase(
        "pre-push passes an update of a feature branch", [*PUSHED, COMMIT], FEATURE_PUSH, None
    ),
    HookCase("pre-push takes a new feature branch", FEATURE, FEATURE_PUSH, None),
    HookCase(
        "pre-push takes a push of main into an empty remote",
        BASE,
        ["push", "-q", "origin", "main"],
        None,
    ),
    HookCase("pre-push takes a fast-forward update", [*PUSHED, COMMIT], ["push", "-q"], None),
    HookCase(
        "pre-push refuses a non-fast-forward update",
        REWRITTEN,
        ["push", "-q", "--force"],
        "pre-push",
    ),
    HookCase(
        "pre-push refuses a non-fast-forward update",
        REWRITTEN,
        ["push", "-q", "origin", "+epic/01-data"],
        "pre-push",
    ),
    HookCase(
        "pre-push refuses a remote branch deletion",
        PUSHED,
        ["push", "-q", "origin", "--delete", "epic/01-data"],
        "pre-push",
    ),
    HookCase(
        "pre-push refuses a remote branch deletion",
        PUSHED,
        ["push", "-q", "origin", ":epic/01-data"],
        "pre-push",
    ),
    NO_LFS,
    NO_LFS._replace(
        sentence="pre-push runs no git-lfs for an untracked .gitattributes setting filter=lfs",
        state=UNTRACKED_LFS,
    ),
    NO_LFS._replace(
        sentence="pre-push runs no git-lfs in a repo whose tracked .gitattributes names filter=lfs only in "
        "a comment",
        state=COMMENTED_LFS,
    ),
    HookCase(
        "pre-push hands the pushed refs to git-lfs where a subfolder's tracked .gitattributes sets filter=lfs",
        NESTED_LFS,
        FEATURE_PUSH,
        None,
        verify=lfs_got_the_pushed_branch,
    ),
]

# FEATURE with a committed Git LFS file.
LFS = [
    *FEATURE,
    ["config", "filter.lfs.clean", "git-lfs clean -- %f"],
    ["config", "filter.lfs.smudge", "git-lfs smudge -- %f"],
    ["config", "filter.lfs.process", "git-lfs filter-process"],
    ["config", "filter.lfs.required", "true"],
    Write(".gitattributes", LFS_ATTRIBUTES),
    Write("data.bin", "data\n"),
    ["add", ".gitattributes", "data.bin"],
    ["commit", "-q", "--no-verify", "-m", "feat: add data"],
]
LFS_UPLOAD_CASES = [
    HookCase(
        "pre-push uploads the Git LFS objects of a pushed branch",
        LFS,
        FEATURE_PUSH,
        None,
        stub_lfs=False,
        verify=has_lfs_object,
    ),
]
# The upload cases where git-lfs is missing: the stub receives the pushed refs.
STUB_LFS_UPLOAD_CASES = [
    case._replace(
        state=[
            *FEATURE,
            Write(".gitattributes", LFS_ATTRIBUTES),
            ["add", ".gitattributes"],
            ["commit", "-q", "--no-verify", "-m", "feat: track data with Git LFS"],
        ],
        stub_lfs=True,
        verify=lfs_got_the_pushed_branch,
    )
    for case in LFS_UPLOAD_CASES
]


def wait_for(path: Path, seconds: float = 20) -> bool:
    deadline = time.monotonic() + seconds
    while not path.exists():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def hook_outcome(base: Path, case: HookCase, linked: bool) -> str | None:
    """The failure message of one hook case, or None when it holds.

    linked: the case runs in linked worktree work/ while linked worktree other/ of the repository
    commits, its check held open until the case's command ends.
    """
    base.mkdir()
    env = case_env(base, stub_lfs=case.stub_lfs)
    work, data = base / "work", config()
    git("init", "-q", "--bare", "-b", case.remote_head, "remote.git", cwd=base)
    try:
        if linked:
            consumer(base / "primary", data, env, branch="park")
            git("worktree", "add", "-q", "-b", "main", "../work", cwd=base / "primary", env=env)
            git("worktree", "add", "-q", "-b", "other", "../other", cwd=base / "primary", env=env)
        else:
            consumer(work, data, env)
        git("remote", "add", "origin", base / "remote.git", cwd=work)
        for step in case.state:
            if isinstance(step, Write):
                (work / step.path).parent.mkdir(parents=True, exist_ok=True)
                (work / step.path).write_text(step.text)
            else:
                git(*step, cwd=work, env=env)
    except AssertionError as error:
        return f"FAIL {case.sentence}: state: {error}"

    other = None
    if linked:
        (base / "other" / "other.txt").write_text("other\n")
        git("add", "other.txt", cwd=base / "other")
        other = subprocess.Popen(
            ["git", "commit", "-q", "-m", "feat: commit beside the case"],
            cwd=base / "other",
            env=dict(env, KIT_TEST_CHECK_WAIT=str(base / "go")),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        other_log = (
            Path(git("rev-parse", "--absolute-git-dir", cwd=base / "other").stdout.strip())
            / "check.log"
        )
        if not wait_for(other_log):
            (base / "go").touch()
            return f"FAIL {case.sentence}: the other worktree's check never started:\n{other.communicate()[0]}"

    result = run("git", *case.args, cwd=work, env=dict(env, **dict(case.env)), check=False)
    stderr, command = result.stderr.strip(), f"git {' '.join(case.args)}"
    failure = None
    if case.refusal is None and result.returncode != 0:
        failure = f"FAIL {case.sentence}: expected success, exit {result.returncode}: {command}\n     {stderr}"
    elif case.refusal is not None and (result.returncode == 0 or f"{case.refusal}:" not in stderr):
        failure = (
            f"FAIL {case.sentence}: expected a {case.refusal} refusal, exit {result.returncode}: "
            f"{command}\n     {stderr}"
        )
    elif case.verify is not None and not case.verify(base):
        failure = f"FAIL {case.sentence}: {command} left no trace\n     {stderr}"

    if other is not None:
        (base / "go").touch()
        output = other.communicate(timeout=60)[0]
        ran_in = other_log.read_text().split()
        if other.returncode != 0 or ran_in != [str((base / "other").resolve())]:
            failure = (
                (failure + "\n" if failure else "")
                + f"FAIL {case.sentence}: the other worktree's commit exited {other.returncode}, "
                f"its check ran in {ran_in}:\n{output}"
            )
    return failure


class HookCaseTest(unittest.TestCase):
    def outcomes(self, cases: Sequence[HookCase], linked: bool) -> None:
        base = Path(tempfile.mkdtemp(dir=TMP))
        with ThreadPoolExecutor() as pool:
            results = list(
                pool.map(
                    lambda indexed: hook_outcome(base / f"case-{indexed[0]}", indexed[1], linked),
                    enumerate(cases),
                )
            )
        failures = [r for r in results if r]
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_hook_case_holds_in_a_main_checkout(self) -> None:
        self.outcomes(HOOK_CASES, linked=False)

    def test_hook_cases_hold_in_two_linked_worktrees_committing_at_the_same_time(self) -> None:
        sentences = (
            "pre-commit takes a commit on a feature branch",
            "pre-commit refuses a commit whose check fails",
            "pre-push takes a new feature branch",
        )
        cases = [case for case in HOOK_CASES if case.sentence in sentences]
        self.assertEqual(len(cases), len(sentences))
        self.outcomes(cases, linked=True)

    @unittest.skipUnless(INSTALLED_LFS, "git-lfs is missing; the stub upload cases run instead")
    def test_pre_push_uploads_git_lfs_objects_in_a_repo_whose_tracked_gitattributes_sets_filter_lfs_and_runs_no_git_lfs_in_a_repo_without_one(
        self,
    ) -> None:
        self.outcomes([*LFS_UPLOAD_CASES, NO_LFS], linked=False)
        self.outcomes([*LFS_UPLOAD_CASES, NO_LFS], linked=True)

    @unittest.skipIf(
        INSTALLED_LFS, "git-lfs is installed; the upload cases reach the remote instead"
    )
    def test_pre_push_hands_the_pushed_refs_to_git_lfs_from_a_main_checkout_and_a_linked_worktree(
        self,
    ) -> None:
        self.outcomes(STUB_LFS_UPLOAD_CASES, linked=False)
        self.outcomes(STUB_LFS_UPLOAD_CASES, linked=True)


sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config as kit_config  # noqa: E402
from epicycle import hooks as kit_hooks  # noqa: E402


class PushRefusalTest(unittest.TestCase):
    def test_a_push_from_a_checkout_whose_config_is_broken_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(["git", "init", "-q", root], check=True, env=ENV)
            (Path(root) / "epicycle.json").write_text("{")
            pushed = subprocess.run(
                [sys.executable, str(ROOT / "hooks" / "pre-push"), "origin", "url"],
                cwd=root,
                env=ENV,
                input="",
                capture_output=True,
                text=True,
            )
        self.assertEqual(pushed.returncode, 1, pushed.stderr)
        self.assertIn("epicycle.json", pushed.stderr)

    def test_a_push_is_refused_naming_the_ref_and_the_way_on(self) -> None:
        new, none = "1" * 40, "0" * 40
        for refs, refusal in (
            (
                f"refs/heads/{TASK_BRANCH} {new} refs/heads/{TASK_BRANCH} {none}",
                f"refusing refs/heads/{TASK_BRANCH} on origin: task branches stay local; run "
                "`epc task finish`",
            ),
            (
                f"refs/heads/main {new} refs/heads/main {none}",
                "refusing an update of main on origin: it is the remote's default branch; "
                "the user's override is `git push --no-verify`",
            ),
            (
                "refs/heads/feature garbage",
                "cannot read pre-push input: refs/heads/feature garbage",
            ),
        ):
            with self.subTest(refs=refs):
                self.assertEqual(
                    kit_hooks.push_refusals("origin", f"{refs}\n", lambda: "main"), [refusal]
                )


class ConfigTest(unittest.TestCase):
    def refusal(self, **changes: object) -> str:
        with self.assertRaises(kit_config.ConfigError) as raised:
            kit_config.Config(config(**changes))
        return str(raised.exception)

    def test_each_form_of_a_config_names_its_checks(self) -> None:
        forms: tuple[tuple[str, object, tuple[str | None, str | None, str | None]], ...] = (
            ("a command", "make test", (None, "make test", "make test")),
            ("feature alone", {"feature": "make test"}, (None, "make test", "make test")),
            ("commit alone", {"commit": "make lint"}, ("make lint", None, None)),
            ("pr alone", {"pr": "make all"}, (None, None, "make all")),
            (
                "all three",
                {"commit": "make lint", "feature": "make test", "pr": "make all"},
                ("make lint", "make test", "make all"),
            ),
            ("no check", None, (None, None, None)),
        )
        for form, check, held in forms:
            with self.subTest(form):
                loaded = kit_config.Config(config(check=check))
                self.assertEqual((loaded.check_commit, loaded.check_feature, loaded.check_pr), held)
                self.assertEqual(loaded.holds_check, check is not None)

    def test_a_check_object_holding_no_command_is_refused(self) -> None:
        for check in ({}, {"feature": None}):
            with self.subTest(check=check):
                self.assertIn(
                    "check holds no command; name commit or feature or pr",
                    self.refusal(check=check),
                )

    def test_a_config_with_an_unknown_check_or_checkout_key_is_refused_naming_the_key_and_its_groups_known_ones(
        self,
    ) -> None:
        self.assertIn(
            "unknown field 'check.skip'; check holds commit, feature, pr",
            self.refusal(check={"commit": "true", "skip": "*.md"}),
        )
        self.assertIn(
            "unknown field 'checkout.clean'; checkout holds setup, teardown, prune",
            self.refusal(checkout={"setup": "true", "clean": "true"}),
        )
        loaded = kit_config.Config(config(checkout={"setup": "a", "teardown": "b", "prune": "c"}))
        self.assertEqual(loaded.checkout, {"setup": "a", "teardown": "b", "prune": "c"})

    def test_a_config_with_an_unknown_top_level_field_is_refused_naming_it(self) -> None:
        self.assertIn(
            "unknown field 'gates'; epicycle.json holds version, commit, check, checkout",
            self.refusal(gates="true"),
        )
        kit_config.Config(config(checkout={"setup": "true"}))


def restricted_path(directory: Path) -> str:
    directory.mkdir()
    for tool in ("git", "python3", "bash", "sh", "cat", "tr", "dirname", "sleep"):
        found = sys.executable if tool == "python3" else shutil.which(tool, path=ENV.get("PATH"))
        (directory / tool).write_text(f'#!/bin/sh\nexec "{found}" "$@"\n')
        (directory / tool).chmod(0o755)
    return str(directory)


class HookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = case_env(self.dir)

    def commit(
        self, work: Path, message: str, ok: bool = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = git("commit", "-q", "-m", message, cwd=work, env=env or self.env, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def check_log(self, work: Path) -> list[str]:
        path = Path(git("rev-parse", "--absolute-git-dir", cwd=work).stdout.strip()) / "check.log"
        return path.read_text().split() if path.exists() else []

    def test_pre_commit_runs_check_commit_from_the_checkout_root_and_refuses_the_commit_while_it_fails(
        self,
    ) -> None:
        work = self.dir / "work"
        work.mkdir()
        consumer(work, config(), self.env)
        (work / "app").mkdir()
        (work / "app" / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work / "app")
        result = git(
            "commit", "-q", "-m", "feat: add code", cwd=work / "app", env=self.env, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.check_log(work), [str(work.resolve())])
        (work / "app" / "more.txt").write_text("more\n")
        git("add", "app/more.txt", cwd=work)
        refused = self.commit(
            work, "feat: add more", ok=False, env=dict(self.env, KIT_TEST_CHECK_FAIL="1")
        )
        self.assertIn(f"pre-commit: the check `{CHECK}` failed (exit 1)", refused.stderr)
        self.assertEqual(git("rev-list", "--count", "HEAD", cwd=work).stdout.strip(), "2")

    def test_a_commits_check_reads_the_kits_kind_and_base_over_its_callers(self) -> None:
        read = 'echo "$EPICYCLE_CHECK_KIND ${EPICYCLE_CHECK_BASE-unset}" >"$(git rev-parse --git-dir)/read"'
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "work"
            env = case_env(Path(tmp), EPICYCLE_CHECK_KIND="pr", EPICYCLE_CHECK_BASE="inherited")
            consumer(checkout, config(check={"commit": read}), env)
            git(*COMMIT, cwd=checkout, env=env)
            self.assertEqual((checkout / ".git" / "read").read_text(), "commit unset\n")

    def test_a_commit_in_a_checkout_holding_check_feature_alone_runs_no_check(self) -> None:
        work = self.dir / "work"
        work.mkdir()
        consumer(work, config(check={"feature": "false"}), self.env)
        (work / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work)
        result = self.commit(work, "feat: add code")
        self.assertEqual(result.stderr, "")
        self.assertEqual(git("rev-list", "--count", "HEAD", cwd=work).stdout.strip(), "2")

    def test_pre_commit_hands_check_commit_the_commits_index_in_place_of_the_hooks_git_variables(
        self,
    ) -> None:
        primary = self.dir / "primary"
        primary.mkdir()
        check = (
            'printf "%s %s\\n" "${GIT_DIR-unset}" "${GIT_INDEX_FILE-unset}" >check.env; '
            "case $EPICYCLE_CHECK_INDEX in /*) "
            'GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git diff --cached --name-only >listed;; esac'
        )
        consumer(primary, config(check={"commit": check}), self.env, branch="park")
        git("worktree", "add", "-q", "-b", "feature", "../work", cwd=primary, env=self.env)

        for checkout in (primary, self.dir / "work"):

            def committed(*args: str) -> list[str]:
                (checkout / "listed").unlink(missing_ok=True)
                git("commit", "-q", "-m", "feat: x", *args, cwd=checkout, env=self.env)
                return (checkout / "listed").read_text().split()

            def change(text: str, *staged: str) -> None:
                for name in ("a.txt", "b.txt"):
                    (checkout / name).write_text(text)
                git("add", *staged, cwd=checkout)

            with self.subTest(checkout=checkout.name):
                change("one\n", "a.txt", "b.txt")
                self.assertEqual(committed(), ["a.txt", "b.txt"])
                self.assertEqual((checkout / "check.env").read_text(), "unset unset\n")
                change("two\n", "a.txt")
                self.assertEqual(committed(), ["a.txt"])
                self.assertEqual(committed("-a"), ["b.txt"])
                change("three\n", "b.txt")
                self.assertEqual(committed("a.txt"), ["a.txt"])

    def lfs_consumer(self, lfs: bool) -> Path:
        work = self.dir / "work"
        work.mkdir()
        git("init", "-q", "--bare", "-b", "main", "remote.git", cwd=self.dir)
        consumer(work, config(), self.env)
        git("remote", "add", "origin", self.dir / "remote.git", cwd=work)
        git("switch", "-q", "-c", "feature", cwd=work)
        if lfs:
            (work / ".gitattributes").write_text(LFS_ATTRIBUTES)
            git("add", ".gitattributes", cwd=work)
        git("commit", "-q", "--no-verify", "--allow-empty", "-m", "feat: y", cwd=work)
        return work

    def test_the_hooks_leave_no_bytecode_in_the_kit_copy(self) -> None:
        # Bytecode on and written in place, as a consumer's interpreter may have it.
        self.env = {k: v for k, v in self.env.items() if k != "PYTHONPYCACHEPREFIX"}
        work = self.lfs_consumer(lfs=True)
        (work / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work)
        self.commit(work, "feat: add code")
        git("push", "-q", "origin", "feature", cwd=work, env=self.env)
        self.assertIn("git-lfs pre-push", lfs_log(self.dir))
        self.assertEqual(
            [str(p.relative_to(work)) for p in (work / ".epicycle").rglob("__pycache__")], []
        )

    def test_pre_push_pushes_without_git_lfs_in_a_repo_without_a_tracked_gitattributes_setting_filter_lfs(
        self,
    ) -> None:
        work = self.lfs_consumer(lfs=False)
        env = dict(self.env, PATH=restricted_path(self.dir / "path"))
        self.assertIsNone(shutil.which("git-lfs", path=env["PATH"]))
        git("push", "-q", "origin", "feature", cwd=work, env=env)
        self.assertEqual(
            git("rev-parse", "feature", cwd=self.dir / "remote.git").stdout,
            git("rev-parse", "feature", cwd=work).stdout,
        )

    def test_pre_push_refuses_a_push_where_a_tracked_gitattributes_sets_filter_lfs_and_git_lfs_is_missing(
        self,
    ) -> None:
        work = self.lfs_consumer(lfs=True)
        env = dict(self.env, PATH=restricted_path(self.dir / "path"))
        result = git("push", "-q", "origin", "feature", cwd=work, env=env, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pre-push: git-lfs is missing", result.stderr)

    def test_pre_push_refuses_a_private_term_in_what_origin_lacks_from_a_worktree_outside_the_workspace(
        self,
    ) -> None:
        ws = self.dir / "ws"
        work, outside = ws / "main" / "app", self.dir / "outside"
        work.mkdir(parents=True)
        (ws / "epicycle.json").write_text(json.dumps({"repos": {"app": {}}}))
        (ws / ".epicycle").mkdir()
        remote = self.dir / "remote.git"
        git("init", "-q", "--bare", "-b", "main", remote, cwd=self.dir)
        consumer(work, config(), self.env)
        git("remote", "add", "origin", remote, cwd=work)
        git("commit", "-q", "--no-verify", "--allow-empty", "-m", "feat: for Acme", cwd=work)
        git("push", "-q", "--no-verify", "origin", "main", cwd=work)
        (ws / ".epicycle" / "private-terms").write_text("acme\n")
        git("worktree", "add", "-q", "-b", "feat/x", outside, cwd=work, env=self.env)

        def push() -> subprocess.CompletedProcess[str]:
            return git("push", "-q", "origin", "feat/x", cwd=outside, env=self.env, check=False)

        def held() -> str:
            return git("for-each-ref", "--format=%(refname) %(objectname)", cwd=remote).stdout

        passed = push()
        self.assertEqual(passed.returncode, 0, passed.stderr)
        git(
            "commit", "-q", "--allow-empty", "-m", "feat: add AcmePortal", cwd=outside, env=self.env
        )
        before = held()
        refused = push()
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("pre-push: the message of ", refused.stderr)
        self.assertIn("'acme'", refused.stderr)
        self.assertEqual(held(), before)
        self.assertIn("rewrite that commit of your branch", refused.stderr)
        git(
            "commit", "-q", "--amend", "--allow-empty", "-m", "feat: add", cwd=outside, env=self.env
        )
        passed = push()
        self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_post_checkout_passes_git_lfs_through_in_a_checkout_whose_config_holds_an_unknown_field(
        self,
    ) -> None:
        work = self.dir / "work"
        work.mkdir()
        consumer(work, config(), self.env)
        (work / ".gitattributes").write_text(LFS_ATTRIBUTES)
        git("add", ".gitattributes", cwd=work)
        git(
            "commit",
            "-q",
            "--no-verify",
            "-m",
            "chore: track data with Git LFS",
            cwd=work,
            env=self.env,
        )
        git("switch", "-q", "-c", "unknown", cwd=work, env=self.env)
        (work / "epicycle.json").write_text(json.dumps(config(extra=True), indent=2) + "\n")
        git(
            "commit",
            "-q",
            "--no-verify",
            "-am",
            "chore: hold an unknown field",
            cwd=work,
            env=self.env,
        )
        (self.dir / "lfs.log").unlink(missing_ok=True)
        result = git("switch", "-q", "main", cwd=work, env=self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = git("switch", "-q", "unknown", cwd=work, env=self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("post-checkout", result.stderr)
        self.assertEqual(lfs_log(self.dir).count("git-lfs post-checkout"), 2)

    def test_each_hook_does_its_work_run_directly_and_in_the_process_of_epc_hook(self) -> None:
        work = self.dir / "ws" / "main" / "app"
        work.mkdir(parents=True)
        (self.dir / "ws" / "epicycle.json").write_text(json.dumps({"repos": {"app": {}}}))
        consumer(work, config(), self.env)
        (work / ".gitattributes").write_text(LFS_ATTRIBUTES)
        git("add", ".gitattributes", cwd=work)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=work)
        (self.dir / "message").write_text("x\n")
        stubs = self.dir / "python"
        stubs.mkdir()
        (stubs / "python3").write_text(
            f'#!/bin/sh\necho "$*" >>"$KIT_TEST_PYTHON_LOG"\nexec "{sys.executable}" "$@"\n'
        )
        (stubs / "python3").chmod(0o755)
        started = self.dir / "python.log"
        env = dict(
            self.env,
            PATH=f"{stubs}{os.pathsep}{self.env['PATH']}",
            KIT_TEST_PYTHON_LOG=str(started),
            KIT_TEST_CHECK_FAIL="1",
        )
        epc: list[object] = [sys.executable, "-B", ROOT / "bin" / "epc", "hook"]
        refs = f"refs/heads/main {'1' * 40} refs/heads/main {'0' * 40}\n"

        def hook(through_epc: bool, name: str, *args: object) -> subprocess.CompletedProcess[str]:
            command = [*epc, name] if through_epc else [ROOT / "hooks" / name]
            return run(*command, *args, cwd=work, env=env, check=False, input=refs)

        for through_epc in (True, False):
            with self.subTest(through_epc=through_epc):
                started.unlink(missing_ok=True)
                (self.dir / "lfs.log").unlink(missing_ok=True)
                for name, args, refusal in (
                    ("pre-commit", [], "pre-commit: the check"),
                    ("commit-msg", [self.dir / "message"], f"{MESSAGE}: header"),
                    (
                        "pre-push",
                        ["origin"],
                        "pre-push: refusing an update of main on origin",
                    ),
                ):
                    refused = hook(through_epc, name, *args)
                    self.assertEqual(refused.returncode, 1, refused.stderr)
                    self.assertIn(refusal, refused.stderr)
                for name, args in (
                    ("post-checkout", ["from a", "to", "1"]),
                    ("post-commit", []),
                    ("post-merge", ["0"]),
                ):
                    passed = hook(through_epc, name, *args)
                    self.assertEqual(passed.returncode, 0, passed.stderr)
                self.assertEqual(
                    lfs_log(self.dir),
                    "git-lfs post-checkout from a to 1\ngit-lfs post-commit\ngit-lfs post-merge 0\n",
                )
                if through_epc:
                    self.assertFalse(started.exists(), "a hook started a second interpreter")

        git("rm", "-q", "--cached", ".gitattributes", cwd=work)
        (self.dir / "lfs.log").unlink()
        passed = hook(True, "post-checkout", "1")
        self.assertEqual((passed.returncode, lfs_log(self.dir)), (0, ""), passed.stderr)


if __name__ == "__main__":
    unittest.main()
