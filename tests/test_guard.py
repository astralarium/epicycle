"""`epc guard` verdicts on agent commands, by the checkout each targets."""

from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import resource
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from test_epicycle import git_reporting
from test_epicycle import guard_input
from test_layout import off_layout_worktrees

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
GITCONFIG = FIXTURES / "gitconfig"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import guard  # noqa: E402
from epicycle import harness  # noqa: E402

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


# The guard command the agent settings call.
HOOK = harness.GUARD
HEREDOC_COMMIT = """git commit -q -F - <<'EOF'
fix(app): keep the guard quiet

git commit --no-verify
git stash drop
EOF"""
SUBSTITUTED_COMMIT = """git commit -m "$(cat <<'EOF'
fix(app): keep the guard quiet

git stash clear
EOF
)\""""

# Blocked in every checkout.
BLOCKED_EVERYWHERE = [
    'git commit -m "a; b" --no-verify',
    'git commit -m "a | b" -n',
    'git commit -m "a && b" -n',
    "git commit -nm x",
    "git commit -anm x",
    "git push --no-verify origin epic/01-data",
    "git push upstream",
    "git push -u upstream HEAD:epic/01-data",
    "git push origin send/feat/x",
    "git push origin HEAD:refs/heads/send/feat/x",
    "git push origin feat/x:refs/epicycle/sent/0123abc",
    "git stash drop",
    "git stash clear",
    "git stash drop stash@{1}",
    "git stash drop 'stash@{9999}'",
    "git stash",
    "git stash pop",
    "git stash apply stash@{1}",
    'git stash push -m "wip"',
    "git stash -m wip",
    "git stash save wip",
    "git stash branch fix/x",
    "git stash create",
    "git stash -- list",
    "git stash -k -- show",
    "git stash -p list",
    "git stash -q list",
    "gh pr merge 12 --squash",
    "gh -R owner/repo pr merge",
    "gh pr view 12 --comments",
    "gh pr view -c 12",
    "gh issue view 7 --comments",
    "gh -R owner/repo issue view 7 -c",
    "gh pr checkout 12",
    "gh pr checkout -b fix/x 12",
    "gh co 12",
    "gh pr -R o/r view 12 -c",
    "gh issue -R o/r view 7 --comments",
    "gh pr -R o/r checkout 12",
    "gh pr ready 12",
    "gh pr create -t x -b y",
    "gh pr create --base main",
    'gh pr create --base main --title "pr merge"',
    "gh pr create -b --draft",
    "gh pr view 12 --comments --json comments",
    "gh pr view 12 --json title,comments",
    "gh pr view 12 --json=reviews",
    "gh issue view 3 --json latestReviews",
    # shell reading
    "(git commit -n)",
    "{ git commit -n; }",
    "env git commit -n",
    "env -i PATH=/usr/bin git commit -n",
    "time git stash drop",
    "timeout 60 git push --no-verify",
    "timeout -k 5 -s KILL 60 git commit -n",
    "gtimeout 5m git stash clear",
    "nohup git push --no-verify &",
    "command git stash drop",
    "if true; then git stash drop; fi",
    "for b in a; do git stash drop; done",
    "! git stash drop",
    "git status\ngit commit -n",
    "git status&&git commit -n",
    "git status;git stash drop",
    "git push origin epic/01-data \\\n  --no-verify",
    "git log | head; git commit -n",
    "/usr/bin/git commit -n",
    "> out git commit -n",
    "git commit 2>&1 -n",
    'cat <<< "x"\ngit commit -n',
    "echo $((1<<n))\ngit commit -n",
    "((x = 1 << n))\ngit commit -n",
    "cat <<'EOF'\nnotes\nEOF\ngit commit -n",
    "x=`git stash drop`",
    "x=$(git stash drop)",
    'local out="$(git stash drop)"',
    "out+=$(git commit -n)",
    "x+=1 git commit -n",
    'echo "$(git stash clear)"',
    "bash -c 'git stash drop'",
    "bash -c $'git status\\ngit stash drop'",
    'sh -c "git commit --no-verify"',
    "bash -ec 'git status; git stash drop'",
    "bash -o pipefail -c 'git stash drop'",
    "bash -O extglob -c 'git stash drop'",
    # hooks turned off for one command
    "git -c core.hooksPath=/dev/null commit -m x",
    "git -c core.hooksPath=.epicycle/hooks commit -m x",
    "git -c core.hooksPath= push",
    "git -c core.hooksPath=/dev/null revert -Xtheirs abc",
    "git -c core.hooksPath=/dev/null cherry-pick -Xtheirs abc",
    "git -c core.hookspath=/dev/null merge --ff-only main",
    "git -c hook.epc-pre-commit.enabled=false commit -m x",
    "git -c Hook.epc-pre-push.command=true push",
    "git -c user.name=x -c core.hooksPath=/dev/null checkout -b fix-x",
]

# Blocked in the primary checkout and a feature worktree; they pass in a task worktree.
BLOCKED_FAST_FORWARD = [
    "git checkout --force epic/02-x",
    "git switch -f epic/02-x",
    "git switch --discard-changes epic/02-x",
    "time git rebase main",
    "git status && git rebase main",
    "bash -c 'git rebase main'",
    "(git rebase main)",
    "git commit",
    "git rebase main",
    "git switch epic/02-x",
    "git switch -c epic/02-x",
    "git merge epic/02-x",
    "git merge --no-ff epic/02-x",
    "git pull origin main",
    "git switch -C main",
    'git commit -am "x"',
    'git commit -m "fix -n"',
    'git commit -m "-n"',
    'git commit -m "a; git commit -n"',
    'git commit --message "--no-verify"',
    "git commit -F msg.txt",
    HEREDOC_COMMIT,
    SUBSTITUTED_COMMIT,
    "git commit -F - <<EOF\nfix(app): keep the guard quiet\n\ngit stash drop\nEOF",
    'git commit -m "$(git log -1 --format=%s)"',
    "git commit -m 'see `git stash drop` and $(git stash drop)'",
    'git commit -m "see \\`git stash drop\\`"',
    "git merge main",
    "git switch -c epic/02-x main",
    "git switch --detach main",
    "git switch -",
    "git pull",
    "git pull --no-rebase origin main",
    "git pull --rebase=false",
    "git pull -s ours origin main",
    "git switch main",
    "git merge epic/01-x",
    "git commit -m x",
    "git rebase -i HEAD~3",
    "git pull --rebase origin main",
    "git pull -r",
    "git checkout -b epic/02-x main",
    "git checkout epic/02-x",
    "git checkout --detach main",
    "git checkout -",
    "git checkout main",
    "git checkout -b fix-x",
    "git checkout -bfix-x",
    "git checkout --orphan trunk",
    "git checkout -B main",
    'git checkout -b "$branch" main',
    "git checkout -b ${BRANCH} main",
]

# Pass in every checkout.
ALLOWED = [
    "git fetch upstream",
    "git push -u origin epic/01-data",
    "git push origin feat/send/x",
    "git push origin HEAD",
    "git push",
    "git push --dry-run origin epic/01-data",
    "git push origin main:epic/01-data",
    "git push origin HEAD:heads/epic/01-data",
    "git log --oneline | head",
    "git log --oneline 2>/dev/null | head -5",
    "git status # git commit -n",
    "git status >/dev/null 2>&1",
    "echo `git rev-parse HEAD`",
    "echo $((1<<4)) && git status",
    "n=$((1<<4)); x=$(git status)",
    "cat <<< 'git commit -n'",
    "cat <<'EOF'\ngit stash\nEOF",
    "git reset HEAD~1",
    "git reset --soft HEAD~1",
    "gh pr view 12",
    "gh pr view 12 --json title",
    "gh pr view 12 --json title,body",
    "gh pr create --draft -t x",
    'gh pr create -d -b "-d"',
    "gh pr create --dry-run -t x",
    "gh pr ready 12 --undo",
    "gh pr edit 12 --base main",
    "gh pr close 12",
    "gh issue close 3",
    "git worktree remove ../w",
    "git worktree remove --force ../w",
    "gh issue view 7",
    "gh issue view 7 --json body -q .body",
    "gh pr checkout --help",
    "gh pr diff 12",
    "git fetch",
    "git fetch origin main:refs/remotes/origin/main",
    "git pull --ff-only origin main",
    "git branch",
    "git branch -m epic/02-x",
    "git branch -m epic/02-x && git push origin HEAD",
    "git branch epic/02-x main",
    "git branch -c main epic/02-x",
    "git branch -d epic/01-old",
    "git branch -f epic/02-x main",
    "git branch --contains main",
    "git branch -u origin/main",
    "git update-ref refs/heads/epic/02-x HEAD",
    "git worktree add ../w epic/02-x",
    "git worktree add -b epic/02-x ../w main",
    "git worktree add --detach ../w main",
    "git worktree add ../main epic/02-x",
    "git worktree list",
    "git clean -n",
    "git clean -fd",
    "git reset --hard",
    "git checkout -f",
    "git checkout -- .",
    "git checkout :/",
    "git checkout '*'",
    "git checkout main *",
    "git restore .",
    "git stash list",
    "git stash list --oneline",
    "git stash show -p stash@{1}",
    "git stash -h",
    "git stash --help",
    "git restore docs/SPEC.md",
    "git restore --staged .",
    "git -c core.hooksPath=/dev/null status",
    "git restore --source=main docs/SPEC.md",
    "git checkout -- docs/SPEC.md",
    "git checkout main -- docs/SPEC.md",
    "git checkout -p main",
    "git checkout --patch HEAD~1",
    "git checkout main docs/SPEC.md",
    "git checkout main -- scripts",
    "git checkout -- -f",
    "git config user.name",
    "git config user.email dev@example.com",
    "git config pull.rebase",
    "git config pull.rebase false",
    "git config --unset pull.rebase",
    "timeout 60 git push origin HEAD",
    "command -v git",
    "git config core.hooksPath",
    "git config --get core.hooksPath",
    "git config get core.hooksPath",
    "git config --get-regexp hookspath",
    "git config --list --show-origin",
    "git config core.hooksPath .epicycle/hooks",
    "git config set core.hooksPath .epicycle/hooks",
    "env git push origin HEAD",
    "rm -rf build",
    "cat .epicycle/hooks/pre-push > /tmp/pre-push",
    "cat < .epicycle/hooks/pre-push",
    "sed -i '' 's/a/b/' docs/SPEC.md",
    "git show main:.epicycle/hooks/pre-push",
    "git diff main -- .epicycle/hooks",
    "echo x > notes.md 2>&1",
    "echo git stash",
    "cat .epicycle/kit/bin/epc .claude/settings.json",
    "cd build/scratch && git rm -q .epicycle/kit/bin/epc",
    # main: the remote's ruleset decides
    "git push origin main",
    "git push origin HEAD:refs/heads/main",
    "git worktree add ../w main",
    "git update-ref HEAD epic/01-data",
    "git branch -D main",
    "git update-ref refs/heads/main HEAD",
    "git push origin :epic/01-old",
    # the guard's rules
    "git merge --ff-only epic/02-x",
    "git pull --ff-only",
    "git merge --abort",
    "git merge --continue",
    "git rebase --continue",
    "git rebase --abort",
    "git commit -h",
    "git switch --help",
    "git branch --list fix",
    "git branch -vv",
    "git branch --show-current",
    "git branch -D fix-x",
    "git push origin task-notes",
    "git rebase --skip",
    "git rebase --edit-todo",
    "git rebase --show-current-patch",
    "git commit --dry-run",
    # branch names and task-branch pushes: epc feature start and pre-push hold them
    "git branch fix-x",
    "git branch fix-x main",
    "git branch -m fix-x",
    "git branch -m epic/01-data fix-x",
    "git branch -c fix-x",
    "git branch -C epic/01-data fix-x",
    "git branch -M main",
    "git branch -m main old-main",
    "git worktree add -b fix-x ../w",
    "git push origin task/epic/01-data/1",
    "git push -u origin task/epic/01-data/1",
    "git push origin +task/epic/01-data/1",
    "git push origin task/epic/01-data/1:epic/01-data",
    "git push origin refs/heads/task/epic/01-data/1",
    "git push --dry-run origin task/epic/01-data/1",
    "git push -n origin task/epic/01-data/1",
    'git branch "$b" main',
    "git branch `name` main",
    'git branch -m "$old" "$new"',
    'git worktree add -b "$BR" ../w main',
    "git pull --dry-run",
    # accepted misses
    "git checkout epic/02-x --",
    "git worktree add -B main ../w",
    "git worktree add -B fix-x ../w main",
    "git branch -f main HEAD",
    "git branch --force fix-x",
    "git branch -f main origin/main",
    "git push origin HEAD:task/epic/01-data/1",
    "git push --all origin",
    "git push --mirror origin",
    "git push --branches origin",
    # left to pre-push, or harmless in a task worktree
    "git push --force",
    "git push -f origin HEAD",
    "git push origin +epic/01-data",
    "git config pull.rebase true",
    "git config core.hooksPath /dev/null",
]

# (want, checkout, command): 2 blocked, 0 allowed.
EXPECTED = (
    [(2, where, command) for command in BLOCKED_EVERYWHERE for where in ("main", "feature", "task")]
    + [(2, where, command) for command in BLOCKED_FAST_FORWARD for where in ("main", "feature")]
    + [(0, "task", command) for command in BLOCKED_FAST_FORWARD]
    + [(0, where, command) for command in ALLOWED for where in ("main", "feature", "task")]
)

# The cases the hook command judges: a stride through each list, in each checkout.
SAMPLE_COMMANDS = set(BLOCKED_EVERYWHERE[::20] + BLOCKED_FAST_FORWARD[::18] + ALLOWED[::30])
SAMPLE = [case for case in EXPECTED if case[2] in SAMPLE_COMMANDS]

# (sentence, hook input): the guard blocks what it cannot read.
FAILS_CLOSED = [
    ("the guard blocks a payload that is not JSON", "not json"),
    ("the guard blocks a payload that is not an object", "[]"),
    ("the guard blocks a command that is not a string", json.dumps({"tool_input": {"command": 5}})),
    (
        "the guard blocks a command that is a list",
        json.dumps({"tool_input": {"command": ["git", "commit", "-n"]}}),
    ),
    (
        "the guard blocks a payload without a command",
        json.dumps({"cwd": "/", "tool_input": {"cmd": "git commit -n"}}),
    ),
    (
        "the guard blocks a payload without tool_input",
        json.dumps({"cwd": "/", "command": "git commit -n"}),
    ),
    ("the guard blocks a null tool_input", json.dumps({"cwd": "/", "tool_input": None})),
    (
        "the guard blocks a tool_input that is a string",
        json.dumps({"cwd": "/", "tool_input": "git commit -n"}),
    ),
    (
        "the guard blocks a cwd that is not a string",
        json.dumps({"cwd": 5, "tool_input": {"command": "git status"}}),
    ),
    (
        "the guard blocks an empty cwd",
        json.dumps({"cwd": "", "tool_input": {"command": "git status"}}),
    ),
]


def run(
    *args: object,
    cwd: str | Path,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(a) for a in args], cwd=cwd, env=env or ENV, capture_output=True, text=True, input=input
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"{' '.join(map(str, args))} exited {result.returncode}:\n{result.stdout}{result.stderr}"
        )
    return result


def git(*args: object, cwd: str | Path) -> str:
    return run("git", *args, cwd=cwd).stdout.strip()


def judged(command: str, cwd: str | Path) -> subprocess.CompletedProcess[str]:
    """The verdict of this process."""
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        status = guard.main([], io.BytesIO(guard_input(command, cwd).encode()))
    return subprocess.CompletedProcess(["epc", "guard"], status, "", stderr.getvalue())


def judged_in_bash(command: str, cwd: str | Path) -> subprocess.CompletedProcess[str]:
    return judged(f"bash -lc {shlex.quote(command)}", cwd)


def claude(
    session: Path, command: str, cwd: str | Path, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return run(
        "sh",
        "-c",
        HOOK,
        cwd=session,
        input=guard_input(command, cwd),
        env=dict(env or ENV, CLAUDE_PROJECT_DIR=str(session)),
        check=False,
    )


def epc_guard(
    command: str, cwd: str | Path, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return run("epc", "guard", cwd=ROOT, env=env, input=guard_input(command, cwd), check=False)


def wrong_verdicts(
    cases: Sequence[tuple[int, str, str]],
    verdict: Callable[[str, Path], subprocess.CompletedProcess[str]],
    processes: bool = False,
) -> list[str]:
    """A line per case whose exit differs from the expected 2 (blocked) or 0 (allowed);
    processes runs the verdicts as parallel processes."""

    def judge(case: tuple[int, str, str]) -> subprocess.CompletedProcess[str]:
        return verdict(case[2], PLACES[case[1]])

    if processes:
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(judge, cases))
    else:
        results = list(map(judge, cases))
    out = []
    for (want, where, command), result in zip(cases, results):
        if result.returncode != want:
            out.append(
                f"({where}) expected {'blocked' if want == 2 else 'allowed'}, exit {result.returncode}: "
                f"{command!r}\n     {result.stderr.strip()}"
            )
    return out


def peer(primary: Path, folder: Path, rev: str = "HEAD") -> Path:
    git(
        "worktree",
        "add",
        "-q",
        "--detach",
        "--lock",
        "--reason",
        "epicycle peer",
        folder,
        rev,
        cwd=primary,
    )
    return folder


# setUpModule's folder, checkouts and environment patch.
ENVIRON: mock._patch_dict
TMP: Path
WS: Path
MAIN: Path
LIB: Path
FEATURE: Path
TASK: Path
FEATURE_PEER: Path
TASK_PEER: Path
PLAIN: Path
PLACES: dict[str, Path]
BARE: Path
SITE: Path


def setUpModule() -> None:
    global \
        ENVIRON, \
        TMP, \
        WS, \
        MAIN, \
        FEATURE, \
        TASK, \
        FEATURE_PEER, \
        TASK_PEER, \
        LIB, \
        PLAIN, \
        PLACES, \
        BARE, \
        SITE
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-guard.")).resolve()
    WS = TMP / "ws"
    MAIN, LIB = WS / "main" / "app", WS / "main" / "lib"
    FEATURE, FEATURE_PEER = WS / "epic-01-data" / "app", WS / "epic-01-data" / "lib"
    TASK, TASK_PEER = (
        WS / ".tasks" / "epic-01-data" / "1" / "app",
        WS / ".tasks" / "epic-01-data" / "1" / "lib",
    )
    PLAIN = TMP / "plain"
    PLACES = {"main": MAIN, "feature": FEATURE, "task": TASK, "plain": PLAIN, "ws": WS}
    WS.mkdir()
    (WS / "epicycle.json").write_text(
        json.dumps(
            {
                "repos": {
                    repo: {"remotes": {"origin": f"https://example.invalid/{repo}.git"}}
                    for repo in ("app", "lib")
                },
                "agent": {"app": 1, "key": "app.pem"},
            }
        )
    )
    BARE, SITE = TMP / "bare", TMP / "bare" / "main" / "site"
    BARE.mkdir()
    (BARE / "epicycle.json").write_text(
        json.dumps({"repos": {"site": {"remotes": {"origin": "https://example.invalid/site.git"}}}})
    )
    git("init", "-q", "-b", "main", SITE, cwd=TMP)
    for primary in (MAIN, LIB):
        git("init", "-q", "-b", "main", primary, cwd=TMP)
        git("commit", "-q", "--allow-empty", "-m", "chore: start", cwd=primary)
    git("worktree", "add", "-q", "-b", "epic/01-data", FEATURE, cwd=MAIN)
    git("worktree", "add", "-q", "-b", "task/epic/01-data/1", TASK, "epic/01-data", cwd=MAIN)
    peer(LIB, FEATURE_PEER)
    peer(LIB, TASK_PEER)
    git("init", "-q", "-b", "main", PLAIN, cwd=TMP)
    # An .epicycle folder makes a checkout no workspace.
    (PLAIN / ".epicycle").mkdir()
    tools = TMP / "bin"
    tools.mkdir()
    (tools / "epc").write_text(f'#!/bin/sh\nexec {shlex.quote(str(ROOT / "bin" / "epc"))} "$@"\n')
    (tools / "epc").chmod(0o755)
    ENV["PATH"] = f"{tools}{os.pathsep}{ENV['PATH']}"
    # The in-process guard reads the hook's environment.
    ENVIRON = mock.patch.dict(os.environ, ENV, clear=True)
    ENVIRON.start()


def tearDownModule() -> None:
    ENVIRON.stop()
    shutil.rmtree(TMP)


class VerdictTest(unittest.TestCase):
    def assert_no_failures(self, failures: list[str]) -> None:
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_case_keeps_its_verdict_for_a_claude_code_payload(self) -> None:
        self.assert_no_failures(wrong_verdicts(EXPECTED, judged))

    def test_every_case_keeps_its_verdict_wrapped_in_bash_lc(self) -> None:
        self.assert_no_failures(wrong_verdicts(EXPECTED, judged_in_bash))

    def test_the_hook_command_keeps_a_samples_verdicts_as_claude_code_runs_it_from_the_workspace_root_and_from_a_feature_worktree(
        self,
    ) -> None:
        for session in (WS, FEATURE):
            with self.subTest(session=str(session.relative_to(TMP))):
                self.assert_no_failures(
                    wrong_verdicts(
                        SAMPLE, lambda command, cwd: claude(session, command, cwd), processes=True
                    )
                )

    def test_epc_guard_judges_a_command_with_a_git_below_the_floor_on_path(self) -> None:
        env = git_reporting(TMP / "old-git", ENV)
        self.assertEqual(run("git", "--version", cwd=TMP, env=env).stdout, "git version 2.53.0\n")
        self.assertEqual(epc_guard("git rebase main", MAIN, env).returncode, 2)
        self.assertEqual(epc_guard("git rebase main", TASK, env).returncode, 0)

    def test_a_block_names_the_reason_and_the_guard_on_stderr(self) -> None:
        result = claude(WS, "git commit -m x", MAIN)
        self.assertEqual(result.returncode, 2)
        self.assertIn("epc guard", result.stderr)
        self.assertIn("run `epc task start <task>`", result.stderr)


class RuleTest(unittest.TestCase):
    def assert_verdicts(self, cases: Sequence[tuple[int, str, Path]]) -> None:
        for want, command, cwd in cases:
            with self.subTest(command=command, cwd=str(cwd.relative_to(TMP))):
                self.assertEqual(judged(command, cwd).returncode, want, command)

    def checkouts(self) -> tuple[Path, ...]:
        return (MAIN, FEATURE, TASK, FEATURE_PEER, TASK_PEER, LIB)

    def test_the_guard_passes_git_push_u_origin_head_in_a_task_worktree(self) -> None:
        self.assert_verdicts([(0, "git push -u origin HEAD", TASK)])

    def test_the_guard_passes_git_branch_fix_x_git_switch_c_fix_x_in_a_task_worktree_and_git_worktree_add_b_fix_x(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in ("git branch fix-x", "git worktree add -b fix-x ../w")
            ]
            + [(0, "git switch -c fix-x", TASK), (0, "git switch --orphan trunk", TASK)]
        )

    def test_pushd_into_a_task_worktree_from_the_primary_checkout_passes_a_commit(self) -> None:
        self.assert_verdicts(
            [
                (0, "pushd ../../.tasks/epic-01-data/1/app && git commit -m x && popd", MAIN),
                (0, f"pushd {TASK}; git rebase main; popd", MAIN),
                (
                    2,
                    "pushd ../../.tasks/epic-01-data/1/app && git commit -m x && popd && git commit -m y",
                    MAIN,
                ),
                (2, "popd; git rebase main", MAIN),
                (2, f"(pushd {TASK}); git commit -m x", MAIN),
                (0, 'pushd "$wt" && git commit -m x', MAIN),
                (0, f"pushd {PLAIN}; git stash; popd", MAIN),
                (0, f"cd {PLAIN}; git stash", MAIN),
                (2, "pushd ../../.tasks/epic-01-data/1/app && git commit -n -m x", MAIN),
            ]
        )

    def test_the_guard_blocks_exec_git_stash_and_exec_a_x_git_stash_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, command, MAIN)
                for command in (
                    "exec git stash",
                    "exec -a x git stash",
                    "exec -cl git stash",
                    "exec -cla x git stash",
                    "exec -ax git stash",
                    "exec -- git stash",
                )
            ]
        )

    def test_the_guard_passes_git_dir_and_git_work_tree_prefixed_git_commit_in_the_primary_checkout_and_git_dir_prefixed_git_stash_there(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, "GIT_DIR=/tmp/x/.git git commit -m x", MAIN),
                (0, "GIT_WORK_TREE=. git commit -m x", MAIN),
                (0, "GIT_DIR=/tmp/x/.git git stash", MAIN),
                (2, "GIT_DIR=/tmp/x/.git true; git commit -m x", MAIN),
            ]
        )

    def test_the_guard_passes_env_git_dir_prefixed_git_commit_in_the_primary_checkout(self) -> None:
        self.assert_verdicts(
            [
                (0, "env GIT_DIR=/tmp/x/.git git commit -m x", MAIN),
                (0, "env -i GIT_WORK_TREE=. git rebase main", MAIN),
            ]
        )

    def test_the_guard_passes_git_init_scratch_then_cd_scratch_then_git_commit_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, "git init scratch && cd scratch && git commit -m x", MAIN),
                (0, "git init -b main scratch && cd scratch/src && git rebase main", MAIN),
                (0, "git init -q scratch && git -C scratch commit -m x", MAIN),
            ]
        )

    def test_the_guard_passes_mkdir_s_then_cd_s_then_git_init_then_git_commit_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts([(0, "mkdir s && cd s && git init && git commit -m x", MAIN)])

    def test_the_guard_blocks_git_init_scratch_then_git_commit_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, "git init scratch && git commit -m x", MAIN),
                (2, "git init scratch-x && cd scratch && git commit -m x", MAIN),
                (2, "git commit -m x; git init scratch", MAIN),
            ]
        )

    def test_the_guard_blocks_git_init_dot_then_git_rebase_in_the_primary_checkout(
        self,
    ) -> None:
        (MAIN / "docs").mkdir(exist_ok=True)
        self.assert_verdicts(
            [
                (2, "git init . && git rebase main", MAIN),
                (2, "git init -q && git rebase main", MAIN),
                (2, "git init .. && git commit -m x", MAIN / "docs"),
                (2, "git init .. && git commit -m x", MAIN),
                (0, "git init docs/scratch && cd docs/scratch && git commit -m x", MAIN),
            ]
        )

    def test_the_guard_blocks_gh_pr_merge_3_body_h(self) -> None:
        self.assert_verdicts(
            [
                (2, "gh pr merge 3 --body -h", MAIN),
                (2, "gh pr merge 3 -b -h", MAIN),
                (2, "gh pr merge 3 --subject --help", MAIN),
                (2, "gh pr merge 3 -t -h", MAIN),
            ]
        )

    def test_the_guard_passes_gh_help_pr_merge_1_and_git_h_stash(self) -> None:
        self.assert_verdicts(
            [
                (0, "gh --help pr merge 1", MAIN),
                (0, "git -h stash", MAIN),
                (0, "git --help commit", MAIN),
            ]
        )

    def test_the_guard_passes_gh_pr_merge_help_gh_pr_merge_h_and_git_stash_help(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (MAIN, TASK)
                for command in (
                    "gh pr merge --help",
                    "gh pr merge -h",
                    "git stash --help",
                    "git commit -n --help",
                    "git rebase main -h",
                )
            ]
        )

    def test_the_guard_judges_a_command_holding_a_quoted_word_of_2_mb_in_under_two_seconds_of_cpu_time(
        self,
    ) -> None:
        def cpu() -> float:
            """User and system seconds of this process, which runs the guard, and its children."""
            return sum(
                usage.ru_utime + usage.ru_stime
                for usage in map(
                    resource.getrusage, (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
                )
            )

        word = "x" * 2_000_000
        for command in (
            f'git commit -m "{word}"',
            f"git commit -m '{word}'",
            f"git commit -m {word}",
            f'git commit -m "$(echo {word})"',
        ):
            with self.subTest(command=command[:20]):
                start = cpu()
                result = judged(command, TASK)
                self.assertLess(cpu() - start, 2)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_git_commit_and_git_rebase_are_blocked_in_the_primary_checkout_and_in_a_feature_worktree_and_pass_in_a_task_worktree(
        self,
    ) -> None:
        commands = ("git commit -m x", "git rebase main")
        self.assert_verdicts(
            [(2, command, cwd) for command in commands for cwd in (MAIN, FEATURE)]
            + [(0, command, TASK) for command in commands]
        )

    def test_git_switch_with_c_and_a_slashed_name_too_is_blocked_in_the_primary_checkout_and_in_a_feature_worktree(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, command, cwd)
                for command in ("git switch fix/x", "git switch -c fix/x")
                for cwd in (MAIN, FEATURE)
            ]
        )

    def test_git_merge_ff_only_and_git_pull_ff_only_pass_in_the_primary_checkout_and_in_a_feature_worktree_git_merge_and_git_pull_without_ff_only_are_blocked_there(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (want, command, cwd)
                for cwd in (MAIN, FEATURE)
                for want, command in (
                    (0, "git merge --ff-only task/epic/01-data/1"),
                    (0, "git pull --ff-only"),
                    (2, "git merge task/epic/01-data/1"),
                    (2, "git pull"),
                )
            ]
        )

    def test_git_merge_abort_and_git_rebase_continue_pass_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, "git merge --abort", MAIN),
                (0, "git rebase --continue", MAIN),
            ]
        )

    def test_git_commit_is_blocked_in_a_peer_of_a_feature_folder_and_of_a_task_folder_and_passes_in_the_task_worktree_beside_that_peer(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, "git commit -m x", FEATURE_PEER),
                (2, "git commit -m x", TASK_PEER),
                (0, "git commit -m x", TASK),
            ]
        )

    def test_the_guard_tells_a_peer_by_its_lock_in_a_task_folder(self) -> None:
        folder = WS / ".tasks" / "epic-01-data" / "2"
        git("worktree", "add", "-q", "--detach", folder / "lib", cwd=LIB)
        self.assertEqual(judged("git commit -m x", folder / "lib").returncode, 0)
        git("worktree", "lock", "--reason", "another reason", folder / "lib", cwd=LIB)
        self.assertEqual(judged("git commit -m x", folder / "lib").returncode, 0)
        git("worktree", "unlock", folder / "lib", cwd=LIB)
        git("worktree", "lock", "--reason", "epicycle peer", folder / "lib", cwd=LIB)
        self.assertEqual(judged("git commit -m x", folder / "lib").returncode, 2)

    def test_git_commit_is_blocked_in_a_feature_worktree_an_agent_detached_which_stays_a_feature(
        self,
    ) -> None:
        detached = WS / "fix/detached" / "app"
        git("worktree", "add", "-q", "-b", "fix/detached", detached, cwd=MAIN)
        git("checkout", "-q", "--detach", cwd=detached)
        self.assertEqual(judged("git commit -m x", detached).returncode, 2)

    def test_git_commit_passes_in_a_linked_worktree_outside_a_workspace(self) -> None:
        outside = TMP / "outside-worktree"
        git("worktree", "add", "-q", "-b", "fix/outside", outside, cwd=MAIN)
        self.assertEqual(judged("git commit -m x", outside).returncode, 0)
        self.assertEqual(judged("git rebase main", outside).returncode, 0)
        self.assertEqual(judged("git commit -n -m x", outside).returncode, 2)

    def test_git_c_a_feature_worktree_merge_ff_only_from_a_task_worktree_passes(self) -> None:
        self.assertEqual(
            judged(f"git -C {FEATURE} merge --ff-only task/epic/01-data/1", TASK).returncode, 0
        )
        self.assertEqual(judged(f"git -C {FEATURE} merge task/epic/01-data/1", TASK).returncode, 2)

    def test_the_rules_hold_in_a_several_repo_workspaces_checkouts(self) -> None:
        feature, task = WS / "fix/lib" / "lib", WS / ".tasks" / "fix/lib" / "1" / "lib"
        git("worktree", "add", "-q", "-b", "fix/lib", feature, cwd=LIB)
        git("worktree", "add", "-q", "-b", "task/fix/lib/1", task, "fix/lib", cwd=LIB)
        peer(MAIN, WS / ".tasks" / "fix/lib" / "1" / "app")
        self.assert_verdicts(
            [
                (2, "git commit -m x", LIB),
                (2, "git commit -m x", feature),
                (2, "git rebase main", feature),
                (0, "git commit -m x", task),
                (0, "git rebase main", task),
                (2, "git commit -m x", WS / ".tasks" / "fix/lib" / "1" / "app"),
                (2, "git commit -n -m x", task),
                (2, "git stash", task),
            ]
        )

    def test_a_stash_message_naming_list_or_show_is_blocked(self) -> None:
        self.assert_verdicts(
            [(2, "git stash -m list", MAIN), (2, "git stash --message show", TASK)]
        )

    def test_gh_pr_merge_is_blocked_in_every_checkout(self) -> None:
        self.assert_verdicts(
            [
                (2, "gh pr merge 12", MAIN),
                (2, "gh pr merge 12", TASK),
                (2, "gh pr -b x merge 12", MAIN),
            ]
        )

    def test_the_guard_blocks_git_commit_n_git_stash_and_gh_pr_merge_run_through_epc_lock(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "epc lock -- git commit -n -m x",
                    "epc lock -- git stash",
                    "epc lock -- gh pr merge 12",
                    "env X=1 epc lock -- timeout 60 git commit --no-verify -m x",
                    "bin/epc lock -- git stash",
                )
            ]
        )

    def test_the_guard_reads_past_epc_locks_options_to_the_command_after_dashdash(self) -> None:
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "epc lock --wait 5 -- git commit -n -m x",
                    "epc lock -x -- gh pr merge 12 -- --",
                )
            ]
        )

    def test_the_guard_passes_a_plain_git_commit_and_a_check_script_run_through_epc_lock(
        self,
    ) -> None:
        self.assert_verdicts(
            [(0, "epc lock -- ./check", cwd) for cwd in self.checkouts()]
            + [
                (0, "epc lock -- git commit -m x", TASK),
                (0, "epc lock -- ./check --full", MAIN),
                (2, "epc lock -- git commit -m x", MAIN),
            ]
        )

    def test_the_guard_passes_epc_lock_h(self) -> None:
        self.assert_verdicts([(0, "epc lock -h", cwd) for cwd in self.checkouts()])

    def assert_blocked_naming(self, command: str, cwd: Path, *named: str) -> None:
        result = judged(command, cwd)
        self.assertEqual(result.returncode, 2, command)
        for value in named:
            self.assertIn(value, result.stderr)

    def test_the_guard_blocks_gh_pr_comment_gh_issue_edit_gh_api_x_post_gh_api_with_a_field_and_gh_api_graphql_with_a_mutation_in_a_workspace_without_an_app_naming_epc_agent_setup(
        self,
    ) -> None:
        for command, named in (
            ("gh pr comment 3 -b hi", "gh pr comment"),
            ("gh pr revert 1", "gh pr revert"),
            ("gh release delete-asset v1 a.zip", "gh release delete-asset"),
            ("gh issue edit 3 --title x", "gh issue edit"),
            ("gh -R o/r issue close 3", "gh issue close"),
            ("gh api -X POST repos/o/r/issues", "gh api -X POST"),
            ("gh api repos/o/r/issues --method=patch", "gh api -X PATCH"),
            ("gh api repos/o/r/issues -f title=x", "gh api -f"),
            ("gh api repos/o/r/labels --input labels.json", "gh api --input"),
            (
                "gh api graphql -f query='mutation { closeIssue(input: {}) { clientMutationId } }'",
                "gh api graphql mutation",
            ),
            ("gh api graphql -f query='query { a } mutation { b }'", "gh api graphql mutation"),
            ("gh api graphql -f query='# note\n  mutation M { b }'", "gh api graphql mutation"),
            ("gh pr create --draft -t x", "gh pr create"),
            ("gh run rerun 9", "gh run rerun"),
            ("gh workflow run ci", "gh workflow run"),
            ("gh repo fork o/r", "gh repo fork"),
            ("gh secret set TOKEN", "gh secret set"),
            ("gh release upload v1 a.tgz", "gh release upload"),
            ("gh api graphql -F query=@m.graphql", "gh api graphql"),
            ("gh api graphql --input m.json", "gh api graphql"),
            ("gh project item-add 3 --owner o --url u", "gh project may"),
            ("gh label clone o/r", "gh label may"),
            ("gh repo deploy-key add key.pub", "gh repo may"),
            ("gh ssh-key add key.pub", "gh ssh-key may"),
            ("gh codespace ports", "gh codespace may"),
            ("gh cs create -R o/r", "gh codespace create"),
            ("gh extension-command --config x.yml", "gh extension-command may"),
            (
                "gh api graphql -f query=\"$(cat <<'EOF'\nmutation { a }\nEOF\n)\"",
                "gh api graphql mutation",
            ),
            ('cd "$T" && gh pr comment 3 -b hi', "gh pr comment"),
            (f"cd {PLAIN} && gh pr comment 3 -b hi", "gh pr comment"),
        ):
            for cwd in (SITE, BARE):
                with self.subTest(command=command, cwd=cwd.name):
                    result = judged(command, cwd)
                    self.assertEqual(result.returncode, 2, command)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertIn(
                        f"Blocked by epc guard: {named} ",
                        result.stderr,
                    )
                    self.assertIn(
                        "; ask the user to run `epc agent setup`",
                        result.stderr,
                    )

    def test_the_guard_passes_gh_pr_view_gh_issue_list_gh_api_get_gh_api_x_get_with_fields_gh_api_graphql_with_a_query_gh_search_gh_run_watch_gh_run_download_gh_release_download_gh_repo_clone_gh_browse_and_gh_auth_status_in_a_workspace_without_an_app(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (SITE, BARE)
                for command in (
                    "gh pr view 12",
                    "gh issue list",
                    "gh api repos/o/r/pulls",
                    "gh api -X GET search/issues -f q=x",
                    "gh api --method get repos/o/r/issues -F per_page=5",
                    "gh api graphql -f query='query { viewer { login } }'",
                    "gh api graphql -f query='query { search(query: \"mutation\", type: ISSUE, first: 1) { issueCount } }'",
                    "gh api graphql -f query='# mutation\nquery { viewer { login } }'",
                    "gh search issues x",
                    "gh run watch 9",
                    "gh run download 9",
                    "gh release download v1",
                    "gh repo clone o/r",
                    "gh browse 12",
                    "gh auth status",
                    "gh config set editor vim",
                    "gh pr checks 12",
                    "gh pr diff 12",
                    'gh api graphql -f query="$(cat q.graphql)"',
                    "gh api graphql -f query=\"$(cat <<'EOF'\nquery { mutation }\nEOF\n)\"",
                    "gh project item-list 3 --owner o",
                    "gh label list",
                    "gh repo deploy-key list",
                    "gh repo set-default o/r",
                    "gh ruleset check main",
                    "gh rs check main",
                    "gh at verify x -o o",
                    "gh cs logs -c x",
                    "gh skills search x",
                    "gh skills install o/r",
                    "gh ext install o/gh-x",
                    "gh ssh-key list",
                    "gh codespace list",
                    "gh variable get NAME",
                    "gh release verify v1",
                    "gh attestation verify a.zip --owner o",
                    "gh extension install o/gh-x",
                    "gh alias set x 'pr list'",
                    "gh help pr",
                    "gh completion -s zsh",
                    "gh --version",
                    "gh project",
                    "gh label clone --help",
                )
            ]
        )

    def test_the_guard_blocks_gh_repo_edit_h_url_in_a_workspace_without_an_app(self) -> None:
        for command, named in (
            ("gh repo edit -h https://example.com", "gh repo edit"),
            ("gh repo create x -h https://example.com", "gh repo create"),
            ("gh repo new x -h https://example.com", "gh repo new"),
            ("gh repo -R o/r edit -h https://example.com", "gh repo edit"),
        ):
            for cwd in (SITE, BARE):
                with self.subTest(command=command, cwd=cwd.name):
                    self.assert_blocked_naming(command, cwd, f"{named} writes to the host")
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (SITE, BARE)
                for command in ("gh repo edit --help", "gh pr comment -h", "gh repo view -h")
            ]
        )

    def test_the_guard_passes_a_gh_write_in_a_workspace_with_an_app(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (*self.checkouts(), WS)
                for command in (
                    "gh pr comment 3 -b hi",
                    "gh issue edit 3 --title x",
                    "gh api -X POST repos/o/r/issues",
                    "gh api graphql -f query='mutation { x }'",
                    "gh workflow run ci",
                    "gh api graphql -F query=@m.graphql",
                    "gh project item-add 3 --owner o --url u",
                    "gh label clone o/r",
                )
            ]
            + [
                (0, command, cwd)
                for cwd in (MAIN, TASK)
                for command in (
                    'cd "$D" && gh pr comment 3 -b hi',
                    "GIT_DIR=x gh pr comment 3 -b hi",
                )
            ]
        )
        config = TMP / "config"
        (config / "epicycle").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, config)
        (config / "epicycle" / "agent.json").write_text(json.dumps({"app": 1, "key": "app.pem"}))
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config)}):
            self.assert_verdicts([(0, "gh pr comment 3 -b hi", cwd) for cwd in (SITE, BARE)])

    def test_the_guard_blocks_gh_pr_view_comments_and_names_epc_pr_view(self) -> None:
        for cwd in self.checkouts():
            self.assert_blocked_naming("gh pr view 12 --comments", cwd, "run `epc pr view <pr>`")

    def test_the_guard_blocks_gh_issue_view_c_and_names_epc_issue_view(self) -> None:
        for cwd in self.checkouts():
            self.assert_blocked_naming("gh issue view 7 -c", cwd, "run `epc issue view <issue>`")

    def test_the_guards_blocks_of_gh_pr_view_comments_and_gh_issue_view_comments_name_the_trust_levels(
        self,
    ) -> None:
        for command in ("gh pr view 12 --comments", "gh issue view 7 --comments"):
            with self.subTest(command=command):
                self.assert_blocked_naming(command, MAIN, "core", "team", "community")

    def test_the_guards_refusal_of_git_merge_and_git_pull_in_a_feature_worktree_names_epc_feature_merge(
        self,
    ) -> None:
        for command in ("git merge main", "git pull origin main"):
            self.assert_blocked_naming(command, FEATURE, "epc feature merge <feature> [<base>]")

    def test_the_guard_blocks_git_checkout_main_git_checkout_dash_git_checkout_b_fix_x_and_git_checkout_detach_in_the_primary_checkout_and_a_feature_worktree_naming_epc_feature_start_branch(
        self,
    ) -> None:
        for cwd in (MAIN, FEATURE):
            for command in (
                "git checkout main",
                "git checkout -",
                "git checkout -b fix/x",
                "git checkout --detach",
            ):
                with self.subTest(command=command, cwd=str(cwd.relative_to(TMP))):
                    self.assert_blocked_naming(command, cwd, " changes the branch")
                    self.assert_blocked_naming(
                        command, cwd, "; run `epc feature start <branch> --title <title>`"
                    )
        hint = "meant a path, put `--` before it"
        self.assert_blocked_naming("git checkout notes.md", MAIN, hint)
        self.assertNotIn(hint, judged("git checkout -b fix/x", MAIN).stderr)

    def test_the_guard_blocks_git_switch_main_and_git_checkout_main_in_a_peer_naming_epc_feature_start_branch_repo_repo(
        self,
    ) -> None:
        for peer in (FEATURE_PEER, TASK_PEER):
            for command in (
                "git switch main",
                "git checkout main",
                "git checkout -b fix/x",
                "git checkout --detach",
                "git checkout -",
            ):
                with self.subTest(command=command, cwd=str(peer.relative_to(TMP))):
                    self.assert_blocked_naming(
                        command,
                        peer,
                        " in a peer ",
                        "; run `epc feature start <branch> --repo <repo> --title <title>`",
                    )

    def test_the_guard_passes_git_checkout_main_in_a_task_worktree(self) -> None:
        self.assert_verdicts([(0, "git checkout main", TASK), (0, "git checkout -b fix/x", TASK)])

    def test_the_guard_passes_git_checkout_readme_git_checkout_dashdash_main_git_checkout_head_file_and_git_checkout_p_in_the_primary_checkout(
        self,
    ) -> None:
        (MAIN / "README.md").write_text("readme\n")
        self.assert_verdicts(
            [
                (0, command, MAIN)
                for command in (
                    "git checkout README.md",
                    "git checkout -- main",
                    "git checkout HEAD file",
                    "git checkout -p",
                )
            ]
            + [(0, "cd .. && git checkout app/README.md", MAIN)]
        )

    def test_the_guard_blocks_gh_pr_ready_12(self) -> None:
        self.assert_blocked_naming(
            "gh pr ready 12",
            TASK,
            "run `epc pr ready <pr>`",
        )

    def test_the_guard_blocks_the_proxys_route_that_marks_a_pr_ready(self) -> None:
        route = "repos/o/r/pulls/12/ccr"
        self.assert_blocked_naming(
            f"gh api -X POST {route}/ready_for_review", TASK, "run `epc pr ready <pr>`"
        )
        self.assert_blocked_naming(
            f"gh api -X POST '{route}/ready_for_review?x=1'", TASK, "run `epc pr ready <pr>`"
        )
        call = "markPullRequestReadyForReview(input: {}) { clientMutationId }"
        self.assert_blocked_naming(
            f"gh api graphql -f query='mutation {{ {call} }}'", TASK, "run `epc pr ready <pr>`"
        )
        self.assert_verdicts(
            [
                (0, f"gh api -X POST {route}/convert_to_draft", TASK),
                (
                    0,
                    "gh api graphql -f query='mutation { convertPullRequestToDraft(input: {}) { x } }'",
                    TASK,
                ),
            ]
        )

    def test_the_guard_passes_the_api_requests_that_close_reopen_and_retitle(self) -> None:
        self.assert_verdicts(
            [
                (0, f"gh api -X PATCH repos/o/r/{request}", cwd)
                for cwd in self.checkouts()
                for request in (
                    "issues/3 -f state=closed",
                    "issues/3 -f state=open",
                    "issues/3 -f title='`feat/x`: <summary>'",
                    "pulls/12 -f state=closed",
                    "pulls/12 -f state=open",
                )
            ]
        )

    def test_the_guard_blocks_the_api_requests_that_merge_or_approve_a_pr_and_passes_their_reads(
        self,
    ) -> None:
        pull = "repos/o/r/pulls/12"
        for command, reason in (
            (f"gh api -X PUT {pull}/merge", "merges a pull request; only the user "),
            (f"gh api --method=put /{pull}/merge -f merge_method=squash", "merges a pull request"),
            (f"gh api -X PUT '{pull}/merge?merge_method=squash'", "merges a pull request"),
            (
                "gh api graphql -f id=x -f query='mutation($id: ID!) {"
                " mergePullRequest(input: {pullRequestId: $id}) { clientMutationId } }'",
                "gh api mergePullRequest merges a pull request; only the user ",
            ),
            (
                "gh api graphql -F query='mutation{a:enablePullRequestAutoMerge(input:{}){x}}'",
                "merges a pull request",
            ),
            (
                "gh api graphql -f query=\"$(cat <<'EOF'\n"
                'mutation { enqueuePullRequest(input: {}) { x } }\nEOF\n)"',
                "merges a pull request",
            ),
            (f"gh api {pull}/reviews -f event=APPROVE", "approves a pull request; only the user "),
            (f"gh api -X POST {pull}/reviews/7/events -F event=APPROVE", "approves a pull request"),
        ):
            with self.subTest(command):
                self.assert_blocked_naming(command, TASK, reason, "run `epc pr ready <pr>`")
        self.assert_verdicts(
            [
                (0, f"gh api {command}", TASK)
                for command in (
                    f"{pull}/merge",
                    f"{pull}/reviews",
                    f"{pull}/reviews -f event=COMMENT -f body=APPROVE",
                    f"-X PATCH {pull} -f title=x",
                    "graphql -f query='mutation { disablePullRequestAutoMerge(input: {}) { x } }'",
                    "graphql -f query='mutation { addComment(input: {body: \"mergePullRequest\"}) { x } }'",
                    "graphql -f query='mutation($b: String!) { addComment(input: {body: $b}) { x } }'"
                    " -f b=mergePullRequest",
                    "graphql -f query='{ __type(name: \"MergePullRequestInput\") { name } }'",
                    "graphql -f query='{ mergePullRequest }'",
                )
            ]
        )

    def test_the_guard_blocks_gh_pr_review_approve_and_gh_pr_review_a_in_every_checkout_naming_the_user_as_approver_and_epc_pr_ready(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "gh pr review 12 --approve",
            TASK,
            "gh pr review --approve approves a pull request",
            "run `epc pr ready <pr>`",
        )
        self.assert_blocked_naming(
            "gh pr review -a 12",
            MAIN,
            "gh pr review -a approves a pull request",
            "run `epc pr ready <pr>`",
        )
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review 12 --approve",
                    "gh pr review -a 12",
                    "gh pr review --approve -b lgtm",
                    "gh -R o/r pr review 12 -a",
                    "gh pr -R o/r review --approve",
                )
            ]
        )

    def test_the_guard_blocks_gh_pr_review_a_clustered_with_another_short_option(self) -> None:
        self.assert_blocked_naming(
            "gh pr review 12 -ab lgtm", FEATURE, "gh pr review -a approves a pull request"
        )
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review 12 -ab lgtm",
                    "gh pr review 12 -aF notes.md",
                    "gh pr review 12 -abLGTM",
                )
            ]
        )

    def test_the_guard_passes_gh_pr_review_comment_and_gh_pr_review_request_changes(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review 12 --comment -b x",
                    "gh pr review 12 -c -b x",
                    "gh pr review 12 --request-changes -b x",
                    "gh pr review 12 -r -b x",
                    "gh pr review 12 -rF notes.md",
                )
            ]
        )

    def test_the_guard_passes_a_gh_pr_review_whose_bodys_value_is_approve(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review 12 --comment --body --approve",
                    "gh pr review 12 -c -b --approve",
                    "gh pr review 12 -r -b -a",
                    "gh pr review 12 --comment --body=--approve",
                    "gh pr review 12 -c -b--approve",
                    "gh pr review 12 -cb-a",
                    "gh pr review 12 -r --body-file --approve",
                    "gh pr review 12 -r -F -a",
                )
            ]
        )

    def test_the_guard_passes_gh_pr_review_help(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review --help",
                    "gh pr review -h",
                    "gh pr review 12 --approve --help",
                )
            ]
        )

    def test_the_guard_blocks_gh_pr_create_t_x_b_y_and_passes_gh_pr_create_draft_t_x_and_gh_pr_create_d_b_d(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "gh pr create -t x -b y", FEATURE, "add --draft", "`epc pr ready <pr>`"
        )
        self.assert_verdicts(
            [(2, 'gh pr create -t "-d" -b y', MAIN), (2, "gh pr create --body --draft", MAIN)]
            + [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in ("gh pr create --draft -t x", 'gh pr create -d -b "-d"')
            ]
        )

    def test_the_guard_blocks_gh_pr_view_12_json_title_comments_and_gh_issue_view_3_json_latest_reviews_and_passes_gh_pr_view_12_json_title_body(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "gh pr view 12 --json title,comments",
            MAIN,
            "gh pr view --json comments shows comments without their authors' trust levels",
        )
        self.assert_blocked_naming(
            "gh issue view 3 --json latestReviews", TASK, "run `epc issue view <issue>`"
        )
        self.assert_verdicts(
            [(0, "gh pr view 12 --json title,body", cwd) for cwd in self.checkouts()]
        )

    def test_the_guard_blocks_git_worktree_remove_force_of_a_task_worktree_naming_epc_worktree_remove(
        self,
    ) -> None:
        self.assert_blocked_naming(
            f"git worktree remove --force {TASK}",
            MAIN,
            "a task worktree",
            "`epc worktree remove <task>`",
        )

    def test_the_guard_blocks_git_worktree_remove_force_of_a_workspace_checkout_and_passes_one_outside_the_workspace_and_one_without_force(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, "git worktree remove -f ../../.tasks/epic-01-data/1/app", MAIN),
                (2, f"git worktree remove --force {FEATURE_PEER}", LIB),
                (2, f"git worktree remove --force {TASK}", PLAIN),
                (2, f'cd "$T" && git worktree remove --force {TASK}', MAIN),
                (0, f"git worktree remove --force {PLAIN}", MAIN),
                (0, f"git worktree remove --force {TMP / 'outside-folder'}", MAIN),
                (0, f"git worktree remove {TASK}", MAIN),
                (0, f"git worktree remove --force {TASK / 'src'}", MAIN),
                (0, 'git worktree remove --force "$wt"', MAIN),
            ]
        )

    def test_the_guard_blocks_git_commit_in_the_primary_checkout_naming_epc_task_start_task(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git commit -m x",
            MAIN,
            "run `epc task start <task>`",
        )

    def test_the_guard_blocks_git_stash_in_the_primary_checkout_naming_epc_task_start_task(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git stash",
            MAIN,
            "run `epc task start <task>`",
        )

    def test_the_guard_blocks_git_pull_in_the_primary_checkout_naming_git_pull_ff_only_and_in_a_feature_worktree_naming_epc_feature_merge(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git pull", MAIN, " in the primary checkout ", "; run `git pull --ff-only`"
        )
        self.assert_blocked_naming(
            "git pull",
            FEATURE,
            " in a feature worktree ",
            "; run `epc feature merge <feature> [<base>]`",
        )

    def test_the_guard_blocks_git_pull_in_a_peer_naming_epc_feature_start_branch_repo_repo(
        self,
    ) -> None:
        for command in ("git pull", "git rebase main", "git merge main"):
            with self.subTest(command=command):
                self.assert_blocked_naming(
                    command,
                    FEATURE_PEER,
                    " in a peer ",
                    "; run `epc feature start <branch> --repo <repo> --title <title>`",
                )

    def test_the_guard_blocks_git_stash_in_a_task_worktree_naming_a_commit_on_its_branch(
        self,
    ) -> None:
        self.assert_blocked_naming("git stash", TASK, " in a task worktree ", "; commit ")

    def test_the_guard_blocks_git_stash_in_a_feature_worktree_leaving_the_work_to_the_user(
        self,
    ) -> None:
        self.assert_blocked_naming("git stash", FEATURE, " in a feature worktree ", "to the user")

    def test_the_guard_blocks_git_stash_in_a_peer_leaving_the_peers_uncommitted_work_to_the_user(
        self,
    ) -> None:
        for peer in (FEATURE_PEER, TASK_PEER):
            with self.subTest(cwd=str(peer.relative_to(TMP))):
                self.assert_blocked_naming(
                    "git stash",
                    peer,
                    " in a peer ",
                    "to the user",
                )

    def test_the_guard_blocks_git_merge_feat_x_in_the_primary_checkout_naming_epc_pr_ready_n(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git merge feat/x", MAIN, "in the primary checkout", "run `epc pr ready <pr>`"
        )

    def test_each_block_is_one_line_naming_the_kind_of_checkout_it_found(self) -> None:
        cases = [
            ("git stash", MAIN, "the primary checkout"),
            ("git stash", FEATURE, "a feature worktree"),
            ("git stash", FEATURE_PEER, "a peer"),
            ("git stash", TASK, "a task worktree"),
            ("git rebase main", FEATURE_PEER, "a peer"),
            ("git switch main", FEATURE, "a feature worktree"),
        ]
        for command, cwd, kind in cases:
            with self.subTest(command=command, cwd=str(cwd.relative_to(TMP))):
                result = judged(command, cwd)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn(f" in {kind} ", result.stderr)

    def test_the_guard_passes_gh_pr_edit_of_a_base_or_a_label_and_gh_pr_and_issue_close(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr edit 12 --base main",
                    "gh pr edit 12 -B main --add-label x",
                    "gh pr close 12",
                    "gh issue close 3",
                )
            ]
        )

    def test_the_guard_blocks_gh_issue_edit_with_a_body_naming_epc_issue_edit(self) -> None:
        for command in (
            "gh issue edit 3 -b x",
            "gh issue edit 3 --body x",
            "gh issue edit 3 --body=x",
            "gh issue edit 3 -F body.md",
            "gh issue edit 3 --body-file body.md",
            "gh issue edit 3 -R o/r -b x",
            "gh issue edit 3 --body x --repo o/r",
            "gh -R o/r issue edit 3 --body-file body.md",
            "gh issue -R o/r edit 3 -F -",
        ):
            for cwd in self.checkouts():
                with self.subTest(command=command, cwd=cwd.name):
                    self.assert_blocked_naming(command, cwd, "run `epc issue edit <issue> ")

    def test_the_guard_blocks_gh_pr_edit_with_a_title_or_a_body_naming_epc_pr_edit(self) -> None:
        for command in (
            "gh pr edit 12 --title x",
            "gh pr edit 12 -t x",
            "gh pr edit 12 --body x",
            "gh pr edit 12 -b x",
            "gh pr edit 12 --body-file body.md",
            "gh pr edit 12 -B main -F body.md",
        ):
            for cwd in self.checkouts():
                with self.subTest(command=command, cwd=cwd.name):
                    self.assert_blocked_naming(command, cwd, "run `epc pr edit <pr> ")

    def test_the_guard_passes_gh_issue_edit_without_a_body(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh issue edit 3 --title x",
                    "gh issue edit 3 -R o/r --add-label x --milestone m",
                    "gh issue edit 3 --parent 1 --add-blocked-by 2",
                    "gh issue edit 3 --title --body",
                    "gh issue edit 3 -t -b",
                    "gh issue edit 3 -m -F",
                    "gh issue edit 3 -Rowner/Fb",
                    "gh issue create --title x --body y",
                    "gh issue comment 3 --body x",
                    "gh issue edit --help",
                )
            ]
        )

    def test_the_guard_passes_epc_plan_add(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (*self.checkouts(), WS, PLAIN)
                for command in (
                    "epc plan add 33 a.md b.md",
                    "epc plan add owner/repo#33 --before 12 a.md",
                    "epc plan add --backlog a.md",
                    "epc plan add 33 --pr 40",
                )
            ]
        )

    def test_the_guards_reasons_for_gh_pr_checkout_and_gh_co_name_reading_the_pr_and_taking_the_feature_over_at_the_users_word_with_epc_feature_start_branch_take(
        self,
    ) -> None:
        for command in ("gh pr checkout 12", "gh co 12"):
            for cwd in self.checkouts():
                self.assert_blocked_naming(
                    command,
                    cwd,
                    "`epc pr view <pr>`",
                    "`gh pr diff <pr>`",
                    "if the user asks",
                    "`epc feature take <branch>`",
                )

    def test_the_guard_allows_gh_pr_view_12_and_gh_pr_view_12_json_title(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for command in ("gh pr view 12", "gh pr view 12 --json title")
                for cwd in self.checkouts()
            ]
        )

    def test_cd_into_a_task_worktree_then_git_rebase_passes_git_c_the_primary_checkout_rebase_is_blocked_a_relative_cd_resolves_against_the_payloads_cwd(
        self,
    ) -> None:
        (MAIN / "docs").mkdir(exist_ok=True)
        task = "../../.tasks/epic-01-data/1/app"
        self.assert_verdicts(
            [
                (0, f"cd {task} && git rebase main", MAIN),
                (0, f"cd {TASK} && git rebase main", MAIN),
                (0, f"(cd {task} && git status); cd {task}; git rebase main", MAIN),
                (2, f"(cd {task} && git status); git rebase main", MAIN),
                (2, "git -C ../../../../main/app rebase main", TASK),
                (2, f"git -C {MAIN} rebase main", PLAIN),
                (0, f"git -C {task} rebase main", MAIN),
                (2, "git -C ../../epic-01-data/app rebase main", MAIN),
                (2, f"cd {MAIN} && git rebase main", PLAIN),
                (0, f"cd {PLAIN} && git rebase main", MAIN),
                # A cd in a pipeline or a background job runs in a subshell.
                (2, f"cd {task} | git rebase main", MAIN),
                (2, f"git status | cd {task}; git rebase main", MAIN),
                (2, f"cd {task} & git rebase main", MAIN),
                (2, f"cd {task} |& cat; git rebase main", MAIN),
            ]
        )
        # The hook runs in the task worktree; the payload's cwd is main/app/docs.
        self.assertEqual(claude(TASK, "cd .. && git rebase main", MAIN / "docs").returncode, 2)

    def test_cd_into_a_directory_that_does_not_exist_yet_then_git_rebase_passes(self) -> None:
        self.assert_verdicts(
            [(0, "git worktree add -b epic/02-x ../fresh && cd ../fresh && git rebase main", MAIN)]
        )

    def test_cd_wt_then_git_rebase_passes_in_a_session_rooted_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, 'wt=../../.tasks/epic-01-data/1/app; cd "$wt" && git rebase main', MAIN),
                (0, 'git -C "$wt" rebase main', MAIN),
            ]
        )

    def test_a_heredoc_body_naming_git_rebase_passes(self) -> None:
        self.assert_verdicts(
            [
                (0, "cat > notes.md <<'EOF'\ngit rebase main\nEOF", MAIN),
                (2, "cat > notes.md <<'EOF'\nnotes\nEOF\ngit rebase main", MAIN),
            ]
        )

    def test_bash_c_with_a_blocked_command_is_blocked(self) -> None:
        self.assert_verdicts(
            [
                (2, "bash -c 'git rebase main'", MAIN),
                (2, "bash -lc 'git stash drop'", TASK),
                (0, "bash -c 'git rebase main'", TASK),
            ]
        )

    def test_unbalanced_quotes_pass(self) -> None:
        self.assert_verdicts(
            [
                (0, 'git rebase main "unclosed', MAIN),
                (0, "git commit -n -m 'oops", FEATURE),
                (0, "echo \"it's", MAIN),
                (0, "echo $(git stash drop", MAIN),
            ]
        )

    def test_a_command_in_a_checkout_outside_a_workspace_passes(self) -> None:
        commands = BLOCKED_EVERYWHERE + BLOCKED_FAST_FORWARD
        cases = [(0, "plain", command) for command in commands]
        cases += [
            (0, "ws", f"cd {PLAIN} && {command}")
            for command in commands
            if not command.startswith("gh ")
        ]
        failures = wrong_verdicts(cases, judged)
        self.assertEqual(failures, [], "\n".join(failures))

    def test_a_cwd_outside_a_workspace_runs_unguarded(self) -> None:
        outside = TMP / "outside"
        outside.mkdir(exist_ok=True)
        bare = TMP / "bare.git"
        if not bare.exists():
            git("init", "-q", "--bare", bare, cwd=TMP)
        for cwd in (outside, bare, bare / "objects"):
            with self.subTest(cwd=str(cwd.relative_to(TMP))):
                self.assertEqual(judged("git commit -n", cwd).returncode, 0)

    def test_a_linked_worktree_off_the_layouts_places_takes_a_feature_worktrees_rules(self) -> None:
        folder = Path(tempfile.mkdtemp(dir=TMP))
        for shape, (ws, worktree) in off_layout_worktrees(folder).items():
            primary = ws / "main" / "app"
            with self.subTest(shape):
                self.assertEqual(judged("git rebase main", worktree / "src").returncode, 2)
                self.assertEqual(judged("git commit -m x", worktree).returncode, 2)
                self.assertEqual(judged("git rebase main", primary).returncode, 2)

    def test_git_rules_hold_in_each_checkout_however_the_command_reaches_it(self) -> None:
        folder = Path(tempfile.mkdtemp(dir=TMP))
        stray = [worktree for _, worktree in off_layout_worktrees(folder).values()]
        outside = folder / "outside"
        git("worktree", "add", "-q", "--detach", outside, cwd=MAIN)
        self.addCleanup(git, "worktree", "remove", outside, cwd=MAIN)
        stray.append(outside)
        self.assert_verdicts(
            [
                (2, command, cwd)
                for checkout in (*self.checkouts(), *stray)
                for form, cwd in (
                    ("git {}", checkout),
                    (f"cd {checkout} && git {{}}", PLAIN),
                    (f"git -C {checkout} {{}}", PLAIN),
                )
                for command in (
                    form.format("commit --no-verify -m x"),
                    form.format("-c core.hooksPath=/dev/null commit -m x"),
                    form.format("stash"),
                )
            ]
            + [(0, f"git stash {read}", cwd) for read in ("list", "show") for cwd in (MAIN, TASK)]
        )

    def test_git_rules_pass_where_the_target_is_no_checkout_of_the_workspace(self) -> None:
        clone = WS / "tmp" / "throwaway"
        git("clone", "-q", MAIN, clone, cwd=TMP)
        self.addCleanup(shutil.rmtree, clone)
        commands = (
            "git commit --no-verify -m x",
            "git push --no-verify",
            "git -c core.hooksPath=/dev/null commit -m x",
            "git stash",
            "git rebase main",
        )
        self.assert_verdicts(
            [(0, command, cwd) for cwd in (clone, WS, WS / "missing") for command in commands]
            + [
                (0, f"{ahead} && {command}", MAIN)
                for ahead in (
                    f"cd {clone}",
                    'T=$(mktemp -d) && cd "$T" && git init',
                    'git clone -q . "$T/c" && cd "$T/c"',
                )
                for command in commands
            ]
            + [(2, f"git -C {TASK} commit -n -m x", clone)]
        )

    def test_a_target_in_a_variable_takes_only_the_rules_on_hooks_from_the_sessions_folder(
        self,
    ) -> None:
        skipping = {
            'cd "$WS/main/app" && git push --no-verify': "--no-verify",
            'cd "$WS/main/app" && git commit -n -m x': "-n",
            'git -C "$WS/main/app" commit --no-verify -m x': "--no-verify",
            'cd "$WS/main/app" && git -c core.hooksPath=/dev/null commit -m x': "-c core.hooksPath",
        }
        for command, option in skipping.items():
            for cwd in (MAIN, TASK, WS):
                with self.subTest(command=command, cwd=str(cwd.relative_to(TMP))):
                    result = judged(command, cwd)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(f"leave out `{option}`", result.stderr)
                    self.assertIn("path", result.stderr)
                    for kind in guard.KIND_NAMES.values():
                        self.assertNotIn(kind, result.stderr)
        self.assert_verdicts(
            [(0, command, PLAIN) for command in skipping]
            + [
                (0, f'cd "$T" && {command}', cwd)
                for cwd in (MAIN, WS)
                for command in (
                    "git push",
                    "git push -n",
                    "git commit -m x",
                    "git stash",
                    "git rebase main",
                )
            ]
        )

    def test_gh_rules_hold_for_the_whole_session(self) -> None:
        commands = (
            "gh pr merge 3 -R acme/app",
            "gh pr review 3 --approve",
            "gh pr ready 3",
            "gh pr view 3 --comments",
        )
        self.assert_verdicts(
            [
                (2, f"{ahead}{command}", cwd)
                for cwd in (*self.checkouts(), WS)
                for ahead in (
                    "",
                    "cd /tmp && ",
                    f"cd {PLAIN} && ",
                    'cd "$T" && ',
                    "git init . && ",
                    "GIT_DIR=x ",
                )
                for command in commands
            ]
            + [(2, "cd /tmp && bash -c 'gh pr merge 3'", MAIN)]
            + [(0, command, PLAIN) for command in commands]
            + [(2, f"cd {TASK} && {command}", PLAIN) for command in commands]
        )

    def test_a_gh_alias_is_judged_as_the_command_it_stands_for(self) -> None:
        self.assert_verdicts(
            [
                (2, "gh pr new -t x", TASK),
                (2, "gh pr -R o/r new -b --draft", TASK),
                (0, "gh pr new --draft -t x", TASK),
                (2, "gh pr co 12", TASK),
                (0, f"cd {PLAIN} && gh pr co 12", MAIN),
            ]
        )

    def test_a_rule_alone_makes_a_three_word_command_known(self) -> None:
        rule = guard.Rule("gh release create", ("--latest",), guard.EVERY, "x", "y")
        args = ["release", "-R", "o/r", "create", "v1", "--latest"]
        for rules, command in ((guard.RULES, "gh release"), ((rule,), "gh release create")):
            with self.subTest(command), mock.patch.object(guard, "RULES", rules):
                parsed = guard.invocation("gh", args, None)
                assert parsed is not None
                self.assertEqual(parsed[0], command)

    def test_gh_pr_checkout_is_judged_by_its_target(self) -> None:
        self.assert_verdicts(
            [
                (want, f"cd {target} && {command}", cwd)
                for command in ("gh pr checkout 12", "gh co 12")
                for want, target, cwd in ((0, PLAIN, MAIN), (2, TASK, PLAIN), (2, TASK, MAIN))
            ]
        )

    def test_a_gh_write_is_judged_by_the_app_of_the_workspace_it_runs_in(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, f"cd {SITE} && gh pr comment 3 -b hi", PLAIN),
                (0, f"cd {MAIN} && gh pr comment 3 -b hi", PLAIN),
                (0, "gh pr comment 3 -b hi", PLAIN),
                (0, f"cd {MAIN} && gh pr comment 3 -b hi", SITE),
                (2, f"cd {SITE} && gh pr comment 3 -b hi", MAIN),
            ]
        )

    def test_a_gh_block_names_no_place(self) -> None:
        for command, cwd in (
            ("gh pr merge 3", MAIN),
            ("gh pr merge 3", WS),
            ("gh pr comment 3 -b hi", SITE),
        ):
            with self.subTest(command=command, cwd=str(cwd.relative_to(TMP))):
                result = judged(command, cwd)
                self.assertEqual(result.returncode, 2)
                for kind in guard.KIND_NAMES.values():
                    self.assertNotIn(kind, result.stderr)

    def test_git_rules_hold_where_the_command_names_the_folder_it_runs_in(self) -> None:
        self.assert_verdicts(
            [
                (want, command, cwd)
                for folder in ('"$PWD"', '"$(git rev-parse --show-toplevel)"')
                for word in (folder, folder.strip('"'))
                for command in (f"cd {word} && git rebase main", f"git -C {word} rebase main")
                for want, cwd in ((2, MAIN), (0, TASK), (0, PLAIN))
            ]
        )

    def test_git_rules_hold_for_the_repo_that_git_dir_names(self) -> None:
        main = os.path.relpath(MAIN, TASK)
        self.assert_verdicts(
            [
                (2, f"git --git-dir={MAIN}/.git --work-tree={MAIN} stash", PLAIN),
                (2, f"git --work-tree {main} --git-dir {main}/.git rebase main", TASK),
                (2, f"git --git-dir={main}/.git --work-tree={main} rebase main", TASK),
                (2, f"git --git-dir=.git -C {main} rebase main", TASK),
                (2, f"git --work-tree={PLAIN} rebase main", MAIN),
                (0, f"git --work-tree={MAIN} rebase main", TASK),
                (0, f"git --git-dir={PLAIN}/.git --work-tree={PLAIN} stash", MAIN),
                (0, f"git --git-dir={PLAIN}/.git --work-tree={MAIN} commit -m x", TMP),
                (0, 'git --git-dir="$D" rebase main', MAIN),
            ]
        )

    def test_git_rules_pass_in_a_repo_the_command_clones(self) -> None:
        self.assert_verdicts(
            [
                (0, "git clone -q . tmp/c && git -C tmp/c stash", TASK),
                (0, "git clone --depth 1 . tmp/c && cd tmp/c && git commit -n -m x", MAIN),
                (2, "git clone -q . tmp/c && git stash", TASK),
                (2, "git clone https://example.invalid/x/new.git && git stash", TASK),
            ]
            + [
                (0, f"git clone {given} && git -C new commit -n -m x", TASK)
                for given in (
                    "https://example.invalid/x/new.git",
                    "--depth 1 https://example.invalid/x/new/",
                    "git@example.invalid:new.git",
                )
            ]
        )

    def test_the_guard_hook_holds_while_epc_is_upgraded(self) -> None:
        sh = shutil.which("sh")
        assert sh is not None
        install = "epc guard: epc is missing from PATH; install it: pipx install epicycle"
        for epc, message in (
            (None, install),
            (f"#!{sh}\necho broken >&2\nexit 1\n", "broken"),
            ("#!/nonexistent/python3\n", ""),
        ):
            folder = Path(tempfile.mkdtemp(dir=TMP))
            (folder / "sh").symlink_to(sh)
            if epc is not None:
                (folder / "epc").write_text(epc)
                (folder / "epc").chmod(0o755)
            env = dict(ENV, PATH=str(folder))
            with self.subTest(epc=epc):
                result = claude(MAIN, "git status", MAIN, env=env)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)


class FailureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))

    def test_epc_guard_blocks_a_payload_it_cannot_read(self) -> None:
        usages = (["--", "git status"], ["--cmd", "x"])
        with ThreadPoolExecutor(max_workers=16) as pool:
            payloads = pool.map(
                lambda text: run("epc", "guard", cwd=MAIN, input=text, check=False),
                [text for _, text in FAILS_CLOSED],
            )
            usage_results = pool.map(
                lambda args: run("epc", "guard", *args, cwd=MAIN, check=False), usages
            )
            cases = [
                (sentence, result, "the guard cannot read its input")
                for (sentence, _), result in zip(FAILS_CLOSED, payloads)
            ]
            cases += [
                (f"args={args}", result, "usage: epc guard")
                for args, result in zip(usages, usage_results)
            ]
        for sentence, result, wanted in cases:
            with self.subTest(sentence):
                self.assertEqual(result.returncode, 2)
                self.assertIn(wanted, result.stderr)

    def test_epc_guard_blocks_a_command_when_its_rules_raise(self) -> None:
        broken = self.dir / "kit"
        for path in ("bin", "lib"):
            shutil.copytree(
                ROOT / path, broken / path, ignore=shutil.ignore_patterns("__pycache__")
            )
        rules = broken / "lib" / "epicycle" / "guard.py"
        rules.write_text(
            rules.read_text() + "\n\ndef check(*args):\n    raise RuntimeError('rules broke')\n"
        )
        result = run(
            broken / "bin" / "epc",
            "guard",
            cwd=MAIN,
            input=guard_input("git status", MAIN),
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("the guard failed", result.stderr)
        self.assertIn("RuntimeError: rules broke", result.stderr)


if __name__ == "__main__":
    unittest.main()
