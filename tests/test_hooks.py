"""The kit's git hooks in consumer checkouts: `.agent-kit/` holding the kit's hooks/, bin/ and
lib/, `agent-kit.json` at the root and core.hooksPath at `.agent-kit/hooks`.

Each hook case runs in its own repository with a local bare remote, once in the main checkout
and once in a linked worktree, starting on main, while a second linked worktree of the same
repository commits through the hooks. A stub git-lfs on PATH logs its calls. The Git LFS upload cases run the
installed git-lfs and look for the object in the remote; where git-lfs is missing they run
against the stub, and the test of the other kind reports a skip.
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
KIT_PATHS = ("hooks", "bin", "lib")
OVERRIDE = "KIT_ALLOW_MAIN"

ENV = {k: v for k, v in os.environ.items()
       if not k.startswith(("GIT_", "AGENT_KIT_", "KIT_")) and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")}
ENV.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", XDG_CONFIG_HOME=os.devnull,
           GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
           GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid")

# Logs the checkout it runs in to the worktree's git dir; fails under KIT_TEST_GATE_FAIL; waits
# (up to 20 s) for the file KIT_TEST_GATE_WAIT names, to hold a commit open.
GATE = ('pwd -P >>"$(git rev-parse --absolute-git-dir)/gate.log"; i=0; '
        'while [ -n "${KIT_TEST_GATE_WAIT:-}" ] && [ ! -e "$KIT_TEST_GATE_WAIT" ] && [ $i -lt 400 ]; '
        'do sleep 0.05; i=$((i + 1)); done; test -z "${KIT_TEST_GATE_FAIL:-}"')
STUB_LFS = """#!/bin/sh
# Stub git-lfs: logs its arguments, and pre-push's stdin, to $KIT_TEST_LFS_LOG.
log=${KIT_TEST_LFS_LOG:-/dev/null}
echo "git-lfs $*" >>"$log"
if [ "$1" = pre-push ]; then cat >>"$log"; fi
"""


def config(**changes):
    data = {"version": "", "commit": "", "skills": [], "agents": [],
            "gate": {"command": GATE, "skip": ["*.md"]},
            "scopes": {"list": ["app"], "command": "printf 'tools\\n'"}, "lfs": False}
    for key, value in changes.items():
        data[key] = value
    return data


def run(*args, cwd, env, check=True, **kwargs):
    result = subprocess.run([str(a) for a in args], cwd=cwd, env=env, capture_output=True, text=True, **kwargs)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(map(str, args))} exited {result.returncode} in {cwd}:\n"
                             f"{result.stdout}{result.stderr}")
    return result


def git(*args, cwd, env=None, check=True):
    return run("git", *args, cwd=cwd, env=env or ENV, check=check)


def take_kit(checkout, data):
    """The kit's working-tree hooks, bin and lib in .agent-kit/, the config and core.hooksPath."""
    for path in KIT_PATHS:
        shutil.copytree(ROOT / path, checkout / ".agent-kit" / path, ignore=shutil.ignore_patterns("__pycache__"))
    (checkout / "agent-kit.json").write_text(json.dumps(data, indent=2) + "\n")
    git("config", "core.hooksPath", ".agent-kit/hooks", cwd=checkout)


def consumer(checkout, data, env, branch="main"):
    """A repository whose first commit, on branch, takes the kit; the commit skips the gate."""
    git("init", "-q", "-b", branch, checkout, cwd=checkout.parent)
    take_kit(checkout, data)
    git("add", "-A", cwd=checkout)
    git("commit", "-q", "--no-verify", "-m", "chore: take the agent kit", cwd=checkout,
        env=dict(env, **{OVERRIDE: "1"}))


def setUpModule():
    global TMP, STUBS
    TMP = Path(tempfile.mkdtemp(prefix="agent-kit-hooks.")).resolve()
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
    # Steps from a checkout on main holding the kit commit: git arguments, run under the
    # override, or a Write.
    state: list
    args: list
    # Whether the command runs under the override.
    override: bool
    # The refusing hook's message prefix, or None for success.
    refusal: Optional[str]
    # Git LFS on in agent-kit.json.
    lfs: bool = False
    # The stub git-lfs first on PATH; otherwise the installed git-lfs runs.
    stub_lfs: bool = True
    # Variables for the command.
    env: tuple = ()
    # Whether the case directory (lfs.log, remote.git/, work/) shows the command's effect.
    verify: Optional[Callable[[Path], bool]] = None


COMMIT = ["commit", "-q", "--allow-empty", "-m", "chore: x"]
MERGE = ["merge", "-q", "--no-ff", "-m", "chore: merge epic/01-data", "epic/01-data"]
BASE = [["commit", "-q", "--allow-empty", "-m", "chore: base"]]
FEATURE = [*BASE, ["push", "-q", "origin", "main"], ["switch", "-q", "-c", "epic/01-data"],
           ["commit", "-q", "--allow-empty", "-m", "feat: y"]]
PUSHED = [*FEATURE, ["push", "-q", "-u", "origin", "epic/01-data"]]
REWRITTEN = [*PUSHED, ["commit", "-q", "--amend", "--allow-empty", "-m", "feat: y2"]]
MERGEABLE = [*FEATURE, ["switch", "-q", "main"]]
# On main, level with origin/main, with a tracked Markdown file, which skips the gate.
SYNCED = [*BASE, Write("notes.md", "a\n"), ["add", "notes.md"], ["commit", "-q", "-m", "docs: notes"],
          ["push", "-q", "origin", "main"]]
# SYNCED with a commit on side/ and its patch in ../patches/.
PICKABLE = [*SYNCED, ["switch", "-q", "-c", "side"], Write("side.md", "b\n"), ["add", "side.md"],
            ["commit", "-q", "-m", "docs: side"], ["format-patch", "-q", "-1", "-o", "../patches"],
            ["switch", "-q", "main"]]
# SYNCED with origin/main one commit ahead of main.
BEHIND = [*SYNCED, ["switch", "-q", "-c", "ahead"], COMMIT, ["push", "-q", "origin", "ahead:main"],
          ["switch", "-q", "main"], ["branch", "-q", "-D", "ahead"]]
ON_FEATURE = [["switch", "-q", "-c", "epic/01-data"]]
# BEHIND on a feature branch.
LAGGING = [*BEHIND, *ON_FEATURE]
# PUSHED with main one commit ahead of origin/main.
DIVERGED = [*PUSHED, ["switch", "-q", "main"], COMMIT, ["switch", "-q", "epic/01-data"]]
TRANSACTION = "reference-transaction"
MESSAGE = "commit message"
NO_VERIFY_COMMIT = ["commit", "-q", "--no-verify", "--allow-empty", "-m", "chore: x"]
FEATURE_PUSH = ["push", "-q", "-u", "origin", "epic/01-data"]
GATE_FAILS = (("KIT_TEST_GATE_FAIL", "1"),)


def lfs_got_the_pushed_branch(base):
    log = lfs_log(base)
    return f"git-lfs pre-push origin {base / 'remote.git'}" in log and \
        any(line.startswith("refs/heads/epic/01-data ") for line in log.splitlines())


def has_lfs_object(base):
    return any(path.is_file() for path in (base / "remote.git" / "lfs" / "objects").rglob("*"))


def lfs_untouched_by_push(base):
    return "pre-push" not in lfs_log(base)


HOOK_CASES = [
    HookCase("pre-commit takes a commit on a feature branch", ON_FEATURE, COMMIT, False, None),
    HookCase("pre-commit refuses a commit whose gate fails", [*ON_FEATURE, Write("code.txt", "a\n"),
             ["add", "code.txt"]], ["commit", "-q", "-m", "feat: add code"], False, "pre-commit",
             env=GATE_FAILS),
    HookCase("pre-commit skips the gate for a commit touching only skip paths",
             [*ON_FEATURE, Write("docs/guide.md", "a\n"), ["add", "docs/guide.md"]],
             ["commit", "-q", "-m", "docs: add a guide"], False, None, env=GATE_FAILS),
    HookCase("commit-msg takes a listed scope", ON_FEATURE,
             ["commit", "-q", "--allow-empty", "-m", "feat(app): add a thing"], False, None),
    HookCase("commit-msg takes a scope the scope command prints", ON_FEATURE,
             ["commit", "-q", "--allow-empty", "-m", "fix(tools): mend a tool"], False, None),
    HookCase("commit-msg refuses an unknown scope", ON_FEATURE,
             ["commit", "-q", "--allow-empty", "-m", "fix(nowhere): mend a tool"], False, MESSAGE),
    HookCase("commit-msg refuses a message outside the commit format", ON_FEATURE,
             ["commit", "-q", "--allow-empty", "-m", "x"], False, MESSAGE),
    HookCase("pre-push refuses an update of main", BASE, ["push", "-q", "origin", "main"], False,
             "pre-push"),
    HookCase("pre-push takes an update of main under the override", BASE,
             ["push", "-q", "origin", "main"], True, None),
    HookCase("pre-push takes a new feature branch", FEATURE, FEATURE_PUSH, False, None),
    HookCase("pre-push refuses a feature branch pushed onto main", FEATURE,
             ["push", "-q", "origin", "epic/01-data:main"], False, "pre-push"),
    HookCase("pre-push refuses an update of main through HEAD:heads/main", FEATURE,
             ["push", "-q", "origin", "HEAD:heads/main"], False, "pre-push"),
    HookCase("pre-push refuses a push of HEAD from main", BASE, ["push", "-q", "origin", "HEAD"], False,
             "pre-push"),
    HookCase("pre-push refuses a plain push from main tracking origin/main",
             [*SYNCED, ["branch", "-q", "-u", "origin/main"], COMMIT], ["push", "-q"], False, "pre-push"),
    HookCase("pre-push takes a fast-forward update", [*PUSHED, COMMIT], ["push", "-q"], False, None),
    HookCase("pre-push refuses a non-fast-forward update", REWRITTEN, ["push", "-q", "--force"],
             False, "pre-push"),
    HookCase("pre-push refuses a non-fast-forward update", REWRITTEN,
             ["push", "-q", "origin", "+epic/01-data"], False, "pre-push"),
    HookCase("pre-push refuses a remote branch deletion", PUSHED,
             ["push", "-q", "origin", "--delete", "epic/01-data"], False, "pre-push"),
    HookCase("pre-push refuses a remote branch deletion", PUSHED,
             ["push", "-q", "origin", ":epic/01-data"], False, "pre-push"),
    HookCase("pre-push takes a non-fast-forward update under the override", REWRITTEN,
             ["push", "-q", "--force"], True, None),
    HookCase("pre-push leaves git-lfs alone when Git LFS is off", FEATURE, FEATURE_PUSH, False, None,
             verify=lfs_untouched_by_push),
    HookCase("reference-transaction refuses a commit on main", [], COMMIT, False, TRANSACTION),
    HookCase("reference-transaction refuses a commit on main that skips pre-commit", SYNCED,
             NO_VERIFY_COMMIT, False, TRANSACTION),
    HookCase("reference-transaction refuses an amend on main", SYNCED,
             ["commit", "-q", "--no-verify", "--amend", "--allow-empty", "-m", "chore: x"], False,
             TRANSACTION),
    HookCase("reference-transaction refuses a merge commit on main", MERGEABLE, MERGE, False,
             TRANSACTION),
    HookCase("reference-transaction refuses a fast-forward merge of a feature branch into main", MERGEABLE,
             ["merge", "-q", "epic/01-data"], False, TRANSACTION),
    HookCase("reference-transaction refuses a revert on main", SYNCED,
             ["revert", "--no-edit", "HEAD"], False, TRANSACTION),
    HookCase("reference-transaction refuses a cherry-pick onto main", PICKABLE,
             ["cherry-pick", "side"], False, TRANSACTION),
    HookCase("reference-transaction refuses git am on main", PICKABLE,
             ["am", "-q", "../patches/0001-docs-side.patch"], False, TRANSACTION),
    HookCase("reference-transaction refuses a reset of main", SYNCED, ["reset", "-q", "HEAD~1"],
             False, TRANSACTION),
    HookCase("reference-transaction takes a deletion of main that origin/main contains", PUSHED,
             ["branch", "-D", "main"], False, None),
    HookCase("reference-transaction takes a deletion of main lagging origin/main", LAGGING,
             ["branch", "-d", "main"], False, None),
    HookCase("reference-transaction refuses a deletion of main holding commits outside origin/main",
             DIVERGED, ["branch", "-D", "main"], False, TRANSACTION),
    HookCase("reference-transaction refuses update-ref deleting main holding commits outside origin/main",
             DIVERGED, ["update-ref", "-d", "refs/heads/main"], False, TRANSACTION),
    HookCase("reference-transaction takes pack-refs on a feature branch", PUSHED,
             ["pack-refs", "--all"], False, None),
    HookCase("reference-transaction takes pack-refs on a feature branch with main lagging origin/main",
             LAGGING, ["pack-refs", "--all"], False, None),
    HookCase("reference-transaction takes gc on a feature branch", PUSHED, ["gc", "-q"], False, None),
    HookCase("reference-transaction takes gc on a feature branch with main lagging origin/main", LAGGING,
             ["gc", "-q"], False, None),
    HookCase("reference-transaction refuses a forced move of main", PUSHED, ["branch", "-f", "main", "HEAD"],
             False, TRANSACTION),
    HookCase("reference-transaction refuses a rename of main holding commits outside origin/main", DIVERGED,
             ["branch", "-m", "main", "old-main"], False, TRANSACTION),
    HookCase("reference-transaction refuses a rename of main holding commits outside origin/main from main",
             [*SYNCED, COMMIT], ["branch", "-m", "renamed"], False, TRANSACTION),
    HookCase("reference-transaction takes a rename of main that origin/main contains", PUSHED,
             ["branch", "-m", "main", "old-main"], False, None),
    HookCase("reference-transaction refuses update-ref of refs/heads/main", PUSHED,
             ["update-ref", "refs/heads/main", "HEAD"], False, TRANSACTION),
    HookCase("reference-transaction refuses update-ref of HEAD on main", SYNCED,
             ["update-ref", "HEAD", "HEAD~1"], False, TRANSACTION),
    HookCase("reference-transaction refuses a fetch into main", PUSHED,
             ["fetch", "-q", "origin", "epic/01-data:main"], False, TRANSACTION),
    HookCase("reference-transaction refuses an update of main spelled refs/heads/MAIN", PUSHED,
             ["update-ref", "refs/heads/MAIN", "HEAD"], False, TRANSACTION),
    HookCase("reference-transaction takes a fast-forward merge of origin/main", BEHIND,
             ["merge", "-q", "--ff-only", "origin/main"], False, None),
    HookCase("reference-transaction takes a fast-forward pull of origin/main", BEHIND,
             ["pull", "-q", "--ff-only", "origin", "main"], False, None),
    HookCase("reference-transaction takes a reset of main onto origin/main", BEHIND,
             ["reset", "-q", "origin/main"], False, None),
    HookCase("reference-transaction takes a commit on a feature branch", FEATURE, COMMIT, False, None),
    HookCase("reference-transaction takes a commit on main under the override", [], COMMIT, True, None),
    HookCase("reference-transaction takes a merge commit on main under the override", MERGEABLE,
             MERGE, True, None),
    HookCase("reference-transaction takes a reset of main under the override", SYNCED,
             ["reset", "-q", "HEAD~1"], True, None),
]

# FEATURE with a committed Git LFS file.
LFS = [*FEATURE, ["config", "filter.lfs.clean", "git-lfs clean -- %f"],
       ["config", "filter.lfs.smudge", "git-lfs smudge -- %f"],
       ["config", "filter.lfs.process", "git-lfs filter-process"],
       ["config", "filter.lfs.required", "true"],
       Write(".gitattributes", "*.bin filter=lfs diff=lfs merge=lfs -text\n"),
       Write("data.bin", "data\n"), ["add", ".gitattributes", "data.bin"],
       ["commit", "-q", "--no-verify", "-m", "feat: add data"]]
LFS_UPLOAD_CASES = [
    HookCase("pre-push uploads the Git LFS objects of a pushed branch", LFS, FEATURE_PUSH, False, None,
             lfs=True, stub_lfs=False, verify=has_lfs_object),
    HookCase("pre-push uploads the Git LFS objects of a pushed branch under the override", LFS,
             FEATURE_PUSH, True, None, lfs=True, stub_lfs=False, verify=has_lfs_object),
]
# The upload cases where git-lfs is missing: the stub receives the pushed refs.
STUB_LFS_UPLOAD_CASES = [
    case._replace(state=FEATURE, stub_lfs=True, verify=lfs_got_the_pushed_branch) for case in LFS_UPLOAD_CASES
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
    repository commits, its gate held open until the case's command ends.
    """
    base.mkdir()
    env = case_env(base, stub_lfs=case.stub_lfs)
    over = dict(env, **{OVERRIDE: "1"})
    work, data = base / "work", config(lfs=case.lfs)
    git("init", "-q", "--bare", "-b", "main", "remote.git", cwd=base)
    try:
        if linked:
            consumer(base / "primary", data, env, branch="park")
            git("worktree", "add", "-q", "-b", "main", "../work", cwd=base / "primary", env=over)
            git("worktree", "add", "-q", "-b", "other", "../other", cwd=base / "primary", env=over)
        else:
            consumer(work, data, env)
        git("remote", "add", "origin", base / "remote.git", cwd=work)
        for step in case.state:
            if isinstance(step, Write):
                (work / step.path).parent.mkdir(parents=True, exist_ok=True)
                (work / step.path).write_text(step.text)
            else:
                git(*step, cwd=work, env=over)
    except AssertionError as error:
        return f"FAIL {case.sentence}: state: {error}"

    other = None
    if linked:
        (base / "other" / "other.txt").write_text("other\n")
        git("add", "other.txt", cwd=base / "other")
        other = subprocess.Popen(["git", "commit", "-q", "-m", "feat: commit beside the case"],
                                 cwd=base / "other", env=dict(env, KIT_TEST_GATE_WAIT=str(base / "go")),
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        other_log = Path(git("rev-parse", "--absolute-git-dir", cwd=base / "other").stdout.strip()) / "gate.log"
        if not wait_for(other_log):
            (base / "go").touch()
            return f"FAIL {case.sentence}: the other worktree's gate never started:\n{other.communicate()[0]}"

    result = run("git", *case.args, cwd=work, env=dict(over if case.override else env, **dict(case.env)),
                 check=False)
    stderr, command = result.stderr.strip(), f"git {' '.join(case.args)}"
    failure = None
    if case.refusal is None and (result.returncode != 0 or f"{TRANSACTION}:" in stderr):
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
                f"its gate ran in {ran_in}:\n{output}"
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
    def test_pre_push_uploads_git_lfs_objects_to_the_remote_from_a_main_checkout_and_a_linked_worktree(self):
        self.outcomes(LFS_UPLOAD_CASES, linked=False)
        self.outcomes(LFS_UPLOAD_CASES, linked=True)

    @unittest.skipIf(INSTALLED_LFS, "git-lfs is installed; the upload cases reach the remote instead")
    def test_pre_push_hands_the_pushed_refs_to_git_lfs_from_a_main_checkout_and_a_linked_worktree(self):
        self.outcomes(STUB_LFS_UPLOAD_CASES, linked=False)
        self.outcomes(STUB_LFS_UPLOAD_CASES, linked=True)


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
        self.over = dict(self.env, **{OVERRIDE: "1"})

    def commit(self, work, message, ok=True, env=None):
        result = git("commit", "-q", "-m", message, cwd=work, env=env or self.env, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def gate_log(self, work):
        path = Path(git("rev-parse", "--absolute-git-dir", cwd=work).stdout.strip()) / "gate.log"
        return path.read_text().split() if path.exists() else []

    def test_pre_commit_runs_the_configured_gate_in_its_configured_directory(self):
        work = self.dir / "work"
        work.mkdir()
        (work / "app").mkdir()
        (work / "app" / "keep.txt").write_text("app\n")
        consumer(work, config(gate={"command": GATE, "directory": "app"}), self.env)
        (work / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work)
        self.commit(work, "feat: add code", env=self.over)
        self.assertEqual(self.gate_log(work), [str((work / "app").resolve())])

    def test_pre_commit_runs_the_gate_without_the_hooks_git_variables_in_a_linked_worktree(self):
        primary = self.dir / "primary"
        primary.mkdir()
        gate = 'printf "%s %s\\n" "${GIT_DIR-unset}" "${GIT_INDEX_FILE-unset}" >gate.env'
        consumer(primary, config(gate={"command": gate}), self.env, branch="park")
        git("worktree", "add", "-q", "-b", "feature", "../work", cwd=primary, env=self.over)
        work = self.dir / "work"
        (work / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work)
        self.commit(work, "feat: add code")
        self.assertEqual((work / "gate.env").read_text(), "unset unset\n")

    def test_pre_commit_skips_the_gate_for_a_commit_touching_only_skip_paths(self):
        work = self.dir / "work"
        work.mkdir()
        consumer(work, config(gate={"command": "exit 1", "skip": ["*.md", "research/"]}), self.env, branch="park")
        for path in ("docs/guide.md", "research/data.txt", "notes.md", "café.md"):
            (work / path).parent.mkdir(exist_ok=True)
            (work / path).write_text("text\n")
        git("add", "docs", "research", "notes.md", "café.md", cwd=work)
        self.commit(work, "docs: add notes and research")
        (work / "code.txt").write_text("code\n")
        (work / "more.md").write_text("more\n")
        git("add", "code.txt", "more.md", cwd=work)
        refused = self.commit(work, "feat: add code", ok=False)
        self.assertIn("pre-commit: the gate `exit 1` failed", refused.stderr)
        git("commit", "-q", "--no-verify", "-m", "feat: add code", cwd=work)
        git("mv", "code.txt", "code.md", cwd=work)
        refused = self.commit(work, "docs: turn code into prose", ok=False)
        self.assertIn("pre-commit: the gate `exit 1` failed", refused.stderr)

    def lfs_consumer(self, lfs):
        work = self.dir / "work"
        work.mkdir()
        git("init", "-q", "--bare", "-b", "main", "remote.git", cwd=self.dir)
        consumer(work, config(lfs=lfs), self.env)
        git("remote", "add", "origin", self.dir / "remote.git", cwd=work)
        git("switch", "-q", "-c", "feature", cwd=work)
        git("commit", "-q", "--allow-empty", "-m", "feat: y", cwd=work)
        return work

    def test_hooks_and_the_guard_leave_no_bytecode_in_the_kit_copy(self):
        # Bytecode on and written in place, as a consumer's interpreter may have it.
        self.env = {k: v for k, v in self.env.items() if k != "PYTHONPYCACHEPREFIX"}
        work = self.lfs_consumer(lfs=True)
        (work / "code.txt").write_text("code\n")
        git("add", "code.txt", cwd=work)
        self.commit(work, "feat: add code")
        git("push", "-q", "origin", "feature", cwd=work, env=self.env)
        guard = run(work / ".agent-kit" / "bin" / "guard-git-command", "--cwd", work, "--", "git reset --hard",
                    cwd=work, env=self.env, check=False)
        self.assertEqual(guard.returncode, 2, guard.stderr)
        self.assertIn("git-lfs pre-push", lfs_log(self.dir))
        self.assertEqual([str(p.relative_to(work)) for p in (work / ".agent-kit").rglob("__pycache__")], [])

    def test_pre_push_refuses_input_it_cannot_read(self):
        work = self.lfs_consumer(lfs=False)
        result = run(work / ".agent-kit" / "hooks" / "pre-push", "origin", self.dir / "remote.git", cwd=work,
                     env=self.env, check=False, input="refs/heads/feature garbage\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("pre-push: cannot read pre-push input: refs/heads/feature garbage", result.stderr)

    def test_pre_push_pushes_without_git_lfs_when_git_lfs_is_off(self):
        work = self.lfs_consumer(lfs=False)
        env = dict(self.env, PATH=restricted_path(self.dir / "path"))
        self.assertIsNone(shutil.which("git-lfs", path=env["PATH"]))
        git("push", "-q", "origin", "feature", cwd=work, env=env)
        self.assertEqual(git("rev-parse", "feature", cwd=self.dir / "remote.git").stdout,
                         git("rev-parse", "feature", cwd=work).stdout)

    def test_pre_push_refuses_a_push_when_git_lfs_is_on_and_git_lfs_is_missing(self):
        work = self.lfs_consumer(lfs=True)
        env = dict(self.env, PATH=restricted_path(self.dir / "path"))
        result = git("push", "-q", "origin", "feature", cwd=work, env=env, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pre-push: git-lfs is missing", result.stderr)

    def test_worktree_add_runs_the_new_worktrees_own_post_checkout_and_none_before_the_kit(self):
        main = self.dir / "main"
        git("init", "-q", "-b", "main", main, cwd=self.dir)
        (main / "README.md").write_text("# project\n")
        git("add", "README.md", cwd=main)
        git("commit", "-q", "-m", "chore: start", cwd=main)
        before_kit = git("rev-parse", "HEAD", cwd=main).stdout.strip()
        take_kit(main, config(lfs=True))
        git("add", "-A", cwd=main)
        self.commit(main, "chore: take the agent kit", env=self.over)
        # Another kit commit's post-checkout: the kit's, logging the path of the copy that runs.
        git("switch", "-q", "-c", "other", cwd=main)
        hook = main / ".agent-kit" / "hooks" / "post-checkout"
        shebang, rest = hook.read_text().split("\n", 1)
        hook.write_text(f"{shebang}\nimport os; open(os.environ['KIT_TEST_HOOK_LOG'], 'a')"
                        f".write(os.path.realpath(__file__) + '\\n')\n{rest}")
        git("commit", "-q", "-am", "chore: take another kit commit", cwd=main)
        git("switch", "-q", "main", cwd=main, env=self.env)
        self.assertIn("git-lfs post-checkout", lfs_log(self.dir))

        hook_log = self.dir / "hooks.log"
        env = dict(self.env, KIT_TEST_HOOK_LOG=str(hook_log))
        (self.dir / "lfs.log").unlink()
        git("worktree", "add", "-q", "../other", "other", cwd=main, env=env)
        own = (self.dir / "other" / ".agent-kit" / "hooks" / "post-checkout").resolve()
        self.assertEqual(hook_log.read_text().split(), [str(own)])
        self.assertEqual(lfs_log(self.dir).count("git-lfs post-checkout"), 1)

        hook_log.unlink()
        (self.dir / "lfs.log").unlink()
        git("worktree", "add", "-q", "--detach", "../old", before_kit, cwd=main, env=env)
        self.assertTrue((self.dir / "old" / "README.md").is_file())
        self.assertFalse(hook_log.exists())
        self.assertEqual(lfs_log(self.dir), "")


if __name__ == "__main__":
    unittest.main()
