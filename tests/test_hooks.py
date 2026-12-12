"""The kit's git hooks in consumer checkouts: `.epicycle/` holding the kit's hooks/, bin/ and
lib/, `epicycle.json` at the root and core.hooksPath at `.epicycle/hooks`.

Each hook case runs in its own repository with a local bare remote, once in the main checkout
and once in a linked worktree, starting on main, while a second linked worktree of the same
repository commits through the hooks. A stub git-lfs on PATH logs its calls. Git LFS is on where a
tracked .gitattributes sets filter=lfs on a non-comment line. The Git LFS upload cases run the
installed git-lfs and look for the object in the remote; where git-lfs is missing they run against
the stub, and the test of the other kind reports a skip.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, NamedTuple, Optional

ROOT = Path(__file__).resolve().parent.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
KIT_PATHS = ("hooks", "bin", "lib", "blocks")

ENV = {k: v for k, v in os.environ.items()
       if not k.startswith(("GIT_", "EPICYCLE_", "KIT_")) and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")}
ENV.update(GIT_CONFIG_GLOBAL=str(GITCONFIG), GIT_CONFIG_NOSYSTEM="1", XDG_CONFIG_HOME=os.devnull,
           GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
           GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid")

# Logs the checkout it runs in to the worktree's git dir; fails under KIT_TEST_CHECK_FAIL; waits
# (up to 20 s) for the file KIT_TEST_CHECK_WAIT names, to hold a commit open.
CHECK = ('pwd -P >>"$(git rev-parse --absolute-git-dir)/check.log"; i=0; '
        'while [ -n "${KIT_TEST_CHECK_WAIT:-}" ] && [ ! -e "$KIT_TEST_CHECK_WAIT" ] && [ $i -lt 400 ]; '
        'do sleep 0.05; i=$((i + 1)); done; test -z "${KIT_TEST_CHECK_FAIL:-}"')
STUB_LFS = """#!/bin/sh
# Stub git-lfs: logs its arguments, and pre-push's stdin, to $KIT_TEST_LFS_LOG.
log=${KIT_TEST_LFS_LOG:-/dev/null}
echo "git-lfs $*" >>"$log"
if [ "$1" = pre-push ]; then cat >>"$log"; fi
"""


def config(**changes):
    """The test config; a change to None leaves its field out."""
    data = {"version": "", "commit": "", "check": CHECK}
    for key, value in changes.items():
        data[key] = value
    return {k: v for k, v in data.items() if v is not None}


def run(*args, cwd, env, check=True, **kwargs):
    result = subprocess.run([str(a) for a in args], cwd=cwd, env=env, capture_output=True, text=True, **kwargs)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(map(str, args))} exited {result.returncode} in {cwd}:\n"
                             f"{result.stdout}{result.stderr}")
    return result


def git(*args, cwd, env=None, check=True):
    return run("git", *args, cwd=cwd, env=env or ENV, check=check)


def take_kit(checkout, data):
    """The kit's working-tree hooks, bin, lib and blocks in .epicycle/, the config and core.hooksPath."""
    for path in KIT_PATHS:
        shutil.copytree(ROOT / path, checkout / ".epicycle" / path, ignore=shutil.ignore_patterns("__pycache__"))
    (checkout / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
    git("config", "core.hooksPath", ".epicycle/hooks", cwd=checkout)


def consumer(checkout, data, env, branch="main"):
    """A repository whose first commit, on branch, takes the kit; the commit skips the hooks."""
    git("init", "-q", "-b", branch, checkout, cwd=checkout.parent)
    take_kit(checkout, data)
    git("add", "-A", cwd=checkout)
    git("commit", "-q", "--no-verify", "-m", "chore: take epicycle", cwd=checkout, env=env)


def setUpModule():
    global TMP, STUBS
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-hooks.")).resolve()
    STUBS = TMP / "stubs"
    STUBS.mkdir()
    (STUBS / "git-lfs").write_text(STUB_LFS)
    (STUBS / "git-lfs").chmod(0o755)


def tearDownModule():
    shutil.rmtree(TMP)


INSTALLED_LFS = shutil.which("git-lfs", path=ENV.get("PATH")) is not None


def case_env(base, stub_lfs=True, **extra):
    path = f"{STUBS}{os.pathsep}{ENV.get('PATH', '')}" if stub_lfs else ENV.get("PATH", "")
    return dict(ENV, PATH=path, KIT_TEST_LFS_LOG=str(base / "lfs.log"), **extra)


def lfs_log(base):
    path = base / "lfs.log"
    return path.read_text() if path.exists() else ""


# --- hook cases ------------------------------------------------------------------------------


class Write(NamedTuple):
    """A state step: writes `text` at `path` in the checkout."""

    path: str
    text: str


class HookCase(NamedTuple):
    """One hook outcome; the sentence's first word names the hook it exercises."""

    sentence: str
    # Steps from a checkout on main holding the kit commit: git arguments or a Write.
    state: list
    args: list
    # The refusal's stderr text up to a `:`, opening with the hook's name; None for success.
    refusal: Optional[str]
    # The bare remote's default branch.
    remote_head: str = "main"
    # The stub git-lfs first on PATH; otherwise the installed git-lfs runs.
    stub_lfs: bool = True
    # Variables for the command.
    env: tuple = ()
    # Whether the case directory (lfs.log, remote.git/, work/) shows the command's effect.
    verify: Optional[Callable[[Path], bool]] = None


COMMIT = ["commit", "-q", "--allow-empty", "-m", "chore: x"]
BASE = [["commit", "-q", "--allow-empty", "-m", "chore: base"]]
# BASE with main on the remote, pushed past the hooks.
MAIN_PUSHED = [*BASE, ["push", "-q", "--no-verify", "origin", "main"]]
MAIN_AHEAD = [*MAIN_PUSHED, COMMIT]
FEATURE = [*MAIN_PUSHED, ["switch", "-q", "-c", "epic/01-data"], ["commit", "-q", "--allow-empty", "-m", "feat: y"]]
PUSHED = [*FEATURE, ["push", "-q", "-u", "origin", "epic/01-data"]]
REWRITTEN = [*PUSHED, ["commit", "-q", "--amend", "--allow-empty", "-m", "feat: y2"]]
ON_FEATURE = [["switch", "-q", "-c", "epic/01-data"]]
MESSAGE = "commit message"
FEATURE_PUSH = ["push", "-q", "-u", "origin", "epic/01-data"]
CHECK_FAILS = (("KIT_TEST_CHECK_FAIL", "1"),)
DEFAULT_MAIN = "pre-push: refusing an update of main on origin"
# The local remote HEAD names trunk while the remote's own HEAD names main.
TRUNK_AHEAD = [*MAIN_PUSHED, ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"],
               ["switch", "-q", "-c", "trunk"], COMMIT]
# master on a remote whose HEAD names master, pushed past the hooks, with no local remote HEAD.
MASTER_AHEAD = [["switch", "-q", "-c", "master"], *BASE, ["push", "-q", "--no-verify", "origin", "master"],
                COMMIT]
# main on the remote; feat/x with a commit, and its task branch checked out with one more.
TASK_BRANCH = "task/feat/x/epicycle-1.1"
ON_TASK = [*MAIN_PUSHED, ["switch", "-q", "-c", "feat/x"], ["commit", "-q", "--allow-empty", "-m", "feat: x"],
           ["switch", "-q", "-c", TASK_BRANCH], ["commit", "-q", "--allow-empty", "-m", "feat: task"]]
TASK_REFUSAL = f"pre-push: refusing refs/heads/{TASK_BRANCH} on origin"
LFS_ATTRIBUTES = "*.bin filter=lfs diff=lfs merge=lfs -text\n"
# FEATURE with a tracked .gitattributes setting filter=lfs in a subfolder.
NESTED_LFS = [*FEATURE, Write("assets/.gitattributes", LFS_ATTRIBUTES), ["add", "assets/.gitattributes"],
              ["commit", "-q", "--no-verify", "-m", "feat: track assets with Git LFS"]]
# FEATURE with an untracked .gitattributes setting filter=lfs.
UNTRACKED_LFS = [*FEATURE, Write(".gitattributes", LFS_ATTRIBUTES)]
# FEATURE with a tracked .gitattributes naming filter=lfs in a comment alone.
COMMENTED_LFS = [*FEATURE, Write(".gitattributes", "# filter=lfs is off here\n  # *.bin filter=lfs\n*.txt text\n"),
                 ["add", ".gitattributes"], ["commit", "-q", "--no-verify", "-m", "chore: describe attributes"]]


def lfs_got_the_pushed_branch(base):
    log = lfs_log(base)
    return f"git-lfs pre-push origin {base / 'remote.git'}" in log and \
        any(line.startswith("refs/heads/epic/01-data ") for line in log.splitlines())


def has_lfs_object(base):
    return any(path.is_file() for path in (base / "remote.git" / "lfs" / "objects").rglob("*"))


def lfs_untouched_by_push(base):
    return "pre-push" not in lfs_log(base)


NO_LFS = HookCase("pre-push runs no git-lfs in a repo without a tracked .gitattributes setting filter=lfs",
                  FEATURE, FEATURE_PUSH, None, verify=lfs_untouched_by_push)
HOOK_CASES = [
    HookCase("pre-commit takes a commit on a feature branch", ON_FEATURE, COMMIT, None),
    HookCase("pre-commit refuses a commit whose check fails", [*ON_FEATURE, Write("code.txt", "a\n"),
             ["add", "code.txt"]], ["commit", "-q", "-m", "feat: add code"], "pre-commit",
             env=CHECK_FAILS),
    HookCase("commit-msg takes a scope the config never lists", ON_FEATURE,
             ["commit", "-q", "--allow-empty", "-m", "feat(app): add a thing"], None),
    HookCase("commit-msg refuses a scope with a space", ON_FEATURE,
             ["commit", "-q", "--allow-empty", "-m", "fix(my tool): mend a tool"], MESSAGE),
    HookCase("commit-msg refuses a message outside the commit format", ON_FEATURE,
             ["commit", "-q", "--allow-empty", "-m", "x"], MESSAGE),
    HookCase("commit-msg refuses a Task trailer outside the form, naming the form", ON_FEATURE,
             ["commit", "-q", "--allow-empty", "-m", "feat: add a thing", "-m", "Task: 54.1"],
             f"{MESSAGE}: the `Task:` trailer `54.1` names no task; write `Task"),
    HookCase("commit-msg takes a Task trailer naming a task", ON_FEATURE,
             ["commit", "-q", "--allow-empty", "-m", "feat: add a thing", "-m", "Task: my-lib#54.1"], None),
    HookCase("pre-push refuses an update of the remote's default branch named by its remote HEAD", TRUNK_AHEAD,
             ["push", "-q", "origin", "trunk"], "pre-push: refusing an update of trunk on origin"),
    HookCase("pre-push refuses an update of a default branch named master on a remote without a local remote HEAD",
             MASTER_AHEAD, ["push", "-q", "origin", "master"], "pre-push: refusing an update of master on origin",
             remote_head="master"),
    HookCase("pre-push refuses an update of the remote's default branch", MAIN_AHEAD,
             ["push", "-q", "origin", "main"], DEFAULT_MAIN),
    HookCase("pre-push refuses an update of the remote's default branch", MAIN_PUSHED,
             ["push", "-q", "origin", "--delete", "main"], DEFAULT_MAIN),
    HookCase("pre-push refuses an update of the remote's default branch", FEATURE,
             ["push", "-q", "origin", "epic/01-data:main"], DEFAULT_MAIN),
    HookCase("pre-push refuses a push whose remote ref is refs/heads/task/feat/x/epicycle-1.1, from HEAD", ON_TASK,
             ["push", "-q", "-u", "origin", "HEAD"], TASK_REFUSAL),
    HookCase("pre-push refuses a push whose remote ref is refs/heads/task/feat/x/epicycle-1.1, from a refspec",
             ON_TASK, ["push", "-q", "origin", f"feat/x:refs/heads/{TASK_BRANCH}"], TASK_REFUSAL),
    HookCase("pre-push refuses a push whose remote ref is refs/heads/task/feat/x/epicycle-1.1, from --all", ON_TASK,
             ["push", "-q", "--all", "origin"], TASK_REFUSAL),
    HookCase("pre-push passes a push of feat/x beside a local task branch it leaves out", ON_TASK,
             ["push", "-q", "-u", "origin", "feat/x"], None),
    HookCase("pre-push passes an update of a feature branch", [*PUSHED, COMMIT], FEATURE_PUSH, None),
    HookCase("pre-push takes a new feature branch", FEATURE, FEATURE_PUSH, None),
    HookCase("pre-push takes a push of main into an empty remote", BASE, ["push", "-q", "origin", "main"], None),
    HookCase("pre-push takes a fast-forward update", [*PUSHED, COMMIT], ["push", "-q"], None),
    HookCase("pre-push refuses a non-fast-forward update", REWRITTEN, ["push", "-q", "--force"],
             "pre-push"),
    HookCase("pre-push refuses a non-fast-forward update", REWRITTEN,
             ["push", "-q", "origin", "+epic/01-data"], "pre-push"),
    HookCase("pre-push refuses a remote branch deletion", PUSHED,
             ["push", "-q", "origin", "--delete", "epic/01-data"], "pre-push"),
    HookCase("pre-push refuses a remote branch deletion", PUSHED,
             ["push", "-q", "origin", ":epic/01-data"], "pre-push"),
    NO_LFS,
    NO_LFS._replace(sentence="pre-push runs no git-lfs for an untracked .gitattributes setting filter=lfs",
                    state=UNTRACKED_LFS),
    NO_LFS._replace(sentence="pre-push runs no git-lfs in a repo whose tracked .gitattributes names filter=lfs in a "
                             "comment alone", state=COMMENTED_LFS),
    HookCase("pre-push hands the pushed refs to git-lfs where a subfolder's tracked .gitattributes sets filter=lfs",
             NESTED_LFS, FEATURE_PUSH, None, verify=lfs_got_the_pushed_branch),
]

# FEATURE with a committed Git LFS file.
LFS = [*FEATURE, ["config", "filter.lfs.clean", "git-lfs clean -- %f"],
       ["config", "filter.lfs.smudge", "git-lfs smudge -- %f"],
       ["config", "filter.lfs.process", "git-lfs filter-process"],
       ["config", "filter.lfs.required", "true"],
       Write(".gitattributes", LFS_ATTRIBUTES),
       Write("data.bin", "data\n"), ["add", ".gitattributes", "data.bin"],
       ["commit", "-q", "--no-verify", "-m", "feat: add data"]]
LFS_UPLOAD_CASES = [
    HookCase("pre-push uploads the Git LFS objects of a pushed branch", LFS, FEATURE_PUSH, None,
             stub_lfs=False, verify=has_lfs_object),
]
# The upload cases where git-lfs is missing: the stub receives the pushed refs.
STUB_LFS_UPLOAD_CASES = [
    case._replace(state=[*FEATURE, Write(".gitattributes", LFS_ATTRIBUTES), ["add", ".gitattributes"],
                         ["commit", "-q", "--no-verify", "-m", "feat: track data with Git LFS"]],
                  stub_lfs=True, verify=lfs_got_the_pushed_branch) for case in LFS_UPLOAD_CASES
]


def wait_for(path, seconds=20):
    deadline = time.monotonic() + seconds
    while not path.exists():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def hook_outcome(base, case, linked):
    """The failure message of one hook case, or None when it holds.

    linked: the case runs in linked worktree work/ while linked worktree other/ of the same
    repository commits, its check held open until the case's command ends.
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
        other = subprocess.Popen(["git", "commit", "-q", "-m", "feat: commit beside the case"],
                                 cwd=base / "other", env=dict(env, KIT_TEST_CHECK_WAIT=str(base / "go")),
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        other_log = Path(git("rev-parse", "--absolute-git-dir", cwd=base / "other").stdout.strip()) / "check.log"
        if not wait_for(other_log):
            (base / "go").touch()
            return f"FAIL {case.sentence}: the other worktree's check never started:\n{other.communicate()[0]}"

    result = run("git", *case.args, cwd=work, env=dict(env, **dict(case.env)),
                 check=False)
    stderr, command = result.stderr.strip(), f"git {' '.join(case.args)}"
    failure = None
    if case.refusal is None and result.returncode != 0:
        failure = f"FAIL {case.sentence}: expected success, exit {result.returncode}: {command}\n     {stderr}"
    elif case.refusal is not None and (result.returncode == 0 or f"{case.refusal}:" not in stderr):
        failure = f"FAIL {case.sentence}: expected a {case.refusal} refusal, exit {result.returncode}: " \
            f"{command}\n     {stderr}"
    elif case.verify is not None and not case.verify(base):
        failure = f"FAIL {case.sentence}: {command} left no trace\n     {stderr}"

    if other is not None:
        (base / "go").touch()
        output = other.communicate(timeout=60)[0]
        ran_in = other_log.read_text().split()
        if other.returncode != 0 or ran_in != [str((base / "other").resolve())]:
            failure = (failure + "\n" if failure else "") + \
                f"FAIL {case.sentence}: the other worktree's commit exited {other.returncode}, " \
                f"its check ran in {ran_in}:\n{output}"
    return failure


class HookCaseTest(unittest.TestCase):
    def outcomes(self, cases, linked):
        base = Path(tempfile.mkdtemp(dir=TMP))
        with ThreadPoolExecutor() as pool:
            results = list(pool.map(lambda indexed: hook_outcome(base / f"case-{indexed[0]}", indexed[1], linked),
                                    enumerate(cases)))
        failures = [r for r in results if r]
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_hook_case_holds_in_a_main_checkout(self):
        self.outcomes(HOOK_CASES, linked=False)

    def test_every_hook_case_holds_in_two_linked_worktrees_committing_at_the_same_time(self):
        self.outcomes(HOOK_CASES, linked=True)

    @unittest.skipUnless(INSTALLED_LFS, "git-lfs is missing; the stub upload cases run instead")
    def test_pre_push_uploads_git_lfs_objects_in_a_repo_whose_tracked_gitattributes_sets_filter_lfs_and_runs_no_git_lfs_in_a_repo_without_one(self):
        self.outcomes([*LFS_UPLOAD_CASES, NO_LFS], linked=False)
        self.outcomes([*LFS_UPLOAD_CASES, NO_LFS], linked=True)

    @unittest.skipIf(INSTALLED_LFS, "git-lfs is installed; the upload cases reach the remote instead")
    def test_pre_push_hands_the_pushed_refs_to_git_lfs_from_a_main_checkout_and_a_linked_worktree(self):
        self.outcomes(STUB_LFS_UPLOAD_CASES, linked=False)
        self.outcomes(STUB_LFS_UPLOAD_CASES, linked=True)


# --- the config ------------------------------------------------------------------------------


sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config as kit_config  # noqa: E402
from epicycle import hooks as kit_hooks  # noqa: E402


class PushRefusalTest(unittest.TestCase):
    def test_pre_push_refuses_a_push_of_a_task_branch_naming_epc_task_finish(self):
        refs = f"refs/heads/{TASK_BRANCH} {'1' * 40} refs/heads/{TASK_BRANCH} {'0' * 40}\n"
        self.assertEqual(kit_hooks.push_refusals("origin", refs, lambda: "main"),
                         [f"refusing refs/heads/{TASK_BRANCH} on origin: task branches stay local; land the task "
                          "with epc task finish"])


class ConfigTest(unittest.TestCase):
    def refusal(self, **changes):
        with self.assertRaises(kit_config.ConfigError) as raised:
            kit_config.Config(config(**changes))
        return str(raised.exception)

    def test_a_check_object_without_commit_is_refused_naming_the_field(self):
        self.assertIn("check.commit is required", self.refusal(check={"merge": "true"}))

    def test_a_config_without_check_holds_no_check_commit_or_check_merge(self):
        loaded = kit_config.Config(config(check=None))
        self.assertEqual((loaded.check_commit, loaded.check_merge), (None, None))

    def test_a_config_whose_check_is_a_string_takes_it_as_check_commit_and_check_merge(self):
        loaded = kit_config.Config(config(check="make test"))
        self.assertEqual((loaded.check_commit, loaded.check_merge), ("make test", "make test"))

    def test_a_config_without_check_merge_takes_check_commit_as_its_merge_check(self):
        loaded = kit_config.Config(config(check={"commit": "make test"}))
        self.assertEqual(loaded.check_merge, "make test")
        loaded = kit_config.Config(config(check={"commit": "make test", "merge": "make all"}))
        self.assertEqual((loaded.check_commit, loaded.check_merge), ("make test", "make all"))

    def test_a_config_with_an_unknown_check_or_checkout_key_is_refused_naming_the_key_and_its_groups_known_ones(self):
        self.assertIn("unknown field 'check.skip'; check holds commit, merge",
                      self.refusal(check={"commit": "true", "skip": "*.md"}))
        self.assertIn("unknown field 'checkout.clean'; checkout holds setup, teardown, prune",
                      self.refusal(checkout={"setup": "true", "clean": "true"}))
        loaded = kit_config.Config(config(checkout={"setup": "a", "teardown": "b", "prune": "c"}))
        self.assertEqual(loaded.checkout, {"setup": "a", "teardown": "b", "prune": "c"})

    def test_the_hooks_name_a_leftover_gate_field_and_check_commit_as_its_home(self):
        self.assertIn("gate is removed; check.commit holds its command", self.refusal(gate={"command": "true"}))

    def test_a_config_with_an_unknown_top_level_field_is_refused_naming_it(self):
        self.assertIn("unknown field 'gates'; epicycle.json holds version, commit, check, checkout",
                      self.refusal(gates="true"))
        kit_config.Config(config(checkout={"setup": "true"}))

    def test_the_hooks_name_leftover_lfs_and_protected_fields_with_where_each_went(self):
        refusal = self.refusal(lfs=True, protected=["main"])
        for named in ("lfs is removed; Git LFS is on where a tracked .gitattributes sets filter=lfs",
                      "protected is removed; pre-push refuses every update of the remote's default branch"):
            self.assertIn(named, refusal)
        self.assertNotIn("unknown field", refusal)

    def test_the_hooks_name_leftover_skills_agents_and_scopes_fields_with_where_each_went(self):
        refusal = self.refusal(skills=["deliver"], agents=["reviewer"], scopes={"list": ["app"]})
        for named in ("skills is removed; install takes every skill of the kit",
                      "agents is removed; install takes every agent of the kit",
                      "scopes is removed; a commit scope is free-form; the project's AGENTS.md describes its scopes"):
            self.assertIn(named, refusal)


# --- pre-commit, pre-push and post-checkout -----------------------------------------------------


def restricted_path(directory):
    """A PATH directory of the tools the hooks and git need, git-lfs left out."""
    directory.mkdir()
    for tool in ("git", "python3", "bash", "sh", "cat", "tr", "dirname", "sleep"):
        found = sys.executable if tool == "python3" else shutil.which(tool, path=ENV.get("PATH"))
        (directory / tool).write_text(f'#!/bin/sh\nexec "{found}" "$@"\n')
        (directory / tool).chmod(0o755)
    return str(directory)


class HookTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = case_env(self.dir)

    def commit(self, work, message, ok=True, env=None):
        result = git("commit", "-q", "-m", message, cwd=work, env=env or self.env, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def check_log(self, work):
        path = Path(git("rev-parse", "--absolute-git-dir", cwd=work).stdout.strip()) / "check.log"
        return path.read_text().split() if path.exists() else []

    def test_pre_commit_runs_check_commit_from_the_checkout_root_and_refuses_the_commit_when_it_fails(self):
        work = self.dir / "work"
        work.mkdir()
        consumer(work, config(), self.env)
        (work / "app").mkdir()
        (work / "app" / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work / "app")
        result = git("commit", "-q", "-m", "feat: add code", cwd=work / "app", env=self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.check_log(work), [str(work.resolve())])
        (work / "app" / "more.txt").write_text("more\n")
        git("add", "app/more.txt", cwd=work)
        refused = self.commit(work, "feat: add more", ok=False, env=dict(self.env, KIT_TEST_CHECK_FAIL="1"))
        self.assertIn(f"pre-commit: the check `{CHECK}` failed (exit 1)", refused.stderr)
        self.assertEqual(git("rev-list", "--count", "HEAD", cwd=work).stdout.strip(), "2")

    def test_the_pre_commit_hook_in_a_repo_without_check_commit_warns_and_passes(self):
        work = self.dir / "work"
        work.mkdir()
        consumer(work, config(check=None), self.env)
        (work / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work)
        result = self.commit(work, "feat: add code")
        self.assertEqual(result.stderr, "pre-commit: warning: work holds no check; declare check.commit in its "
                                        "epicycle.json\n")
        self.assertEqual(git("rev-list", "--count", "HEAD", cwd=work).stdout.strip(), "2")

    def test_pre_commit_runs_check_commit_without_the_hooks_git_variables_in_a_linked_worktree(self):
        primary = self.dir / "primary"
        primary.mkdir()
        check = 'printf "%s %s\\n" "${GIT_DIR-unset}" "${GIT_INDEX_FILE-unset}" >check.env'
        consumer(primary, config(check=check), self.env, branch="park")
        git("worktree", "add", "-q", "-b", "feature", "../work", cwd=primary, env=self.env)
        work = self.dir / "work"
        (work / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work)
        self.commit(work, "feat: add code")
        self.assertEqual((work / "check.env").read_text(), "unset unset\n")

    def test_pre_commit_runs_check_commit_for_a_commit_touching_markdown_alone(self):
        work = self.dir / "work"
        work.mkdir()
        consumer(work, config(), self.env, branch="park")
        (work / "notes.md").write_text("text\n")
        git("add", "notes.md", cwd=work)
        refused = self.commit(work, "docs: add notes", ok=False, env=dict(self.env, KIT_TEST_CHECK_FAIL="1"))
        self.assertIn("pre-commit: the check", refused.stderr)
        self.commit(work, "docs: add notes")
        self.assertEqual(self.check_log(work), [str(work.resolve())] * 2)

    def marked_consumer(self, conventions):
        """A consumer whose AGENTS.md holds `conventions` between conventions markers, and nothing
        else of the kit's: no links, no agent settings."""
        work = self.dir / "work"
        work.mkdir()
        marker = "<!-- epicycle:conventions -->\n"
        (work / "AGENTS.md").write_text(f"# Project\n\n{marker}{conventions}{marker}\n## Notes\n")
        consumer(work, config(), self.env, branch="park")
        (work / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work)
        return work

    def test_pre_commit_refuses_a_commit_in_a_checkout_whose_marked_block_differs_from_the_kits_before_running_the_check(self):
        kit = (ROOT / "blocks" / "conventions.md").read_text()
        self.assertIn("fewest words", kit)
        work = self.marked_consumer(kit.replace("fewest words", "fewest possible words"))
        refused = self.commit(work, "feat: add code", ok=False)
        self.assertIn('pre-commit: AGENTS.md:3: block conventions differs from the kit\'s blocks/ at '
                      f'{(work / ".epicycle").resolve()} at word', refused.stderr)
        self.assertEqual(self.check_log(work), [])

    def test_pre_commits_verification_passes_in_a_checkout_whose_links_and_agent_settings_are_missing(self):
        work = self.marked_consumer((ROOT / "blocks" / "conventions.md").read_text())
        for missing in (".claude", ".agents", ".codex"):
            self.assertFalse((work / missing).exists())
        self.commit(work, "feat: add code")
        self.assertEqual(self.check_log(work), [str(work.resolve())])

    def lfs_consumer(self, lfs):
        """A consumer on a feature branch with a remote; lfs: a tracked .gitattributes sets filter=lfs."""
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

    def test_the_hooks_leave_no_bytecode_in_the_kit_copy(self):
        # Bytecode on and written in place, as a consumer's interpreter may have it.
        self.env = {k: v for k, v in self.env.items() if k != "PYTHONPYCACHEPREFIX"}
        work = self.lfs_consumer(lfs=True)
        (work / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work)
        self.commit(work, "feat: add code")
        git("push", "-q", "origin", "feature", cwd=work, env=self.env)
        self.assertIn("git-lfs pre-push", lfs_log(self.dir))
        self.assertEqual([str(p.relative_to(work)) for p in (work / ".epicycle").rglob("__pycache__")], [])

    def test_pre_push_refuses_input_it_cannot_read(self):
        work = self.lfs_consumer(lfs=False)
        result = run(work / ".epicycle" / "hooks" / "pre-push", "origin", self.dir / "remote.git", cwd=work,
                     env=self.env, check=False, input="refs/heads/feature garbage\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("pre-push: cannot read pre-push input: refs/heads/feature garbage", result.stderr)

    def test_pre_push_names_the_default_branch_and_the_override_in_its_refusal(self):
        work = self.dir / "work"
        work.mkdir()
        git("init", "-q", "--bare", "-b", "main", "remote.git", cwd=self.dir)
        consumer(work, config(), self.env)
        git("remote", "add", "origin", self.dir / "remote.git", cwd=work)
        git("push", "-q", "--no-verify", "origin", "main", cwd=work, env=self.env)
        pushed = git("rev-parse", "main", cwd=self.dir / "remote.git").stdout
        git("commit", "-q", "--no-verify", "--allow-empty", "-m", "chore: x", cwd=work, env=self.env)
        result = git("push", "-q", "origin", "main", cwd=work, env=self.env, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pre-push: refusing an update of main on origin: it is the remote's default branch; "
                      "the user's override is `git push --no-verify`", result.stderr)
        self.assertEqual(git("rev-parse", "main", cwd=self.dir / "remote.git").stdout, pushed)

    def test_pre_push_pushes_without_git_lfs_in_a_repo_without_a_tracked_gitattributes_setting_filter_lfs(self):
        work = self.lfs_consumer(lfs=False)
        env = dict(self.env, PATH=restricted_path(self.dir / "path"))
        self.assertIsNone(shutil.which("git-lfs", path=env["PATH"]))
        git("push", "-q", "origin", "feature", cwd=work, env=env)
        self.assertEqual(git("rev-parse", "feature", cwd=self.dir / "remote.git").stdout,
                         git("rev-parse", "feature", cwd=work).stdout)

    def test_pre_push_refuses_a_push_where_a_tracked_gitattributes_sets_filter_lfs_and_git_lfs_is_missing(self):
        work = self.lfs_consumer(lfs=True)
        env = dict(self.env, PATH=restricted_path(self.dir / "path"))
        result = git("push", "-q", "origin", "feature", cwd=work, env=env, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pre-push: git-lfs is missing", result.stderr)

    def test_post_checkout_passes_git_lfs_through_in_a_checkout_whose_config_holds_a_removed_field(self):
        work = self.dir / "work"
        work.mkdir()
        consumer(work, config(), self.env)
        (work / ".gitattributes").write_text(LFS_ATTRIBUTES)
        git("add", ".gitattributes", cwd=work)
        git("commit", "-q", "--no-verify", "-m", "chore: track data with Git LFS", cwd=work, env=self.env)
        git("switch", "-q", "-c", "old", cwd=work, env=self.env)
        (work / "epicycle.json").write_text(json.dumps(config(lfs=True), indent=2) + "\n")
        git("commit", "-q", "--no-verify", "-am", "chore: keep an old config", cwd=work, env=self.env)
        (self.dir / "lfs.log").unlink(missing_ok=True)
        result = git("switch", "-q", "main", cwd=work, env=self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = git("switch", "-q", "old", cwd=work, env=self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("post-checkout", result.stderr)
        self.assertEqual(lfs_log(self.dir).count("git-lfs post-checkout"), 2)


if __name__ == "__main__":
    unittest.main()
